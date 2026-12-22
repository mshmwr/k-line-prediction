import { useEffect, useState } from 'react'
import type { BacktestSummary, ActiveParams, Prediction, ActualOutcome, ChartPoint } from '../types/backtest'

import { DATA_FILES, fetchJson } from '../utils/dataPaths'

// Static-site version: the daily GitHub Actions job writes these JSON files
// (backend/data_store.py) and they ship with the site. Firestore is gone.

type Status = 'loading' | 'ready' | 'error'

export interface BacktestDataResult {
  summary: BacktestSummary | null
  params: ActiveParams | null
  predictions: Prediction[]
  actuals: ActualOutcome[]
  chartPoints: ChartPoint[]
  status: Status
  error: string | null
}

interface PredictionRecord extends Omit<Prediction, '_doc_id'> {
  id: string
  actual: Omit<ActualOutcome, '_doc_id'> | null
}

/**
 * Defaults shown when params.json does not exist yet (the weekly optimizer has
 * never adopted new params). Matches backend data_store.DEFAULT_PARAMS.
 * AC-081-ACTIVE-PARAMS-CARD: card displays "Defaults — never optimized".
 */
const DEFAULT_ACTIVE_PARAMS_SENTINEL: Omit<ActiveParams, 'params_hash'> = {
  window_days: 180,
  pearson_threshold: 0.4,
  top_k: 10,
  optimized_at: null,
}

async function computeParamsHash(window_days: number, pearson: number, top_k: number): Promise<string> {
  const hashSource = `${window_days}:${pearson.toFixed(6)}:${top_k}`
  try {
    const encoded = new TextEncoder().encode(hashSource)
    const hashBuffer = await crypto.subtle.digest('SHA-256', encoded)
    const hashArray = Array.from(new Uint8Array(hashBuffer))
    return hashArray.map(b => b.toString(16).padStart(2, '0')).join('')
  } catch {
    // crypto.subtle unavailable in some test environments — use placeholder
    return hashSource
  }
}

async function fetchActiveParams(): Promise<ActiveParams> {
  let raw: { ma_trend_window_days: number; pearson_threshold: number; top_k: number; optimized_at?: string | null }
  try {
    raw = await fetchJson(DATA_FILES.params)
  } catch {
    const { window_days, pearson_threshold, top_k } = DEFAULT_ACTIVE_PARAMS_SENTINEL
    return { ...DEFAULT_ACTIVE_PARAMS_SENTINEL, params_hash: await computeParamsHash(window_days, pearson_threshold, top_k) }
  }
  const window_days = Number(raw.ma_trend_window_days)
  const pearson = Number(raw.pearson_threshold)
  const top_k = Number(raw.top_k)
  return {
    window_days,
    pearson_threshold: pearson,
    top_k,
    optimized_at: raw.optimized_at ?? null,
    params_hash: await computeParamsHash(window_days, pearson, top_k),
  }
}

async function fetchSummary(): Promise<BacktestSummary> {
  try {
    return await fetchJson<BacktestSummary>(DATA_FILES.summary)
  } catch {
    throw new Error('No backtest summary available yet')
  }
}

/** Records whose query_ts falls in the 30 days ending at the newest record. */
export function lastThirtyDays(records: PredictionRecord[]): PredictionRecord[] {
  if (!records.length) return []
  const newest = records.reduce((m, r) => (r.query_ts > m ? r.query_ts : m), '')
  const end = Date.parse(`${newest.slice(0, 16).replace(' ', 'T')}:00Z`)
  if (Number.isNaN(end)) return records
  const cutoff = new Date(end - 30 * 24 * 3600 * 1000).toISOString().slice(0, 16).replace('T', ' ')
  return records.filter(r => r.query_ts.slice(0, 16) >= cutoff)
}

export function splitRecords(records: PredictionRecord[]): { predictions: Prediction[]; actuals: ActualOutcome[] } {
  const predictions: Prediction[] = []
  const actuals: ActualOutcome[] = []
  for (const { id, actual, ...pred } of records) {
    predictions.push({ ...pred, _doc_id: id })
    if (actual) actuals.push({ ...actual, _doc_id: id })
  }
  return { predictions, actuals }
}

// ─── Chart points assembly ─────────────────────────────────────────────────────

function assembleChartPoints(predictions: Prediction[], actuals: ActualOutcome[]): ChartPoint[] {
  const actualsMap = new Map<string, ActualOutcome>()
  for (const a of actuals) {
    if (a._doc_id) actualsMap.set(a._doc_id, a)
  }
  const points: ChartPoint[] = []
  for (const p of predictions) {
    if (!p._doc_id || p.projected_median == null) continue
    const actual = actualsMap.get(p._doc_id)
    if (!actual) continue
    points.push({
      date: p.query_ts.slice(0, 10), // YYYY-MM-DD
      projectedMedian: p.projected_median,
      actualClose: (actual.actual_high + actual.actual_low) / 2,
    })
  }
  return points
}

// ─── Hook ──────────────────────────────────────────────────────────────────────

export function useBacktestData(): BacktestDataResult {
  const [status, setStatus] = useState<Status>('loading')
  const [error, setError] = useState<string | null>(null)
  const [summary, setSummary] = useState<BacktestSummary | null>(null)
  const [params, setParams] = useState<ActiveParams | null>(null)
  const [predictions, setPredictions] = useState<Prediction[]>([])
  const [actuals, setActuals] = useState<ActualOutcome[]>([])
  const [chartPoints, setChartPoints] = useState<ChartPoint[]>([])

  useEffect(() => {
    let cancelled = false

    async function load() {
      try {
        const [summaryResult, paramsResult, store] = await Promise.all([
          fetchSummary(),
          fetchActiveParams(),
          fetchJson<{ predictions: PredictionRecord[] }>(DATA_FILES.predictions),
        ])
        if (cancelled) return
        const { predictions: predsResult, actuals: actualsResult } = splitRecords(lastThirtyDays(store.predictions ?? []))
        const points = assembleChartPoints(predsResult, actualsResult)
        setSummary(summaryResult)
        setParams(paramsResult)
        setPredictions(predsResult)
        setActuals(actualsResult)
        setChartPoints(points)
        setStatus('ready')
      } catch (err) {
        if (cancelled) return
        setError(err instanceof Error ? err.message : String(err))
        setStatus('error')
      }
    }

    load()
    return () => { cancelled = true }
  }, [])

  return { summary, params, predictions, actuals, chartPoints, status, error }
}
