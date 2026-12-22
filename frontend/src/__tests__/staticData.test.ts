import { describe, expect, it } from 'vitest'
import { parseHistoryCsv } from '../lib/historyData'
import { freshnessHours, toHistoryInfo } from '../hooks/useHistoryUpload'
import { selectBars } from '../components/HistoryRangePicker'
import { lastThirtyDays, splitRecords } from '../hooks/useBacktestData'
import { publicUrl } from '../utils/dataPaths'

describe('parseHistoryCsv', () => {
  it('reads the repo CSV format', () => {
    const bars = parseHistoryCsv('date,open,high,low,close\n2017-08-17 04:00,301.13,302.57,298.0,301.61\n\n')
    expect(bars).toEqual([{ date: '2017-08-17 04:00', open: 301.13, high: 302.57, low: 298, close: 301.61 }])
  })

  it('reads CryptoDataDownload files newest-first and reverses them', () => {
    const text = [
      'https://www.CryptoDataDownload.com',
      'Unix,Date,Symbol,Open,High,Low,Close,Volume ETH',
      '1774652400000,2026-03-27 23:00:00,ETHUSDT,2,3,1,2.5,0',
      '1774648800000,2026-03-27 22:00:00,ETHUSDT,1,2,0.5,1.5,0',
    ].join('\n')
    expect(parseHistoryCsv(text).map(b => b.date)).toEqual(['2026-03-27 22:00', '2026-03-27 23:00'])
  })
})

describe('history info', () => {
  it('computes freshness like the old /api/history-info', () => {
    const now = Date.parse('2026-12-22T05:30:00Z')
    expect(freshnessHours('2026-12-21 23:00', false, now)).toBe(6)
    expect(freshnessHours('2026-12-21 00:00', true, now)).toBe(29)
    expect(freshnessHours(null, false, now)).toBeNull()
    const info = toHistoryInfo({
      '1H': { filename: 'a.csv', earliest: 'x', latest: '2026-12-21 23:00', bar_count: 10 },
      '1D': { filename: 'b.csv', earliest: 'x', latest: '2026-12-21 00:00', bar_count: 2 },
    }, now)
    expect(info['1H']).toEqual({ filename: 'a.csv', latest: '2026-12-21 23:00', bar_count: 10, freshness_hours: 6 })
  })
})

describe('selectBars (old GET /api/history/bars)', () => {
  const hist = Array.from({ length: 30 }, (_, i) => ({
    date: `2026-01-01 ${String(i % 24).padStart(2, '0')}:00`.replace('2026-01-01', i < 24 ? '2026-01-01' : '2026-01-02'),
    open: i, high: i + 1, low: i - 1, close: i,
  }))

  it('returns the inclusive range as editor rows', () => {
    const rows = selectBars(hist, '2026-01-01T00:00', '2026-01-01 11:00')
    expect(rows).toHaveLength(12)
    expect(rows[0]).toEqual({ open: '0', high: '1', low: '-1', close: '0', time: '2026-01-01 00:00' })
  })

  it('needs at least 12 bars and a forward range', () => {
    expect(() => selectBars(hist, '2026-01-01 00:00', '2026-01-01 05:00')).toThrow(/at least 12 hours/)
    expect(() => selectBars(hist, '2026-01-02 00:00', '2026-01-01 00:00')).toThrow(/start must be before end/)
  })
})

describe('backtest data helpers', () => {
  const rec = (id: string, query_ts: string, withActual: boolean) => ({
    id, query_ts, params_hash: 'h', projected_high: 2, projected_low: 1, projected_median: 1.5,
    top_k_count: 5, trend: 'up' as const, created_at: 'c',
    actual: withActual ? { high_hit: true, low_hit: false, mae: 1, rmse: 1, actual_high: 3, actual_low: 1, computed_at: 'c' } : null,
  })

  it('keeps the 30 days ending at the newest prediction', () => {
    const records = [rec('a', '2026-09-01 10:00', true), rec('b', '2026-10-15 10:00', true), rec('c', '2026-10-31 10:00', false)]
    expect(lastThirtyDays(records).map(r => r.id)).toEqual(['b', 'c'])
  })

  it('splits records into predictions and actuals with doc ids', () => {
    const { predictions, actuals } = splitRecords([rec('a', '2026-10-01 10:00', true), rec('b', '2026-10-02 10:00', false)])
    expect(predictions.map(p => p._doc_id)).toEqual(['a', 'b'])
    expect(actuals.map(a => a._doc_id)).toEqual(['a'])
    expect('actual' in predictions[0]).toBe(false)
  })
})

describe('publicUrl', () => {
  it('prefixes the Vite base path', () => {
    expect(publicUrl('data/summary.json')).toBe(`${import.meta.env.BASE_URL}data/summary.json`)
    expect(publicUrl('/diary.json')).toBe(`${import.meta.env.BASE_URL}diary.json`)
  })
})
