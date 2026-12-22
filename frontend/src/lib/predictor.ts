// frontend/src/lib/predictor.ts
//
// Browser port of backend/predictor.py (find_top_matches, compute_stats and the
// MA99 helpers) plus the two former API handlers that used them:
//   POST /api/predict               → predictLocally()
//   POST /api/merge-and-compute-ma99 → computeQueryMa99()
//
// The site is fully static now, so the pattern search runs in the browser
// against the history CSVs shipped with the site (see lib/historyData.ts).
// The Python version stays the source of truth for the daily job; parity is
// checked by src/__tests__/predictor.parity.test.ts against fixtures that
// backend/tests/fixtures/generate_predictor_parity_cases.py writes.
//
// Floating point: numpy's convolve/corrcoef may sum in a different order, so
// values agree to ~1e-12, not bit for bit. Correlations are rounded to 4
// decimals exactly like Python, so rankings match except on exact ties.

export interface HistoryBar {
  date: string // 'YYYY-MM-DD HH:MM' UTC
  open: number
  high: number
  low: number
  close: number
}

export interface InputBar {
  open: number
  high: number
  low: number
  close: number
  time: string
}

export interface PredictorParams {
  maTrendWindowDays: number
  maTrendPearsonThreshold: number
}

export const DEFAULT_PREDICTOR_PARAMS: PredictorParams = {
  maTrendWindowDays: 180,
  maTrendPearsonThreshold: 0.4,
}

export const MA_WINDOW = 99
const MIN_BARS_FOR_MA_TREND = 2
export const FUTURE_LOOKAHEAD_BARS = 72
const TOP_K_DISPLAY = 5
const VOL_RATIO_MIN = 0.25
const VOL_RATIO_MAX = 4.0

// Output shapes mirror the old API JSON (snake_case) so the mapping in
// usePrediction stays the single place that converts to camelCase.
export interface RawBar { open: number; high: number; low: number; close: number; time: string }
export interface RawGap { from_date: string; to_date: string }
export interface RawMatch {
  id: string
  correlation: number
  historical_ohlc: RawBar[]
  future_ohlc: RawBar[]
  historical_ohlc_1d: RawBar[]
  future_ohlc_1d: RawBar[]
  start_date: string
  end_date: string
  historical_ma99: (number | null)[]
  future_ma99: (number | null)[]
  historical_ma99_1d: (number | null)[]
  future_ma99_1d: (number | null)[]
}
export interface RawSuggestion {
  label: string
  price: number
  pct: number
  occurrence_bar: number
  occurrence_window: string
  historical_time: string
}
export interface RawStats {
  highest: RawSuggestion
  second_highest: RawSuggestion
  second_lowest: RawSuggestion
  lowest: RawSuggestion
  win_rate: number
  mean_correlation: number
  consensus_forecast_1h: never[]
  consensus_forecast_1d: never[]
}
export interface RawPredictResponse {
  matches: RawMatch[]
  stats: RawStats
  query_ma99_1h: (number | null)[]
  query_ma99_1d: (number | null)[]
  query_ma99_gap_1h: RawGap | null
  query_ma99_gap_1d: RawGap | null
}
export interface RawMa99Response {
  query_ma99_1h: (number | null)[]
  query_ma99_1d: (number | null)[]
  query_ma99_gap_1h: RawGap | null
  query_ma99_gap_1d: RawGap | null
}

// ─── numeric helpers (numpy / statistics equivalents) ───────────────────────

/** Python round(x, nd) for the values we produce (half-even on ties). */
export function pyRound(x: number, nd: number): number {
  const m = 10 ** nd
  const y = x * m
  const r = Math.round(y)
  // Math.round rounds .5 up; Python rounds exact halves to even.
  if (Math.abs(y - Math.trunc(y)) === 0.5) {
    const down = Math.floor(y)
    return (down % 2 === 0 ? down : down + 1) / m
  }
  return r / m
}

function mean(a: number[]): number {
  let s = 0
  for (const v of a) s += v
  return s / a.length
}

/** numpy arr.std() (population). */
function std(a: number[]): number {
  if (a.length === 0) return NaN
  const m = mean(a)
  let s = 0
  for (const v of a) s += (v - m) * (v - m)
  return Math.sqrt(s / a.length)
}

export function zScoreNormalize(series: number[]): number[] {
  const s = std(series)
  if (s === 0) return series.map(() => 0)
  const m = mean(series)
  return series.map(v => (v - m) / s)
}

/** float(np.corrcoef(a, b)[0, 1]) with NaN → 0. */
export function pearsonCorrelation(a: number[], b: number[]): number {
  if (a.length < 2 || b.length < 2) return 0
  const n = Math.min(a.length, b.length)
  const ma = mean(a.slice(0, n))
  const mb = mean(b.slice(0, n))
  let sab = 0
  let saa = 0
  let sbb = 0
  for (let i = 0; i < n; i++) {
    const da = a[i] - ma
    const db = b[i] - mb
    sab += da * db
    saa += da * da
    sbb += db * db
  }
  const r = sab / Math.sqrt(saa) / Math.sqrt(sbb)
  if (Number.isNaN(r)) return 0
  return Math.max(-1, Math.min(1, r))
}

/** np.convolve(values, ones(window)/window, 'valid'). */
export function rollingMean(values: number[], window: number): number[] {
  if (values.length < window) return []
  const k = 1 / window
  const out: number[] = new Array(values.length - window + 1)
  for (let i = 0; i < out.length; i++) {
    let s = 0
    for (let j = 0; j < window; j++) s += values[i + j] * k
    out[i] = s
  }
  return out
}

function median(values: number[]): number {
  if (values.length === 0) return 0
  const s = [...values].sort((x, y) => x - y)
  const mid = Math.floor(s.length / 2)
  return s.length % 2 ? s[mid] : (s[mid - 1] + s[mid]) / 2
}

// ─── time helpers ───────────────────────────────────────────────────────────

/** backend time_utils.normalize_bar_time → 'YYYY-MM-DD HH:MM' (UTC). */
export function normalizeBarTime(raw: string | number): string {
  const value = String(raw ?? '').trim()
  if (!value) throw new Error(`Empty timestamp string: '${raw}'`)
  if (/^-?\d+$/.test(value)) {
    const n = Number(value)
    const abs = Math.abs(n)
    const seconds = abs >= 1e18 ? n / 1e9 : abs >= 1e15 ? n / 1e6 : abs >= 1e12 ? n / 1e3 : n
    return new Date(Math.floor(seconds) * 1000).toISOString().slice(0, 16).replace('T', ' ')
  }
  const m = value.match(/^(\d{4}-\d{2}-\d{2})(?:[ T](\d{2}):(\d{2})(?::\d{2})?)?$/)
  if (!m) throw new Error(`Unrecognized timestamp format: '${raw}'`)
  return `${m[1]} ${m[2] ?? '00'}:${m[3] ?? '00'}`
}

function normalizeTime(raw: string, timeframe: string): string {
  const t = (raw || '').trim()
  return timeframe === '1D' ? t.slice(0, 10) : t.slice(0, 16)
}

function barTime(bar: HistoryBar | InputBar): string {
  return 'date' in bar ? bar.date : bar.time
}

export function getBarHour(bar: HistoryBar | InputBar): number {
  const raw = barTime(bar)
  if (!raw) throw new Error('bar has no time field')
  const hour = Number.parseInt(raw.slice(11, 13), 10)
  if (!Number.isFinite(hour) || hour < 0 || hour > 23) throw new Error(`unrecognised time format: '${raw}'`)
  return hour
}

/** {normalized time → index}; later duplicates win, like the Python dict. */
export function historyTimeIndex(history: HistoryBar[], timeframe: string): Map<string, number> {
  const idx = new Map<string, number>()
  history.forEach((bar, i) => idx.set(normalizeTime(bar.date, timeframe), i))
  return idx
}

const closes = (bars: (HistoryBar | InputBar)[]) => bars.map(b => b.close)

// ─── MA99 helpers ───────────────────────────────────────────────────────────

function alignedMaSeries(windowBars: (HistoryBar | InputBar)[], precedingBars: (HistoryBar | InputBar)[]): number[] {
  const ma = rollingMean(closes([...precedingBars, ...windowBars]), MA_WINDOW)
  if (ma.length < windowBars.length) return []
  return ma.slice(ma.length - windowBars.length)
}

/** _compute_ma99_for_window: MA99 per window bar, null where prefix is short. */
export function computeMa99ForWindow(
  windowBars: (HistoryBar | InputBar)[],
  prefixBars: (HistoryBar | InputBar)[],
): (number | null)[] {
  // Only the last MA_WINDOW-1 prefix bars can affect the result.
  const prefix = prefixBars.length > MA_WINDOW - 1 ? prefixBars.slice(prefixBars.length - (MA_WINDOW - 1)) : prefixBars
  const all = closes([...prefix, ...windowBars])
  if (all.length < MA_WINDOW) return windowBars.map(() => null)
  const maFull = rollingMean(all, MA_WINDOW)
  const nPrefix = prefix.length
  return windowBars.map((_, j) => {
    const maIdx = nPrefix + j - (MA_WINDOW - 1)
    return maIdx >= 0 ? maFull[maIdx] : null
  })
}

export function extractMa99Gap(windowBars: InputBar[], values: (number | null)[]): RawGap | null {
  let start: string | null = null
  let end: string | null = null
  for (let i = 0; i < Math.min(windowBars.length, values.length); i++) {
    if (values[i] !== null) break
    const t = windowBars[i].time
    if (t && start === null) start = t
    if (t) end = t
  }
  return start ? { from_date: start, to_date: end ?? start } : null
}

export function getPrefixBars(history: HistoryBar[], firstTime: string, timeframe: string, index?: Map<string, number>): HistoryBar[] {
  if (!firstTime) return []
  const idx = (index ?? historyTimeIndex(history, timeframe)).get(normalizeTime(firstTime, timeframe))
  return idx !== undefined ? history.slice(0, idx) : []
}

function fetchMaTrendSeries(
  anchorEndTime: string,
  maHistory: HistoryBar[],
  timeIndex: Map<string, number>,
  params: PredictorParams,
): number[] {
  if (!anchorEndTime || maHistory.length === 0) return []
  const idx = timeIndex.get(normalizeTime(anchorEndTime, '1D'))
  if (idx === undefined) return []
  const windowEnd = idx + 1
  const windowStart = Math.max(0, windowEnd - params.maTrendWindowDays)
  const windowBars = maHistory.slice(windowStart, windowEnd)
  if (windowBars.length === 0) return []
  const prefixBars = maHistory.slice(Math.max(0, windowStart - MA_WINDOW), windowStart)
  const combined = [...closes(prefixBars), ...closes(windowBars)]
  if (combined.length < params.maTrendWindowDays + MA_WINDOW) return []
  const maFull = rollingMean(combined, MA_WINDOW)
  const out: number[] = []
  for (let j = 0; j < windowBars.length; j++) {
    const maIdx = prefixBars.length + j - (MA_WINDOW - 1)
    if (maIdx >= 0) out.push(maFull[maIdx])
  }
  return out
}

function queryMaSeries(inputBars: InputBar[], history: HistoryBar[], timeframe: string): number[] {
  const firstTime = inputBars.length ? normalizeTime(inputBars[0].time, timeframe) : ''
  const index = historyTimeIndex(history, timeframe)
  if (firstTime && index.has(firstTime)) {
    const startIdx = index.get(firstTime)!
    const preceding = history.slice(Math.max(0, startIdx - (MA_WINDOW - 1)), startIdx)
    const ma = alignedMaSeries(inputBars, preceding)
    if (ma.length >= 2) return ma
    if (inputBars.length < MA_WINDOW) {
      throw new Error('Need at least 98 prior historical bars before the input segment to compute MA99 trend.')
    }
  }
  if (inputBars.length < MA_WINDOW) {
    throw new Error('Input shorter than 99 bars must include time values that map to historical data for MA99 trend comparison.')
  }
  const ma = rollingMean(closes(inputBars), MA_WINDOW)
  if (ma.length < 2) {
    throw new Error('At least 100 bars are required when no prior historical context is available for MA99 trend comparison.')
  }
  return ma
}

function trendDirection(series: number[], epsilon = 1e-9): number {
  if (series.length < 2) return 0
  const delta = series[series.length - 1] - series[0]
  if (delta > epsilon) return 1
  if (delta < -epsilon) return -1
  return 0
}

function classifyTrendByPearson(series: number[], params: PredictorParams): number {
  const clean = series.filter(v => v != null)
  if (clean.length < 2) return 0
  const r = pearsonCorrelation(clean, clean.map((_, i) => i))
  if (r >= params.maTrendPearsonThreshold) return 1
  if (r <= -params.maTrendPearsonThreshold) return -1
  return 0
}

const safePct = (num: number, den: number) => (den === 0 ? 0 : num / den)

function candleFeatureVector(bars: (HistoryBar | InputBar)[]): number[] {
  const features: number[] = []
  let prevClose: number | null = null
  for (const b of bars) {
    const { open, high, low, close } = b
    features.push(
      safePct(close - open, open),
      safePct(high - low, open),
      safePct(high - Math.max(open, close), open),
      safePct(Math.min(open, close) - low, open),
      prevClose === null || prevClose === 0 ? 0 : (close - prevClose) / prevClose,
    )
    prevClose = close
  }
  return features
}

function pctStd(bars: (HistoryBar | InputBar)[]): number {
  const pct: number[] = []
  for (let i = 1; i < bars.length; i++) pct.push((bars[i].close - bars[i - 1].close) / bars[i - 1].close)
  return pct.length > 0 ? std(pct) : 0
}

function aggregateBarsTo1d(bars: HistoryBar[]): HistoryBar[] {
  const groups = new Map<string, HistoryBar>()
  for (const bar of bars) {
    const day = normalizeTime(bar.date, '1D')
    if (!day) continue
    const g = groups.get(day)
    if (!g) groups.set(day, { date: day, open: bar.open, high: bar.high, low: bar.low, close: bar.close })
    else {
      g.high = Math.max(g.high, bar.high)
      g.low = Math.min(g.low, bar.low)
      g.close = bar.close
    }
  }
  return [...groups.values()]
}

const toRaw = (b: HistoryBar, withTime: boolean): RawBar => ({
  open: b.open, high: b.high, low: b.low, close: b.close,
  // The API built match bars with OHLCBar(**dict_with_date_key), so their time
  // came back empty for the 1H bars; the 1D bars carried the date. Kept as is.
  time: withTime ? b.date : '',
})

// ─── find_top_matches ────────────────────────────────────────────────────────

export function findTopMatches(
  inputBars: InputBar[],
  history: HistoryBar[],
  timeframe: string,
  maHistory: HistoryBar[],
  history1d: HistoryBar[] | null,
  hourStart: number | null,
  params: PredictorParams,
  futureN = FUTURE_LOOKAHEAD_BARS,
): RawMatch[] {
  const n = inputBars.length
  if (n < MIN_BARS_FOR_MA_TREND) throw new Error(`At least ${MIN_BARS_FOR_MA_TREND} bars are required to compare trends.`)

  const queryFeatures = zScoreNormalize(candleFeatureVector(inputBars))
  const index1d = historyTimeIndex(maHistory, '1D')
  const maCache = new Map<string, number[]>()
  const maTrend = (endTime: string) => {
    const key = normalizeTime(endTime, '1D')
    let v = maCache.get(key)
    if (!v) {
      v = fetchMaTrendSeries(key, maHistory, index1d, params)
      maCache.set(key, v)
    }
    return v
  }

  const inputEndTime = n ? normalizeTime(inputBars[n - 1].time, '1D') : ''
  const query30dMa = maTrend(inputEndTime)
  if (query30dMa.length === 0) {
    throw new Error(
      `Unable to compute 30-day MA99 trend for ${inputEndTime}: ` +
      `ma_history requires at least ${params.maTrendWindowDays + MA_WINDOW} daily bars ending at that date.`,
    )
  }
  const queryDirection = classifyTrendByPearson(query30dMa, params)
  const queryLocalDirection = trendDirection(queryMaSeries(inputBars, history, timeframe))
  const queryVol = pctStd(inputBars)

  const results: { r: number; i: number }[] = []
  for (let i = 0; i < history.length - n - futureN; i++) {
    if (hourStart !== null && getBarHour(history[i]) !== hourStart) continue
    const window = history.slice(i, i + n)
    const cand30dMa = maTrend(window[n - 1].date)
    if (cand30dMa.length === 0) continue
    if (classifyTrendByPearson(cand30dMa, params) !== queryDirection) continue
    const candLocalDirection = trendDirection(alignedMaSeries(window, history.slice(Math.max(0, i - (MA_WINDOW - 1)), i)))
    if (queryLocalDirection !== 0 && candLocalDirection !== 0 && queryLocalDirection !== candLocalDirection) continue
    if (queryVol > 0) {
      const ratio = pctStd(window) / queryVol
      if (!(VOL_RATIO_MIN <= ratio && ratio <= VOL_RATIO_MAX)) continue
    }
    const candleScore = pearsonCorrelation(queryFeatures, zScoreNormalize(candleFeatureVector(window)))
    const r = cand30dMa.length !== query30dMa.length
      ? pyRound(candleScore, 4)
      : pyRound(0.6 * candleScore + 0.4 * pearsonCorrelation(query30dMa, cand30dMa), 4)
    results.push({ r, i })
  }

  if (results.length === 0) {
    const label = ({ 1: 'up', '-1': 'down', 0: 'flat' } as Record<string, string>)[String(queryDirection)] ?? 'unknown'
    throw new Error(`No historical matches found with MA99 trend direction '${label}'. Try a different input range.`)
  }

  // Stable sort, highest first — same order as Python's list.sort(reverse=True).
  results.sort((a, b) => b.r - a.r)
  const index1dOverlay = history1d && history1d.length ? historyTimeIndex(history1d, '1D') : null

  return results.slice(0, TOP_K_DISPLAY).map(({ r, i }) => {
    const window = history.slice(i, i + n)
    const future = history.slice(i + n, i + n + futureN)
    const combined = computeMa99ForWindow([...window, ...future], history.slice(Math.max(0, i - (MA_WINDOW - 1)), i))

    let hist1d: HistoryBar[] = []
    let fut1d: HistoryBar[] = []
    let histMa1d: (number | null)[] = []
    let futMa1d: (number | null)[] = []
    if (history1d && history1d.length) {
      hist1d = aggregateBarsTo1d(window)
      fut1d = aggregateBarsTo1d(future)
      if (hist1d.length) {
        const prefix1d = getPrefixBars(history1d, hist1d[0].date, '1D', index1dOverlay!)
        const combined1d = computeMa99ForWindow([...hist1d, ...fut1d], prefix1d)
        histMa1d = combined1d.slice(0, hist1d.length)
        futMa1d = combined1d.slice(hist1d.length)
      }
    }

    return {
      id: `match_${i}`,
      correlation: pyRound(r, 4),
      historical_ohlc: window.map(b => toRaw(b, false)),
      future_ohlc: future.map(b => toRaw(b, false)),
      historical_ohlc_1d: hist1d.map(b => toRaw(b, true)),
      future_ohlc_1d: fut1d.map(b => toRaw(b, true)),
      start_date: window[0].date,
      end_date: future[future.length - 1].date,
      historical_ma99: combined.slice(0, n),
      future_ma99: combined.slice(n),
      historical_ma99_1d: histMa1d,
      future_ma99_1d: futMa1d,
    }
  })
}

// ─── compute_stats ───────────────────────────────────────────────────────────

interface ProjectedBar { time_index: number; open: number; high: number; low: number; close: number }

function projectedFutureBars(matches: RawMatch[], currentClose: number): ProjectedBar[] {
  const out: ProjectedBar[] = []
  for (let index = 0; index < FUTURE_LOOKAHEAD_BARS; index++) {
    const projected: { open: number; high: number; low: number; close: number }[] = []
    for (const m of matches) {
      const base = m.historical_ohlc.length ? m.historical_ohlc[m.historical_ohlc.length - 1].close : 0
      if (!base || m.future_ohlc.length <= index) continue
      const bar = m.future_ohlc[index]
      projected.push({
        open: currentClose * (bar.open / base),
        high: currentClose * (bar.high / base),
        low: currentClose * (bar.low / base),
        close: currentClose * (bar.close / base),
      })
    }
    if (!projected.length) continue
    const open = median(projected.map(b => b.open))
    const close = median(projected.map(b => b.close))
    out.push({
      time_index: index + 1,
      open: pyRound(open, 2),
      high: pyRound(Math.max(median(projected.map(b => b.high)), open, close), 2),
      low: pyRound(Math.min(median(projected.map(b => b.low)), open, close), 2),
      close: pyRound(close, 2),
    })
  }
  return out
}

export function computeStats(matches: RawMatch[], currentClose: number, timeframe: string): RawStats {
  if (!matches.length) throw new Error('At least one match is required to compute statistics.')
  const bars = projectedFutureBars(matches, currentClose)
  if (bars.length < 2) throw new Error('At least two future bars are required to build order suggestions.')
  // Python sorted() is stable; Array.prototype.sort is stable too.
  const highs = [...bars].sort((a, b) => b.high - a.high)
  const lows = [...bars].sort((a, b) => a.low - b.low)
  const wins = bars.filter(b => b.close > currentClose)
  const label = (i: number) => (timeframe === '1D' ? `Day +${i}` : `Hour +${i}`)
  const suggestion = (name: string, c: ProjectedBar, price: number): RawSuggestion => ({
    label: name,
    price,
    pct: pyRound(((price - currentClose) / currentClose) * 100, 2),
    occurrence_bar: c.time_index,
    occurrence_window: label(c.time_index),
    historical_time: 'Consensus',
  })
  return {
    highest: suggestion('Highest', highs[0], highs[0].high),
    second_highest: suggestion('Second Highest', highs[1], highs[1].high),
    second_lowest: suggestion('Second Lowest', lows[1], lows[1].low),
    lowest: suggestion('Lowest', lows[0], lows[0].low),
    win_rate: pyRound(wins.length / bars.length, 4),
    mean_correlation: pyRound(mean(matches.map(m => m.correlation)), 4),
    consensus_forecast_1h: [],
    consensus_forecast_1d: [],
  }
}

// ─── former API handlers ────────────────────────────────────────────────────

/** history_utils._merge_bars: input bars replace same-time history bars; result sorted. */
export function mergeBars(history: HistoryBar[], inputBars: InputBar[], index?: Map<string, number>): HistoryBar[] {
  const withTime = inputBars.filter(b => b.time)
  if (!withTime.length) return history
  const idx = index ?? new Map(history.map((b, i) => [b.date, i]))
  const merged = history.slice()
  const extra = new Map<string, HistoryBar>()
  for (const b of withTime) {
    const date = normalizeBarTime(b.time)
    const bar = { date, open: b.open, high: b.high, low: b.low, close: b.close }
    const at = idx.get(date)
    if (at !== undefined) merged[at] = bar
    else extra.set(date, bar)
  }
  if (!extra.size) return merged
  return [...merged, ...extra.values()].sort((a, b) => (a.date < b.date ? -1 : a.date > b.date ? 1 : 0))
}

export interface HistorySet {
  h1: HistoryBar[]
  d1: HistoryBar[]
}

function queryMa99(inputBars: InputBar[], history: HistoryBar[], timeframe: string) {
  const prefix = getPrefixBars(history, inputBars[0]?.time ?? '', timeframe)
  const ma = computeMa99ForWindow(inputBars, prefix)
  return { ma, gap: extractMa99Gap(inputBars, ma) }
}

/** Former POST /api/merge-and-compute-ma99. */
export function computeQueryMa99(inputBars: InputBar[], timeframe: string, hist: HistorySet): RawMa99Response {
  const is1d = timeframe === '1D'
  const merged = mergeBars(is1d ? hist.d1 : hist.h1, inputBars)
  const { ma, gap } = queryMa99(inputBars, merged, timeframe)
  return is1d
    ? { query_ma99_1h: [], query_ma99_1d: ma, query_ma99_gap_1h: null, query_ma99_gap_1d: gap }
    : { query_ma99_1h: ma, query_ma99_1d: [], query_ma99_gap_1h: gap, query_ma99_gap_1d: null }
}

/** Former POST /api/predict (selected_ids was always empty from the UI). */
export function predictLocally(
  inputBars: InputBar[],
  timeframe: string,
  hist: HistorySet,
  params: PredictorParams = DEFAULT_PREDICTOR_PARAMS,
): RawPredictResponse {
  const is1d = timeframe === '1D'
  const merged = mergeBars(is1d ? hist.d1 : hist.h1, inputBars)
  const matches = is1d
    ? findTopMatches(inputBars, merged, timeframe, merged, hist.d1, null, params)
    : findTopMatches(inputBars, merged, timeframe, hist.d1, hist.d1, inputBars.length ? getBarHour(inputBars[0]) : null, params)
  if (!matches.length) throw new Error('No historical matches were found with the same MA99 trend direction.')
  const stats = computeStats(matches, inputBars[inputBars.length - 1].close, timeframe)
  const { ma, gap } = queryMa99(inputBars, merged, timeframe)
  return is1d
    ? { matches, stats, query_ma99_1h: [], query_ma99_1d: ma, query_ma99_gap_1h: null, query_ma99_gap_1d: gap }
    : { matches, stats, query_ma99_1h: ma, query_ma99_1d: [], query_ma99_gap_1h: gap, query_ma99_gap_1d: null }
}
