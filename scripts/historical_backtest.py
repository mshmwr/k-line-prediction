"""
scripts/historical_backtest.py — K-085 (static-site version)

Re-runnable: rebuild predictions.json (+ outcomes) and summary.json from the CSVs
by simulating what the daily predictor would have output on each past day.

Lookahead safety: for day D only bars strictly before D 00:00 UTC are given to the
predictor (1H and 1D). Outcomes come from the full CSV (ground truth).

Usage:
    python scripts/historical_backtest.py [--days 365] [--workers 0] [--dry-run] [--keep-existing]

Doc ids use the same convention as daily_predict.py: "<date of the query bars>-23".
By default existing records in the window are recomputed with the current params;
--keep-existing leaves them alone (e.g. to keep predictions made by the daily job).
"""
import argparse
import bisect
import logging
import multiprocessing
import random
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional

_REPO_ROOT = Path(__file__).resolve().parents[1]
for _p in (str(_REPO_ROOT / "scripts"), str(_REPO_ROOT / "backend")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from data_store import (  # noqa: E402
    load_active_params,
    load_predictions,
    upsert_prediction,
    save_predictions,
)
from daily_predict import (  # noqa: E402
    HISTORY_1D_PATH,
    HISTORY_1H_PATH,
    compute_outcome,
    df_to_bar_list,
    load_csv_history_as_df,
    refresh_outcomes_and_summary,
    run_prediction,
)
from mock_data import load_csv_history  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s — %(message)s",
)
logger = logging.getLogger("historical_backtest")

# Worker globals (fork start method shares them copy-on-write)
_H1H: list = []
_H1D: list = []
_H1H_DATES: list = []
_H1D_DATES: list = []
_PARAMS = None


def _hour_start_for(d: date) -> int:
    """Deterministic hour_start per date so re-runs produce the same prediction."""
    return random.Random(d.toordinal()).randint(0, 17)


def query_window_before(history_1h: list, dates_1h: list, cutoff: str, hour_start: int) -> Optional[tuple]:
    """6 × 1H bars ending at the latest bar with hour == hour_start before `cutoff`.

    Same window as daily_predict.build_6h_query_window applied to the bars before
    cutoff. Returns (query_bars, number_of_bars_before_cutoff) or None.
    """
    cut = bisect.bisect_left(dates_1h, cutoff)
    anchor = None
    for idx in range(cut - 1, max(-1, cut - 49), -1):
        if int(history_1h[idx]["date"][11:13]) == hour_start:
            anchor = idx
            break
    if anchor is None or anchor < 5:
        return None
    return history_1h[anchor - 5: anchor + 1], cut


def predict_day(d: date) -> Optional[tuple]:
    """Simulate the daily run made on day D (bars before D 00:00 known).

    Returns (doc_id, prediction) or None when there is no usable window.
    """
    cutoff = f"{d.isoformat()} 00:00"
    hour_start = _hour_start_for(d)
    found = query_window_before(_H1H, _H1H_DATES, cutoff, hour_start)
    if found is None:
        return None
    query, cut = found
    if cut < 200:
        return None
    cut_1d = bisect.bisect_left(_H1D_DATES, cutoff)
    prediction = run_prediction(query, _PARAMS, _H1H[:cut], _H1D[:cut_1d], hour_start)
    prediction["source"] = "historical"
    doc_id = f"{query[-1]['date'][:10]}-23"
    return doc_id, prediction


def replay_prediction(query_ts: str, hour_start: int, params) -> Optional[dict]:
    """Re-run a stored prediction under `params`: same 6 query bars (ending at
    query_ts) and the same knowledge cutoff (00:00 UTC of the following day) as
    the daily run / rebuild used. Requires _init_globals to have been called."""
    anchor = bisect.bisect_left(_H1H_DATES, str(query_ts)[:16].replace("T", " "))
    if anchor >= len(_H1H_DATES) or _H1H_DATES[anchor] != str(query_ts)[:16].replace("T", " ") or anchor < 5:
        return None
    next_day = datetime.strptime(_H1H_DATES[anchor][:10], "%Y-%m-%d").date() + timedelta(days=1)
    cutoff = f"{next_day.isoformat()} 00:00"
    cut = bisect.bisect_left(_H1H_DATES, cutoff)
    cut_1d = bisect.bisect_left(_H1D_DATES, cutoff)
    return run_prediction(_H1H[anchor - 5: anchor + 1], params, _H1H[:cut], _H1D[:cut_1d], hour_start)


def _init_globals(h1h, h1d, params) -> None:
    global _H1H, _H1D, _H1H_DATES, _H1D_DATES, _PARAMS
    _H1H, _H1D, _PARAMS = h1h, h1d, params
    _H1H_DATES = [b["date"] for b in h1h]
    _H1D_DATES = [b["date"] for b in h1d]


def simulate_days(days: list, history_1h: list, history_1d: list, params, workers: int = 0) -> list:
    """Run predict_day for every day; returns [(doc_id, prediction)] (no None)."""
    _init_globals(history_1h, history_1d, params)
    n_workers = workers if workers > 0 else multiprocessing.cpu_count()
    if n_workers <= 1 or len(days) < 4:
        results = [predict_day(d) for d in days]
    else:
        ctx = multiprocessing.get_context("fork")
        with ctx.Pool(processes=n_workers) as pool:
            results = pool.map(predict_day, days, chunksize=4)
    return [r for r in results if r is not None]


def collect_pairs(days: list, df, history_1h: list, history_1d: list, params, workers: int = 0) -> list:
    """[{prediction, actual}] for days whose prediction has matches and a complete outcome."""
    pairs = []
    for doc_id, pred in simulate_days(days, history_1h, history_1d, params, workers):
        if pred.get("top_k_count", 0) == 0:
            continue
        outcome = compute_outcome(pred, df)
        if outcome is None:
            continue
        pairs.append({"prediction": {**pred, "_doc_id": doc_id}, "actual": {**outcome, "_doc_id": doc_id}})
    return pairs


def main() -> None:
    parser = argparse.ArgumentParser(description="Rebuild predictions.json/summary.json from the CSVs.")
    parser.add_argument("--days", type=int, default=365, help="Calendar days to walk back (default: 365)")
    parser.add_argument("--workers", type=int, default=0, help="Worker processes (0 = all CPUs)")
    parser.add_argument("--dry-run", action="store_true", help="Print counts only — write nothing")
    parser.add_argument("--keep-existing", action="store_true", help="Do not overwrite records that already exist")
    args = parser.parse_args()
    if args.days < 5:
        parser.error("--days must be >= 5")

    params = load_active_params()
    logger.info("params_hash: %s (source: %s)", params.params_hash[:12], params.source)

    df = load_csv_history_as_df(HISTORY_1H_PATH)
    history_1h = df_to_bar_list(df)
    history_1d = load_csv_history(HISTORY_1D_PATH)
    logger.info("loaded %d 1H bars, %d 1D bars", len(history_1h), len(history_1d))

    # The last CSV bar bounds "today": simulate days up to the day after the last bar.
    last_day = datetime.strptime(history_1h[-1]["date"][:10], "%Y-%m-%d").date() + timedelta(days=1)
    start = last_day - timedelta(days=args.days - 1)
    days = [start + timedelta(days=i) for i in range(args.days)]
    logger.info("range: %s to %s (%d days)", days[0], days[-1], len(days))

    records = load_predictions()
    results = simulate_days(days, history_1h, history_1d, params, args.workers)
    wrote = skipped = 0
    for doc_id, pred in results:
        if args.keep_existing and doc_id in records:
            skipped += 1
            continue
        upsert_prediction(records, doc_id, pred)
        wrote += 1
    zero = sum(1 for _, p in results if p["top_k_count"] == 0)
    logger.info("simulated %d days: %d predictions (%d with 0 matches), wrote %d, kept %d existing",
                len(days), len(results), zero, wrote, skipped)

    if args.dry_run:
        logger.info("DRY RUN — nothing written")
        return

    # Outcomes are judged against the full CSV; "now" = just after the last bar.
    now_utc = datetime.strptime(history_1h[-1]["date"], "%Y-%m-%d %H:%M") + timedelta(hours=1)
    refresh_outcomes_and_summary(records, df, now_utc)


if __name__ == "__main__":
    main()
