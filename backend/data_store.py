"""
backend/data_store.py — static-site data store (replaces firestore_config.py)

All state that used to live in Firestore now lives in JSON files committed to
the repo under frontend/public/data/. GitHub Actions writes them; the static
frontend reads them. No network, no credentials.

Files (all paths relative to DATA_DIR):
  params.json          active predictor params (written by weekly_optimize.py,
                       read by daily_predict.py / historical_backtest.py / frontend)
  predictions.json     every daily prediction + its realised outcome (actual)
  summary.json         latest 30-day backtest summary
  optimize-runs.json   audit trail of weekly optimizer runs (newest last)
  history-info.json    latest bar / bar count of the history CSVs (frontend)
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal, Optional

logger = logging.getLogger(__name__)

_REPO_ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = Path(os.environ.get("KLINE_DATA_DIR", str(_REPO_ROOT / "frontend" / "public" / "data")))

PARAMS_FILE = "params.json"
PREDICTIONS_FILE = "predictions.json"
SUMMARY_FILE = "summary.json"
OPTIMIZE_RUNS_FILE = "optimize-runs.json"
HISTORY_INFO_FILE = "history-info.json"

# ---------------------------------------------------------------------------
# Schema contracts (field names carried over from the Firestore documents)
# ---------------------------------------------------------------------------
PREDICTOR_PARAMS_FIELDS: frozenset = frozenset({
    "ma_trend_window_days",
    "pearson_threshold",
    "top_k",
    "optimized_at",
})

PREDICTION_FIELDS: frozenset = frozenset({
    "params_hash",
    "projected_high",
    "projected_low",
    "projected_median",
    "top_k_count",
    "trend",
    "query_ts",
    "created_at",
    "hour_start",
})

ACTUAL_FIELDS: frozenset = frozenset({
    "high_hit",
    "low_hit",
    "mae",
    "rmse",
    "actual_high",
    "actual_low",
    "computed_at",
})

BACKTEST_SUMMARY_FIELDS: frozenset = frozenset({
    "hit_rate_high",
    "hit_rate_low",
    "avg_mae",
    "avg_rmse",
    "sample_size",
    "per_trend",
    "window_days",
    "computed_at",
})

OPTIMIZE_RUN_FIELDS: frozenset = frozenset({
    "run_id",
    "best_score",
    "best_params",
    "iterations_run",
    "early_exit",
    "data_window_days",
    "sample_size",
    "started_at",
    "completed_at",
})


# ---------------------------------------------------------------------------
# Params
# ---------------------------------------------------------------------------

@dataclass
class ParamSnapshot:
    ma_trend_window_days: int
    ma_trend_pearson_threshold: float
    top_k_matches: int
    params_hash: str              # sha256 hex of canonical tuple
    optimized_at: Optional[str]   # ISO8601 or None
    source: Literal["file", "default", "optimizer"]


def _compute_params_hash(window: int, pearson: float, top_k: int) -> str:
    """Deterministic sha256 of canonical tuple (pearson at 6dp). Same formula as the
    frontend ActiveParamsCard so both sides show the same hash."""
    raw = f"{window}:{pearson:.6f}:{top_k}"
    return hashlib.sha256(raw.encode()).hexdigest()


DEFAULT_PARAMS = ParamSnapshot(
    ma_trend_window_days=180,
    ma_trend_pearson_threshold=0.4,
    top_k_matches=10,
    params_hash=_compute_params_hash(180, 0.4, 10),
    optimized_at=None,
    source="default",
)


def _path(name: str, data_dir: Optional[Path] = None) -> Path:
    return Path(data_dir) / name if data_dir is not None else DATA_DIR / name


def _read_json(path: Path, default):
    if not path.exists():
        return default
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, path)


def load_active_params(data_dir: Optional[Path] = None) -> ParamSnapshot:
    """Load the active params from params.json. Returns DEFAULT_PARAMS (with a
    warning) when the file is missing or malformed. Never returns None."""
    path = _path(PARAMS_FILE, data_dir)
    try:
        data = _read_json(path, None)
        if data is None:
            logger.info("data_store: %s not found; using DEFAULT_PARAMS", path)
            return DEFAULT_PARAMS
        window = int(data["ma_trend_window_days"])
        pearson = float(data["pearson_threshold"])
        top_k = int(data["top_k"])
        if top_k < 1:
            logger.warning("data_store: top_k=%d in %s is invalid; using DEFAULT_PARAMS", top_k, path)
            return DEFAULT_PARAMS
        optimized_at = data.get("optimized_at")
        return ParamSnapshot(
            ma_trend_window_days=window,
            ma_trend_pearson_threshold=pearson,
            top_k_matches=top_k,
            params_hash=_compute_params_hash(window, pearson, top_k),
            optimized_at=str(optimized_at) if optimized_at is not None else None,
            source="file",
        )
    except Exception as exc:  # malformed JSON, missing keys, bad types
        logger.warning("data_store: failed to read %s (%s: %s); using DEFAULT_PARAMS",
                       path, type(exc).__name__, exc)
        return DEFAULT_PARAMS


def save_active_params(doc: dict, data_dir: Optional[Path] = None) -> None:
    if set(doc.keys()) != PREDICTOR_PARAMS_FIELDS:
        raise ValueError(f"params doc keys {sorted(doc)} != {sorted(PREDICTOR_PARAMS_FIELDS)}")
    out = dict(doc)
    out["params_hash"] = _compute_params_hash(
        int(doc["ma_trend_window_days"]), float(doc["pearson_threshold"]), int(doc["top_k"])
    )
    _write_json(_path(PARAMS_FILE, data_dir), out)


# ---------------------------------------------------------------------------
# Predictions + actuals
# ---------------------------------------------------------------------------
# In memory: {doc_id: {"id": doc_id, **prediction_fields, "actual": {...} | None}}
# doc_id format: "YYYY-MM-DD-HH" (same as the old Firestore document ids).

def load_predictions(data_dir: Optional[Path] = None) -> dict:
    data = _read_json(_path(PREDICTIONS_FILE, data_dir), {"predictions": []})
    return {rec["id"]: rec for rec in data.get("predictions", [])}


def save_predictions(records: dict, data_dir: Optional[Path] = None) -> None:
    ordered = [records[k] for k in sorted(records)]
    _write_json(_path(PREDICTIONS_FILE, data_dir), {"predictions": ordered})


def upsert_prediction(records: dict, doc_id: str, data: dict) -> None:
    """Insert or overwrite a prediction. Extra keys (e.g. 'source') are allowed;
    every PREDICTION_FIELDS key must be present. Keeps an existing actual."""
    missing = PREDICTION_FIELDS - set(data)
    if missing:
        raise ValueError(f"prediction {doc_id} missing fields: {sorted(missing)}")
    prev_actual = records.get(doc_id, {}).get("actual")
    records[doc_id] = {"id": doc_id, **data, "actual": prev_actual}


def set_actual(records: dict, doc_id: str, data: dict) -> None:
    missing = ACTUAL_FIELDS - set(data)
    if missing:
        raise ValueError(f"actual {doc_id} missing fields: {sorted(missing)}")
    if doc_id not in records:
        raise KeyError(f"no prediction {doc_id} to attach an actual to")
    records[doc_id]["actual"] = dict(data)


def prediction_of(rec: dict) -> dict:
    """The prediction part of a record (without id/actual)."""
    return {k: v for k, v in rec.items() if k not in ("id", "actual")}


def list_predictions_older_than(records: dict, cutoff_ts: datetime) -> list:
    """Predictions whose query_ts is older than cutoff_ts, each with '_doc_id'."""
    cutoff = cutoff_ts.strftime("%Y-%m-%d %H:%M")
    out = []
    for doc_id in sorted(records):
        rec = records[doc_id]
        qts = str(rec.get("query_ts") or "")[:16].replace("T", " ")
        if qts and qts < cutoff:
            out.append({**prediction_of(rec), "_doc_id": doc_id})
    return out


def completed_pairs_since(records: dict, cutoff_ts: datetime) -> list:
    """[{prediction, actual}] for predictions with query_ts >= cutoff and an actual."""
    cutoff = cutoff_ts.strftime("%Y-%m-%d %H:%M")
    pairs = []
    for doc_id in sorted(records):
        rec = records[doc_id]
        qts = str(rec.get("query_ts") or "")[:16].replace("T", " ")
        if rec.get("actual") is None or qts < cutoff:
            continue
        pairs.append({"prediction": {**prediction_of(rec), "_doc_id": doc_id},
                      "actual": {**rec["actual"], "_doc_id": doc_id}})
    return pairs


# ---------------------------------------------------------------------------
# Summary / optimize runs / history info
# ---------------------------------------------------------------------------

def load_summary(data_dir: Optional[Path] = None) -> Optional[dict]:
    return _read_json(_path(SUMMARY_FILE, data_dir), None)


def save_summary(summary: dict, data_dir: Optional[Path] = None) -> None:
    missing = BACKTEST_SUMMARY_FIELDS - set(summary)
    if missing:
        raise ValueError(f"summary missing fields: {sorted(missing)}")
    _write_json(_path(SUMMARY_FILE, data_dir), summary)


def append_optimize_run(run_doc: dict, data_dir: Optional[Path] = None, keep: int = 104) -> None:
    if set(run_doc.keys()) != OPTIMIZE_RUN_FIELDS:
        raise ValueError(f"optimize run keys {sorted(run_doc)} != {sorted(OPTIMIZE_RUN_FIELDS)}")
    path = _path(OPTIMIZE_RUNS_FILE, data_dir)
    runs = [r for r in _read_json(path, {"runs": []}).get("runs", []) if r.get("run_id") != run_doc["run_id"]]
    runs.append(run_doc)
    _write_json(path, {"runs": runs[-keep:]})


def save_history_info(info: dict, data_dir: Optional[Path] = None) -> None:
    _write_json(_path(HISTORY_INFO_FILE, data_dir), info)
