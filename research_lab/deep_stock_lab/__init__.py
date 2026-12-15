"""
Trillionaire Single-Stock Deep Core AI Lab (`research_lab.deep_stock_lab`)
5-year historical DNA, official NSE filings/ownership/options ingestion,
global macro lead-lag correlation, rolling 10-day forecast, self-learning
15:35 IST autopsy loop, and MIS-charge-accurate forecast backtesting.
"""

from pathlib import Path

DEEP_LAB_ROOT = Path(__file__).resolve().parent


def get_symbol_lab_dir(symbol: str, base_dir: Path | None = None) -> Path:
    root = base_dir or DEEP_LAB_ROOT
    sym_dir = root / symbol.strip().upper()
    sym_dir.mkdir(parents=True, exist_ok=True)
    return sym_dir
