"""
Trillionaire Algo Engine - 5-Factor Conviction & Confidence Scoring Engine (50% -> 100%)
Shared by Nifty50Scalper and LiveStrategyRunner so every emitted Signal, Order, Position,
and ClosedTrade carries a transparent, deterministic conviction score and component breakdown:
- Base (Entry Gate): +50% (30m & 1H MACD / strategy directional gate unlocked)
- EMA 20 Slope:      +15% (steep >0.12%/bar over last 3 bars = +15, gentle = +8, flat = 0)
- EMA 20 vs CPR:     +10% (nearing CPR with steady/steep slope or cleanly past CPR = +10, gentle on trade side = +5)
- EMA 200 Align:     +10% (price & EMA 20 aligned with EMA 200 trend direction)
- CPR Width:         +10% (<0.25% LTP = +10, 0.25%-0.50% = +5, >0.50% = 0)
- Volume & Sector:    +5% (+3 RVOL >= 1.3 + +2 aligned parent sector index)
"""

from dataclasses import dataclass
from typing import Any, Dict, Optional, Sequence

from shared.enums import Side


@dataclass(frozen=True)
class ConfidenceResult:
    """Computed 5-factor trade conviction score [50..100] and UI breakdown."""

    score_pct: int
    confidence: float
    tier: str
    breakdown: Dict[str, Any]


def compute_trade_confidence(
    side: Side,
    ltp: float,
    ema20_history: Optional[Sequence[float]] = None,
    ema20_curr: Optional[float] = None,
    ema20_prev: Optional[float] = None,
    cpr_bc: Optional[float] = None,
    cpr_tc: Optional[float] = None,
    ema200: Optional[float] = None,
    rvol: Optional[float] = None,
    sector_aligned: Optional[bool] = None,
    macd_30m_aligned: Optional[bool] = None,
    macd_1h_aligned: Optional[bool] = None,
    is_entry: bool = True,
) -> ConfidenceResult:
    """
    Computes deterministic conviction score across 6 components (Base + 5 factors).
    At entry time (or when both 30m & 1H MACD agree), Base = 50% giving [50..100].
    During live open-position recalculation, if 30m or 1H MACD weakens against the
    trade direction, Base drops dynamically (35% mixed, 20% both flipped) so a
    weakening trade can fall below 80% HIGH into STD management dynamically.
    """
    px = float(ltp or 0.0)
    if macd_30m_aligned is None and macd_1h_aligned is None:
        base_pts = 50
    elif macd_30m_aligned is False and macd_1h_aligned is False:
        base_pts = 20
    elif macd_30m_aligned is False or macd_1h_aligned is False:
        base_pts = 35
    else:
        base_pts = 50

    # Resolve current & 3-bar-ago EMA 20 to compute per-bar slope percentage
    hist = [float(v) for v in (ema20_history or []) if v is not None and float(v) > 0]
    curr_ema = float(ema20_curr) if (ema20_curr is not None and float(ema20_curr) > 0) else (hist[-1] if hist else 0.0)

    slope_per_bar_raw = 0.0
    if len(hist) >= 4 and hist[-1] > 0:
        slope_per_bar_raw = (hist[-1] - hist[-4]) / (3.0 * hist[-1])
        curr_ema = hist[-1]
    elif len(hist) >= 2 and hist[-1] > 0:
        bars = len(hist) - 1
        slope_per_bar_raw = (hist[-1] - hist[0]) / (bars * hist[-1])
        curr_ema = hist[-1]
    elif curr_ema > 0 and ema20_prev is not None and float(ema20_prev) > 0:
        slope_per_bar_raw = (curr_ema - float(ema20_prev)) / curr_ema

    signed_slope = slope_per_bar_raw if side == Side.BUY else -slope_per_bar_raw

    # 1. EMA 20 Slope (+15 max)
    if signed_slope > 0.0012:
        slope_pts = 15
    elif signed_slope > 0.0002:
        slope_pts = 8
    else:
        slope_pts = 0

    # 2. EMA 20 Nearing/Past CPR (+10 max, NO 3-bar cap)
    cpr_pts = 0
    if curr_ema > 0 and cpr_bc is not None and cpr_tc is not None and cpr_bc > 0 and cpr_tc >= cpr_bc:
        bc = float(cpr_bc)
        tc = float(cpr_tc)
        if side == Side.BUY:
            past_cpr = curr_ema > tc
            nearing_steady_steep = curr_ema <= tc and signed_slope > 0.0004
            gentle_trade_side = curr_ema >= bc and signed_slope > 0.0001
        else:
            past_cpr = curr_ema < bc
            nearing_steady_steep = curr_ema >= bc and signed_slope > 0.0004
            gentle_trade_side = curr_ema <= tc and signed_slope > 0.0001

        if past_cpr or nearing_steady_steep:
            cpr_pts = 10
        elif gentle_trade_side:
            cpr_pts = 5

    # 3. EMA 200 Alignment (+10)
    ema200_pts = 0
    if ema200 is not None and float(ema200) > 0 and px > 0:
        e200 = float(ema200)
        ema_ref = curr_ema if curr_ema > 0 else px
        if side == Side.BUY and px > e200 and ema_ref > e200:
            ema200_pts = 10
        elif side == Side.SELL and px < e200 and ema_ref < e200:
            ema200_pts = 10

    # 4. CPR Width (+10 max)
    cpr_width_pts = 0
    if px > 0 and cpr_bc is not None and cpr_tc is not None and cpr_tc >= cpr_bc > 0:
        width_pct = ((float(cpr_tc) - float(cpr_bc)) / px) * 100.0
        if width_pct < 0.25:
            cpr_width_pts = 10
        elif width_pct <= 0.50:
            cpr_width_pts = 5

    # 5. Volume & Sector Support (+5 max)
    vol_pts = 3 if (rvol is not None and float(rvol) >= 1.3) else 0
    sector_pts = 2 if sector_aligned else 0
    vol_sector_pts = vol_pts + sector_pts

    min_floor = 50 if is_entry or base_pts >= 50 else 0
    total_pct = min(100, max(min_floor, base_pts + slope_pts + cpr_pts + ema200_pts + cpr_width_pts + vol_sector_pts))
    high_thresh_raw = 0.80
    try:
        from config.settings import settings as _cfg_settings
        raw_t = float(getattr(_cfg_settings, "high_confidence_threshold", 0.80))
        high_thresh_raw = raw_t / 100.0 if raw_t > 1.0 else raw_t
    except Exception:
        pass
    high_thresh_pct = int(round(high_thresh_raw * 100))
    tier = "HIGH" if total_pct >= high_thresh_pct else "STD"
    breakdown = {
        "base": base_pts,
        "ema20_slope": slope_pts,
        "ema20_cpr": cpr_pts,
        "ema200_align": ema200_pts,
        "cpr_width": cpr_width_pts,
        "volume_sector": vol_sector_pts,
        "total": total_pct,
        "tier": tier,
    }
    return ConfidenceResult(
        score_pct=total_pct,
        confidence=round(total_pct / 100.0, 2),
        tier=tier,
        breakdown=breakdown,
    )


def get_strategy_clue_configs(strategy_name: str) -> list[Dict[str, Any]]:
    """Returns active customizable 10-clue confidence definitions for a strategy."""
    key = str(strategy_name or "").strip().upper()
    try:
        from config.settings import settings as _cfg_settings
        all_cfgs = getattr(_cfg_settings, "strategy_clue_configs", {}) or {}
        if key in all_cfgs and isinstance(all_cfgs[key], list):
            return [dict(c) for c in all_cfgs[key]]
    except Exception:
        pass
    return []


def compute_strategy_10clue_confidence(
    strategy_name: str,
    clue_checks: Dict[str, bool],
    clue_configs: Optional[Sequence[Dict[str, Any]]] = None,
) -> ConfidenceResult:
    """
    Computes customizable 10-clue conviction score (default 10 clues x 10 pts = 100 pts)
    for PAIR_TRADING, TREND_MOMENTUM, MEAN_REVERSION, HIGH_RVOL_BREAKOUT, and MORNING_GAP_FILL.
    NIFTY50_SCALP continues using compute_trade_confidence() unchanged.
    """
    clues = [dict(c) for c in clue_configs] if clue_configs is not None else get_strategy_clue_configs(strategy_name)
    raw_score = 0
    clue_details: list[Dict[str, Any]] = []
    breakdown: Dict[str, Any] = {}

    for clue in clues:
        cid = str(clue.get("id") or "")
        label = str(clue.get("label") or cid)
        enabled = bool(clue.get("enabled", True))
        pts = max(0, int(clue.get("points", 0) or 0))
        passed = bool(clue_checks.get(cid, False)) if enabled else False
        awarded = pts if (enabled and passed) else 0
        raw_score += awarded
        breakdown[cid] = awarded
        clue_details.append(
            {
                "id": cid,
                "label": label,
                "enabled": enabled,
                "points": pts,
                "passed": passed,
                "awarded": awarded,
            }
        )

    total_pct = min(100, max(0, raw_score))
    high_thresh_raw = 0.80
    try:
        from config.settings import settings as _cfg_settings
        raw_t = float(getattr(_cfg_settings, "high_confidence_threshold", 0.80))
        high_thresh_raw = raw_t / 100.0 if raw_t > 1.0 else raw_t
    except Exception:
        pass
    high_thresh_pct = int(round(high_thresh_raw * 100))
    tier = "HIGH" if total_pct >= high_thresh_pct else ("STD" if total_pct >= 50 else "WEAK")
    breakdown["clues"] = clue_details
    breakdown["total"] = total_pct
    breakdown["tier"] = tier
    return ConfidenceResult(
        score_pct=total_pct,
        confidence=round(total_pct / 100.0, 2),
        tier=tier,
        breakdown=breakdown,
    )
