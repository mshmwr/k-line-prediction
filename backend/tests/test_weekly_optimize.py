"""
backend/tests/test_weekly_optimize.py — K-083 (static-site version)

The optimizer now reads predictions.json and writes params.json (no Firestore,
no gcloud). These tests point data_store at tmp_path and stub the replay.
"""
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO_ROOT / "scripts"))
sys.path.insert(0, str(_REPO_ROOT / "backend"))

import data_store  # noqa: E402
import predictor as _predictor  # noqa: E402
import weekly_optimize as wopt  # noqa: E402
from data_store import DEFAULT_PARAMS, ParamSnapshot, _compute_params_hash, upsert_prediction, set_actual  # noqa: E402
from optimizer import objective_score, param_override  # noqa: E402


@pytest.fixture
def store_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(data_store, "DATA_DIR", tmp_path)
    return tmp_path


def _record(records: dict, day: datetime, high=2100.0, low=1950.0, with_actual=True, hour_start=7):
    doc_id = day.strftime("%Y-%m-%d") + "-23"
    upsert_prediction(records, doc_id, {
        "params_hash": "a" * 64, "projected_high": high, "projected_low": low,
        "projected_median": 2000.0, "top_k_count": 5 if high is not None else 0, "trend": "up",
        "query_ts": day.strftime("%Y-%m-%d") + f" {hour_start + 5:02d}:00",
        "created_at": "x", "hour_start": hour_start,
    })
    if with_actual:
        set_actual(records, doc_id, {"high_hit": True, "low_hit": False, "mae": 1.0, "rmse": 1.0,
                                     "actual_high": 2150.0, "actual_low": 1960.0, "computed_at": "x"})
    return doc_id


def _write_corpus(store_dir, n: int) -> dict:
    records = {}
    today = datetime.utcnow()
    for i in range(n):
        _record(records, today - timedelta(days=5 + i))
    data_store.save_predictions(records)
    return records


def _fake_result(points):
    """points: [(pearson, top_k, score)] — first point is x0 (current params)."""
    res = MagicMock()
    res.func_vals = [-s for _, _, s in points]
    res.x_iters = [[p, k] for p, k, _ in points]
    return res


# ---------------------------------------------------------------------------
# Corpus + objective
# ---------------------------------------------------------------------------

def test_build_completed_pairs_filters():
    records = {}
    now = datetime.utcnow()
    _record(records, now - timedelta(days=3))
    _record(records, now - timedelta(days=4), with_actual=False)          # no outcome yet
    _record(records, now - timedelta(days=5), high=None, low=None)        # 0-match
    _record(records, now - timedelta(days=200))                           # outside 90 days
    pairs = wopt.build_completed_pairs(records, now - timedelta(days=90))
    assert len(pairs) == 1
    assert pairs[0]["prediction"]["hour_start"] == 7
    assert pairs[0]["actual"]["actual_high"] == 2150.0


def test_objective_score_weights():
    assert objective_score(0, 0, 0) == 0.0
    assert objective_score(10, 10, 10) == pytest.approx(1.0)
    assert objective_score(10, 0, 10) == pytest.approx(0.3)
    assert objective_score(0, 10, 10) == pytest.approx(0.7)


def test_evaluate_params_scores_replayed_predictions():
    records = {}
    now = datetime.utcnow()
    for i in range(3):
        _record(records, now - timedelta(days=3 + i))
    pairs = wopt.build_completed_pairs(records, now - timedelta(days=90))
    # actual_high=2150, actual_low=1960 → high hit iff proj_high <= 2150; low hit iff proj_low >= 1960
    replies = iter([
        {"projected_high": 2100.0, "projected_low": 1970.0},  # high hit, low hit
        {"projected_high": 2200.0, "projected_low": 1900.0},  # neither
        None,                                                 # unscoreable
    ])
    seen = []

    def fake_replay(query_ts, hour_start, snapshot):
        seen.append((query_ts, hour_start, snapshot.ma_trend_pearson_threshold, snapshot.top_k_matches))
        return next(replies)

    with patch.object(wopt.hb, "replay_prediction", side_effect=fake_replay):
        score = wopt.evaluate_params(pairs, 180, 0.55, 12)
    assert score == pytest.approx(0.3 * 0.5 + 0.7 * 0.5)
    assert all(s[1] == 7 and s[2] == 0.55 and s[3] == 12 for s in seen)


# ---------------------------------------------------------------------------
# main(): guard, adopt, keep
# ---------------------------------------------------------------------------

def test_data_sufficiency_guard_fires_below_30(store_dir):
    _write_corpus(store_dir, 29)
    with patch.object(wopt, "gp_minimize") as gp, pytest.raises(SystemExit) as exc:
        wopt.main(["--workers", "1"])
    assert exc.value.code == 0
    gp.assert_not_called()
    assert not (store_dir / "params.json").exists()


def test_winner_written_to_params_json(store_dir):
    """The --no-traffic fix: the winner lands in params.json, which daily_predict reads."""
    _write_corpus(store_dir, 35)
    fake = _fake_result([(0.4, 10, 0.60), (0.62, 7, 0.71), (0.3, 20, 0.50)])
    with patch.object(wopt, "load_csv_history", return_value=[]), \
         patch.object(wopt, "gp_minimize", return_value=fake) as gp, \
         pytest.raises(SystemExit) as exc:
        wopt.main(["--workers", "1"])
    assert exc.value.code == 0
    assert gp.call_args.kwargs["x0"] == [0.4, 10]  # current params evaluated first

    saved = json.loads((store_dir / "params.json").read_text())
    assert saved["pearson_threshold"] == 0.62 and saved["top_k"] == 7
    assert saved["ma_trend_window_days"] == 180
    assert saved["params_hash"] == _compute_params_hash(180, 0.62, 7)

    loaded = data_store.load_active_params()
    assert loaded.source == "file"
    assert loaded.ma_trend_pearson_threshold == 0.62
    assert loaded.params_hash == saved["params_hash"]

    runs = json.loads((store_dir / "optimize-runs.json").read_text())["runs"]
    assert runs[-1]["best_params"]["top_k"] == 7
    assert set(runs[-1]) == data_store.OPTIMIZE_RUN_FIELDS


def test_current_params_kept_when_winner_not_better(store_dir):
    _write_corpus(store_dir, 35)
    fake = _fake_result([(0.4, 10, 0.70), (0.62, 7, 0.70)])
    with patch.object(wopt, "load_csv_history", return_value=[]), \
         patch.object(wopt, "gp_minimize", return_value=fake), \
         pytest.raises(SystemExit) as exc:
        wopt.main(["--workers", "1"])
    assert exc.value.code == 0
    assert not (store_dir / "params.json").exists()
    assert (store_dir / "optimize-runs.json").exists()  # the run is still logged


def test_early_exit_uses_last_result(store_dir):
    _write_corpus(store_dir, 35)

    def fake_gp(**kwargs):
        res = _fake_result([(0.4, 10, 0.60), (0.5, 9, 0.65)])
        kwargs["callback"][0](res)
        raise wopt.EarlyExitSignal("early exit after 2 iterations")

    with patch.object(wopt, "load_csv_history", return_value=[]), \
         patch.object(wopt, "gp_minimize", side_effect=fake_gp), \
         pytest.raises(SystemExit):
        wopt.main(["--workers", "1"])
    runs = json.loads((store_dir / "optimize-runs.json").read_text())["runs"]
    assert runs[-1]["early_exit"] is True
    assert json.loads((store_dir / "params.json").read_text())["pearson_threshold"] == 0.5


def test_no_cloud_run_or_gcloud_left():
    src = (_REPO_ROOT / "scripts" / "weekly_optimize.py").read_text()
    assert "subprocess" not in src
    assert "gcloud run" not in src.replace("`gcloud run services update --no-traffic`", "")


def test_cost_guard_constants():
    assert wopt.NO_IMPROVE_WINDOW == 20
    assert wopt.MIN_SAMPLES == 30
    assert wopt.CORPUS_WINDOW_DAYS == 90


def test_predictor_params_restored_after_param_override():
    original = _predictor.params
    snapshot = ParamSnapshot(20, 0.5, 8, _compute_params_hash(20, 0.5, 8), None, "optimizer")
    with param_override(snapshot):
        assert _predictor.params is snapshot
    assert _predictor.params is original


# ---------------------------------------------------------------------------
# data_store params file
# ---------------------------------------------------------------------------

def test_load_active_params_defaults_when_missing(store_dir):
    assert data_store.load_active_params() is DEFAULT_PARAMS


def test_load_active_params_defaults_on_bad_file(store_dir):
    (store_dir / "params.json").write_text("{not json")
    assert data_store.load_active_params() is DEFAULT_PARAMS
    (store_dir / "params.json").write_text(json.dumps(
        {"ma_trend_window_days": 180, "pearson_threshold": 0.5, "top_k": 0, "optimized_at": None}))
    assert data_store.load_active_params() is DEFAULT_PARAMS


def test_save_active_params_rejects_extra_fields(store_dir):
    with pytest.raises(ValueError):
        data_store.save_active_params({"ma_trend_window_days": 180, "pearson_threshold": 0.5,
                                       "top_k": 5, "optimized_at": None, "extra": 1})
