import type { Page } from '@playwright/test'

/**
 * The pattern search runs in the browser (src/lib/predictor.ts), so there is no
 * /api/predict or /api/merge-and-compute-ma99 request to intercept any more.
 * This helper keeps UI specs deterministic by replacing the two exported entry
 * points in the module that the Vite dev server sends to the page. Everything
 * else (hooks, response mapping, charts) stays real.
 *
 * Handlers return the raw snake_case response and may be async, e.g. to hold
 * the MA99 loading state open. Call before page.goto(). Dev server only.
 */
export interface PredictorMock {
  ma99: (timeframe: string) => object | Promise<object>
  predict?: (timeframe: string) => object | Promise<object>
}

const CSV_HEADER = 'date,open,high,low,close\n'

export async function mockPredictor(page: Page, mock: PredictorMock): Promise<void> {
  await page.exposeFunction('__mockMa99', (timeframe: string) => mock.ma99(timeframe))
  await page.exposeFunction('__mockPredict', (timeframe: string) => {
    if (!mock.predict) throw new Error('mockPredictor: predict was called but not mocked')
    return mock.predict(timeframe)
  })

  // The mocked functions ignore the history, so skip the ~3 MB CSV download.
  await page.route('**/data/history/*.csv', route =>
    route.fulfill({ status: 200, contentType: 'text/csv', body: CSV_HEADER })
  )

  await page.route(/\/src\/lib\/predictor\.ts(\?.*)?$/, async route => {
    const response = await route.fetch()
    let body = await response.text()
    for (const [name, binding] of [
      ['computeQueryMa99', '__mockMa99'],
      ['predictLocally', '__mockPredict'],
    ]) {
      const declaration = `export function ${name}(`
      if (!body.includes(declaration)) {
        throw new Error(`mockPredictor: "${declaration}" not found in predictor.ts`)
      }
      body = body.replace(declaration, `function __real_${name}(`)
      body += `\nexport function ${name}(_bars, timeframe) { return window.${binding}(timeframe) }\n`
    }
    // Drop etag/length headers: the body no longer matches them.
    await route.fulfill({ status: 200, contentType: 'text/javascript', body })
  })
}

/** Fulfil data/history-info.json (written by the daily Actions job). */
export async function mockHistoryInfo(page: Page, info: object): Promise<void> {
  await page.route('**/data/history-info.json', route =>
    route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(info) })
  )
}
