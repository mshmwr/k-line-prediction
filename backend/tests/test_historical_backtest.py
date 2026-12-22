"""Rebuild-from-CSV (scripts/historical_backtest.py) — lookahead safety and replay parity."""
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO_ROOT / "scripts"))
sys.path.insert(0, str(_REPO_ROOT / "backend"))

import historical_backtest as hb  # noqa: E402
from data_store import DEFAULT_PARAMS  # noqa: E402
from mock_data import load_csv_history  # noqa: E402

H1 = load_csv_history(_REPO_ROOT / "history_database" / "Binance_ETHUSDT_1h.csv")
D1 = load_csv_history(_REPO_ROOT / "history_database" / "Binance_ETHUSDT_d.csv")


def test_query_window_matches_build_6h_query_window():
    """Same slice daily_predict.build_6h_query_window takes: 6 bars ENDING at the
    latest bar whose hour == hour_start (K-084 behaviour, kept as is)."""
    dates = [b["date"] for b in H1]
    query, cut = hb.query_window_before(H1, dates, "2026-06-10 00:00", 4)
    assert len(query) == 6
    assert query[0]["date"] == "2026-06-08 23:00"
    assert query[-1]["date"] == "2026-06-09 04:00"
    assert all(b["date"] < "2026-06-10 00:00" for b in H1[:cut])
    assert H1[cut]["date"] >= "2026-06-10 00:00"


def test_predict_day_then_replay_gives_same_prediction():
    hb._init_globals(H1, D1, DEFAULT_PARAMS)
    d = date(2026, 6, 10)
    doc_id, pred = hb.predict_day(d)
    assert doc_id == f"{pred['query_ts'][:10]}-23"
    assert pred["query_ts"] < "2026-06-10 00:00"         # lookahead-safe
    assert pred["source"] == "historical"
    again = hb.replay_prediction(pred["query_ts"], pred["hour_start"], DEFAULT_PARAMS)
    assert again["projected_high"] == pred["projected_high"]
    assert again["projected_low"] == pred["projected_low"]
    assert again["top_k_count"] == pred["top_k_count"]


def test_hour_start_is_deterministic_per_day():
    assert hb._hour_start_for(date(2026, 1, 1)) == hb._hour_start_for(date(2026, 1, 1))
    assert 0 <= hb._hour_start_for(date(2026, 1, 2)) <= 17
