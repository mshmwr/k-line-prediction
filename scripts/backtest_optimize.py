"""
scripts/backtest_optimize.py — K-086 (static-site version)

CSV-only experiment: simulate N days of daily predictions, then run the same
Bayesian search the weekly job runs, and print baseline vs winner. Writes nothing.

Usage:
    python scripts/backtest_optimize.py [--days 365] [--n-calls 50] [--workers N]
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
from data_store import _compute_params_hash, load_active_params  # noqa: E402
from daily_predict import HISTORY_1D_PATH, HISTORY_1H_PATH, df_to_bar_list, load_csv_history_as_df  # noqa: E402
from mock_data import load_csv_history  # noqa: E402
from optimizer import RANDOM_STATE  # noqa: E402
from weekly_optimize import evaluate_params  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s — %(message)s")
logger = logging.getLogger("backtest_optimize")


def main() -> None:
    parser = argparse.ArgumentParser(description="CSV-only backtest + Bayesian optimize experiment.")
    parser.add_argument("--days", type=int, default=365)
    parser.add_argument("--n-calls", type=int, default=50)
    parser.add_argument("--workers", type=int, default=0, help="Worker processes (0 = all CPUs)")
    args = parser.parse_args()
    if args.days < 5:
        parser.error("--days must be >= 5")
    if args.n_calls < 10:
        parser.error("--n-calls must be >= 10")

    params = load_active_params()
    window = params.ma_trend_window_days
    df = load_csv_history_as_df(HISTORY_1H_PATH)
    history_1h = df_to_bar_list(df)
    history_1d = load_csv_history(HISTORY_1D_PATH)

    last_day = datetime.strptime(history_1h[-1]["date"][:10], "%Y-%m-%d").date() + timedelta(days=1)
    days = [last_day - timedelta(days=args.days - 1 - i) for i in range(args.days)]
    pairs = hb.collect_pairs(days, df, history_1h, history_1d, params, args.workers)
    if not pairs:
        logger.error("0 pairs collected")
        sys.exit(1)

    base_high = sum(1 for p in pairs if p["actual"]["high_hit"]) / len(pairs)
    base_low = sum(1 for p in pairs if p["actual"]["low_hit"]) / len(pairs)
    print(f"\n=== Baseline ({len(pairs)} pairs  window={window} "
          f"pearson={params.ma_trend_pearson_threshold:.4f} top_k={params.top_k_matches}) ===")
    print(f"  high_hit={base_high:.1%}  low_hit={base_low:.1%}  score={0.3 * base_high + 0.7 * base_low:.4f}")

    n_workers = args.workers if args.workers > 0 else multiprocessing.cpu_count()
    with multiprocessing.get_context("fork").Pool(processes=n_workers) as pool:
        result = gp_minimize(
            func=lambda x: -evaluate_params(pairs, window, float(x[0]), int(x[1]), pool),
            dimensions=[Real(0.2, 0.7), Integer(5, 30)],
            n_calls=args.n_calls,
            x0=[params.ma_trend_pearson_threshold, params.top_k_matches],
            random_state=RANDOM_STATE,
        )

    best_idx = int(result.func_vals.argmin())
    pearson, top_k = float(result.x_iters[best_idx][0]), int(result.x_iters[best_idx][1])
    print(f"\n=== Optimizer result ({len(result.func_vals)} iterations, {n_workers} workers) ===")
    print(f"  window={window}  pearson={pearson:.4f}  top_k={top_k}  score={-result.func_vals[best_idx]:.4f} "
          f"(current {-result.func_vals[0]:.4f})  hash={_compute_params_hash(window, pearson, top_k)[:12]}")


if __name__ == "__main__":
    main()
