"""
Historical Forecast Backtester (`research_lab/deep_stock_lab/backtester.py`)
Replays historical sessions for a researched symbol using exact Zerodha MIS statutory
charges (`calculate_mis_net_pnl`) and outputs Total Trades, Win Rate %, Profit Factor,
Max Drawdown, and Net Rupee Profit.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional

from research_lab.deep_stock_lab.analyzer import _fetch_5y_daily_bars
from research_lab.profiler.indian_charges import calculate_mis_net_pnl
from shared.enums import Side


def run_forecast_backtest(
    symbol: str,
    ohlcv_bars: Optional[List[Dict[str, Any]]] = None,
    capital: float = 500000.0,
    risk_pct: float = 0.0035,
    base_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Simulates forecast-band mean-reversion/momentum intraday trades over historical
    sessions with exact Zerodha MIS round-trip statutory charges.
    """
    sym = symbol.strip().upper()
    bars = ohlcv_bars if ohlcv_bars is not None else _fetch_5y_daily_bars(sym)
    if len(bars) < 20:
        return {
            "symbol": sym,
            "total_trades": 0,
            "winning_trades": 0,
            "losing_trades": 0,
            "win_rate_pct": 0.0,
            "profit_factor": 0.0,
            "max_drawdown_rupees": 0.0,
            "net_profit_rupees": 0.0,
            "total_charges_rupees": 0.0,
            "trades": [],
        }

    risk_budget = capital * risk_pct
    trades: List[Dict[str, Any]] = []
    equity = 0.0
    peak_equity = 0.0
    max_drawdown = 0.0
    gross_wins = 0.0
    gross_losses = 0.0
    total_charges = 0.0

    # Replay trailing 120 sessions using rolling 14-day ADR bands
    start_idx = max(14, len(bars) - 120)
    for i in range(start_idx, len(bars)):
        window = bars[i - 14 : i]
        adr = sum(max(0.0, float(b["high"]) - float(b["low"])) for b in window) / 14.0
        if adr < 10.0:
            continue

        prev_c = float(bars[i - 1]["close"])
        bar = bars[i]
        o = float(bar["open"])
        h = float(bar["high"])
        l = float(bar["low"])
        c = float(bar["close"])
        if o <= 0:
            continue

        # Forecast band anchored on open/prev_close
        side = Side.BUY if o >= prev_c else Side.SELL
        sl_dist = max(6.0, round(adr * 0.20, 2))
        tp_dist = max(11.0, round(sl_dist * 1.85, 2))
        qty = max(1, int(min(risk_budget // sl_dist, 150000.0 // o)))

        if side == Side.BUY:
            entry_px = o
            sl_px = round(entry_px - sl_dist, 2)
            tp_px = round(entry_px + tp_dist, 2)
            if l <= sl_px:
                exit_px = sl_px
                outcome = "SL_HIT"
            elif h >= tp_px:
                exit_px = tp_px
                outcome = "TARGET_HIT"
            else:
                exit_px = c
                outcome = "EOD_SQUARE_OFF"
        else:
            entry_px = o
            sl_px = round(entry_px + sl_dist, 2)
            tp_px = round(entry_px - tp_dist, 2)
            if h >= sl_px:
                exit_px = sl_px
                outcome = "SL_HIT"
            elif l <= tp_px:
                exit_px = tp_px
                outcome = "TARGET_HIT"
            else:
                exit_px = c
                outcome = "EOD_SQUARE_OFF"

        chg = calculate_mis_net_pnl(
            entry_price=entry_px,
            exit_price=exit_px,
            quantity=qty,
            side=side,
        )
        net_pnl = float(chg.net_pnl)
        charges = float(chg.total_charges)
        total_charges += charges
        equity += net_pnl
        peak_equity = max(peak_equity, equity)
        max_drawdown = max(max_drawdown, peak_equity - equity)
        if net_pnl > 0:
            gross_wins += net_pnl
        elif net_pnl < 0:
            gross_losses += abs(net_pnl)

        trades.append(
            {
                "date": bar.get("date"),
                "side": side.value,
                "qty": qty,
                "entry_price": round(entry_px, 2),
                "exit_price": round(exit_px, 2),
                "outcome": outcome,
                "charges": round(charges, 2),
                "net_pnl": round(net_pnl, 2),
            }
        )

    wins = sum(1 for t in trades if t["net_pnl"] > 0)
    losses = sum(1 for t in trades if t["net_pnl"] <= 0)
    total = len(trades)
    win_rate = round((wins / total) * 100.0, 1) if total > 0 else 0.0
    pf = round(gross_wins / gross_losses, 2) if gross_losses > 0 else (round(gross_wins, 2) if gross_wins > 0 else 0.0)

    return {
        "symbol": sym,
        "total_trades": total,
        "winning_trades": wins,
        "losing_trades": losses,
        "win_rate_pct": win_rate,
        "profit_factor": pf,
        "max_drawdown_rupees": round(max_drawdown, 2),
        "net_profit_rupees": round(equity, 2),
        "total_charges_rupees": round(total_charges, 2),
        "trades": trades[-30:],
    }
