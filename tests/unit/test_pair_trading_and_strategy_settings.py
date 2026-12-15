"""
Unit tests for Pair Trading (PAIR_TRADING), linked 2-leg execution & atomic closeout,
<40% CONFIDENCE_STOP, >=80% target ride, customizable 10-clue confidence weights,
and GET/POST /api/v1/settings persistence.
"""

from datetime import datetime, timedelta
from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from api_bridge.routes.engine_control import get_engine
from api_bridge.routes.settings_control import router as settings_router
from config.settings import settings
from shared.constants import IST_TZ
from shared.enums import Side, Timeframe, TradingMode
from shared.schemas import Candle, Signal, Tick
from trading_engine.core.engine import TrillionaireEngine
from trading_engine.core.event_bus import CandleCloseEvent, EventBus, SignalEvent, TickEvent
from trading_engine.execution.order_manager import OrderManager
from trading_engine.execution.paper_broker import PaperBroker
from trading_engine.risk.portfolio_risk import PortfolioRiskGatekeeper
from trading_engine.strategy.confidence import compute_strategy_10clue_confidence
from trading_engine.strategy.pair_trader import PairTradingRunner


def _ist(hour: int = 10, minute: int = 15) -> datetime:
    return datetime(2026, 12, 15, hour, minute, 0, tzinfo=IST_TZ)


def _make_candle(sym: str, o: float, h: float, l: float, c: float, ts: datetime, vol: int = 10000) -> Candle:
    return Candle(
        tradingsymbol=sym,
        timeframe=Timeframe.M5,
        open=o,
        high=h,
        low=l,
        close=c,
        volume=vol,
        vwap=c,
        ema_200=c * 0.99,
        atr_14=15.0,
        rvol=1.2,
        timestamp_ist=ts,
    )


def _make_tick(sym: str, ltp: float, ts: datetime, token: int = 1001) -> Tick:
    return Tick(
        instrument_token=token,
        tradingsymbol=sym,
        ltp=ltp,
        bid=ltp - 0.05,
        ask=ltp + 0.05,
        volume=1000,
        timestamp_ist=ts,
    )


@pytest.mark.asyncio
async def test_pair_trading_linked_two_leg_execution_and_single_slot():
    """PairTradingRunner emits linked BUY/SELL signals sharing pair_id and 1 combined slot."""
    bus = EventBus()
    runner = PairTradingRunner(event_bus=bus)
    runner.seed_pair_spread_stats("HDFCBANK", "ICICIBANK", mean=0.25, std=0.02, correlation=0.90)
    runner.seed_daily_adr("HDFCBANK", 22.0)
    runner.seed_daily_adr("ICICIBANK", 18.0)

    emitted_signals = []

    async def _capture(evt):
        emitted_signals.append(evt.signal)

    bus.subscribe(SignalEvent, _capture)

    t1 = _ist(10, 15)
    # Bar 1: stretched above +1.2 std (log(1800/1200) = 0.405 -> z = +7.77)
    await runner.on_candle_close(CandleCloseEvent(candle=_make_candle("HDFCBANK", 1790.0, 1805.0, 1788.0, 1800.0, t1, 10000)))
    await runner.on_candle_close(CandleCloseEvent(candle=_make_candle("ICICIBANK", 1195.0, 1205.0, 1192.0, 1200.0, t1, 10000)))
    assert len(emitted_signals) == 0

    # Bar 2: curling back toward mean -> triggers BUY laggard (ICICIBANK) + SELL leader (HDFCBANK)
    t2 = t1 + timedelta(minutes=5)
    await runner.on_candle_close(CandleCloseEvent(candle=_make_candle("HDFCBANK", 1800.0, 1802.0, 1778.0, 1780.0, t2, 10500)))
    await runner.on_candle_close(CandleCloseEvent(candle=_make_candle("ICICIBANK", 1200.0, 1215.0, 1198.0, 1212.0, t2, 10200)))
    assert len(emitted_signals) == 2
    sides = {s.tradingsymbol: s.side for s in emitted_signals}
    assert sides["ICICIBANK"] == Side.BUY
    assert sides["HDFCBANK"] == Side.SELL
    assert emitted_signals[0].pair_id is not None
    assert emitted_signals[0].pair_id == emitted_signals[1].pair_id
    assert emitted_signals[0].confidence >= 0.60

    # Verify PortfolioRiskGatekeeper allows both legs in same sector under 1 shared slot
    gate = PortfolioRiskGatekeeper(event_bus=bus, trading_mode=TradingMode.PAPER, max_open_positions=5)
    om = OrderManager(event_bus=bus, broker=PaperBroker(event_bus=bus), risk_gatekeeper=gate)
    for sig in emitted_signals:
        qty = gate.calculate_position_size(sig)
        assert qty > 0
        await om.submit_signal_order(sig, qty)

    assert len(om.open_positions) == 2
    assert om.open_positions["ICICIBANK"].pair_id == om.open_positions["HDFCBANK"].pair_id

    # Atomic closeout on <40% CONFIDENCE_STOP on one leg closes BOTH legs together
    await om.update_position_confidence(
        "ICICIBANK",
        confidence=0.30,
        breakdown={"total": 30, "tier": "WEAK"},
        timestamp_ist=t2 + timedelta(minutes=1),
    )
    assert len(om.open_positions) == 0
    assert len(om.closed_trades) == 2
    assert all(ct.exit_reason == "CONFIDENCE_STOP" for ct in om.closed_trades)


@pytest.mark.asyncio
async def test_pair_trading_atomic_combined_target_and_high_confidence_ride():
    """Combined pair Profit Target closes both legs atomically, and >=80% skips partial booking."""
    bus = EventBus()
    gate = PortfolioRiskGatekeeper(event_bus=bus, trading_mode=TradingMode.PAPER, max_open_positions=5)
    om = OrderManager(event_bus=bus, broker=PaperBroker(event_bus=bus), risk_gatekeeper=gate)

    pair_id = "PAIR_TCS_INFY_test1"
    t0 = _ist(10, 30)
    sig_buy = Signal(
        signal_id="sig-pair-1",
        tradingsymbol="INFY",
        parent_index="NIFTY IT",
        side=Side.BUY,
        entry_price=1500.0,
        stop_loss=1485.0,
        target_price=1530.0,
        confidence=0.90,
        strategy_name="PAIR_TRADING",
        pair_id=pair_id,
        generated_at_ist=t0,
        metadata={"confidence_breakdown": {"total": 90, "tier": "HIGH"}},
    )
    sig_sell = Signal(
        signal_id="sig-pair-2",
        tradingsymbol="TCS",
        parent_index="NIFTY IT",
        side=Side.SELL,
        entry_price=3000.0,
        stop_loss=3030.0,
        target_price=2940.0,
        confidence=0.90,
        strategy_name="PAIR_TRADING",
        pair_id=pair_id,
        generated_at_ist=t0,
        metadata={"confidence_breakdown": {"total": 90, "tier": "HIGH"}},
    )

    q1 = gate.calculate_position_size(sig_buy)
    assert q1 > 0
    await om.submit_signal_order(sig_buy, q1)
    q2 = gate.calculate_position_size(sig_sell)
    assert q2 > 0
    await om.submit_signal_order(sig_sell, q2)
    assert len(om.open_positions) == 2

    # Move INFY up +1.6% and TCS down -1.6% -> combined PnL > 1.5% -> triggers PAIR_TARGET_HIT on both legs
    await om.on_tick(TickEvent(tick=_make_tick("INFY", 1525.0, t0, 1001)))
    assert "INFY" in om.open_positions  # >= 80% skips partial booking at +1R!
    await om.on_tick(TickEvent(tick=_make_tick("TCS", 2950.0, t0, 1002)))
    assert len(om.open_positions) == 0
    assert len(om.closed_trades) == 2
    assert all(ct.exit_reason == "PAIR_TARGET_HIT" for ct in om.closed_trades)


def test_customizable_10clue_confidence_weights_and_settings_persistence(monkeypatch):
    """Editable 10-clue confidence weights and settings endpoint persistence work cleanly."""
    custom_clues = [
        {"id": "gap_stretch_size", "label": "Gap Stretch Size", "enabled": True, "points": 40},
        {"id": "twin_bond_strength", "label": "6-Month Twin Bond", "enabled": True, "points": 30},
        {"id": "snap_back_turn", "label": "5m Snap-Back", "enabled": False, "points": 30},
    ]
    res = compute_strategy_10clue_confidence(
        "PAIR_TRADING",
        {"gap_stretch_size": True, "twin_bond_strength": True, "snap_back_turn": True},
        clue_configs=custom_clues,
    )
    # Disabled clue awards 0; 40 + 30 = 70
    assert res.score_pct == 70
    assert res.confidence == 0.70
    assert res.tier == "STD"

    # Settings API GET/POST persistence
    bus = EventBus()
    engine = TrillionaireEngine(trading_mode=TradingMode.PAPER, event_bus=bus)
    app = FastAPI()
    app.include_router(settings_router, prefix="/api/v1")
    app.dependency_overrides[get_engine] = lambda: engine
    client = TestClient(app)
    headers = {"X-API-Key": settings.trillionaire_admin_key}

    monkeypatch.setattr("api_bridge.routes.settings_control.persist_env_updates", lambda *a, **kw: None)
    monkeypatch.setattr("api_bridge.routes.settings_control.reload_settings_from_env", lambda *a, **kw: settings)

    get_resp = client.get("/api/v1/settings", headers=headers)
    assert get_resp.status_code == 200
    body = get_resp.json()
    assert "pair_trading_pairs" in body and len(body["pair_trading_pairs"]) >= 16
    assert "strategy_clue_configs" in body
    for s_key in ("PAIR_TRADING", "TREND_MOMENTUM", "MEAN_REVERSION", "HIGH_RVOL_BREAKOUT", "MORNING_GAP_FILL"):
        assert len(body["strategy_clue_configs"][s_key]) == 10

    post_resp = client.post(
        "/api/v1/settings",
        headers=headers,
        json={
            "pair_gap_trigger_std": 1.6,
            "pair_max_open_pairs": 3,
            "trend_min_adx": 24.0,
        },
    )
    assert post_resp.status_code == 200
    assert settings.pair_gap_trigger_std == 1.6
    assert settings.pair_max_open_pairs == 3
    assert settings.trend_min_adx == 24.0
