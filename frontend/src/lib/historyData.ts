// Loads the ETH/USDT history CSVs and the active predictor params that the
// daily GitHub Actions job publishes with the site. Cached for the page's life:
// the 1H file is ~3 MB (about 1 MB over the wire with compression) and is only
// fetched when the App page first needs it.

import { DATA_FILES, fetchJson, publicUrl } from '../utils/dataPaths'
import { DEFAULT_PREDICTOR_PARAMS, HistoryBar, HistorySet, PredictorParams, normalizeBarTime } from './predictor'

/** backend mock_data.load_csv_history: header row (date|unix, open, high, low, close), optional CryptoDataDownload URL line. */
export function parseHistoryCsv(text: string): HistoryBar[] {
  const lines = text.split(/\r?\n/).filter(l => l.trim())
  if (!lines.length) return []
  const isCdd = lines[0].trim().startsWith('http')
  const header = lines[isCdd ? 1 : 0].split(',').map(h => h.trim().toLowerCase())
  const col = (name: string) => header.indexOf(name)
  const dateCol = col('date') >= 0 ? col('date') : col('unix') >= 0 ? col('unix') : 0
  const [o, h, l, c] = ['open', 'high', 'low', 'close'].map(col)
  const bars: HistoryBar[] = []
  for (const line of lines.slice(isCdd ? 2 : 1)) {
    const f = line.split(',')
    try {
      const bar = { date: normalizeBarTime(f[dateCol]), open: +f[o], high: +f[h], low: +f[l], close: +f[c] }
      if ([bar.open, bar.high, bar.low, bar.close].every(Number.isFinite)) bars.push(bar)
    } catch {
      // skip unparseable rows, like the Python loader
    }
  }
  if (isCdd) bars.reverse()
  return bars
}

let historyPromise: Promise<HistorySet> | null = null
let paramsPromise: Promise<PredictorParams> | null = null

async function fetchCsv(path: string): Promise<HistoryBar[]> {
  const res = await fetch(publicUrl(path))
  if (!res.ok) throw new Error(`Could not load price history (HTTP ${res.status}).`)
  return parseHistoryCsv(await res.text())
}

export function loadHistory(): Promise<HistorySet> {
  if (!historyPromise) {
    historyPromise = Promise.all([fetchCsv(DATA_FILES.history1h), fetchCsv(DATA_FILES.history1d)])
      .then(([h1, d1]) => ({ h1, d1 }))
      .catch(err => {
        historyPromise = null // allow a retry
        throw err
      })
  }
  return historyPromise
}

interface ParamsFile { ma_trend_window_days: number; pearson_threshold: number }

/** params.json written by the weekly optimizer; defaults when it doesn't exist yet. */
export function loadPredictorParams(): Promise<PredictorParams> {
  if (!paramsPromise) {
    paramsPromise = fetchJson<ParamsFile>(DATA_FILES.params)
      .then(p => ({ maTrendWindowDays: Number(p.ma_trend_window_days), maTrendPearsonThreshold: Number(p.pearson_threshold) }))
      .catch(() => DEFAULT_PREDICTOR_PARAMS)
  }
  return paramsPromise
}

/** Test hook. */
export function resetHistoryCache(): void {
  historyPromise = null
  paramsPromise = null
}
