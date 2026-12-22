"""
Generate frontend/src/__tests__/fixtures/predictor_parity_cases.json.

The browser predictor (frontend/src/lib/predictor.ts) replaces the old
POST /api/predict and /api/merge-and-compute-ma99 handlers. This script runs the
Python predictor the same way those handlers did, on slices of the committed
history CSVs, and records inputs + outputs so the frontend parity test can
check the TypeScript port.

Run after changing backend/predictor.py:
    python backend/tests/fixtures/generate_predictor_parity_cases.py
"""
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "backend"))

from history_utils import _merge_bars  # noqa: E402
from mock_data import load_csv_history  # noqa: E402
from models import OHLCBar  # noqa: E402
from predictor import (  # noqa: E402
    _compute_ma99_for_window,
    _extract_ma99_gap,
    _get_bar_hour,
    compute_stats,
    find_top_matches,
    get_prefix_bars,
)

OUT = REPO / "frontend" / "src" / "__tests__" / "fixtures" / "predictor_parity_cases.json"


def _bars(rows, key="date"):
    return [OHLCBar(open=r["open"], high=r["high"], low=r["low"], close=r["close"], time=r[key]) for r in rows]


def run_case(name, inputs, timeframe, h1, d1, history_cut):
    """Mirror the deleted backend/main.py handlers. history_cut limits the
    history to keep the case independent of future scraper commits."""
    hist_1h = h1[:history_cut["1H"]]
    hist_1d = d1[:history_cut["1D"]]
    is_1d = timeframe == "1D"
    history = hist_1d if is_1d else hist_1h
    merged = _merge_bars(history, [
        {"date": b.time, "open": b.open, "high": b.high, "low": b.low, "close": b.close} for b in inputs if b.time
    ])
    if is_1d:
        matches = find_top_matches(inputs, history=merged, timeframe=timeframe, history_1d=hist_1d)
    else:
        matches = find_top_matches(inputs, history=merged, timeframe=timeframe, ma_history=hist_1d,
                                   history_1d=hist_1d, hour_start=_get_bar_hour(inputs[0]))
    stats = compute_stats(matches, inputs[-1].close, timeframe)
    prefix = get_prefix_bars(merged, inputs[0].time, timeframe)
    ma = _compute_ma99_for_window(inputs, prefix)
    gap = _extract_ma99_gap(inputs, ma)
    return {
        "name": name,
        "timeframe": timeframe,
        "history_cut": history_cut,
        "inputs": [b.model_dump() for b in inputs],
        "expected": {
            "match_ids": [m.id for m in matches],
            "correlations": [m.correlation for m in matches],
            "first_match": matches[0].model_dump(),
            "stats": stats.model_dump(),
            "query_ma99": ma,
            "query_ma99_gap": gap.model_dump() if gap else None,
        },
    }


def main():
    h1 = load_csv_history(REPO / "history_database" / "Binance_ETHUSDT_1h.csv")
    d1 = load_csv_history(REPO / "history_database" / "Binance_ETHUSDT_d.csv")
    idx_1h = {b["date"]: i for i, b in enumerate(h1)}
    idx_1d = {b["date"][:10]: i for i, b in enumerate(d1)}

    def cut_after(day):  # history known up to the end of `day`
        return {"1H": idx_1h[f"{day} 23:00"] + 1, "1D": idx_1d[day] + 1}

    cases = []
    s = idx_1h["2026-10-20 00:00"]
    cases.append(run_case("1H 24 bars from DB", _bars(h1[s:s + 24]), "1H", h1, d1, cut_after("2026-10-20")))
    s = idx_1h["2025-03-11 07:00"]
    cases.append(run_case("1H 6 bars", _bars(h1[s:s + 6]), "1H", h1, d1, cut_after("2025-03-11")))
    # Upload-style case: bars past the end of the history are merged in.
    s = idx_1h["2026-08-01 12:00"]
    cut = {"1H": s + 12, "1D": idx_1d["2026-08-02"] + 1}
    cases.append(run_case("1H 24 bars, half newer than history", _bars(h1[s:s + 24]), "1H", h1, d1, cut))
    s = idx_1d["2026-09-01"]
    cases.append(run_case("1D 20 bars", _bars([{**b, "date": b["date"][:10]} for b in d1[s:s + 20]]), "1D",
                          h1, d1, cut_after("2026-09-20")))

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps({"cases": cases}, indent=1) + "\n")
    print(f"wrote {len(cases)} cases to {OUT}")


if __name__ == "__main__":
    main()
