import { test, expect, type Page } from '@playwright/test'

// K-081 — /backtest route E2E spec
// The page reads static JSON files (data/*.json, written by the daily and weekly
// Actions jobs). They are intercepted here so results don't depend on live data.

// ─── Mock payloads ─────────────────────────────────────────────────────────────

const mockSummary = {
  hit_rate_high: 0.75,
  hit_rate_low: 0.68,
  avg_mae: 12.3456,
  avg_rmse: 15.6789,
  sample_size: 28,
  window_days: 30,
  computed_at: '2026-05-02T04:00:00Z',
  per_trend: {
    up: { hit_rate_high: 0.8, hit_rate_low: 0.72, avg_mae: 11.1111, sample_size: 14 },
    down: { hit_rate_high: 0.65, hit_rate_low: 0.6, avg_mae: 14.2222, sample_size: 10 },
    flat: { hit_rate_high: 0.5, hit_rate_low: 0.5, avg_mae: 13.3333, sample_size: 4 },
  },
}

const mockParams = { ma_trend_window_days: 30, pearson_threshold: 0.45, top_k: 10, optimized_at: null }

const basePrediction = { params_hash: 'abc123', top_k_count: 10, trend: 'up', hour_start: 4, source: 'live' }

// Two predictions with realised outcomes, for the chart
const mockPredictions = {
  predictions: [
    {
      ...basePrediction,
      id: '2026-05-01-04',
      projected_high: 3200, projected_low: 3100, projected_median: 3150,
      query_ts: '2026-05-01 04:00', created_at: '2026-05-01T04:01:00Z',
      actual: {
        high_hit: true, low_hit: false, mae: 11.1, rmse: 14.2,
        actual_high: 3210, actual_low: 3090, computed_at: '2026-05-04T04:00:00Z',
      },
    },
    {
      ...basePrediction,
      id: '2026-05-02-04',
      projected_high: 3300, projected_low: 3200, projected_median: 3250,
      query_ts: '2026-05-02 04:00', created_at: '2026-05-02T04:01:00Z',
      actual: {
        high_hit: true, low_hit: true, mae: 10.5, rmse: 13.8,
        actual_high: 3320, actual_low: 3180, computed_at: '2026-05-05T04:00:00Z',
      },
    },
  ],
}

// ─── Route mock helper ─────────────────────────────────────────────────────────

async function mockBacktestData(page: Page, delayMs = 0) {
  for (const [file, payload] of [
    ['summary', mockSummary],
    ['params', mockParams],
    ['predictions', mockPredictions],
  ] as const) {
    await page.route(`**/data/${file}.json`, async route => {
      if (delayMs) await new Promise(resolve => setTimeout(resolve, delayMs))
      await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(payload) })
    })
  }
}

// ─── Test cases ────────────────────────────────────────────────────────────────

test.describe('AC-081-PLAYWRIGHT-SPEC — /backtest route', () => {
  // Case 1: route renders without console error; all 4 testids present + chart dimensions
  test('case 1: all 4 section testids present and chart has non-zero dimensions', async ({ page }) => {
    const consoleErrors: string[] = []
    page.on('console', msg => {
      if (msg.type() === 'error') consoleErrors.push(msg.text())
    })

    await mockBacktestData(page)
    await page.goto('/backtest')

    await expect(page.getByTestId('backtest-summary-card')).toBeVisible({ timeout: 10000 })
    await expect(page.getByTestId('per-trend-table')).toBeVisible()
    await expect(page.getByTestId('time-series-chart')).toBeVisible()
    await expect(page.getByTestId('active-params-card')).toBeVisible()

    // Values come from the mocked files, not the committed data
    await expect(page.getByTestId('summary-hit_rate_high')).toHaveText('75.0%')
    await expect(page.getByTestId('param-pearson_threshold')).toHaveText('0.45')

    // Chart container must have non-zero dimensions (AC-081-TIME-SERIES-CHART)
    const chartBox = await page.getByTestId('time-series-chart').boundingBox()
    expect(chartBox).not.toBeNull()
    expect(chartBox!.width).toBeGreaterThanOrEqual(600)
    expect(chartBox!.height).toBeGreaterThanOrEqual(240)

    // No console errors
    expect(consoleErrors.filter(e => !e.includes('ResizeObserver'))).toHaveLength(0)
  })

  // Case 2: per-trend table has exactly 3 data rows in order up → down → flat
  test('case 2: per-trend table has 3 rows in order up → down → flat', async ({ page }) => {
    await mockBacktestData(page)
    await page.goto('/backtest')
    await expect(page.getByTestId('per-trend-table')).toBeVisible({ timeout: 10000 })

    const rows = page.getByTestId('per-trend-table').locator('tbody tr')
    await expect(rows).toHaveCount(3)

    const firstCell = rows.nth(0).locator('td').first()
    const secondCell = rows.nth(1).locator('td').first()
    const thirdCell = rows.nth(2).locator('td').first()
    await expect(firstCell).toHaveText('up', { exact: true })
    await expect(secondCell).toHaveText('down', { exact: true })
    await expect(thirdCell).toHaveText('flat', { exact: true })
  })

  // Case 3: loading state — summary-card-loading visible while the data files load
  test('case 3: loading state shows summary-card-loading while fetch is pending', async ({ page }) => {
    // 600ms delay so we can catch the loading state
    await mockBacktestData(page, 600)

    await page.goto('/backtest')
    // Loading skeleton should be immediately visible before fetch resolves
    await expect(page.getByTestId('summary-card-loading')).toBeVisible({ timeout: 2000 })
  })

  // Case 4: error state — summary-card-error visible when the fetch fails
  test('case 4: error state shows summary-card-error when summary.json cannot be loaded', async ({ page }) => {
    await page.route('**/data/summary.json', route =>
      route.fulfill({ status: 500, contentType: 'application/json', body: '{"error":"Internal"}' })
    )

    await page.goto('/backtest')
    await expect(page.getByTestId('summary-card-error')).toHaveText('No backtest summary available yet', { timeout: 10_000 })
  })
})
