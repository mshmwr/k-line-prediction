# backend/predictor.py
import json as _json
import numpy as np
import statistics
from pathlib import Path as _Path
from typing import List, Optional, Tuple
from models import OHLCBar, MatchCase, OrderSuggestion, PredictStats
from mock_data import MOCK_HISTORY

_MA99_CACHE_PATH = _Path(__file__).resolve().parents[1] / "history_database" / "ma99_1d_cache.json"
_MA99_CACHE: dict = {}  # date_str → float; populated by build_ma99_cache()

MA_WINDOW = 99
MIN_BARS_FOR_MA_TREND = 2
FUTURE_LOOKAHEAD_BARS = 72
MA_TREND_WINDOW_DAYS = 30
MA_TREND_PEARSON_THRESHOLD = 0.4
TOP_K_DISPLAY = 5   # max matches returned by find_top_matches (display + backtest)
VOL_RATIO_MIN = 0.25   # K-094: reject candidate if std(pct) < VOL_RATIO_MIN * query std
VOL_RATIO_MAX = 4.0    # K-094: reject candidate if std(pct) > VOL_RATIO_MAX * query std

# K-078: single-namespace param object; default preserves byte-identical behavior.
# Scripts replace it with data_store.load_active_params() (frontend/public/data/params.json).
from data_store import DEFAULT_PARAMS, ParamSnapshot  # noqa: E402
params: ParamSnapshot = DEFAULT_PARAMS

def z_score_normalize(series: List[float]) -> List[float]:
    arr = np.array(series, dtype=float)
    std = arr.std()
    if std == 0:
        return [0.0] * len(series)
    return ((arr - arr.mean()) / std).tolist()

def pearson_correlation(a: List[float], b: List[float]) -> float:
    if len(a) < 2 or len(b) < 2:
        return 0.0
    corr = float(np.corrcoef(a, b)[0, 1])
    if np.isnan(corr):
        return 0.0
    return corr

def _extract_closes(bars) -> List[float]:
    return [b['close'] if isinstance(b, dict) else b.close for b in bars]

def _bar_value(bar, key: str) -> float:
    return float(bar[key] if isinstance(bar, dict) else getattr(bar, key))

def _bar_time(bar) -> str:
    if isinstance(bar, dict):
        return str(bar.get('date') or bar.get('time') or '')
    return str(getattr(bar, 'time', '') or '')

def _get_bar_hour(bar) -> int:
    """Extract integer hour (0–23) from a bar's time field.

    Accepts bar dict (key 'date' or 'time') or OHLCBar object.
    Time string format: 'YYYY-MM-DD HH:MM' or 'YYYY-MM-DD HH:MM:SS'.
    Raises ValueError for empty/missing time or unrecognised format.
    """
    raw = _bar_time(bar)
    if not raw:
        raise ValueError("bar has no time field")
    try:
        hour = int(raw[11:13])
    except (ValueError, IndexError):
        raise ValueError(f"unrecognised time format: {raw!r}")
    if not (0 <= hour <= 23):
        raise ValueError(f"unrecognised time format: {raw!r}")
    return hour

def _safe_pct(numerator: float, denominator: float) -> float:
    if denominator == 0:
        return 0.0
    return numerator / denominator

def _rolling_mean(values: List[float], window: int) -> List[float]:
    if len(values) < window:
        return []
    arr = np.array(values, dtype=float)
    kernel = np.ones(window, dtype=float) / window
    return np.convolve(arr, kernel, mode='valid').tolist()

def build_ma99_cache(history_1d: list, csv_path=None) -> None:
    """Pre-compute MA99 for every date in history_1d and persist to _MA99_CACHE_PATH.

    Sets the module-level _MA99_CACHE so _fetch_30d_ma_series can use the fast path.
    csv_path: used for mtime-based cache invalidation; pass None to skip mtime check.
    """
    global _MA99_CACHE
    csv_mtime = float(_Path(csv_path).stat().st_mtime) if csv_path and _Path(csv_path).exists() else None

    if _MA99_CACHE_PATH.exists():
        try:
            cached = _json.loads(_MA99_CACHE_PATH.read_text())
            if csv_mtime is None or cached.get("csv_mtime") == csv_mtime:
                _MA99_CACHE = cached["values"]
                return
        except Exception:
            pass

    closes = _extract_closes(history_1d)
    ma_values = _rolling_mean(closes, MA_WINDOW)
    # _rolling_mean with 'valid' mode: ma_values[j] = MA99 for history_1d[j + MA_WINDOW - 1]

    values: dict = {}
    for j, ma_val in enumerate(ma_values):
        bar = history_1d[j + MA_WINDOW - 1]
        date_str = _normalize_time(bar.get("date", ""), "1D")
        if date_str:
            values[date_str] = float(ma_val)

    try:
        _MA99_CACHE_PATH.write_text(_json.dumps({"csv_mtime": csv_mtime, "values": values}))
    except Exception:
        pass
    _MA99_CACHE = values


def _ma_trend_series(bars, window: int = MA_WINDOW) -> List[float]:
    closes = _extract_closes(bars)
    return _rolling_mean(closes, window)

def _normalize_time(raw: str, timeframe: str) -> str:
    raw = (raw or '').strip()
    if timeframe == '1D':
        return raw[:10]
    return raw[:16]

def _history_time_index(history, timeframe: str):
    return {
        _normalize_time(bar.get('date', ''), timeframe): idx
        for idx, bar in enumerate(history)
    }

def _aligned_ma_series(window_bars, preceding_bars) -> List[float]:
    combined = list(preceding_bars) + list(window_bars)
    ma = _ma_trend_series(combined)
    if len(ma) < len(window_bars):
        return []
    return ma[-len(window_bars):]

def _compute_ma99_for_window(
    window_bars,   # List[OHLCBar] or List[dict]
    prefix_bars,   # List[OHLCBar] or List[dict]
) -> List[Optional[float]]:
    """
    用 prefix_bars + window_bars 計算 MA99。
    回傳 len(window_bars) 個值，不足以計算的位置填 None。
    """
    combined = list(prefix_bars) + list(window_bars)
    closes = _extract_closes(combined)
    n_prefix = len(prefix_bars)

    if len(closes) < MA_WINDOW:
        return [None] * len(window_bars)

    ma_full = _rolling_mean(closes, MA_WINDOW)

    result: List[Optional[float]] = []
    for j in range(len(window_bars)):
        ma_idx = n_prefix + j - (MA_WINDOW - 1)
        result.append(float(ma_full[ma_idx]) if ma_idx >= 0 else None)
    return result


def _extract_ma99_gap(window_bars, ma99_values: List[Optional[float]]):
    """
    找出 ma99_values 開頭連續為 None 的日期範圍。
    若 bars 無時間戳，回傳 None（無法告知使用者日期）。

    注意：只偵測前綴連續 None（前置資料不足造成的缺口）。
    中間或末尾孤立的 None 不會被回報，也不屬於此函式的職責範圍。
    """
    from models import Ma99Gap
    gap_start: Optional[str] = None
    gap_end: Optional[str] = None
    for bar, val in zip(window_bars, ma99_values):
        if val is None:
            t = _bar_time(bar)
            if t and gap_start is None:
                gap_start = t
            if t:
                gap_end = t
        else:
            break
    if gap_start:
        return Ma99Gap(from_date=gap_start, to_date=gap_end or gap_start)
    return None


def get_prefix_bars(history: list, first_time: str, timeframe: str) -> list:
    """回傳 history 中 first_time 之前的所有 bars（不含 first_time 本身）。"""
    if not first_time:
        return []
    norm = _normalize_time(first_time, timeframe)
    idx = _history_time_index(history, timeframe).get(norm)
    return history[:idx] if idx is not None else []


def _fetch_30d_ma_series(anchor_end_time: str, ma_history_1d: list, time_index: Optional[dict] = None) -> List[float]:
    """Fetch trailing MA99 series (ma_trend_window_days long) ending at anchor_end_time.

    Fast path: reads from _MA99_CACHE when populated by build_ma99_cache().
    Slow path: computes on-the-fly from ma_history_1d (original behaviour).
    time_index: pre-built {date_str -> idx}; built on-demand if not provided.
    """
    if not anchor_end_time or not ma_history_1d:
        return []

    norm = _normalize_time(anchor_end_time, '1D')
    _tidx = time_index if time_index is not None else _history_time_index(ma_history_1d, '1D')
    idx = _tidx.get(norm)
    if idx is None:
        return []

    window_end = idx + 1
    window_start = max(0, window_end - params.ma_trend_window_days)
    window_bars = ma_history_1d[window_start:window_end]
    if not window_bars:
        return []

    # Fast path: look up pre-computed MA99 values from cache
    if _MA99_CACHE:
        result = []
        for b in window_bars:
            d = _normalize_time(b.get("date", ""), "1D")
            if d in _MA99_CACHE:
                result.append(_MA99_CACHE[d])
        return result

    # Slow path: compute MA99 on-the-fly
    prefix_start = max(0, window_start - MA_WINDOW)
    prefix_bars = ma_history_1d[prefix_start:window_start]

    combined_closes = _extract_closes(prefix_bars) + _extract_closes(window_bars)
    if len(combined_closes) < params.ma_trend_window_days + MA_WINDOW:
        return []

    ma_full = _rolling_mean(combined_closes, MA_WINDOW)
    n_prefix = len(prefix_bars)
    result = []
    for j in range(len(window_bars)):
        ma_idx = n_prefix + j - (MA_WINDOW - 1)
        if ma_idx >= 0:
            result.append(float(ma_full[ma_idx]))
    return result

def _query_ma_series(input_bars, history, timeframe: str) -> Tuple[List[float], str]:
    input_times = [_normalize_time(_bar_time(bar), timeframe) for bar in input_bars]
    first_time = input_times[0] if input_times else ''
    history_index = _history_time_index(history, timeframe) if history is not None else {}

    if first_time and first_time in history_index:
        start_idx = history_index[first_time]
        prefix_start = max(0, start_idx - (MA_WINDOW - 1))
        preceding = history[prefix_start:start_idx]
        ma = _aligned_ma_series(input_bars, preceding)
        if len(ma) >= 2:
            return ma, 'aligned'
        if len(input_bars) < MA_WINDOW:
            raise ValueError("Need at least 98 prior historical bars before the input segment to compute MA99 trend.")

    if len(input_bars) < MA_WINDOW:
        raise ValueError("Input shorter than 99 bars must include time values that map to historical data for MA99 trend comparison.")

    ma = _ma_trend_series(input_bars)
    if len(ma) < 2:
        raise ValueError("At least 100 bars are required when no prior historical context is available for MA99 trend comparison.")
    return ma, 'internal'

def _trend_direction(series: List[float], epsilon: float = 1e-9) -> int:
    if len(series) < 2:
        return 0
    delta = series[-1] - series[0]
    if delta > epsilon:
        return 1
    if delta < -epsilon:
        return -1
    return 0

def _classify_trend_by_pearson(series: List[float]) -> int:
    """Classify MA trend by Pearson correlation against a linear reference line.
    Returns 1 (up), -1 (down), or 0 (flat).
    """
    clean = [v for v in series if v is not None]
    if len(clean) < 2:
        return 0
    reference = list(range(len(clean)))
    r = pearson_correlation(clean, reference)
    if r >= params.ma_trend_pearson_threshold:
        return 1
    if r <= -params.ma_trend_pearson_threshold:
        return -1
    return 0

def _candle_feature_vector(bars) -> List[float]:
    features = []
    prev_close = None
    for bar in bars:
        open_ = _bar_value(bar, 'open')
        high = _bar_value(bar, 'high')
        low = _bar_value(bar, 'low')
        close = _bar_value(bar, 'close')
        body_pct = _safe_pct(close - open_, open_)
        range_pct = _safe_pct(high - low, open_)
        upper_wick_pct = _safe_pct(high - max(open_, close), open_)
        lower_wick_pct = _safe_pct(min(open_, close) - low, open_)
        close_return_pct = 0.0 if prev_close in (None, 0) else (close - prev_close) / prev_close
        features.extend([body_pct, range_pct, upper_wick_pct, lower_wick_pct, close_return_pct])
        prev_close = close
    return features

def _normalized_similarity(a: List[float], b: List[float]) -> float:
    return pearson_correlation(z_score_normalize(a), z_score_normalize(b))


def _future_window_label(bar_index: int, timeframe: str) -> str:
    if timeframe == '1D':
        return f'Day +{bar_index}'
    return f'Hour +{bar_index}'

def _median(values: List[float]) -> float:
    if not values:
        return 0.0
    return float(statistics.median(values))

def _aggregate_bars_to_1d(bars: list) -> list:
    """Aggregate list of bar dicts (with 'date' key) into daily OHLC bar dicts."""
    groups: dict = {}
    order: list = []
    for bar in bars:
        day = _normalize_time(_bar_time(bar), '1D')
        if not day:
            continue
        if day not in groups:
            groups[day] = {
                'date': day,
                'open': _bar_value(bar, 'open'),
                'high': _bar_value(bar, 'high'),
                'low': _bar_value(bar, 'low'),
                'close': _bar_value(bar, 'close'),
            }
            order.append(day)
        else:
            groups[day]['high'] = max(groups[day]['high'], _bar_value(bar, 'high'))
            groups[day]['low'] = min(groups[day]['low'], _bar_value(bar, 'low'))
            groups[day]['close'] = _bar_value(bar, 'close')
    return [groups[day] for day in order]


def _projected_future_bars(matches: List[MatchCase], current_close: float):
    """Build the per-bar consensus projection for the given match set.

    Returns up to FUTURE_LOOKAHEAD_BARS dicts with integer-valued
    `time_index` (1-based) and rounded open/high/low/close (2 decimals).
    Each bar's OHLC is the median-across-matches of scaled values, where
    scaling normalises each match's historical last close to `current_close`.

    K-013 contract note: this is the backend "all top-N matches" baseline.
    The frontend computes subset projections via
    `frontend/src/utils/statsComputation.ts::computeStatsFromMatches`; both
    sides are locked to the same algorithm by
    `backend/tests/fixtures/stats_contract_cases.json` (1e-6 tolerance).
    """
    projected_bars = []
    for index in range(FUTURE_LOOKAHEAD_BARS):
        projected = []
        for match in matches:
            base_price = match.historical_ohlc[-1].close if match.historical_ohlc else 0.0
            if not base_price or len(match.future_ohlc) <= index:
                continue
            bar = match.future_ohlc[index]
            projected.append({
                "open": current_close * (bar.open / base_price),
                "high": current_close * (bar.high / base_price),
                "low": current_close * (bar.low / base_price),
                "close": current_close * (bar.close / base_price),
            })
        if not projected:
            continue
        open_price = _median([bar["open"] for bar in projected])
        close_price = _median([bar["close"] for bar in projected])
        high_price = max(_median([bar["high"] for bar in projected]), open_price, close_price)
        low_price = min(_median([bar["low"] for bar in projected]), open_price, close_price)
        projected_bars.append({
            "time_index": index + 1,
            "open": round(open_price, 2),
            "high": round(high_price, 2),
            "low": round(low_price, 2),
            "close": round(close_price, 2),
        })
    return projected_bars

def find_top_matches(
    input_bars: List[OHLCBar],
    future_n: int = FUTURE_LOOKAHEAD_BARS,
    history=None,
    timeframe: str = '1H',
    ma_history=None,
    history_1d=None,
    hour_start: Optional[int] = None,   # K-084: intraday 6H window filter; None = pre-K-084 behavior
) -> List[MatchCase]:
    if history is None:
        history = MOCK_HISTORY
    if ma_history is None:
        ma_history = history
    n = len(input_bars)
    if n < MIN_BARS_FOR_MA_TREND:
        raise ValueError(f"At least {MIN_BARS_FOR_MA_TREND} bars are required to compare trends.")
    query_candle_features = _candle_feature_vector(input_bars)
    input_end_time = _normalize_time(_bar_time(input_bars[-1]), '1D') if input_bars else ''
    query_30d_ma = _fetch_30d_ma_series(input_end_time, ma_history)
    if not query_30d_ma:
        raise ValueError(
            f"Unable to compute 30-day MA99 trend for {input_end_time}: "
            f"ma_history requires at least {params.ma_trend_window_days + MA_WINDOW} daily bars ending at that date."
        )
    query_direction = _classify_trend_by_pearson(query_30d_ma)
    query_local_ma, _ = _query_ma_series(input_bars, history, timeframe)
    query_local_direction = _trend_direction(query_local_ma)
    _query_closes = np.array(_extract_closes(input_bars), dtype=float)
    _query_pct = np.diff(_query_closes) / _query_closes[:-1]
    query_vol = float(_query_pct.std()) if len(_query_pct) > 0 else 0.0
    _1d_index = _history_time_index(ma_history, '1D')
    results = []
    for i in range(0, len(history) - n - future_n):
        window = history[i:i + n]
        # K-084: skip positions where the window start hour != hour_start (when set)
        if hour_start is not None and _get_bar_hour(history[i]) != hour_start:
            continue
        candidate_end_time = _normalize_time(_bar_time(window[-1]), '1D')
        candidate_30d_ma = _fetch_30d_ma_series(candidate_end_time, ma_history, _1d_index)
        if not candidate_30d_ma:
            continue
        if _classify_trend_by_pearson(candidate_30d_ma) != query_direction:
            continue
        # Only the last MA_WINDOW-1 prefix bars affect the window-aligned MA99
        # values, so slice instead of copying the whole history[:i] each time
        # (identical output, O(n) instead of O(n^2) over the scan).
        candidate_local_ma = _aligned_ma_series(window, history[max(0, i - (MA_WINDOW - 1)):i])
        candidate_local_direction = _trend_direction(candidate_local_ma)
        if query_local_direction != 0 and candidate_local_direction != 0:
            if query_local_direction != candidate_local_direction:
                continue
        if query_vol > 0:
            _cand_closes = np.array(_extract_closes(window), dtype=float)
            _cand_pct = np.diff(_cand_closes) / _cand_closes[:-1]
            cand_vol = float(_cand_pct.std()) if len(_cand_pct) > 0 else 0.0
            ratio = cand_vol / query_vol
            if not (VOL_RATIO_MIN <= ratio <= VOL_RATIO_MAX):
                continue
        candle_score = _normalized_similarity(query_candle_features, _candle_feature_vector(window))
        if len(candidate_30d_ma) != len(query_30d_ma):
            r = round(candle_score, 4)
        else:
            ma_score = pearson_correlation(query_30d_ma, candidate_30d_ma)
            r = round(0.6 * candle_score + 0.4 * ma_score, 4)
        future = history[i + n:i + n + future_n]
        results.append((r, i, window, future))
    if not results:
        direction_label = {1: 'up', -1: 'down', 0: 'flat'}.get(query_direction, 'unknown')
        raise ValueError(
            f"No historical matches found with MA99 trend direction '{direction_label}'. "
            "Try a different input range."
        )
    results.sort(key=lambda x: x[0], reverse=True)
    top = results[:TOP_K_DISPLAY]
    matches = []
    for r, i, window, future in top:
        prefix = history[:i]
        n_win = len(window)
        combined_ma99 = _compute_ma99_for_window(
            list(window) + list(future),
            prefix,
        )

        hist_1d_bars: list = []
        fut_1d_bars: list = []
        hist_ma99_1d: List[Optional[float]] = []
        fut_ma99_1d: List[Optional[float]] = []
        if history_1d:
            hist_1d_bars = _aggregate_bars_to_1d(window)
            fut_1d_bars = _aggregate_bars_to_1d(future)
            if hist_1d_bars:
                first_1d_date = hist_1d_bars[0]['date']
                prefix_1d = get_prefix_bars(history_1d, first_1d_date, '1D')
                combined_ma99_1d = _compute_ma99_for_window(
                    hist_1d_bars + fut_1d_bars, prefix_1d
                )
                n_hist_1d = len(hist_1d_bars)
                hist_ma99_1d = combined_ma99_1d[:n_hist_1d]
                fut_ma99_1d = combined_ma99_1d[n_hist_1d:]

        matches.append(MatchCase(
            id=f"match_{i}",
            correlation=round(r, 4),
            historical_ohlc=[OHLCBar(**b) for b in window],
            future_ohlc=[OHLCBar(**b) for b in future],
            historical_ohlc_1d=[
                OHLCBar(open=b['open'], high=b['high'], low=b['low'], close=b['close'], time=b['date'])
                for b in hist_1d_bars
            ],
            future_ohlc_1d=[
                OHLCBar(open=b['open'], high=b['high'], low=b['low'], close=b['close'], time=b['date'])
                for b in fut_1d_bars
            ],
            start_date=window[0]['date'],
            end_date=future[-1]['date'],
            historical_ma99=combined_ma99[:n_win],
            future_ma99=combined_ma99[n_win:],
            historical_ma99_1d=hist_ma99_1d,
            future_ma99_1d=fut_ma99_1d,
        ))
    return matches

def compute_stats(matches: List[MatchCase], current_close: float, timeframe: str = '1H') -> PredictStats:
    """Compute the 4-bucket OrderSuggestion + win_rate + mean_correlation stats.

    K-013 (TD-008 Option C) contract:

    - The return of this function is the full-set baseline — the server only
      computes stats for all top-N matches returned by `find_top_matches`.
      When the user deselects some matches in the UI, the frontend recomputes
      subset stats locally via
      `frontend/src/utils/statsComputation.ts::computeStatsFromMatches`.
    - Both implementations are locked bit-exact (<= 1e-6 tolerance) by
      `backend/tests/fixtures/stats_contract_cases.json`. When this function
      changes, regenerate the fixture via
      `backend/tests/fixtures/generate_stats_contract_cases.py` and verify
      both `test_predictor.py::test_contract_*` and the frontend
      `statsComputation.test.ts` still pass.
    - The `consensus_forecast_1h/1d` fields on the returned `PredictStats`
      remain at their default `[]` (pre-existing behaviour, K-013 KG-013-01).
      The frontend injects projected bars into these fields on the subset
      branch; the full-set branch keeps them empty (no consensus chart).
    """
    if not matches:
        raise ValueError("At least one match is required to compute statistics.")
    projected_bars = _projected_future_bars(matches, current_close)
    if len(projected_bars) < 2:
        raise ValueError("At least two future bars are required to build order suggestions.")
    corrs = [m.correlation for m in matches]
    sorted_highs = sorted(projected_bars, key=lambda item: item["high"], reverse=True)
    sorted_lows = sorted(projected_bars, key=lambda item: item["low"])
    wins = [bar for bar in projected_bars if bar["close"] > current_close]

    def build_high_suggestion(label: str, candidate: dict) -> OrderSuggestion:
        return OrderSuggestion(
            label=label,
            price=candidate["high"],
            pct=round(((candidate["high"] - current_close) / current_close) * 100, 2),
            occurrence_bar=candidate["time_index"],
            occurrence_window=_future_window_label(candidate["time_index"], timeframe),
            historical_time="Consensus",
        )

    def build_low_suggestion(label: str, candidate: dict) -> OrderSuggestion:
        return OrderSuggestion(
            label=label,
            price=candidate["low"],
            pct=round(((candidate["low"] - current_close) / current_close) * 100, 2),
            occurrence_bar=candidate["time_index"],
            occurrence_window=_future_window_label(candidate["time_index"], timeframe),
            historical_time="Consensus",
        )

    return PredictStats(
        highest=build_high_suggestion('Highest', sorted_highs[0]),
        second_highest=build_high_suggestion('Second Highest', sorted_highs[1]),
        second_lowest=build_low_suggestion('Second Lowest', sorted_lows[1]),
        lowest=build_low_suggestion('Lowest', sorted_lows[0]),
        win_rate=round(len(wins) / len(projected_bars), 4),
        mean_correlation=round(statistics.mean(corrs), 4)
    )
