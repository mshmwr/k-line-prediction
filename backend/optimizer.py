"""
backend/optimizer.py — K-083

Pure helper functions for the weekly Bayesian optimizer.
Single responsibility: objective score, document builders, param_override context manager.
No file I/O, no subprocess calls, no module-level side effects.
"""
from contextlib import contextmanager

# ---------------------------------------------------------------------------
# Module constants
# ---------------------------------------------------------------------------

RANDOM_STATE: int = 42  # fixed seed for deterministic candidate sequence per session
HIGH_HIT_WEIGHT: float = 0.3  # projected_high is only ~+2% above close; inflated by normal ETH vol
LOW_HIT_WEIGHT: float = 0.7   # projected_low requires a genuine directional move; stronger edge signal


# ---------------------------------------------------------------------------
# param_override context manager
# ---------------------------------------------------------------------------

@contextmanager
def param_override(snapshot):
    """Temporarily replace predictor.params for one objective evaluation.

    Used on: backend/optimizer.py (evaluate_corpus), backend/tests/test_weekly_optimize.py
    Restores predictor.params unconditionally on __exit__ (even on exception).
    snapshot: ParamSnapshot — must have ma_trend_window_days, ma_trend_pearson_threshold,
              top_k_matches fields matching predictor.params attribute names.
    """
    import predictor as _predictor  # late import keeps this module importable without backend/ on sys.path
    original = _predictor.params
    _predictor.params = snapshot
    try:
        yield
    finally:
        _predictor.params = original  # unconditional restore — AC-083-OBJECTIVE-FUNCTION


# ---------------------------------------------------------------------------
# Objective
# ---------------------------------------------------------------------------

def objective_score(high_hits: int, low_hits: int, total: int) -> float:
    """HIGH_HIT_WEIGHT·high_hit_rate + LOW_HIT_WEIGHT·low_hit_rate (0.3/0.7).

    Returns 0.0 when nothing was scoreable (degenerate corpus — optimizer explores further).
    Replay of the corpus lives in scripts/weekly_optimize.py (evaluate_params).
    """
    if total == 0:
        return 0.0
    return HIGH_HIT_WEIGHT * (high_hits / total) + LOW_HIT_WEIGHT * (low_hits / total)


# ---------------------------------------------------------------------------
# Document builders — no Firestore I/O; pure dict construction
# ---------------------------------------------------------------------------

def build_predictor_params_doc(
    ma_trend_window_days: int,
    pearson_threshold: float,
    top_k: int,
    optimized_at: str,
) -> dict:
    """Build the params.json payload (data_store.save_active_params adds params_hash).

    Keys match data_store.PREDICTOR_PARAMS_FIELDS exactly.
    """
    return {
        "ma_trend_window_days": ma_trend_window_days,
        "pearson_threshold": pearson_threshold,
        "top_k": top_k,
        "optimized_at": optimized_at,
    }


def build_optimize_run_doc(
    run_id: str,
    best_score: float,
    best_params: dict,
    iterations_run: int,
    early_exit: bool,
    data_window_days: int,
    sample_size: int,
    started_at: str,
    completed_at: str,
) -> dict:
    """Build one optimize-runs.json entry.

    Keys match data_store.OPTIMIZE_RUN_FIELDS exactly.
    best_params: {"ma_trend_window_days": int, "pearson_threshold": float, "top_k": int}
    """
    return {
        "run_id": run_id,
        "best_score": best_score,
        "best_params": best_params,
        "iterations_run": iterations_run,
        "early_exit": early_exit,
        "data_window_days": data_window_days,
        "sample_size": sample_size,
        "started_at": started_at,
        "completed_at": completed_at,
    }
