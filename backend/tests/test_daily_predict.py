"""
backend/tests/test_daily_predict.py — K-080 (static-site version)

Unit tests for scripts/daily_predict.py. State lives in JSON files
(backend/data_store.py); tests point the store at tmp_path.
Fixture CSV: backend/tests/fixtures/ETHUSDT-1h-2026-04-07-original.csv (24-bar slice).
"""
import json
import logging
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pandas as pd
import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO_ROOT / "scripts"))
sys.path.insert(0, str(_REPO_ROOT / "backend"))

import data_store  # noqa: E402
from daily_predict import (  # noqa: E402
    backfill_actuals,
    build_6h_query_window,
    check_circuit_breaker,
    compute_backtest_summary,
    compute_outcome,
    df_to_bar_list,
    refresh_outcomes_and_summary,
    run_prediction,
)
from data_store import DEFAULT_PARAMS, PREDICTION_FIELDS, upsert_prediction  # noqa: E402
from mock_data import load_official_day_csv  # noqa: E402

FIXTURE_CSV = Path(__file__).parent / "fixtures" / "ETHUSDT-1h-2026-04-07-original.csv"


def _load_fixture_df() -> pd.DataFrame:
    """Load the Binance-format fixture CSV (headerless, microsecond timestamps) into a DataFrame.

    Returns DataFrame with columns [open, high, low, close, time].
    load_official_day_csv handles microsecond timestamp normalization.
    """
    bars = load_official_day_csv(FIXTURE_CSV)
    df = pd.DataFrame(bars)
    if "date" in df.columns and "time" not in df.columns:
        df = df.rename(columns={"date": "time"})
    return df[["open", "high", "low", "close", "time"]]

@pytest.fixture
def sample_df():
    """Load the real fixture CSV into a DataFrame; normalize to 72+ bars for outcome tests.

    The 24-bar fixture is replicated to provide enough rows for the 72-bar window requirement.
    """
    df = _load_fixture_df()
    # Replicate to 200+ rows so window tests have sufficient data
    copies = []
    base_time = datetime(2026, 1, 1, 0, 0)
    for rep in range(10):
        chunk = df.copy()
        for i, row in chunk.iterrows():
            offset_hours = rep * 24 + i
            chunk.at[i, "time"] = (base_time + timedelta(hours=offset_hours)).strftime("%Y-%m-%d %H:%M")
        copies.append(chunk)
    combined = pd.concat(copies, ignore_index=True)
    return combined

@pytest.fixture
def minimal_prediction():
    """A minimal prediction dict derived from fixture CSV price range."""
    df = _load_fixture_df()
    midprice = float(df["close"].mean())
    return {
        "params_hash": "a" * 64,
        "projected_high": midprice * 1.02,
        "projected_low": midprice * 0.98,
        "projected_median": midprice,
        "top_k_count": 5,
        "trend": "flat",
        "query_ts": "2026-01-01 00:00",
        "created_at": "2026-01-01T00:00:00Z",
    }


def test_compute_outcome_high_hit_true():
    """high_hit == True when any bar's high >= projected_high in 72-bar window."""
    # Build a 73-bar DataFrame: bar at index 0 is the anchor, bars 1-72 are the window
    base = datetime(2025, 1, 1, 0, 0)
    rows = []
    for i in range(73):
        t = (base + timedelta(hours=i)).strftime("%Y-%m-%d %H:%M")
        rows.append({"time": t, "open": 2000.0, "high": 2001.0, "low": 1999.0, "close": 2000.0})
    # Set one bar's high to 2100 (above projected_high=2050)
    rows[36]["high"] = 2100.0
    df = pd.DataFrame(rows)

    prediction = {
        "projected_high": 2050.0,
        "projected_low": 1800.0,
        "projected_median": 2000.0,
        "query_ts": base.strftime("%Y-%m-%d %H:%M"),
    }
    outcome = compute_outcome(prediction, df)
    assert outcome is not None
    assert outcome["high_hit"] is True


def test_compute_outcome_low_hit_false():
    """low_hit == False when all bars' low >= projected_low."""
    base = datetime(2025, 2, 1, 0, 0)
    rows = []
    for i in range(73):
        t = (base + timedelta(hours=i)).strftime("%Y-%m-%d %H:%M")
        rows.append({"time": t, "open": 1900.0, "high": 1950.0, "low": 1900.0, "close": 1920.0})
    df = pd.DataFrame(rows)

    prediction = {
        "projected_high": 2000.0,
        "projected_low": 1800.0,   # all lows are >= 1900, so low_hit must be False
        "projected_median": 1920.0,
        "query_ts": base.strftime("%Y-%m-%d %H:%M"),
    }
    outcome = compute_outcome(prediction, df)
    assert outcome is not None
    assert outcome["low_hit"] is False


def test_compute_outcome_mae_rmse():
    """With projected_median=2000.0 and all 72 closes at 2100.0, mae==100.0 and rmse==100.0."""
    base = datetime(2025, 3, 1, 0, 0)
    rows = []
    for i in range(73):
        t = (base + timedelta(hours=i)).strftime("%Y-%m-%d %H:%M")
        rows.append({"time": t, "open": 2100.0, "high": 2110.0, "low": 2090.0, "close": 2100.0})
    df = pd.DataFrame(rows)

    prediction = {
        "projected_high": 2150.0,
        "projected_low": 2000.0,
        "projected_median": 2000.0,
        "query_ts": base.strftime("%Y-%m-%d %H:%M"),
    }
    outcome = compute_outcome(prediction, df)
    assert outcome is not None
    assert outcome["mae"] == pytest.approx(100.0, abs=1e-6)
    assert outcome["rmse"] == pytest.approx(100.0, abs=1e-6)


def test_compute_outcome_incomplete_window_returns_none():
    """compute_outcome returns None if only 50 bars available (< 72)."""
    base = datetime(2025, 4, 1, 0, 0)
    rows = []
    for i in range(51):  # anchor + 50 window bars (< 72)
        t = (base + timedelta(hours=i)).strftime("%Y-%m-%d %H:%M")
        rows.append({"time": t, "open": 2000.0, "high": 2010.0, "low": 1990.0, "close": 2000.0})
    df = pd.DataFrame(rows)

    prediction = {
        "projected_high": 2050.0,
        "projected_low": 1900.0,
        "projected_median": 2000.0,
        "query_ts": base.strftime("%Y-%m-%d %H:%M"),
    }
    outcome = compute_outcome(prediction, df)
    assert outcome is None


def test_build_6h_query_window_returns_6_bars():
    """K-084 AC-084-HOUR-PICK: build_6h_query_window returns exactly 6 rows for a valid hour."""
    base = datetime(2025, 8, 1, 0, 0)
    rows = []
    for i in range(48):
        t = (base + timedelta(hours=i)).strftime("%Y-%m-%d %H:%M")
        rows.append({"time": t, "open": 1800.0, "high": 1810.0, "low": 1790.0, "close": 1800.0})
    df = pd.DataFrame(rows)

    # hour_start=14: there are 2 bars at hour 14 (index 14 and 38); anchor = index 38
    result = build_6h_query_window(df, 14)

    assert len(result) == 6
    # All returned bars should have hour 9–14 (the 6-bar window ending at 14:00)
    assert result.iloc[-1]["time"][11:13] == "14"


def test_build_6h_query_window_missing_hour_raises():
    """K-084 AC-084-NO-MATCH-GRACEFUL: no bars at hour_start=3 raises ValueError."""
    # Build 48 bars spanning hours 0–23 twice, but skip hour 3
    base = datetime(2025, 9, 1, 0, 0)
    rows = []
    for i in range(48):
        dt = base + timedelta(hours=i)
        if dt.hour == 3:
            continue  # skip hour 3 deliberately
        t = dt.strftime("%Y-%m-%d %H:%M")
        rows.append({"time": t, "open": 1700.0, "high": 1710.0, "low": 1690.0, "close": 1700.0})
    df = pd.DataFrame(rows)

    with pytest.raises(ValueError, match="hour_start=3"):
        build_6h_query_window(df, 3)


def _flat_bars(start: datetime, n: int, price: float = 2000.0) -> list:
    return [
        {"date": (start + timedelta(hours=i)).strftime("%Y-%m-%d %H:%M"),
         "open": price, "high": price + 10, "low": price - 10, "close": price}
        for i in range(n)
    ]


def _pred(query_ts: str, trend: str = "flat", high: float = 2100.0, low: float = 1950.0) -> dict:
    return {
        "params_hash": "a" * 64,
        "projected_high": high,
        "projected_low": low,
        "projected_median": 2000.0,
        "top_k_count": 5,
        "trend": trend,
        "query_ts": query_ts,
        "created_at": "2026-04-30T04:00:00Z",
        "hour_start": 7,
    }


def _actual(high_hit: bool, low_hit: bool) -> dict:
    return {
        "high_hit": high_hit, "low_hit": low_hit, "mae": 50.0, "rmse": 60.0,
        "actual_high": 2200.0, "actual_low": 1900.0, "computed_at": "2026-05-01T04:00:00Z",
    }


@pytest.fixture
def store_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(data_store, "DATA_DIR", tmp_path)
    return tmp_path


# ---------------------------------------------------------------------------
# Prediction shape
# ---------------------------------------------------------------------------

def test_run_prediction_real_csv_field_set():
    """Real 1H + 1D CSVs: prediction has every PREDICTION_FIELDS key and >=1 match."""
    from mock_data import load_csv_history
    h1 = load_csv_history(_REPO_ROOT / "history_database" / "Binance_ETHUSDT_1h.csv")
    d1 = load_csv_history(_REPO_ROOT / "history_database" / "Binance_ETHUSDT_d.csv")
    end = len(h1) - 300
    while int(h1[end - 5]["date"][11:13]) != 9:
        end -= 1
    query = h1[end - 5:end + 1]
    prediction = run_prediction(query, DEFAULT_PARAMS, h1[:end + 1], d1, hour_start=9)
    assert set(prediction.keys()) == PREDICTION_FIELDS
    assert prediction["top_k_count"] >= 1
    assert prediction["projected_high"] >= prediction["projected_low"]
    assert prediction["params_hash"] == DEFAULT_PARAMS.params_hash
    assert prediction["query_ts"] == query[-1]["date"]


def test_run_prediction_restores_predictor_params():
    import predictor
    before = predictor.params
    other = data_store.ParamSnapshot(180, 0.55, 12, "x", None, "optimizer")
    with patch("daily_predict.find_top_matches", side_effect=ValueError("no matches")):
        run_prediction(_flat_bars(datetime(2025, 5, 1), 6), other, _flat_bars(datetime(2025, 1, 1), 50), [], 0)
    assert predictor.params is before


def test_zero_match_prediction_fields():
    """Zero-match case: top_k_count=0, null prices, trend='unknown', hour_start kept."""
    bars = _flat_bars(datetime(2025, 5, 1), 24)
    with patch("daily_predict.find_top_matches", side_effect=ValueError("No historical matches found...")):
        prediction = run_prediction(bars[:6], DEFAULT_PARAMS, bars, bars, hour_start=7)
    assert prediction["top_k_count"] == 0
    assert prediction["projected_high"] is None
    assert prediction["projected_low"] is None
    assert prediction["projected_median"] is None
    assert prediction["trend"] == "unknown"
    assert prediction["hour_start"] == 7
    assert set(prediction.keys()) == PREDICTION_FIELDS


def test_run_prediction_uses_daily_history_for_ma_trend():
    """Daily / rebuild / optimizer share one model: ma_history is the 1D history."""
    h1 = _flat_bars(datetime(2025, 1, 1), 50)
    d1 = [{"date": "2025-01-01 00:00", "open": 1, "high": 1, "low": 1, "close": 1}]
    with patch("daily_predict.find_top_matches", side_effect=ValueError("x")) as ftm:
        run_prediction(h1[:6], DEFAULT_PARAMS, h1, d1, hour_start=0)
    assert ftm.call_args.kwargs["ma_history"] is d1
    assert ftm.call_args.kwargs["history"] is h1
    assert ftm.call_args.kwargs["hour_start"] == 0


def test_df_to_bar_list_round_trip():
    df = pd.DataFrame([{"open": 1, "high": 2, "low": 0.5, "close": 1.5, "time": "2026-01-01 00:00"}])
    assert df_to_bar_list(df) == [{"open": 1.0, "high": 2.0, "low": 0.5, "close": 1.5, "date": "2026-01-01 00:00"}]


# ---------------------------------------------------------------------------
# Store, backfill, summary
# ---------------------------------------------------------------------------

def test_upsert_prediction_requires_all_fields():
    records = {}
    bad = _pred("2026-04-07 23:00")
    del bad["hour_start"]
    with pytest.raises(ValueError, match="hour_start"):
        upsert_prediction(records, "2026-04-07-23", bad)


def test_upsert_prediction_overwrites_and_keeps_actual():
    records = {}
    upsert_prediction(records, "2026-04-07-23", _pred("2026-04-07 23:00"))
    data_store.set_actual(records, "2026-04-07-23", _actual(True, False))
    upsert_prediction(records, "2026-04-07-23", _pred("2026-04-07 23:00", trend="up"))
    assert records["2026-04-07-23"]["trend"] == "up"
    assert records["2026-04-07-23"]["actual"]["high_hit"] is True


def test_backtest_summary_aggregation():
    """3 completed pairs: 2 high_hit=True → hit_rate_high ≈ 2/3, sample_size=3; old pairs excluded."""
    records = {}
    for doc_id, qts, trend, hh, lh in [
        ("2026-04-29-23", "2026-04-29 10:00", "up", True, True),
        ("2026-04-30-23", "2026-04-30 10:00", "up", True, False),
        ("2026-05-01-23", "2026-05-01 10:00", "down", False, True),
        ("2026-03-01-23", "2026-03-01 10:00", "up", False, False),  # outside 30-day window
    ]:
        upsert_prediction(records, doc_id, _pred(qts, trend))
        data_store.set_actual(records, doc_id, _actual(hh, lh))
    upsert_prediction(records, "2026-05-01-22", _pred("2026-05-01 09:00"))  # no actual yet

    summary = compute_backtest_summary(records, date(2026, 5, 2))
    assert summary is not None
    assert summary["sample_size"] == 3
    assert summary["hit_rate_high"] == pytest.approx(2 / 3, abs=1e-6)
    assert summary["per_trend"]["up"]["sample_size"] == 2
    assert summary["per_trend"]["down"]["hit_rate_low"] == 1.0
    assert "flat" not in summary["per_trend"]
    assert summary["window_days"] == 30
    assert set(summary) == data_store.BACKTEST_SUMMARY_FIELDS


def test_backtest_summary_none_without_pairs():
    assert compute_backtest_summary({}, date(2026, 5, 2)) is None


def test_backfill_actuals_only_old_complete_predictions(sample_df):
    records = {}
    upsert_prediction(records, "old", _pred("2026-01-01 00:00", high=1e9, low=0.0))
    upsert_prediction(records, "zero", {**_pred("2026-01-01 01:00"), "projected_high": None, "projected_low": None})
    upsert_prediction(records, "new", _pred("2026-01-10 00:00"))
    written = backfill_actuals(records, sample_df, datetime(2026, 1, 5))
    assert written == 1
    assert records["old"]["actual"]["high_hit"] is False
    assert records["old"]["actual"]["low_hit"] is False
    assert records["zero"]["actual"] is None
    assert records["new"]["actual"] is None


def test_refresh_writes_json_files(store_dir, sample_df):
    records = {}
    upsert_prediction(records, "2026-01-01-23", _pred("2026-01-01 00:00"))
    refresh_outcomes_and_summary(records, sample_df, datetime(2026, 1, 9))
    saved = json.loads((store_dir / "predictions.json").read_text())
    assert saved["predictions"][0]["id"] == "2026-01-01-23"
    assert saved["predictions"][0]["actual"] is not None
    assert json.loads((store_dir / "summary.json").read_text())["sample_size"] == 1


# ---------------------------------------------------------------------------
# K-097 circuit breaker (reads summary.json; returns a bool instead of exiting)
# ---------------------------------------------------------------------------

def test_circuit_breaker_trigger(caplog):
    with caplog.at_level(logging.WARNING, logger="daily_predict"):
        assert check_circuit_breaker({"hit_rate_low": 0.35, "sample_size": 25}) is True
    assert any("circuit breaker" in r.message and "triggered" in r.message for r in caplog.records)


def test_circuit_breaker_pass(caplog):
    with caplog.at_level(logging.INFO, logger="daily_predict"):
        assert check_circuit_breaker({"hit_rate_low": 0.45, "sample_size": 30}) is False
    assert any("circuit breaker" in r.message and "passed" in r.message for r in caplog.records)


def test_circuit_breaker_cold_start_guard():
    assert check_circuit_breaker({"hit_rate_low": 0.1, "sample_size": 5}) is False


def test_circuit_breaker_fail_open(caplog):
    with caplog.at_level(logging.WARNING, logger="daily_predict"):
        assert check_circuit_breaker({"hit_rate_low": "bad", "sample_size": None}) is False
        assert check_circuit_breaker(None) is False
