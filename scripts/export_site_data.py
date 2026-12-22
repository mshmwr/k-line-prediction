"""
scripts/export_site_data.py — write frontend/public/data/history-info.json

Small summary of the history CSVs for the App page ("History Reference" box and
the date-range picker) so the browser does not need the 3 MB CSV just to show
the latest bar. freshness is computed in the browser from `latest`.

Usage: python scripts/export_site_data.py
"""
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO_ROOT / "backend"))

from data_store import save_history_info  # noqa: E402
from mock_data import load_csv_history  # noqa: E402

HISTORY_1H_PATH = _REPO_ROOT / "history_database" / "Binance_ETHUSDT_1h.csv"
HISTORY_1D_PATH = _REPO_ROOT / "history_database" / "Binance_ETHUSDT_d.csv"


def _info(path: Path) -> dict:
    bars = load_csv_history(path)
    return {
        "filename": path.name,
        "earliest": bars[0]["date"] if bars else None,
        "latest": bars[-1]["date"] if bars else None,
        "bar_count": len(bars),
    }


def build_history_info() -> dict:
    return {"1H": _info(HISTORY_1H_PATH), "1D": _info(HISTORY_1D_PATH)}


if __name__ == "__main__":
    info = build_history_info()
    save_history_info(info)
    print(info)
