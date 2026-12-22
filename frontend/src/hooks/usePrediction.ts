import { useState } from 'react'
import { Ma99Gap, OHLCRow, PredictResponse } from '../types'
import { loadHistory, loadPredictorParams } from '../lib/historyData'
import { InputBar, computeQueryMa99, predictLocally } from '../lib/predictor'

// The pattern search used to be POST /api/predict on Cloud Run. The site is
// static now, so it runs in the browser (lib/predictor.ts) against the history
// CSVs published with the site. The response keeps the old API shape so the
// mapping below is unchanged.

function toInputBars(ohlcRows: OHLCRow[]): InputBar[] {
  return ohlcRows.map(r => ({
    open: Number(r.open),
    high: Number(r.high),
    low: Number(r.low),
    close: Number(r.close),
    time: r.time ?? '',
  }))
}

// Let React paint the loading state before the ~0.2 s synchronous search.
const nextFrame = () => new Promise<void>(resolve => setTimeout(resolve, 0))

function mapGap(raw: { from_date: string; to_date: string } | null | undefined): Ma99Gap | null {
  return raw ? { fromDate: raw.from_date, toDate: raw.to_date } : null
}

export function usePrediction() {
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)

  async function predict(
    ohlcRows: OHLCRow[],
    selectedIds: string[],
    timeframe: string = '1H',
  ): Promise<PredictResponse | null> {
    setLoading(true)
    setError(null)
    void selectedIds // the UI always asked for the full set; subsets are computed in workspaceComputation
    try {
      const [hist, params] = await Promise.all([loadHistory(), loadPredictorParams()])
      await nextFrame()
      // eslint-disable-next-line @typescript-eslint/no-explicit-any
      const raw: any = await predictLocally(toInputBars(ohlcRows), timeframe, hist, params)
      return {
        matches: raw.matches.map((m: any) => ({
          id: m.id,
          correlation: m.correlation,
          historicalOhlc: m.historical_ohlc ?? [],
          futureOhlc: m.future_ohlc ?? [],
          historicalOhlc1d: m.historical_ohlc_1d ?? [],
          futureOhlc1d: m.future_ohlc_1d ?? [],
          startDate: m.start_date,
          endDate: m.end_date,
          historicalMa99: m.historical_ma99 ?? [],
          futureMa99: m.future_ma99 ?? [],
          historicalMa991d: m.historical_ma99_1d ?? [],
          futureMa991d: m.future_ma99_1d ?? [],
        })),
        stats: {
          highest: {
            label: raw.stats.highest.label,
            price: raw.stats.highest.price,
            pct: raw.stats.highest.pct,
            occurrenceBar: raw.stats.highest.occurrence_bar,
            occurrenceWindow: raw.stats.highest.occurrence_window,
            historicalTime: raw.stats.highest.historical_time,
          },
          secondHighest: {
            label: raw.stats.second_highest.label,
            price: raw.stats.second_highest.price,
            pct: raw.stats.second_highest.pct,
            occurrenceBar: raw.stats.second_highest.occurrence_bar,
            occurrenceWindow: raw.stats.second_highest.occurrence_window,
            historicalTime: raw.stats.second_highest.historical_time,
          },
          secondLowest: {
            label: raw.stats.second_lowest.label,
            price: raw.stats.second_lowest.price,
            pct: raw.stats.second_lowest.pct,
            occurrenceBar: raw.stats.second_lowest.occurrence_bar,
            occurrenceWindow: raw.stats.second_lowest.occurrence_window,
            historicalTime: raw.stats.second_lowest.historical_time,
          },
          lowest: {
            label: raw.stats.lowest.label,
            price: raw.stats.lowest.price,
            pct: raw.stats.lowest.pct,
            occurrenceBar: raw.stats.lowest.occurrence_bar,
            occurrenceWindow: raw.stats.lowest.occurrence_window,
            historicalTime: raw.stats.lowest.historical_time,
          },
          winRate: raw.stats.win_rate,
          meanCorrelation: raw.stats.mean_correlation,
          consensusForecast1h: raw.stats.consensus_forecast_1h ?? [],
          consensusForecast1d: raw.stats.consensus_forecast_1d ?? [],
        },
        queryMa991h: raw.query_ma99_1h ?? [],
        queryMa991d: raw.query_ma99_1d ?? [],
        queryMa99Gap1h: mapGap(raw.query_ma99_gap_1h),
        queryMa99Gap1d: mapGap(raw.query_ma99_gap_1d),
      }
    } catch (e: unknown) {
      setError(e instanceof Error && e.message ? e.message : 'Prediction failed.')
      return null
    } finally {
      setLoading(false)
    }
  }

  async function computeMa99(
    ohlcRows: OHLCRow[],
    timeframe: string = '1H',
  ): Promise<{
    queryMa991h: (number | null)[]
    queryMa991d: (number | null)[]
    queryMa99Gap1h: Ma99Gap | null
    queryMa99Gap1d: Ma99Gap | null
  }> {
    const hist = await loadHistory()
    const raw = await computeQueryMa99(toInputBars(ohlcRows), timeframe, hist)
    return {
      queryMa991h: raw.query_ma99_1h ?? [],
      queryMa991d: raw.query_ma99_1d ?? [],
      queryMa99Gap1h: mapGap(raw.query_ma99_gap_1h),
      queryMa99Gap1d: mapGap(raw.query_ma99_gap_1d),
    }
  }

  return { predict, computeMa99, loading, error }
}
