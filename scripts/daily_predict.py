"""
scripts/daily_predict.py — K-080 (static-site version)

Daily prediction workflow: load CSVs, run prediction, backfill outcomes and
write the 30-day backtest summary — all into JSON files under
frontend/public/data/ (see backend/data_store.py). No Firestore, no GCP.

Usage:
    python scripts/daily_predict.py

Schedule: .github/workflows/daily.yml, right after the scraper step.
Params: read from params.json, which weekly_optimize.py writes — so the
weekly winner is what the next daily run uses.
Exits 0 on graceful skip (stale CSV / no 6H window).
"""
import logging
import math
import os
import random
import statistics
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional

import pandas as pd

# Ensure backend/ is on sys.path for imports from backend package
_REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO_ROOT / "backend"))

import predictor  # noqa: E402 — imported after path setup
from data_store import (  # noqa: E402
    ParamSnapshot,
    list_predictions_older_than,
    load_active_params,
    load_predictions,
    load_summary,
    save_predictions,
    save_summary,
    set_actual,
    upsert_prediction,
)
from mock_data import load_csv_history  # noqa: E402
from models import OHLCBar  # noqa: E402
from predictor import compute_stats, find_top_matches  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s — %(message)s",
)
logger = logging.getLogger("daily_predict")

HISTORY_1H_PATH = _REPO_ROOT / "history_database" / "Binance_ETHUSDT_1h.csv"
HISTORY_1D_PATH = _REPO_ROOT / "history_database" / "Binance_ETHUSDT_d.csv"
CSV_FRESHNESS_THRESHOLD_SECONDS = 90 * 60  # 90 minutes
CIRCUIT_BREAKER_LOW_HIT_THRESHOLD = 0.40


# ---------------------------------------------------------------------------
# Circuit breaker
# ---------------------------------------------------------------------------

def check_circuit_breaker(summary: Optional[dict]) -> bool:
    """Return True if today's new prediction should be skipped (low-edge condition).

    Condition: hit_rate_low < CIRCUIT_BREAKER_LOW_HIT_THRESHOLD AND sample_size >= 20,
    read from the latest summary.json. Missing/odd summary → False (fail-open).
    Unlike the Firestore version this no longer exits the run: outcomes and the
    summary are still recomputed, so the breaker releases once the 30-day window
    rolls past the bad stretch (the old exit made a tripped breaker permanent).
    """
    if not summary:
        logger.info("circuit breaker: no summary yet → proceed")
        return False
    try:
        hit_rate_low = float(summary.get("hit_rate_low", 1.0))
        sample_size = int(summary.get("sample_size", 0))
    except (TypeError, ValueError) as exc:
        logger.warning("circuit breaker: unreadable summary (%s) → skipped", exc)
        return False

    if hit_rate_low < CIRCUIT_BREAKER_LOW_HIT_THRESHOLD and sample_size >= 20:
        logger.warning(
            "circuit breaker: hit_rate_low=%.3f sample_size=%d → triggered",
            hit_rate_low,
            sample_size,
        )
        return True
    logger.info(
        "circuit breaker: hit_rate_low=%.3f sample_size=%d → passed%s",
        hit_rate_low,
        sample_size,
        " (cold-start guard)" if sample_size < 20 else "",
    )
    return False


# ---------------------------------------------------------------------------
# Data loading
# ---------------------------------------------------------------------------

def load_csv_history_as_df(path: Path) -> pd.DataFrame:
    """Read Binance_ETHUSDT_1h.csv into DataFrame with columns [open, high, low, close, time].

    'time' column holds normalized UTC datetime strings (YYYY-MM-DD HH:MM).
    """
    bars = load_csv_history(path)
    if not bars:
        raise ValueError(f"No bars loaded from {path}")
    df = pd.DataFrame(bars)
    # Rename 'date' → 'time' to match design spec column contract
    if "date" in df.columns and "time" not in df.columns:
        df = df.rename(columns={"date": "time"})
    return df[["open", "high", "low", "close", "time"]]


def build_query_window(df: pd.DataFrame, anchor_ts: datetime) -> pd.DataFrame:
    """Return the 24 × 1H bars ending at anchor_ts (inclusive).

    anchor_ts must be in the form 'YYYY-MM-DD HH:MM' after string formatting.
    Raises ValueError if fewer than 24 bars are available up to anchor_ts.
    """
    anchor_str = anchor_ts.strftime("%Y-%m-%d %H:%M")
    mask = df["time"] <= anchor_str
    subset = df[mask].tail(24)
    if len(subset) < 24:
        raise ValueError(
            f"Fewer than 24 bars available up to anchor {anchor_str}; "
            f"found {len(subset)}. CSV may be stale or truncated."
        )
    return subset.reset_index(drop=True)


def build_6h_query_window(df: pd.DataFrame, hour_start: int) -> pd.DataFrame:
    """Return exactly 6 × 1H bars whose window starts at hour_start.

    Finds the most recent bar in df where the hour == hour_start (anchor),
    then takes df.iloc[anchor_idx - 5 : anchor_idx + 1] — a 6-bar slice
    ending at the anchor.

    Raises ValueError if no bar with hour_start exists, or if fewer than 6
    bars are available before (and including) the anchor.

    K-084: replaces build_query_window for daily prediction runs.
    build_query_window (24-bar) is NOT modified — optimizer replay depends on it.
    """
    filtered = df[df["time"].str[11:13].astype(int) == hour_start]
    if filtered.empty:
        raise ValueError(
            f"No bars found at hour_start={hour_start} in CSV. "
            "CSV may be stale or missing that time slot."
        )
    anchor_idx = filtered.index[-1]
    # Locate positional index in df (not label-based) for clean iloc slice
    pos_idx = df.index.get_loc(anchor_idx)
    result = df.iloc[max(0, pos_idx - 5) : pos_idx + 1]
    if len(result) < 6:
        raise ValueError(
            f"Fewer than 6 bars available at hour_start={hour_start}; found {len(result)}."
        )
    return result.reset_index(drop=True)


# ---------------------------------------------------------------------------
# Prediction
# ---------------------------------------------------------------------------

def df_to_bar_list(frame: pd.DataFrame) -> list:
    """DataFrame [open, high, low, close, time] → list of predictor bar dicts ('date' key)."""
    return [
        {"open": float(o), "high": float(h), "low": float(l), "close": float(c), "date": str(t)}
        for o, h, l, c, t in zip(frame["open"], frame["high"], frame["low"], frame["close"], frame["time"])
    ]


def run_prediction(
    query_bars: list,
    params: ParamSnapshot,
    history_1h: list,
    history_1d: list,
    hour_start: int,        # K-084: sampled window start hour; stored on the prediction
) -> dict:
    """Run find_top_matches + compute_stats for one query window.

    query_bars / history_1h / history_1d: lists of bar dicts ('date' key).
    history_1d is the MA-trend history (30-day MA99 filter on daily bars), the
    same as the interactive predictor in the browser uses. Daily, historical
    rebuild and weekly optimizer all go through this one function so the params
    the optimizer picks are scored on exactly the model the daily run uses.

    Returns a prediction dict with every data_store.PREDICTION_FIELDS key.
    Zero-match case: catches ValueError, returns top_k_count=0 and null prices.
    """
    input_bars_ohlc = [
        OHLCBar(open=b["open"], high=b["high"], low=b["low"], close=b["close"], time=b["date"])
        for b in query_bars
    ]

    current_close = float(query_bars[-1]["close"])
    anchor_ts_str = str(query_bars[-1]["date"])
    created_at = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")

    previous_params = predictor.params
    predictor.params = params
    try:
        matches = find_top_matches(
            input_bars=input_bars_ohlc,
            history=history_1h,
            ma_history=history_1d,      # daily bars for the 30-day MA99 trend filter
            history_1d=None,            # skip the 1D chart overlay (not stored)
            hour_start=hour_start,      # K-084: intraday slot filter
        )
        stats = compute_stats(matches, current_close)

        # projected_median = mean of bar-72 close across top-K match future paths (0-indexed bar 71)
        bar_71_closes = [m.future_ohlc[71].close for m in matches if len(m.future_ohlc) >= 72]
        projected_median = float(statistics.mean(bar_71_closes)) if bar_71_closes else None

        # Trend label: win_rate proxy (>0.55 up, <0.45 down, else flat) — unchanged from K-080.
        win_rate = stats.win_rate
        if win_rate > 0.55:
            trend = "up"
        elif win_rate < 0.45:
            trend = "down"
        else:
            trend = "flat"

        return {
            "params_hash": params.params_hash,
            "projected_high": stats.second_highest.price,
            "projected_low": stats.second_lowest.price,
            "projected_median": projected_median,
            "top_k_count": len(matches),
            "trend": trend,
            "query_ts": anchor_ts_str,
            "created_at": created_at,
            "hour_start": hour_start,   # K-084
        }

    except ValueError as exc:
        logger.warning("zero matches for %s — prediction stored with top_k_count=0: %s", anchor_ts_str, exc)
        return {
            "params_hash": params.params_hash,
            "projected_high": None,
            "projected_low": None,
            "projected_median": None,
            "top_k_count": 0,
            "trend": "unknown",
            "query_ts": anchor_ts_str,
            "created_at": created_at,
            "hour_start": hour_start,   # K-084
        }
    finally:
        predictor.params = previous_params


# ---------------------------------------------------------------------------
# Outcome computation
# ---------------------------------------------------------------------------

def compute_outcome(prediction: dict, df: pd.DataFrame) -> Optional[dict]:
    """Given a prediction dict and the full CSV DataFrame, compute actual outcome metrics.

    Extracts 72-bar window from query_ts. Returns None if window is incomplete (< 72 bars).
    Uses simplified single-scalar MAE/RMSE (projected_path = [projected_median] * 72).
    Known Gap (K-082): per-bar path storage would improve accuracy.
    """
    query_ts_str = prediction.get("query_ts")
    projected_high = prediction.get("projected_high")
    projected_low = prediction.get("projected_low")
    projected_median = prediction.get("projected_median")

    if not query_ts_str:
        return None

    # Normalize to YYYY-MM-DD HH:MM for comparison
    try:
        # Support both "YYYY-MM-DD HH:MM" and "YYYY-MM-DD-HH" format
        if "T" in query_ts_str:
            qt = datetime.strptime(query_ts_str[:16], "%Y-%m-%dT%H:%M")
        elif len(query_ts_str) == 13 and query_ts_str[10] == "-":
            qt = datetime.strptime(query_ts_str, "%Y-%m-%d-%H")
        else:
            qt = datetime.strptime(query_ts_str[:16], "%Y-%m-%d %H:%M")
    except ValueError:
        logger.warning("compute_outcome: unparseable query_ts '%s' — skipping", query_ts_str)
        return None

    # Bars after query_ts: query_ts + 1H through query_ts + 72H
    start_dt = qt + timedelta(hours=1)
    end_dt = qt + timedelta(hours=72)
    start_str = start_dt.strftime("%Y-%m-%d %H:%M")
    end_str = end_dt.strftime("%Y-%m-%d %H:%M")

    window_df = df[(df["time"] >= start_str) & (df["time"] <= end_str)]

    if len(window_df) < 65:
        return None  # window not yet complete; caller logs and skips

    actual_bars = window_df.head(72)
    actual_closes = actual_bars["close"].tolist()
    actual_high = float(actual_bars["high"].max())
    actual_low = float(actual_bars["low"].min())

    high_hit: bool
    low_hit: bool
    if projected_high is not None:
        high_hit = any(float(h) >= projected_high for h in actual_bars["high"])
    else:
        high_hit = False  # null projected_high (0-match) → cannot compute; treated as miss

    if projected_low is not None:
        low_hit = any(float(l) <= projected_low for l in actual_bars["low"])
    else:
        low_hit = False

    # MAE/RMSE: simplified flat projection (K-080 Known Gap; K-082 extends to per-bar path)
    if projected_median is not None:
        n = len(actual_closes)
        projected_path = [projected_median] * n
        diffs = [abs(projected_path[i] - actual_closes[i]) for i in range(n)]
        sq_diffs = [(projected_path[i] - actual_closes[i]) ** 2 for i in range(n)]
        mae = float(statistics.mean(diffs))
        rmse = float(math.sqrt(statistics.mean(sq_diffs)))
    else:
        mae = 0.0
        rmse = 0.0

    return {
        "high_hit": high_hit,
        "low_hit": low_hit,
        "mae": mae,
        "rmse": rmse,
        "actual_high": actual_high,
        "actual_low": actual_low,
        "computed_at": datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


# ---------------------------------------------------------------------------
# Backfill and summary
# ---------------------------------------------------------------------------

def backfill_actuals(records: dict, df: pd.DataFrame, cutoff_ts: datetime) -> int:
    """For predictions older than cutoff_ts, compute and attach the actual outcome.

    Returns count of actuals written. Skips predictions with incomplete 72-bar windows
    and 0-match predictions. Recomputes existing actuals (idempotent, CSV-deterministic).
    """
    written = 0
    skipped = 0
    for pred in list_predictions_older_than(records, cutoff_ts):
        ts = pred["_doc_id"]
        if pred.get("projected_high") is None:
            continue  # 0-match prediction — nothing to score
        outcome = compute_outcome(pred, df)
        if outcome is None:
            skipped += 1
            continue
        set_actual(records, ts, outcome)
        written += 1

    logger.info("backfill_actuals: wrote %d actuals, skipped %d incomplete windows", written, skipped)
    return written


def compute_backtest_summary(records: dict, today: date, window_days: int = 30) -> Optional[dict]:
    """Aggregate completed (prediction, actual) pairs whose query_ts falls in the
    last `window_days` calendar days. Returns None if there are no completed pairs."""
    window_start = f"{(today - timedelta(days=window_days)).isoformat()} 00:00"
    pairs = []
    for doc_id in sorted(records):
        rec = records[doc_id]
        actual = rec.get("actual")
        qts = str(rec.get("query_ts") or "")[:16].replace("T", " ")
        if actual is None or qts < window_start:
            continue
        pairs.append({"prediction": rec, "actual": actual})

    if not pairs:
        return None

    def _agg(group: list) -> dict:
        return {
            "hit_rate_high": sum(1 for p in group if p["actual"]["high_hit"]) / len(group),
            "hit_rate_low": sum(1 for p in group if p["actual"]["low_hit"]) / len(group),
            "avg_mae": float(statistics.mean(p["actual"]["mae"] for p in group)),
            "sample_size": len(group),
        }

    overall = _agg(pairs)
    per_trend: dict = {}
    for trend_label in ("up", "down", "flat"):
        group = [p for p in pairs if p["prediction"].get("trend") == trend_label]
        if group:
            per_trend[trend_label] = _agg(group)

    return {
        "hit_rate_high": overall["hit_rate_high"],
        "hit_rate_low": overall["hit_rate_low"],
        "avg_mae": overall["avg_mae"],
        "avg_rmse": float(statistics.mean(p["actual"]["rmse"] for p in pairs)),
        "sample_size": len(pairs),
        "per_trend": per_trend,
        "window_days": window_days,
        "computed_at": datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def refresh_outcomes_and_summary(records: dict, df: pd.DataFrame, now_utc: datetime) -> Optional[dict]:
    """Backfill actuals (72h+ old predictions), then write predictions.json + summary.json."""
    backfill_actuals(records, df, now_utc - timedelta(hours=72))
    save_predictions(records)
    summary = compute_backtest_summary(records, now_utc.date())
    if summary is not None:
        save_summary(summary)
        logger.info(
            "wrote summary.json sample_size=%d hit_rate_high=%.2f hit_rate_low=%.2f",
            summary["sample_size"], summary["hit_rate_high"], summary["hit_rate_low"],
        )
    else:
        logger.info("no completed pairs for summary window")
    return summary


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------

def main() -> None:
    """freshness gate → params → prediction → backfill → summary, all to JSON."""
    csv_path = Path(os.environ.get("CSV_PATH", str(HISTORY_1H_PATH)))

    if not csv_path.exists():
        logger.error("CSV not found at %s; aborting", csv_path)
        sys.exit(1)

    # Freshness gate: CSV mtime must be within 90 minutes (the workflow scrapes first)
    mtime_age_seconds = (datetime.utcnow() - datetime.utcfromtimestamp(csv_path.stat().st_mtime)).total_seconds()
    if mtime_age_seconds > CSV_FRESHNESS_THRESHOLD_SECONDS:
        logger.warning(
            "CSV stale: last modified %.0f minutes ago (threshold: 90 min); exiting 0 (graceful skip)",
            mtime_age_seconds / 60,
        )
        sys.exit(0)

    params = load_active_params()
    logger.info("active params_hash: %s (source: %s)", params.params_hash[:12], params.source)

    df = load_csv_history_as_df(csv_path)
    history_1h = df_to_bar_list(df)
    history_1d = load_csv_history(HISTORY_1D_PATH)
    logger.info("loaded %d 1H bars, %d 1D bars", len(history_1h), len(history_1d))

    records = load_predictions()
    now_utc = datetime.utcnow()

    if check_circuit_breaker(load_summary()):   # K-097
        logger.warning("circuit breaker tripped: no new prediction today")
    else:
        # Anchor label: yesterday's 23:00 UTC (doc id format YYYY-MM-DD-HH)
        anchor_ts = (now_utc - timedelta(days=1)).replace(hour=23, minute=0, second=0, microsecond=0)
        hour_start = random.randint(0, 17)   # AC-084-HOUR-PICK
        logger.info("anchor_ts: %s hour_start: %d", anchor_ts.strftime("%Y-%m-%d %H:%M"), hour_start)
        try:
            query_df = build_6h_query_window(df, hour_start)
        except ValueError as exc:
            logger.warning("build_6h_query_window failed for hour_start=%d: %s", hour_start, exc)
            query_df = None

        if query_df is not None:
            prediction = run_prediction(df_to_bar_list(query_df), params, history_1h, history_1d, hour_start)
            ts = anchor_ts.strftime("%Y-%m-%d-%H")
            upsert_prediction(records, ts, prediction)
            logger.info("prediction ts=%s top_k_count=%d trend=%s",
                        ts, prediction["top_k_count"], prediction["trend"])

    refresh_outcomes_and_summary(records, df, now_utc)
    logger.info("daily_predict complete")


if __name__ == "__main__":
    main()
