"""
scripts/weekly_optimize.py — K-083 (static-site version)

Weekly Bayesian optimizer.

Schedule: .github/workflows/weekly-optimize.yml (Mon 05:00 UTC).
Reads the last 90 days of completed (prediction, actual) pairs from
predictions.json, replays each prediction under candidate (pearson, top_k)
values with ma_trend_window_days fixed, and writes the winner to params.json.

The --no-traffic fix: the old version wrote the winner to Firestore and then
ran `gcloud run services update --no-traffic`, which created a revision that
never received traffic, so the live predictor kept the old params. Now the
winner is a file in the repo; the workflow commits it and the next daily run
(and the browser predictor) read that same file.

Replay uses the same model as the daily run (daily_predict.run_prediction):
the stored query window and hour_start, history cut at 00:00 UTC of the day
after the query, 1D bars for the MA-trend filter, and projected_high/low =
second highest/lowest consensus bar. The current params are evaluated as the
first point, so the winner is never worse than what is live.

Exit codes:
  0 — success, graceful skip (insufficient data), or params unchanged
  1 — hard fail
"""
import argparse
import logging
import multiprocessing
import sys
from datetime import datetime, timedelta
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
for _p in (str(_REPO_ROOT / "scripts"), str(_REPO_ROOT / "backend")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from skopt import gp_minimize  # noqa: E402
from skopt.space import Integer, Real  # noqa: E402

import historical_backtest as hb  # noqa: E402
from data_store import (  # noqa: E402
    OPTIMIZE_RUN_FIELDS,
    PREDICTOR_PARAMS_FIELDS,
    ParamSnapshot,
    _compute_params_hash,
    append_optimize_run,
    completed_pairs_since,
    load_active_params,
    load_predictions,
    save_active_params,
)
from mock_data import load_csv_history  # noqa: E402
from optimizer import (  # noqa: E402
    RANDOM_STATE,
    build_optimize_run_doc,
    build_predictor_params_doc,
    objective_score,
)

MIN_SAMPLES: int = 30          # corpus gate — exit 0 if fewer completed pairs
MAX_ITERATIONS: int = 50       # skopt n_calls
IMPROVEMENT_EPSILON: float = 1e-4
NO_IMPROVE_WINDOW: int = 20    # consecutive no-improvement iterations before early exit
CORPUS_WINDOW_DAYS: int = 90

HISTORY_1H_PATH = _REPO_ROOT / "history_database" / "Binance_ETHUSDT_1h.csv"
HISTORY_1D_PATH = _REPO_ROOT / "history_database" / "Binance_ETHUSDT_d.csv"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s — %(message)s",
)
logger = logging.getLogger("weekly_optimize")


class EarlyExitSignal(Exception):
    """Raised inside the skopt callback to stop gp_minimize early."""


# ---------------------------------------------------------------------------
# Corpus
# ---------------------------------------------------------------------------

def build_completed_pairs(records: dict, cutoff_dt: datetime) -> list:
    """Completed pairs since cutoff_dt, excluding 0-match predictions."""
    return [
        p for p in completed_pairs_since(records, cutoff_dt)
        if p["prediction"].get("projected_high") is not None
        and p["prediction"].get("hour_start") is not None
    ]


def make_snapshot(window: int, pearson: float, top_k: int) -> ParamSnapshot:
    return ParamSnapshot(
        ma_trend_window_days=int(window),
        ma_trend_pearson_threshold=float(pearson),
        top_k_matches=int(top_k),
        params_hash=_compute_params_hash(int(window), float(pearson), int(top_k)),
        optimized_at=None,
        source="optimizer",
    )


def _replay_task(args: tuple) -> tuple:
    """(query_ts, hour_start, actual_high, actual_low, window, pearson, top_k) → (high_hit, low_hit, scored)."""
    query_ts, hour_start, actual_high, actual_low, window, pearson, top_k = args
    try:
        pred = hb.replay_prediction(query_ts, int(hour_start), make_snapshot(window, pearson, top_k))
    except Exception:  # noqa: BLE001 — one bad pair must not abort the run
        return (0, 0, 0)
    if pred is None or pred.get("projected_high") is None:
        return (0, 0, 0)
    high_hit = actual_high is not None and actual_high >= pred["projected_high"]
    low_hit = actual_low is not None and actual_low <= pred["projected_low"]
    return (int(high_hit), int(low_hit), 1)


def evaluate_params(pairs: list, window: int, pearson: float, top_k: int, pool=None) -> float:
    """Objective for one candidate: 0.3·high_hit_rate + 0.7·low_hit_rate over replayed pairs."""
    tasks = [
        (p["prediction"]["query_ts"], p["prediction"]["hour_start"],
         p["actual"].get("actual_high"), p["actual"].get("actual_low"), window, pearson, top_k)
        for p in pairs
    ]
    results = pool.map(_replay_task, tasks) if pool is not None else [_replay_task(t) for t in tasks]
    return objective_score(
        sum(r[0] for r in results), sum(r[1] for r in results), sum(r[2] for r in results)
    )


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main(argv=None) -> None:  # noqa: C901 — orchestrator
    parser = argparse.ArgumentParser(description="Weekly Bayesian optimizer (writes params.json).")
    parser.add_argument("--n-calls", type=int, default=MAX_ITERATIONS)
    parser.add_argument("--workers", type=int, default=0, help="Worker processes (0 = all CPUs)")
    args = parser.parse_args(argv)

    # [1] Corpus
    cutoff_dt = datetime.utcnow() - timedelta(days=CORPUS_WINDOW_DAYS)
    records = load_predictions()
    completed_pairs = build_completed_pairs(records, cutoff_dt)
    logger.info("weekly_optimize: %d records, %d completed pairs in last %d days",
                len(records), len(completed_pairs), CORPUS_WINDOW_DAYS)

    # [2] Data-sufficiency guard
    if len(completed_pairs) < MIN_SAMPLES:
        logger.info("weekly_optimize: insufficient data: %d completed pairs found, minimum %d required "
                    "— exiting without optimization", len(completed_pairs), MIN_SAMPLES)
        sys.exit(0)

    # [3] Current params
    current = load_active_params()
    window = current.ma_trend_window_days
    logger.info("weekly_optimize: current params hash=%s source=%s pearson=%.4f top_k=%d",
                current.params_hash[:8], current.source, current.ma_trend_pearson_threshold,
                current.top_k_matches)

    # [4] History (loaded once; shared with workers via fork)
    try:
        history_1h = load_csv_history(HISTORY_1H_PATH)
        history_1d = load_csv_history(HISTORY_1D_PATH)
    except Exception as exc:
        logger.error("weekly_optimize: failed to load history CSVs: %s", exc)
        sys.exit(1)
    hb._init_globals(history_1h, history_1d, current)
    logger.info("weekly_optimize: loaded %d 1H bars, %d 1D bars", len(history_1h), len(history_1d))

    # [5] Bayesian search over (pearson, top_k); current params evaluated first
    space = [Real(0.2, 0.7), Integer(5, 30)]
    x0 = [min(max(current.ma_trend_pearson_threshold, 0.2), 0.7), min(max(current.top_k_matches, 5), 30)]
    no_improve_streak = [0]
    best_seen = [-float("inf")]
    last_result = [None]

    def cost_guard_callback(res):
        last_result[0] = res
        current_best = -min(res.func_vals)
        if (current_best - best_seen[0]) > IMPROVEMENT_EPSILON:
            best_seen[0] = current_best
            no_improve_streak[0] = 0
        else:
            no_improve_streak[0] += 1
        if no_improve_streak[0] >= NO_IMPROVE_WINDOW:
            raise EarlyExitSignal(
                f"early exit after {len(res.func_vals)} iterations — no improvement > "
                f"{IMPROVEMENT_EPSILON} over last {NO_IMPROVE_WINDOW} iterations"
            )

    started_at = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
    n_workers = args.workers if args.workers > 0 else multiprocessing.cpu_count()
    early_exit = False
    pool = multiprocessing.get_context("fork").Pool(processes=n_workers) if n_workers > 1 else None
    result = None
    try:
        def objective(x):
            return -evaluate_params(completed_pairs, window, float(x[0]), int(x[1]), pool)
        try:
            result = gp_minimize(
                func=objective,
                dimensions=space,
                n_calls=args.n_calls,
                x0=x0,
                random_state=RANDOM_STATE,
                callback=[cost_guard_callback],
            )
        except EarlyExitSignal as sig:
            logger.info("weekly_optimize: %s", sig)
            early_exit = True
            result = last_result[0]
    finally:
        if pool is not None:
            pool.close()
            pool.join()

    if result is None:
        logger.error("weekly_optimize: optimization produced no result — aborting")
        sys.exit(1)

    func_vals = list(result.func_vals)
    iterations_run = len(func_vals)
    best_idx = func_vals.index(min(func_vals))
    winner_pearson = float(result.x_iters[best_idx][0])
    winner_top_k = int(result.x_iters[best_idx][1])
    winner_score = -func_vals[best_idx]
    current_score = -func_vals[0]  # x0 is evaluated first
    winner_hash = _compute_params_hash(window, winner_pearson, winner_top_k)
    completed_at = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")

    logger.info("weekly_optimize: winner pearson=%.4f top_k=%d score=%.4f (current %.4f) hash=%s "
                "iterations=%d early_exit=%s", winner_pearson, winner_top_k, winner_score,
                current_score, winner_hash[:8], iterations_run, early_exit)

    run_doc = build_optimize_run_doc(
        run_id=f"optimize-{datetime.utcnow().strftime('%Y-%m-%d')}",
        best_score=winner_score,
        best_params={"ma_trend_window_days": window, "pearson_threshold": winner_pearson, "top_k": winner_top_k},
        iterations_run=iterations_run,
        early_exit=early_exit,
        data_window_days=CORPUS_WINDOW_DAYS,
        sample_size=len(completed_pairs),
        started_at=started_at,
        completed_at=completed_at,
    )
    assert set(run_doc.keys()) == OPTIMIZE_RUN_FIELDS, "run_doc field mismatch"
    append_optimize_run(run_doc)

    # [6] Adopt the winner only if it changes params and scores strictly better
    if winner_hash == current.params_hash or winner_score <= current_score + IMPROVEMENT_EPSILON:
        logger.info("weekly_optimize: keeping current params (winner not better or identical)")
        sys.exit(0)

    active_doc = build_predictor_params_doc(
        ma_trend_window_days=window,
        pearson_threshold=winner_pearson,
        top_k=winner_top_k,
        optimized_at=completed_at,
    )
    assert set(active_doc.keys()) == PREDICTOR_PARAMS_FIELDS, "active_doc field mismatch"
    save_active_params(active_doc)
    logger.info("weekly_optimize: wrote params.json — the next daily run uses hash %s", winner_hash[:8])
    sys.exit(0)


if __name__ == "__main__":
    main()
