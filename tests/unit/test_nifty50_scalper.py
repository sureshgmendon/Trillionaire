"""
Unit tests for the Parallel NIFTY 50 Quick Scalp (NIFTY50_SCALP) strategy,
persistent Redis + .env runtime toggle, and isolated 1-slot risk bucket.
"""

from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List
import json
import sys
import types
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api_bridge.routes.engine_control import get_engine, router as engine_router
from api_bridge.routes.settings_control import router as settings_router
from config.settings import persist_runtime_settings_to_redis, settings, sync_runtime_settings_from_redis
from shared.constants import IST_TZ, KEY_RUNTIME_SETTINGS
from shared.enums import SentinelStatus, Side, Timeframe, TradingMode
from shared.schemas import Candle, NewsSentinelTag, Position, Signal, Tick
from trading_engine.core.event_bus import CandleCloseEvent, EventBus, SignalEvent, TickEvent
from trading_engine.risk.portfolio_risk import PortfolioRiskGatekeeper
from trading_engine.strategy.nifty50_scalper import Nifty50Scalper


def _ist(hour: int, minute: int) -> datetime:
    return datetime(2026, 6, 15, hour, minute, 0, tzinfo=IST_TZ)


def _candle(
    symbol: str,
    tf: Timeframe,
    hour: int,
    minute: int,
    open_p: float,
    high_p: float,
    low_p: float,
    close_p: float,
    vwap: float,
    atr_14: float = 10.0,
    rvol: float = 1.6,
    volume: int = 50000,
) -> Candle:
    return Candle(
        tradingsymbol=symbol,
        timeframe=tf,
        timestamp_ist=_ist(hour, minute),
        open=open_p,
        high=high_p,
        low=low_p,
        close=close_p,
        volume=volume,
        vwap=vwap,
        ema_200=vwap,
        atr_14=atr_14,
        rvol=rvol,
    )


class _DummySentinel:
    def __init__(self, blocked: set[str] | None = None):
        self.blocked = blocked or set()

    def get_effective_risk_multiplier(self, symbol: str) -> NewsSentinelTag:
        if symbol in self.blocked:
            return NewsSentinelTag(
                tradingsymbol=symbol,
                status=SentinelStatus.DO_NOT_TRADE,
                risk_multiplier=0.0,
                reason="Test halt",
                updated_at_ist=_ist(9, 15),
            )
        return NewsSentinelTag(
            tradingsymbol=symbol,
            status=SentinelStatus.NORMAL,
            risk_multiplier=1.0,
            reason="Clear",
            updated_at_ist=_ist(9, 15),
        )


class _FakeRedisStore:
    def __init__(self):
        self.kv: Dict[str, str] = {}

    def get(self, key: str) -> str | None:
        return self.kv.get(key)

    def set(self, key: str, val: str) -> bool:
        self.kv[key] = val
        return True


def test_runtime_toggle_persists_env_and_redis_across_reload(monkeypatch, tmp_path: Path):
    """POST /settings persists enable_nifty50_scalp to .env + Redis and survives state reset."""
    fake_redis = _FakeRedisStore()
    fake_redis_mod = types.ModuleType("redis")
    fake_redis_mod.from_url = lambda *args, **kwargs: fake_redis
    monkeypatch.setitem(sys.modules, "redis", fake_redis_mod)

    temp_env = tmp_path / ".env"
    temp_env.write_text('TRADING_MODE="PAPER"\nENABLE_NIFTY50_SCALP="false"\n', encoding="utf-8")

    cfg_mod = sys.modules["config.settings"]

    orig_persist = cfg_mod.persist_env_updates
    orig_reload = cfg_mod.reload_settings_from_env
    monkeypatch.setattr(cfg_mod, "persist_env_updates", lambda u, env_path=None: orig_persist(u, env_path=temp_env))
    monkeypatch.setattr(cfg_mod, "reload_settings_from_env", lambda env_path=None: orig_reload(env_path=temp_env))
    import api_bridge.routes.settings_control as sc_mod
    monkeypatch.setattr(sc_mod, "persist_env_updates", lambda u, env_path=None: orig_persist(u, env_path=temp_env))
    monkeypatch.setattr(sc_mod, "reload_settings_from_env", lambda env_path=None: orig_reload(env_path=temp_env))

    class _StubRisk:
        tier_name = "PRO_1L"
        allocated_capital = 100000.0
        risk_per_trade_pct = 0.5

    class _StubOM:
        open_positions = {}
        closed_trades = []

    class _StubRunner:
        profiles = {"RELIANCE": True}

    class _StubEngine:
        trading_mode = TradingMode.PAPER
        data_feeder = type("DF", (), {"value": "ZERODHA_KITE"})()
        risk_gatekeeper = _StubRisk()
        order_manager = _StubOM()
        strategy_runner = _StubRunner()
        broker = type("BR", (), {"token_expired": False})()
        is_running = True
        is_booted = True

        def get_lifecycle_milestones(self):
            return {}

        def get_status(self):
            return {
                "trading_mode": "PAPER",
                "data_feeder": "ZERODHA_KITE",
                "is_running": True,
                "is_booted": True,
                "trading_paused": False,
                "capital_tier": "PRO_1L",
                "allocated_capital": 100000.0,
                "paper_balance": 100000.0,
                "risk_per_trade_pct": 0.5,
                "daily_total_mtm": 0.0,
                "daily_realized_pnl": 0.0,
                "kill_switch_active": False,
                "profit_lock_armed": False,
                "token_expired": False,
                "ticker_reconnecting": False,
                "open_positions_count": 0,
                "closed_trades_count": 0,
                "enable_nifty50_scalp": bool(settings.enable_nifty50_scalp),
            }

    app = FastAPI()
    app.include_router(settings_router, prefix="/api/v1")
    app.include_router(engine_router, prefix="/api/v1")
    stub_engine = _StubEngine()
    app.dependency_overrides[get_engine] = lambda: stub_engine

    client = TestClient(app)
    monkeypatch.setattr(settings, "enable_nifty50_scalp", False)

    # Save toggle ON via POST /api/v1/settings
    resp = client.post(
        "/api/v1/settings",
        headers={"X-API-Key": settings.trillionaire_admin_key},
        json={"enable_nifty50_scalp": True},
    )
    assert resp.status_code == 200
    assert resp.json()["settings"]["enable_nifty50_scalp"] is True
    assert 'ENABLE_NIFTY50_SCALP="true"' in temp_env.read_text(encoding="utf-8")
    assert json.loads(fake_redis.kv[KEY_RUNTIME_SETTINGS])["enable_nifty50_scalp"] == "true"

    # Simulate container/memory reset: Redis rehydrates enable_nifty50_scalp back to True on GET /settings
    settings.enable_nifty50_scalp = False
    get_res = client.get("/api/v1/settings", headers={"X-API-Key": settings.trillionaire_admin_key})
    assert get_res.status_code == 200
    assert get_res.json()["enable_nifty50_scalp"] is True

    status_res = client.get("/api/v1/status")
    assert status_res.status_code == 200
    assert status_res.json()["enable_nifty50_scalp"] is True


@pytest.mark.asyncio
async def test_nifty50_scalper_buy_sell_filters_and_cooldown(monkeypatch):
    """Validates toggle gate, universe/price >= 1500, IST windows, BUY/SELL rules, TP/SL, and 15m cooldown."""
    bus = EventBus()
    emitted: List[Signal] = []

    async def _capture(evt: SignalEvent):
        emitted.append(evt.signal)

    bus.subscribe(SignalEvent, _capture)
    scalper = Nifty50Scalper(event_bus=bus, sentinel_orchestrator=_DummySentinel(blocked={"INFY"}))

    # Context candles: NIFTY 50 bullish (> VWAP), RELIANCE bullish M5 (> VWAP), INFY bullish M5
    await bus.publish(CandleCloseEvent(candle=_candle("NIFTY 50", Timeframe.M5, 10, 0, 24000, 24060, 23990, 24050, vwap=24010)))
    await bus.publish(CandleCloseEvent(candle=_candle("RELIANCE", Timeframe.M5, 10, 0, 2990, 3015, 2988, 3010, vwap=2995)))
    await bus.publish(CandleCloseEvent(candle=_candle("SBIN", Timeframe.M5, 10, 0, 795, 805, 792, 802, vwap=798)))
    await bus.publish(CandleCloseEvent(candle=_candle("ZOMATO", Timeframe.M5, 10, 0, 1795, 1810, 1790, 1808, vwap=1800)))
    await bus.publish(CandleCloseEvent(candle=_candle("INFY", Timeframe.M5, 10, 0, 1600, 1615, 1595, 1612, vwap=1602)))

    # 1) Disabled toggle emits nothing even on textbook setup
    monkeypatch.setattr(settings, "enable_nifty50_scalp", False)
    await bus.publish(
        CandleCloseEvent(candle=_candle("RELIANCE", Timeframe.M1, 10, 1, 3001, 3012, 2999.5, 3010, vwap=3000, atr_14=10.0, rvol=1.5))
    )
    assert len(emitted) == 0

    monkeypatch.setattr(settings, "enable_nifty50_scalp", True)

    # 2) Rejected: SBIN < Rs.1500, ZOMATO not NIFTY 50, INFY Sentinel DO_NOT_TRADE
    await bus.publish(CandleCloseEvent(candle=_candle("SBIN", Timeframe.M1, 10, 2, 798.5, 803, 798.2, 802, vwap=798.5, atr_14=4.0, rvol=1.6)))
    await bus.publish(CandleCloseEvent(candle=_candle("ZOMATO", Timeframe.M1, 10, 2, 1801, 1810, 1800, 1808, vwap=1800, atr_14=10.0, rvol=1.6)))
    await bus.publish(CandleCloseEvent(candle=_candle("INFY", Timeframe.M1, 10, 2, 1603, 1612, 1602, 1610, vwap=1602, atr_14=10.0, rvol=1.6)))
    assert len(emitted) == 0

    # 3) Rejected: Outside IST windows (09:20 and 12:30)
    await bus.publish(CandleCloseEvent(candle=_candle("RELIANCE", Timeframe.M1, 9, 20, 3001, 3012, 2999.5, 3010, vwap=3000, atr_14=10.0, rvol=1.5)))
    await bus.publish(CandleCloseEvent(candle=_candle("RELIANCE", Timeframe.M1, 12, 30, 3001, 3012, 2999.5, 3010, vwap=3000, atr_14=10.0, rvol=1.5)))
    assert len(emitted) == 0

    # 4) Valid BUY scalp at 10:05 IST (low 2999.2 is within 0.15 * 10.0 = 1.5 of vwap=3000)
    await bus.publish(TickEvent(tick=Tick(tradingsymbol="RELIANCE", instrument_token=738561, ltp=3010.0, volume=100000, bid=3009.9, ask=3010.1, timestamp_ist=_ist(10, 5))))
    await bus.publish(
        CandleCloseEvent(candle=_candle("RELIANCE", Timeframe.M1, 10, 5, 3000.0, 3012.0, 2999.2, 3010.0, vwap=3000.0, atr_14=10.0, rvol=1.5))
    )
    assert len(emitted) == 1
    buy_sig = emitted[0]
    assert buy_sig.strategy_name == "NIFTY50_SCALP"
    assert buy_sig.side == Side.BUY
    assert buy_sig.target_price == round(3010.0 * 1.0028, 2)
    assert buy_sig.stop_loss == round(3010.0 * (1.0 - 0.0018), 2)

    # 5) 15-min cooldown blocks signal at 10:12 IST, allows at 10:21 IST
    await bus.publish(
        CandleCloseEvent(candle=_candle("RELIANCE", Timeframe.M1, 10, 12, 3000.5, 3012.0, 2999.8, 3010.0, vwap=3000.0, atr_14=10.0, rvol=1.5))
    )
    assert len(emitted) == 1
    await bus.publish(
        CandleCloseEvent(candle=_candle("RELIANCE", Timeframe.M1, 10, 21, 3000.5, 3012.0, 2999.8, 3010.0, vwap=3000.0, atr_14=10.0, rvol=1.5))
    )
    assert len(emitted) == 2

    # 6) Afternoon window (13:30-14:15 IST) SELL scalp via streaming M1 EMA(20)
    await bus.publish(CandleCloseEvent(candle=_candle("NIFTY 50", Timeframe.M5, 13, 40, 24010, 24015, 23940, 23950, vwap=24000)))
    await bus.publish(CandleCloseEvent(candle=_candle("TCS", Timeframe.M5, 13, 40, 3810, 3812, 3780, 3785, vwap=3800)))
    # Seed TCS M1 EMA(20) cleanly around ~3800 then rally into EMA(20) & close red
    await bus.publish(CandleCloseEvent(candle=_candle("TCS", Timeframe.M1, 13, 41, 3802, 3803, 3798, 3800, vwap=3820, atr_14=10.0, rvol=1.0)))
    await bus.publish(CandleCloseEvent(candle=_candle("TCS", Timeframe.M1, 13, 42, 3798, 3799.5, 3788, 3790, vwap=3820, atr_14=10.0, rvol=1.45)))
    assert len(emitted) == 3
    sell_sig = emitted[2]
    assert sell_sig.tradingsymbol == "TCS"
    assert sell_sig.side == Side.SELL
    assert sell_sig.target_price == round(3790.0 * (1.0 - 0.0028), 2)
    assert sell_sig.stop_loss == round(3790.0 * 1.0018, 2)
    assert len(scalper.emitted_signals) == 3


def test_portfolio_risk_isolated_scalp_slot_and_sizing():
    """NIFTY50_SCALP uses a separate 1-slot bucket with 0.20% risk independent of 3 main M5 slots."""
    gatekeeper = PortfolioRiskGatekeeper(trading_mode=TradingMode.PAPER, allocated_capital=200000.0)
    gatekeeper.max_open_positions = 3
    gatekeeper.max_scalp_positions = 1
    gatekeeper.scalp_risk_pct = 0.002  # 0.20% => Rs.400 max risk

    # Occupy all 3 main M5 slots
    for idx, sym in enumerate(["HDFCBANK", "ICICIBANK", "AXISBANK"]):
        gatekeeper.register_position(
            Position(
                tradingsymbol=sym,
                side=Side.BUY,
                quantity=30,
                average_entry_price=1500.0,
                ltp=1500.0,
                stop_loss=1490.0,
                target_price=1520.0,
                strategy_name="TREND_MOMENTUM",
                entry_time=_ist(9, 35 + idx),
            )
        )

    # A 4th main M5 signal must be blocked
    main_sig = Signal(
        signal_id="sig-main-4",
        tradingsymbol="BAJFINANCE",
        parent_index="NIFTY 50",
        side=Side.BUY,
        entry_price=7000.0,
        stop_loss=6965.0,
        target_price=7070.0,
        confidence=0.85,
        strategy_name="TREND_MOMENTUM",
        generated_at_ist=_ist(10, 5),
    )
    assert gatekeeper.calculate_position_size(main_sig) == 0

    # Outside scalp window rejected
    off_window_scalp = Signal(
        signal_id="sig-scalp-off",
        tradingsymbol="RELIANCE",
        parent_index="NIFTY 50",
        side=Side.BUY,
        entry_price=2500.0,
        stop_loss=2495.5,
        target_price=2507.0,
        confidence=0.82,
        strategy_name="NIFTY50_SCALP",
        generated_at_ist=_ist(12, 30),
    )
    assert gatekeeper.calculate_position_size(off_window_scalp) == 0

    # Inside scalp window APPROVED despite all 3 main slots full, sized at 0.20% risk (Rs.400 / Rs.4.5 risk/sh = 88)
    scalp_sig = Signal(
        signal_id="sig-scalp-1",
        tradingsymbol="RELIANCE",
        parent_index="NIFTY 50",
        side=Side.BUY,
        entry_price=2500.0,
        stop_loss=2495.5,
        target_price=2507.0,
        confidence=0.82,
        strategy_name="NIFTY50_SCALP",
        generated_at_ist=_ist(10, 5),
    )
    qty = gatekeeper.calculate_position_size(scalp_sig)
    assert qty == 88

    # Register 1 active scalp position -> 2nd concurrent scalp signal must be blocked
    gatekeeper.register_position(
        Position(
            tradingsymbol="RELIANCE",
            side=Side.BUY,
            quantity=88,
            average_entry_price=2500.0,
            ltp=2500.0,
            stop_loss=2495.5,
            target_price=2507.0,
            strategy_name="NIFTY50_SCALP",
            entry_time=_ist(10, 5),
        )
    )
    second_scalp = Signal(
        signal_id="sig-scalp-2",
        tradingsymbol="TCS",
        parent_index="NIFTY 50",
        side=Side.SELL,
        entry_price=3800.0,
        stop_loss=3806.84,
        target_price=3789.36,
        confidence=0.82,
        strategy_name="NIFTY50_SCALP",
        generated_at_ist=_ist(10, 10),
    )
    assert gatekeeper.calculate_position_size(second_scalp) == 0
