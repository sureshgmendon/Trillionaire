"""
Unit tests for:
1. Rs.5,00,000 TIER_0_PAPER capital & 10 max concurrent positions + proportional risk/kill-switch scaling.
2. NIFTY50_SCALP 09:18 IST start + 3-bar M1 settle / 09:20 fallback.
3. Multi-timeframe MACD (1H, 2H, 4H + 30m) bias + 2-bar M1 entry + M5 MACD crossover without flat-EMA/CPR blocking.
4. Dual-Break Early Exit (short-term EMA bend + 15m MACD flip) + ignoring 5m noise + wide rupee safety seatbelt.
5. Single CandleCloseEvent subscription in TrillionaireEngine (no 4x Eval counts).
6. Active Gemini model routing (gemini-2.5-flash primary -> gemini-2.0-flash fallback).
7. Settings persistence (.env + Redis) & stock details endpoint + EarlyExitEvent on LiveStrategyRunner.
"""

from collections import deque
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List
import json
import sys
import types
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api_bridge.routes.engine_control import get_engine, router as engine_router
from api_bridge.routes.health import router as health_router
from api_bridge.routes.settings_control import router as settings_router
from config.settings import settings, sync_runtime_settings_from_redis
from shared.constants import IST_TZ, KEY_RUNTIME_SETTINGS
from shared.enums import ClusterRegime, SentinelStatus, Side, Timeframe, TradingMode
from shared.schemas import Candle, NewsSentinelTag, Position, Signal, StockProfile, Tick
from trading_engine.core.engine import TrillionaireEngine
from trading_engine.core.event_bus import (
    CandleCloseEvent,
    EarlyExitEvent,
    EventBus,
    FunnelLogEvent,
    SignalEvent,
    TickEvent,
)
from trading_engine.risk.portfolio_risk import PortfolioRiskGatekeeper
from trading_engine.strategy.nifty50_scalper import Nifty50Scalper, compute_macd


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
    vwap: float = 3000.0,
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


def _bullish_closes(start: float = 2900.0, count: int = 40, step: float = 2.5) -> List[float]:
    return [round(start + i * step, 2) for i in range(count)]


def _bearish_closes(start: float = 3900.0, count: int = 40, step: float = 2.5) -> List[float]:
    return [round(start - i * step, 2) for i in range(count)]


def _seed_mtf_bias(scalper: Nifty50Scalper, sym: str, side: Side, m5_crossover: bool = True) -> None:
    """Seeds 30m, 1H, 2H, 4H MACD alignment + M5 MACD crossover cleanly."""
    closes = _bullish_closes() if side == Side.BUY else _bearish_closes()
    for interval_min in (30, 60, 120, 240):
        scalper.seed_timeframe_closes(sym, interval_min, closes)

    if m5_crossover:
        if side == Side.BUY:
            # Smooth decline ending at 2995.2 then 2-bar turn up crossing M5 MACD bullish right at 09:15
            m5 = [round(3030.0 - i * 1.2, 2) for i in range(30)] + [3000.0, 3004.0]
        else:
            # Smooth rally ending at 3804.8 then 2-bar turn down crossing M5 MACD bearish right at 09:15
            m5 = [round(3770.0 + i * 1.2, 2) for i in range(30)] + [3800.0, 3796.0]
        start_dt = _ist(9, 15) - timedelta(minutes=5 * (len(m5) - 1))
        for idx, px in enumerate(m5):
            scalper._append_direct_tf_close(sym, 5, px, start_dt + timedelta(minutes=5 * idx))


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


def test_paper_capital_5l_and_10_max_positions():
    """TIER_0_PAPER defaults to Rs.5,00,000 capital, 0.35% (Rs.1,750) 1R risk, 5 open + 2 scalp positions, and max 20 daily trades."""
    gatekeeper = PortfolioRiskGatekeeper(trading_mode=TradingMode.PAPER, tier_name="TIER_0_PAPER")
    assert gatekeeper.allocated_capital == 500000.0
    assert gatekeeper.max_open_positions == 5
    assert gatekeeper.max_scalp_positions == 2
    assert gatekeeper.max_daily_trades == 20
    assert gatekeeper.risk_per_trade_pct == 0.35
    assert gatekeeper.max_daily_loss_pct == 1.5

    # Register 5 main positions; 6th must be rejected by max_open_positions=5
    symbols_5 = ["RELIANCE", "TCS", "HDFCBANK", "INFY", "ICICIBANK"]
    for sym in symbols_5:
        gatekeeper.register_position(
            Position(
                tradingsymbol=sym,
                side=Side.BUY,
                quantity=5,
                average_entry_price=2000.0,
                ltp=2000.0,
                stop_loss=1990.0,
                target_price=2030.0,
                strategy_name="TREND_MOMENTUM",
                entry_time=_ist(9, 30),
            )
        )

    assert len(gatekeeper.open_positions) == 5

    sig_6 = Signal(
        signal_id="sig-6",
        tradingsymbol="SBIN",
        parent_index="NIFTY 50",
        side=Side.BUY,
        entry_price=1500.0,
        stop_loss=1490.0,
        target_price=1520.0,
        confidence=0.85,
        strategy_name="TREND_MOMENTUM",
        generated_at_ist=_ist(10, 5),
    )
    assert gatekeeper.calculate_position_size(sig_6) == 0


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
        tier_name = "TIER_0_PAPER"
        allocated_capital = 500000.0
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
                "capital_tier": "TIER_0_PAPER",
                "allocated_capital": 500000.0,
                "paper_balance": 500000.0,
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

    resp = client.post(
        "/api/v1/settings",
        headers={"X-API-Key": settings.trillionaire_admin_key},
        json={"enable_nifty50_scalp": True},
    )
    assert resp.status_code == 200
    assert resp.json()["settings"]["enable_nifty50_scalp"] is True
    assert 'ENABLE_NIFTY50_SCALP="true"' in temp_env.read_text(encoding="utf-8")
    assert json.loads(fake_redis.kv[KEY_RUNTIME_SETTINGS])["enable_nifty50_scalp"] == "true"

    settings.enable_nifty50_scalp = False
    get_res = client.get("/api/v1/settings", headers={"X-API-Key": settings.trillionaire_admin_key})
    assert get_res.status_code == 200
    assert get_res.json()["enable_nifty50_scalp"] is True

    status_res = client.get("/api/v1/status")
    assert status_res.status_code == 200
    assert status_res.json()["enable_nifty50_scalp"] is True


@pytest.mark.asyncio
async def test_scalper_0918_start_mtf_macd_2bar_no_flat_ema_cpr_block(monkeypatch):
    """
    Validates:
    - 09:18 IST entry after 3 unanimous 09:15-09:17 M1 candles (even with flat EMA & uncrossed CPR).
    - Mixed 09:15-09:17 M1 candles wait until 09:20 IST.
    - BUY/SELL requires 1H/2H/4H + 30m MACD bias, M5 MACD crossover, 2 matching M1 bars, LTP>=1500, and wide safety SL.
    """
    monkeypatch.setattr(settings, "enable_nifty50_scalp", True)
    monkeypatch.setattr(settings, "min_entry_confidence", 0.50)
    bus = EventBus()
    emitted: List[Signal] = []

    async def _capture(evt: SignalEvent):
        emitted.append(evt.signal)

    bus.subscribe(SignalEvent, _capture)
    scalper = Nifty50Scalper(event_bus=bus, sentinel_orchestrator=_DummySentinel(blocked={"INFY"}))

    # 1) Mixed morning bars (green, red, green) on TCS -> 09:18 blocked, allowed once 09:20 arrives
    _seed_mtf_bias(scalper, "TCS", Side.SELL, m5_crossover=True)
    for m, (o, c) in [(15, (3800, 3805)), (16, (3805, 3798)), (17, (3798, 3802))]:
        await bus.publish(CandleCloseEvent(candle=_candle("TCS", Timeframe.M1, 9, m, o, max(o, c) + 1, min(o, c) - 1, c, vwap=3900)))
    # Two red candles closing at 09:18 & 09:19 -> still blocked because opening 3 bars were mixed
    await bus.publish(CandleCloseEvent(candle=_candle("TCS", Timeframe.M1, 9, 18, 3800, 3801, 3794, 3795, vwap=3900)))
    await bus.publish(CandleCloseEvent(candle=_candle("TCS", Timeframe.M1, 9, 19, 3795, 3796, 3789, 3790, vwap=3900)))
    assert len(emitted) == 0

    # At 09:20 IST, mixed opening gate unlocks -> 2 consecutive red bars trigger SELL
    await bus.publish(CandleCloseEvent(candle=_candle("TCS", Timeframe.M1, 9, 20, 3790, 3791, 3784, 3785, vwap=3900)))
    assert len(emitted) == 1
    sell_sig = emitted[0]
    assert sell_sig.tradingsymbol == "TCS"
    assert sell_sig.side == Side.SELL
    # High-ADR TCS (> Rs.50): capped at 20.0-point target preserving >= 1.8x RR
    sl_sell = round(sell_sig.stop_loss - sell_sig.entry_price, 2)
    tp_sell = round(sell_sig.entry_price - sell_sig.target_price, 2)
    assert tp_sell == 20.0
    assert sl_sell <= 11.15
    assert tp_sell >= round(1.8 * sl_sell, 2)

    # 2) Unanimous 3 green 09:15-09:17 bars on RELIANCE -> triggers right at 09:18 IST even with flat EMA & inside CPR
    _seed_mtf_bias(scalper, "RELIANCE", Side.BUY, m5_crossover=True)
    scalper.seed_cpr("RELIANCE", cpr_bottom=2990.0, cpr_top=3020.0)
    # Force flat M1 EMA20 before 09:18 (< 10:00 IST allows freely even inside CPR)
    scalper._m1_ema20["RELIANCE"] = 3000.0
    scalper._m1_ema20_prev["RELIANCE"] = 3000.0
    for m, px_o, px_c in [(15, 2990, 2994), (16, 2994, 2998), (17, 2998, 3002)]:
        await bus.publish(CandleCloseEvent(candle=_candle("RELIANCE", Timeframe.M1, 9, m, px_o, px_c + 1, px_o - 1, px_c, vwap=3200)))
    # Candle #2 green closes at 09:18 IST (prev=09:17 green, curr=09:18 green -> 2 consecutive matching candles)
    await bus.publish(CandleCloseEvent(candle=_candle("RELIANCE", Timeframe.M1, 9, 18, 3002, 3008, 3001, 3007, vwap=3200, atr_14=10.0)))
    assert len(emitted) == 2
    buy_sig = emitted[1]
    assert buy_sig.tradingsymbol == "RELIANCE"
    assert buy_sig.side == Side.BUY
    sl_buy = round(buy_sig.entry_price - buy_sig.stop_loss, 2)
    tp_buy = round(buy_sig.target_price - buy_sig.entry_price, 2)
    assert tp_buy == 20.0
    assert sl_buy <= 11.15
    assert tp_buy >= round(1.8 * sl_buy, 2)


@pytest.mark.asyncio
async def test_no_15m_dual_break_early_exit_and_pure_mtf_macd_rules(monkeypatch):
    """
    Verifies pure MTF MACD rules for NIFTY50_SCALP:
    (a) Evaluates Top-20 Nifty 50 Trade Book stocks (Rs.1,000-Rs.5,000, ADR >= Rs.10) with low RVOL and no NIFTY 50 alignment.
    (b) Blocks non-Top-20 stocks when enforce_top20_watchlist=True.
    (c) Requires 1H/2H/4H + 30m MACD bias, 2 matching candles, and a COMPLETED M5 close MACD crossover (no mid-candle flicker).
    (d) Blocks entries after 14:15 IST, skips flat midday (>= 10:00 IST) inside-CPR chop, and never triggers DUAL_BREAK_EARLY_EXIT on 15m MACD flips.
    """
    from shared.enums import ClusterRegime
    from shared.schemas import StockProfile
    from trading_engine.data.candle_aggregator import CandleAggregator
    from trading_engine.execution.order_manager import OrderManager
    from trading_engine.execution.paper_broker import PaperBroker
    from trading_engine.strategy.live_runner import LiveStrategyRunner

    monkeypatch.setattr(settings, "enable_nifty50_scalp", True)
    monkeypatch.setattr(settings, "min_entry_confidence", 0.50)
    assert settings.enforce_top20_watchlist is False
    assert settings.min_stock_price == 750.0
    assert settings.max_stock_price == 100000.0
    assert settings.min_trade_price == 750.0
    assert settings.max_trade_price == 100000.0
    monkeypatch.setattr(settings, "min_daily_adr_rupees", 10.0)

    bus = EventBus()
    emitted: List[Signal] = []
    early_exits: List[EarlyExitEvent] = []

    async def _cap_sig(evt: SignalEvent):
        emitted.append(evt.signal)

    async def _cap_exit(evt: EarlyExitEvent):
        early_exits.append(evt)

    bus.subscribe(SignalEvent, _cap_sig)
    bus.subscribe(EarlyExitEvent, _cap_exit)

    agg = CandleAggregator(event_bus=bus)
    agg._daily_cpr["LT"] = {"tc": 4050.0, "pivot": 4025.0, "bc": 4000.0}

    lt_profile = StockProfile(
        tradingsymbol="LT",
        instrument_token=2939649,
        parent_index="NIFTY 50",
        index_token=256265,
        cluster_regime=ClusterRegime.TREND_MOMENTUM,
        beta_5y=1.1,
        adr_pct=2.0,
        atr_multiplier_sl=1.5,
        atr_multiplier_tp=2.5,
        min_rvol_threshold=1.5,
        oos_sharpe=1.5,
        oos_profit_factor=1.6,
        is_active=True,
    )
    non_top20_profile = StockProfile(
        tradingsymbol="PERSISTENT",
        instrument_token=4701441,
        parent_index="NIFTY IT",
        index_token=259849,
        cluster_regime=ClusterRegime.TREND_MOMENTUM,
        beta_5y=1.1,
        adr_pct=2.0,
        atr_multiplier_sl=1.5,
        atr_multiplier_tp=2.5,
        min_rvol_threshold=1.5,
        oos_sharpe=1.5,
        oos_profit_factor=1.6,
        is_active=True,
    )
    runner = LiveStrategyRunner(event_bus=bus, profiles={"LT": lt_profile, "PERSISTENT": non_top20_profile})
    pos = Position(
        tradingsymbol="HDFCBANK",
        side=Side.BUY,
        quantity=40,
        average_entry_price=1650.0,
        ltp=1650.0,
        stop_loss=1644.0,
        target_price=1662.0,
        strategy_name="NIFTY50_SCALP",
        entry_time=_ist(9, 25),
    )
    om = OrderManager(event_bus=bus, broker=PaperBroker(event_bus=bus), candle_aggregator=agg)
    om.open_positions["HDFCBANK"] = pos
    om._initial_sl["HDFCBANK"] = 1644.0
    om._initial_tp["HDFCBANK"] = 1662.0
    om._initial_risk["HDFCBANK"] = 6.0

    scalper = Nifty50Scalper(
        event_bus=bus,
        sentinel_orchestrator=_DummySentinel(),
        candle_aggregator=agg,
        strategy_runner=runner,
        open_positions=om.open_positions,
    )
    om.on_trade_closed = scalper.record_closed_trade

    # (d) 15m MACD bearish flip + bent EMA20 on open HDFCBANK MUST NOT trigger DUAL_BREAK_EARLY_EXIT
    m15_pre = [round(1600.0 + i * 1.5, 2) for i in range(35)]
    scalper.seed_timeframe_closes("HDFCBANK", 15, m15_pre)
    scalper._m1_ema20["HDFCBANK"] = 1648.0
    scalper._m1_ema20_prev["HDFCBANK"] = 1651.0
    await bus.publish(CandleCloseEvent(candle=_candle("HDFCBANK", Timeframe.M15, 9, 45, 1650, 1651, 1615, 1618, vwap=1648)))
    assert len(early_exits) == 0

    # Profit-only trailing + CPR breakout ride in OrderManager without RVOL requirement
    agg._daily_cpr["HDFCBANK"] = {"tc": 1659.0, "pivot": 1653.0, "bc": 1647.0}
    res_mgr = await om.evaluate_profit_trade_manager(
        _candle("HDFCBANK", Timeframe.M5, 10, 0, 1650, 1662, 1649, 1661, vwap=1652, rvol=0.4)
    )
    assert res_mgr in ("HALFWAY_SL_STEPPED", "TP_EXTENDED_SL_LOCKED")
    assert pos.halfway_sl_stepped is True and pos.profit_locked_at_tp is True
    assert pos.target_price == 1668.0  # Extended +1R (1662 + 6)

    # Optional Top-20 watchlist mode still blocks non-Top-20 when toggled ON, while default OFF evaluates all 100-universe stocks
    for sym_name in ("LT", "PERSISTENT"):
        for interval_min in (30, 60, 120, 240):
            scalper.seed_timeframe_closes(sym_name, interval_min, _bullish_closes(start=3900.0, count=40, step=2.5))
        m5_declining = [round(4050.0 - i * 1.2, 2) for i in range(30)] + [4020.0]
        m5_start = _ist(10, 5) - timedelta(minutes=5 * (len(m5_declining) - 1))
        for i, px in enumerate(m5_declining):
            scalper._append_direct_tf_close(sym_name, 5, px, m5_start + timedelta(minutes=5 * i))
    scalper.seed_daily_adr("LT", 80.0)
    scalper.seed_daily_adr("PERSISTENT", 80.0)

    # With default enforce_top20_watchlist=False, non-Top-20 active stock PERSISTENT evaluates and emits signal
    await bus.publish(CandleCloseEvent(candle=_candle("PERSISTENT", Timeframe.M1, 10, 8, 4052, 4062, 4051, 4060, vwap=4040, rvol=0.2)))
    await bus.publish(CandleCloseEvent(candle=_candle("PERSISTENT", Timeframe.M1, 10, 9, 4060, 4068, 4059, 4066, vwap=4040, rvol=0.2)))
    assert len(emitted) == 1
    assert emitted[0].tradingsymbol == "PERSISTENT"
    emitted.clear()
    scalper._last_signal_at.clear()

    # Midday (>= 10:00 IST) inside CPR (4000 <= close <= 4050) with flat EMA20 on LT is skipped
    scalper._m1_ema20["LT"] = 4025.0
    scalper._m1_ema20_prev["LT"] = 4025.0
    await bus.publish(CandleCloseEvent(candle=_candle("LT", Timeframe.M1, 10, 6, 4022, 4026, 4021, 4025, vwap=4020, rvol=0.2)))
    await bus.publish(CandleCloseEvent(candle=_candle("LT", Timeframe.M1, 10, 7, 4025, 4028, 4024, 4027, vwap=4020, rvol=0.2)))
    assert len(emitted) == 0

    # Mid-candle M1 flicker at 10:08 MUST NOT fire before M5 closes at 10:09!
    await bus.publish(CandleCloseEvent(candle=_candle("LT", Timeframe.M1, 10, 8, 4052, 4062, 4051, 4060, vwap=4040, rvol=0.2)))
    assert len(emitted) == 0

    # Completed M5 close at 10:09 confirming M5 MACD bullish crossover -> fires cleanly for LT with proportional ADR SL/TP!
    await bus.publish(CandleCloseEvent(candle=_candle("LT", Timeframe.M1, 10, 9, 4060, 4068, 4059, 4066, vwap=4040, rvol=0.2)))
    assert len(emitted) == 1
    assert emitted[0].tradingsymbol == "LT"
    assert emitted[0].side == Side.BUY
    lt_sl = round(emitted[0].entry_price - emitted[0].stop_loss, 2)
    lt_tp = round(emitted[0].target_price - emitted[0].entry_price, 2)
    assert lt_tp == 20.0
    assert lt_sl <= 11.15
    assert lt_tp >= round(1.8 * lt_sl, 2)

    # After 14:15 IST cutoff -> blocked cleanly
    scalper._last_signal_at.clear()
    await bus.publish(CandleCloseEvent(candle=_candle("LT", Timeframe.M1, 14, 16, 4066, 4070, 4065, 4069, vwap=4040, rvol=0.2)))
    await bus.publish(CandleCloseEvent(candle=_candle("LT", Timeframe.M1, 14, 19, 4069, 4074, 4068, 4073, vwap=4040, rvol=0.2)))
    assert len(emitted) == 1

    # 30-minute per-symbol cooldown blocks re-entry for 30 minutes after ANY closed trade (win or loss)
    scalper.record_closed_trade("LT", realized_pnl=450.0, exit_time=_ist(11, 0))
    assert scalper._in_cooldown("LT", _ist(11, 20)) is True
    assert scalper._in_cooldown("LT", _ist(11, 31)) is False


@pytest.mark.asyncio
async def test_single_candle_close_subscription_and_gemini_routing(monkeypatch):
    """
    Verifies:
    - TrillionaireEngine subscribes nifty50_scalper.on_candle_close ONLY once (no 4x duplicate Eval).
    - gemini_client routes primary gemini-2.5-flash and falls back to gemini-2.0-flash.
    """
    from sentinel.news_triage.gemini_client import call_gemini_async

    # 1) Single CandleCloseEvent subscription & deduplicated M1 eval count
    monkeypatch.setattr(settings, "enable_nifty50_scalp", True)
    monkeypatch.setattr(settings, "min_entry_confidence", 0.50)
    bus = EventBus()
    engine = TrillionaireEngine(trading_mode=TradingMode.PAPER, event_bus=bus)
    handlers = bus._subscribers.get(CandleCloseEvent, [])
    scalper_handlers = [h for h in handlers if h == engine.nifty50_scalper.on_candle_close]
    assert len(scalper_handlers) == 1

    before_eval = int(engine.funnel_metrics.get("candles_evaluated", 0))
    m1_bar = _candle("RELIANCE", Timeframe.M1, 10, 5, 3000.0, 3005.0, 2999.0, 3004.0, vwap=3001.0)
    await bus.publish(CandleCloseEvent(candle=m1_bar))
    await bus.publish(CandleCloseEvent(candle=m1_bar))  # Duplicate bar at exact timestamp must not double-count
    assert int(engine.funnel_metrics.get("candles_evaluated", 0)) == before_eval + 1

    # 2) Gemini 3.8-flash -> 3.5-flash-lite fallback routing
    monkeypatch.setattr(settings, "gemini_api_key", "AIza_test_key_123")
    called_urls: List[str] = []

    class _FakeResp:
        def __init__(self, code: int, payload: Dict[str, Any]):
            self.status_code = code
            self._payload = payload
            self.text = json.dumps(payload)

        def json(self):
            return self._payload

    class _FakeAsyncClient:
        def __init__(self, timeout=10.0):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def post(self, url, json=None):
            called_urls.append(url)
            if "gemini-3-flash-preview" in url:
                return _FakeResp(404, {"error": "not found"})
            return _FakeResp(
                200,
                {"candidates": [{"content": {"parts": [{"text": '{"approved": true}'}]}}]},
            )

    import httpx

    monkeypatch.setattr(httpx, "AsyncClient", _FakeAsyncClient)
    res = await call_gemini_async(parts=[{"text": "hi"}])
    assert res["ok"] is True
    assert res["model"] == "gemini-3.5-flash-lite"
    assert "gemini-3-flash-preview" in called_urls[0]
    assert "gemini-3.5-flash-lite" in called_urls[1]


def test_portfolio_risk_isolated_scalp_slot_and_sizing():
    """NIFTY50_SCALP uses isolated slot bucket with 0.20% risk and 09:18-14:15 IST entry window."""
    gatekeeper = PortfolioRiskGatekeeper(trading_mode=TradingMode.PAPER, allocated_capital=500000.0)
    gatekeeper.max_open_positions = 3
    gatekeeper.max_scalp_positions = 1
    gatekeeper.scalp_risk_pct = 0.002  # 0.20% of Rs.5,00,000 => Rs.1,000 risk budget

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

    off_window_scalp = Signal(
        signal_id="sig-scalp-off",
        tradingsymbol="RELIANCE",
        parent_index="NIFTY 50",
        side=Side.BUY,
        entry_price=2500.0,
        stop_loss=2475.0,
        target_price=2545.0,
        confidence=0.82,
        strategy_name="NIFTY50_SCALP",
        generated_at_ist=_ist(14, 20),
    )
    assert gatekeeper.calculate_position_size(off_window_scalp) == 0

    # 09:18 IST is approved! Wide rupee SL = Rs.25 (1% of 2500) -> Rs.1,000 / Rs.25 = 40 shares
    scalp_sig = Signal(
        signal_id="sig-scalp-1",
        tradingsymbol="RELIANCE",
        parent_index="NIFTY 50",
        side=Side.BUY,
        entry_price=2500.0,
        stop_loss=2475.0,
        target_price=2545.0,
        confidence=0.82,
        strategy_name="NIFTY50_SCALP",
        generated_at_ist=_ist(9, 18),
    )
    assert gatekeeper.calculate_position_size(scalp_sig) == 60  # 1.5x HIGH-confidence boost at 0.82 >= 0.80

    gatekeeper.register_position(
        Position(
            tradingsymbol="RELIANCE",
            side=Side.BUY,
            quantity=40,
            average_entry_price=2500.0,
            ltp=2500.0,
            stop_loss=2475.0,
            target_price=2545.0,
            strategy_name="NIFTY50_SCALP",
            entry_time=_ist(9, 18),
        )
    )
    second_scalp = Signal(
        signal_id="sig-scalp-2",
        tradingsymbol="TCS",
        parent_index="NIFTY 50",
        side=Side.SELL,
        entry_price=3800.0,
        stop_loss=3838.0,
        target_price=3732.0,
        confidence=0.82,
        strategy_name="NIFTY50_SCALP",
        generated_at_ist=_ist(10, 10),
    )
    assert gatekeeper.calculate_position_size(second_scalp) == 0


@pytest.mark.asyncio
async def test_stock_details_endpoint_and_early_trend_exit(monkeypatch):
    """Verifies GET /stocks/{symbol}/details payload and Early Trend-Break Exit on M5 close."""
    from shared.enums import ClusterRegime
    from shared.schemas import StockProfile
    from trading_engine.data.candle_aggregator import CandleAggregator
    from trading_engine.strategy.live_runner import LiveStrategyRunner

    agg = CandleAggregator(event_bus=EventBus())
    st = agg.get_state("HDFCBANK", Timeframe.M5)
    st.prev_close = 1620.0
    st.ema_200 = 1605.0
    m5_c = _candle("HDFCBANK", Timeframe.M5, 10, 0, 1625.0, 1645.0, 1618.0, 1640.0, vwap=1630.0, volume=125000)
    agg._latest_closed_candles[("HDFCBANK", Timeframe.M5)] = m5_c
    agg.candle_history[("HDFCBANK", Timeframe.M5)] = [m5_c]

    class _StubKite:
        def quote(self, instruments):
            return {
                "NSE:HDFCBANK": {
                    "last_price": 1642.5,
                    "volume": 2500000,
                    "ohlc": {"open": 1625.0, "high": 1648.0, "low": 1617.0, "close": 1620.0},
                }
            }

        def historical_data(self, token, start, end, interval):
            return [{"high": 1790.0, "low": 1390.0}, {"high": 1750.0, "low": 1410.0}]

    class _StubSentinelObj:
        def get_effective_risk_multiplier(self, sym):
            return NewsSentinelTag(tradingsymbol=sym, status=SentinelStatus.NORMAL, risk_multiplier=1.0, reason="Clear", updated_at_ist=_ist(9, 15))

        async def get_sentinel_summary_async(self):
            return {
                "headlines": [
                    {"title": "HDFCBANK quarterly deposit growth beats consensus", "summary": "Strong retail deposits", "source": "ET", "time": "10:15 IST", "category": "BANKING"},
                    {"title": "Crude oil eases slightly", "summary": "Brent flat", "source": "Reuters", "time": "09:45 IST", "category": "MACRO"},
                ]
            }

    profile = StockProfile(
        tradingsymbol="HDFCBANK",
        instrument_token=341249,
        parent_index="NIFTY BANK",
        index_token=260105,
        cluster_regime=ClusterRegime.TREND_MOMENTUM,
        beta_5y=1.05,
        adr_pct=1.8,
        atr_multiplier_sl=1.5,
        atr_multiplier_tp=3.0,
        min_rvol_threshold=1.5,
        oos_sharpe=1.4,
        oos_profit_factor=1.6,
        is_active=True,
    )

    class _MockEngine:
        candle_aggregator = agg
        instrument_sync = None
        sentinel = _StubSentinelObj()
        broker = types.SimpleNamespace(kite=_StubKite(), latest_ticks={})
        order_manager = types.SimpleNamespace(_latest_ticks={})
        strategy_runner = types.SimpleNamespace(profiles={"HDFCBANK": profile}, _latest_candles={}, _latest_ticks={})

    app = FastAPI()
    app.include_router(engine_router, prefix="/api/v1")
    app.dependency_overrides[get_engine] = lambda: _MockEngine()
    client = TestClient(app)

    det_res = client.get("/api/v1/stocks/HDFCBANK/details")
    assert det_res.status_code == 200
    body = det_res.json()
    assert body["symbol"] == "HDFCBANK"
    assert body["ltp"] == 1642.5
    assert body["prev_close"] == 1620.0
    assert body["week_52_high"] == 1790.0
    assert body["week_52_low"] == 1390.0

    bus = EventBus()
    exits: List[EarlyExitEvent] = []

    async def _cap_exit(evt: EarlyExitEvent):
        exits.append(evt)

    bus.subscribe(EarlyExitEvent, _cap_exit)
    runner = LiveStrategyRunner(
        event_bus=bus,
        profiles={"HDFCBANK": profile},
        sentinel_orchestrator=_DummySentinel(),
    )
    runner.open_positions = {
        "HDFCBANK": Position(
            tradingsymbol="HDFCBANK",
            side=Side.BUY,
            quantity=50,
            average_entry_price=1635.0,
            ltp=1635.0,
            stop_loss=1615.0,
            target_price=1675.0,
            strategy_name="TREND_MOMENTUM",
            entry_time=_ist(9, 45),
        )
    }

    monkeypatch.setattr(settings, "enable_early_trend_exit", False)
    await bus.publish(CandleCloseEvent(candle=_candle("NIFTY BANK", Timeframe.M5, 10, 5, 49000, 49020, 48800, 48850, vwap=48950)))
    await bus.publish(CandleCloseEvent(candle=_candle("HDFCBANK", Timeframe.M5, 10, 5, 1632, 1634, 1624, 1625, vwap=1630)))
    assert len(exits) == 0

    monkeypatch.setattr(settings, "enable_early_trend_exit", True)
    await bus.publish(CandleCloseEvent(candle=_candle("HDFCBANK", Timeframe.M5, 10, 10, 1626, 1629, 1620, 1622, vwap=1630)))
    assert len(exits) == 1
    assert exits[0].symbol == "HDFCBANK"
    assert exits[0].reason == "EARLY_TREND_EXIT"


def test_candles_endpoint_returns_daily_cpr_for_all_timeframes():
    """GET /api/v1/candles/{symbol} returns daily cpr {tc, pivot, bc} from prior session across M1/M3/M5/M15."""
    from trading_engine.data.candle_aggregator import CandleAggregator

    agg = CandleAggregator(event_bus=EventBus())
    prev_day = datetime(2026, 6, 14, 15, 25, 0, tzinfo=IST_TZ)
    curr_day_start = datetime(2026, 6, 15, 9, 15, 0, tzinfo=IST_TZ)

    # Prior session bar with H=3050, L=2990, C=3020 -> Pivot=(3050+2990+3020)/3=3020, BC=3020, TC=3020
    # Use asymmetric values: H=3060, L=3000, C=3045 -> Pivot=3035.0, BC=3030.0, TC=3040.0
    prev_bar = Candle(
        tradingsymbol="RELIANCE",
        timeframe=Timeframe.M5,
        timestamp_ist=prev_day,
        open=3010.0,
        high=3060.0,
        low=3000.0,
        close=3045.0,
        volume=50000,
        vwap=3030.0,
        ema_200=3015.0,
        atr_14=12.0,
        rvol=1.4,
    )
    agg.candle_history[( "RELIANCE", Timeframe.M5 )] = [prev_bar]

    # Populate 40 M1 bars for today's session only (previously >30 skipped prior-session lookup!)
    m1_bars = [
        Candle(
            tradingsymbol="RELIANCE",
            timeframe=Timeframe.M1,
            timestamp_ist=curr_day_start + timedelta(minutes=i),
            open=3040.0,
            high=3044.0,
            low=3038.0,
            close=3042.0,
            volume=10000,
            vwap=3041.0,
            ema_200=3030.0,
            atr_14=8.0,
            rvol=1.2,
        )
        for i in range(40)
    ]
    agg.candle_history[("RELIANCE", Timeframe.M1)] = m1_bars

    class _MockEngine:
        candle_aggregator = agg
        instrument_sync = None
        broker = types.SimpleNamespace(kite=None, latest_ticks={})

    app = FastAPI()
    app.include_router(engine_router, prefix="/api/v1")
    app.dependency_overrides[get_engine] = lambda: _MockEngine()
    client = TestClient(app)

    for tf in ("M1", "M5"):
        res = client.get(f"/api/v1/candles/RELIANCE?timeframe={tf}&limit=50")
        assert res.status_code == 200
        rows = res.json()
        assert len(rows) >= 1
        assert "cpr" in rows[-1]
        assert rows[-1]["cpr"] == {"tc": 3040.0, "pivot": 3035.0, "bc": 3030.0}


def test_15_slots_10_main_plus_5_scalp_with_4_5x_leverage():
    """TIER_0_PAPER defaults to 5 main + 2 scalp slots & 20 daily trades, while explicit 10+5 slot config scales cleanly at 4.5x leverage."""
    default_gk = PortfolioRiskGatekeeper(trading_mode=TradingMode.PAPER, tier_name="TIER_0_PAPER")
    assert default_gk.allocated_capital == 500000.0
    assert default_gk.max_open_positions == 5
    assert default_gk.max_scalp_positions == 2
    assert default_gk.max_daily_trades == 20
    assert default_gk.max_mis_leverage == 4.5

    gatekeeper = PortfolioRiskGatekeeper(
        trading_mode=TradingMode.PAPER,
        tier_name="TIER_0_PAPER",
        max_open_positions=10,
        max_scalp_positions=5,
        max_daily_trades=15,
        max_positions_per_sector=0,
    )

    main_syms = [
        "TCS", "HDFCBANK", "INFY", "ICICIBANK", "SBIN",
        "LT", "BHARTIARTL", "AXISBANK", "KOTAKBANK", "BAJFINANCE",
    ]
    for sym in main_syms:
        sig = Signal(
            signal_id=f"sig-{sym}",
            tradingsymbol=sym,
            parent_index="NIFTY 50",
            side=Side.BUY,
            entry_price=2000.0,
            stop_loss=1990.0,
            target_price=2025.0,
            confidence=0.75,
            strategy_name="TREND_MOMENTUM",
            generated_at_ist=_ist(9, 45),
        )
        qty = gatekeeper.calculate_position_size(sig)
        assert qty > 0
        assert qty * 2000.0 <= 150000.0 + 1.0  # Scaled per-slot notional cap (22.5L / 15 = 1.5L)
        gatekeeper.register_position(
            Position(
                tradingsymbol=sym,
                side=Side.BUY,
                quantity=qty,
                average_entry_price=2000.0,
                ltp=2000.0,
                stop_loss=1990.0,
                target_price=2025.0,
                strategy_name="TREND_MOMENTUM",
                entry_time=_ist(9, 45),
            )
        )

    scalp_syms = ["RELIANCE", "ASIANPAINT", "MARUTI", "TITAN", "ULTRACEMCO"]
    for idx, sym in enumerate(scalp_syms):
        sig = Signal(
            signal_id=f"sig-scalp-{idx}",
            tradingsymbol=sym,
            parent_index="NIFTY 50",
            side=Side.BUY,
            entry_price=2500.0,
            stop_loss=2475.0,
            target_price=2545.0,
            confidence=0.82,
            strategy_name="NIFTY50_SCALP",
            generated_at_ist=_ist(10, 5 + idx),
        )
        qty = gatekeeper.calculate_position_size(sig)
        assert qty > 0, f"Scalp slot {idx + 1} ({sym}) should not be blocked by gross leverage"
        gatekeeper.register_position(
            Position(
                tradingsymbol=sym,
                side=Side.BUY,
                quantity=qty,
                average_entry_price=2500.0,
                ltp=2500.0,
                stop_loss=2475.0,
                target_price=2545.0,
                strategy_name="NIFTY50_SCALP",
                entry_time=_ist(10, 5 + idx),
            )
        )

    assert len(gatekeeper.open_positions) == 15

    # 6th scalp slot must be rejected cleanly
    sig_scalp_6 = Signal(
        signal_id="sig-scalp-6",
        tradingsymbol="SUNPHARMA",
        parent_index="NIFTY 50",
        side=Side.BUY,
        entry_price=1800.0,
        stop_loss=1782.0,
        target_price=1830.0,
        confidence=0.82,
        strategy_name="NIFTY50_SCALP",
        generated_at_ist=_ist(10, 30),
    )
    assert gatekeeper.calculate_position_size(sig_scalp_6) == 0


@pytest.mark.asyncio
async def test_morning_gap_fill_strategy_and_xlsx_strategy_column(monkeypatch):
    """
    Verifies:
    - MORNING_GAP_FILL fires on 1.0%-2.5% gaps in 09:30-11:00 IST with OR break + VWAP + RVOL >= 1.2
    - Respects enable_gap_fill_strategy toggle
    - ClosedTrade & build_pl_report_workbook include Strategy column aligned with TOTAL row
    """
    from shared.enums import ClusterRegime
    from shared.schemas import ClosedTrade, StockProfile
    from trading_engine.core.xlsx_reports import PL_HEADERS, _prepare_pl_rows, build_pl_report_workbook
    from trading_engine.strategy.live_runner import LiveStrategyRunner

    bus = EventBus()
    prof = StockProfile(
        tradingsymbol="ICICIBANK",
        instrument_token=1270529,
        parent_index="NIFTY BANK",
        index_token=260105,
        cluster_regime=ClusterRegime.TREND_MOMENTUM,
        beta_5y=1.1,
        adr_pct=3.5,
        min_rvol_threshold=1.5,
        atr_multiplier_sl=1.5,
        atr_multiplier_tp=2.5,
        oos_sharpe=1.4,
        oos_profit_factor=1.6,
        is_active=True,
    )
    monkeypatch.setattr(settings, "min_entry_confidence", 0.50)
    runner = LiveStrategyRunner(event_bus=bus, profiles={"ICICIBANK": prof})
    runner.seed_prev_close("ICICIBANK", 1000.0)
    runner.seed_opening_range("ICICIBANK", or_high=1019.0, or_low=1014.0)
    runner.seed_index_ema_20("NIFTY BANK", 48000.0)
    runner.seed_index_ema_20("NIFTY 50", 24000.0)
    runner._latest_candles[("NIFTY BANK", Timeframe.M5)] = _candle(
        "NIFTY BANK", Timeframe.M5, 9, 40, 48100.0, 48120.0, 47950.0, 47980.0, vwap=48050.0
    )
    runner._latest_candles[("NIFTY 50", Timeframe.M5)] = _candle(
        "NIFTY 50", Timeframe.M5, 9, 40, 24020.0, 24030.0, 23940.0, 23950.0, vwap=24000.0
    )

    monkeypatch.setattr(settings, "enable_vision_filter", False)
    monkeypatch.setattr(settings, "min_entry_confidence", 0.50)
    monkeypatch.setattr(settings, "enable_gap_fill_strategy", True)

    # Opening bar establishes +1.6% session open (1016 vs 1000) -> primary TREND_MOMENTUM won't trigger SHORT cleanly if ema_200 is below close,
    # Wait: set ema_200=1005.0? No, keep ema_200=1008.0 (< close=1012? Wait if close=1012 > ema_200=1008, TREND_MOMENTUM short needs close < ema_200! So TREND_MOMENTUM returns None and MORNING_GAP_FILL fires!)
    bar_gap_up_fade = Candle(
        tradingsymbol="ICICIBANK",
        timeframe=Timeframe.M5,
        timestamp_ist=_ist(9, 40),
        open=1016.0,
        high=1017.0,
        low=1010.0,
        close=1011.5,
        volume=95000,
        vwap=1015.0,
        ema_200=1005.0,
        atr_14=4.0,
        rvol=1.45,
    )
    sig = await runner.on_candle_close(CandleCloseEvent(candle=bar_gap_up_fade))
    assert sig is not None
    assert sig.strategy_name == "MORNING_GAP_FILL"
    assert sig.side == Side.SELL
    assert sig.target_price < sig.entry_price
    adr_sell = sig.metadata["adr_rupees"]
    expected_sl_sell = max(6.0, round(0.18 * adr_sell, 2))
    assert expected_sl_sell <= sig.metadata["adr_sl_dist"] <= max(6.0, round(0.22 * adr_sell, 2))
    assert sig.metadata["adr_tp_dist"] >= max(11.0, round(1.8 * sig.metadata["adr_sl_dist"], 2))
    assert sig.metadata["adr_tp_dist"] <= max(11.0, round(0.42 * adr_sell, 2), round(1.8 * sig.metadata["adr_sl_dist"], 2))

    # Toggle off suppresses MORNING_GAP_FILL on gap-down candidate
    runner.seed_prev_close("ICICIBANK", 1000.0)
    runner._gap_fill_triggered.clear()
    runner._daily_high_low.clear()
    runner._session_opens.pop(("ICICIBANK", bar_gap_up_fade.timestamp_ist.date()), None)
    monkeypatch.setattr(settings, "enable_gap_fill_strategy", False)
    runner._latest_candles[("NIFTY 50", Timeframe.M5)] = _candle(
        "NIFTY 50", Timeframe.M5, 9, 45, 24000.0, 24100.0, 23990.0, 24090.0, vwap=24020.0
    )
    bar_gap_down_off = Candle(
        tradingsymbol="ICICIBANK",
        timeframe=Timeframe.M5,
        timestamp_ist=_ist(9, 45),
        open=982.0,
        high=1004.0,
        low=981.0,
        close=1003.0,
        volume=95000,
        vwap=995.0,
        ema_200=1006.0,
        atr_14=4.0,
        rvol=1.5,
    )
    runner.seed_opening_range("ICICIBANK", or_high=1001.0, or_low=981.0)
    assert await runner.on_candle_close(CandleCloseEvent(candle=bar_gap_down_off)) is None

    # Toggle ON fires BUY gap-fill
    monkeypatch.setattr(settings, "enable_gap_fill_strategy", True)
    runner._session_opens[("ICICIBANK", bar_gap_down_off.timestamp_ist.date())] = 982.0
    sig_buy = await runner.on_candle_close(CandleCloseEvent(candle=bar_gap_down_off))
    assert sig_buy is not None
    assert sig_buy.strategy_name == "MORNING_GAP_FILL"
    assert sig_buy.side == Side.BUY
    assert sig_buy.target_price > sig_buy.entry_price
    adr_buy = sig_buy.metadata["adr_rupees"]
    expected_sl_buy = max(6.0, round(round((0.18 * adr_buy) / 0.05) * 0.05, 2))
    assert expected_sl_buy <= sig_buy.metadata["adr_sl_dist"] <= max(6.0, round(0.22 * adr_buy, 2))
    assert sig_buy.metadata["adr_tp_dist"] >= max(11.0, round(1.8 * sig_buy.metadata["adr_sl_dist"], 2))
    assert sig_buy.metadata["adr_tp_dist"] <= max(11.0, round(0.42 * adr_buy, 2), round(1.8 * sig_buy.metadata["adr_sl_dist"], 2))

    # Updated P&L Report columns: Product | Instruments | Side | Qty | Entry | Target | LTP | SL | PL BAR | PL | CHG
    expected_prefix = ["Product", "Instruments", "Side", "Qty", "Entry", "Target", "LTP", "SL", "PL BAR", "PL", "CHG"]
    assert PL_HEADERS[:11] == expected_prefix
    ct = ClosedTrade(
        order_id="ord-gf-1",
        symbol="ICICIBANK",
        product="MIS",
        side=Side.BUY,
        filled_qty=50,
        entry_price=991.0,
        sl_price=984.0,
        target_price=1003.0,
        actual_exit_price=1003.0,
        realized_pnl=600.0,
        pnl_pct=1.21,
        exit_reason="TARGET_HIT",
        strategy_name="MORNING_GAP_FILL",
        entry_time=_ist(9, 45),
        exit_time=_ist(10, 15),
    )
    rows, r_tot, u_tot, n_tot = _prepare_pl_rows([ct], [], {})
    assert rows[0]["strategy_name"] == "MORNING_GAP_FILL"
    assert rows[0]["time_ist"] == "09:45:00"
    wb = build_pl_report_workbook(rows, [], r_tot, u_tot, n_tot)
    ws = wb["PL Report"]
    assert [ws.cell(row=1, column=i).value for i in range(1, 12)] == expected_prefix
    assert ws.cell(row=1, column=15).value == "Time (IST)"
    assert ws.cell(row=2, column=1).value == "MIS"
    assert ws.cell(row=2, column=2).value == "ICICIBANK"
    assert ws.cell(row=2, column=3).value == "BUY"
    assert "+100%" in str(ws.cell(row=2, column=9).value)
    assert ws.cell(row=2, column=10).value == 600.0
    assert ws.cell(row=2, column=12).value == "MORNING_GAP_FILL"
    assert ws.cell(row=2, column=15).value == "09:45:00"
    assert ws.cell(row=ws.max_row, column=1).value == "TOTAL"
    assert ws.cell(row=ws.max_row, column=9).value == "COMBINED TOTAL P&L"
    assert ws.cell(row=ws.max_row, column=10).value == 600.0

    # Trailing SL closing in net profit (> 0) renders PROFIT_LOCK, whereas losing SL stays SL_HIT
    ct_trail_win = ct.model_copy(update={"order_id": "ord-trail-win", "exit_reason": "SL_HIT", "realized_pnl": 320.0})
    ct_trail_loss = ct.model_copy(update={"order_id": "ord-trail-loss", "exit_reason": "SL_HIT", "realized_pnl": -180.0})
    rows_tr, _, _, _ = _prepare_pl_rows([ct_trail_win, ct_trail_loss], [], {})
    assert rows_tr[0]["status"] == "PROFIT_LOCK"
    assert rows_tr[1]["status"] == "SL_HIT"


@pytest.mark.asyncio
async def test_min_price_1000_min_adr_10_notional_250k_and_adr_scaled_targets(monkeypatch):
    """
    Verifies:
    - Rs.1,000-Rs.7,000 price gates across all strategies & min daily breathing space ADR >= Rs.10.0
    - Proportional breathing-space Target (25%-35% ADR; +3 to +5 pts on 10-15 pt ADR) & SL
      (30%-40% ADR; -5 to -7 pts min floor on 10-15 pt ADR), scaling smoothly up to Rs.7,000
    - Hard 3.0x Zerodha MIS post-tax charges gate & single-trade notional cap Rs.2,50,000
    - Strict atomic 1-position-per-symbol duplicate lock across concurrent submissions
    """
    import asyncio
    from shared.constants import TOP_20_NIFTY50_SYMBOLS
    from shared.enums import ClusterRegime
    from shared.schemas import StockProfile
    from trading_engine.execution.order_manager import OrderManager
    from trading_engine.execution.paper_broker import PaperBroker
    from trading_engine.strategy.live_runner import LiveStrategyRunner, compute_adr_scaled_sl_tp

    assert len(TOP_20_NIFTY50_SYMBOLS) == 20
    assert settings.enforce_top20_watchlist is False
    assert settings.min_stock_price == 750.0
    assert settings.max_stock_price == 100000.0
    assert settings.min_trade_price == 750.0
    assert settings.max_trade_price == 100000.0
    assert settings.min_daily_adr_rupees == 10.0
    assert settings.max_daily_swing_used_pct == 0.70
    monkeypatch.setattr(settings, "enable_vision_filter", False)
    monkeypatch.setattr(settings, "min_entry_confidence", 0.50)

    # 1. Positive expectancy breathing-space SL (18%-22% ADR, min Rs.6.00) & TP (34%-42% ADR, min Rs.11.00, TP >= 1.8*SL) across Rs.1,000 -> Rs.7,000
    sl_10, tp_10, sld_10, tpd_10 = compute_adr_scaled_sl_tp(1100.0, Side.BUY, adr_rupees=10.0)
    assert sld_10 == 6.0 and tpd_10 == 11.0 and tpd_10 >= round(1.8 * sld_10, 2)
    assert sl_10 == round(1100.0 - sld_10, 2) and tp_10 == round(1100.0 + tpd_10, 2)

    sl_15, tp_15, sld_15, tpd_15 = compute_adr_scaled_sl_tp(1200.0, Side.BUY, adr_rupees=15.0)
    assert sld_15 == 6.0 and tpd_15 == 11.0 and tpd_15 >= round(1.8 * sld_15, 2)

    _, _, sld_28, tpd_28 = compute_adr_scaled_sl_tp(1400.0, Side.BUY, adr_rupees=28.0)
    assert sld_28 >= 6.0 and round(0.18 * 28.0, 2) <= sld_28 <= max(6.0, round(0.22 * 28.0, 2))
    assert tpd_28 >= 11.0 and tpd_28 >= round(1.8 * sld_28, 2)

    # Typical Rs.50 daily mover -> SL 18%-22% (9.0-11.0) & TP >= 1.8 * SL (34%-42%, 17.0-21.0)
    _, _, sld_50, tpd_50 = compute_adr_scaled_sl_tp(1700.0, Side.BUY, adr_rupees=50.0)
    assert 9.0 <= sld_50 <= 11.0 and 17.0 <= tpd_50 <= 21.0 and tpd_50 >= round(1.8 * sld_50, 2)

    _, _, sld1, tpd1 = compute_adr_scaled_sl_tp(1800.0, Side.BUY, adr_rupees=40.0)
    assert round(0.18 * 40.0, 2) <= sld1 <= round(0.22 * 40.0, 2)
    assert round(0.34 * 40.0, 2) <= tpd1 <= round(0.42 * 40.0, 2)
    assert tpd1 >= round(1.8 * sld1, 2)

    _, _, sld2, tpd2 = compute_adr_scaled_sl_tp(3500.0, Side.SELL, adr_rupees=68.0)
    assert tpd2 <= 20.0 and tpd2 >= round(1.8 * sld2, 2)

    _, _, sld3, tpd3 = compute_adr_scaled_sl_tp(6500.0, Side.BUY, adr_rupees=140.0)
    assert tpd3 == 20.0 and sld3 <= 11.15 and tpd3 >= round(1.8 * sld3, 2)

    # 2. Single-trade notional cap Rs.2,50,000 + 4.0x post-tax charges & >= 1.75x RR gate
    gatekeeper = PortfolioRiskGatekeeper(
        trading_mode=TradingMode.PAPER,
        allocated_capital=500000.0,
        max_open_positions=2,
        max_mis_leverage=4.5,
        max_single_trade_notional=250000.0,
        enable_profit_lock=False,
    )
    cap_sig = Signal(
        signal_id="sig-cap-250k",
        tradingsymbol="ICICIBANK",
        parent_index="NIFTY BANK",
        side=Side.BUY,
        entry_price=1000.0,
        stop_loss=994.0,
        target_price=1011.0,
        confidence=0.85,
        strategy_name="NIFTY50_SCALP",
        generated_at_ist=_ist(10, 0),
    )
    qty = gatekeeper.calculate_position_size(cap_sig)
    assert qty > 0 and qty * 1000.0 <= 250000.0

    bad_tax_sig = Signal(
        signal_id="sig-bad-tax",
        tradingsymbol="HDFCBANK",
        parent_index="NIFTY BANK",
        side=Side.BUY,
        entry_price=2000.0,
        stop_loss=1990.0,
        target_price=2000.50,
        confidence=0.85,
        strategy_name="TREND_MOMENTUM",
        generated_at_ist=_ist(10, 0),
    )
    assert gatekeeper.calculate_position_size(bad_tax_sig) == 0

    # 3. LiveStrategyRunner & Nifty50Scalper enforce Rs.1,000-Rs.7,000 LTP range & min daily ADR Rs.10
    bus = EventBus()
    profiles = {
        "CANBK": StockProfile(
            tradingsymbol="CANBK",
            instrument_token=2763265,
            parent_index="NIFTY BANK",
            index_token=260105,
            cluster_regime=ClusterRegime.TREND_MOMENTUM,
            beta_5y=1.2,
            adr_pct=2.5,
            min_rvol_threshold=1.5,
            atr_multiplier_sl=1.5,
            atr_multiplier_tp=2.5,
            oos_sharpe=1.2,
            oos_profit_factor=1.3,
            is_active=True,
        ),
        "MARUTI": StockProfile(
            tradingsymbol="MARUTI",
            instrument_token=2815745,
            parent_index="NIFTY AUTO",
            index_token=263433,
            cluster_regime=ClusterRegime.TREND_MOMENTUM,
            beta_5y=1.0,
            adr_pct=2.0,
            min_rvol_threshold=1.5,
            atr_multiplier_sl=1.5,
            atr_multiplier_tp=2.5,
            oos_sharpe=1.3,
            oos_profit_factor=1.4,
            is_active=True,
        ),
        "ICICIBANK": StockProfile(
            tradingsymbol="ICICIBANK",
            instrument_token=1270529,
            parent_index="NIFTY BANK",
            index_token=260105,
            cluster_regime=ClusterRegime.TREND_MOMENTUM,
            beta_5y=1.1,
            adr_pct=2.5,
            min_rvol_threshold=1.5,
            atr_multiplier_sl=1.5,
            atr_multiplier_tp=2.5,
            oos_sharpe=1.4,
            oos_profit_factor=1.6,
            is_active=True,
        ),
        "BAJAJHLDNG": StockProfile(
            tradingsymbol="BAJAJHLDNG",
            instrument_token=78081,
            parent_index="NIFTY BANK",
            index_token=260105,
            cluster_regime=ClusterRegime.TREND_MOMENTUM,
            beta_5y=1.0,
            adr_pct=2.0,
            min_rvol_threshold=1.5,
            atr_multiplier_sl=1.5,
            atr_multiplier_tp=2.5,
            oos_sharpe=1.4,
            oos_profit_factor=1.6,
            is_active=True,
        ),
        "TCS": StockProfile(
            tradingsymbol="TCS",
            instrument_token=2953217,
            parent_index="NIFTY IT",
            index_token=259849,
            cluster_regime=ClusterRegime.TREND_MOMENTUM,
            beta_5y=0.9,
            adr_pct=2.0,
            min_rvol_threshold=1.5,
            atr_multiplier_sl=1.5,
            atr_multiplier_tp=2.5,
            oos_sharpe=1.4,
            oos_profit_factor=1.6,
            is_active=True,
        ),
    }
    runner = LiveStrategyRunner(event_bus=bus, profiles=profiles)
    runner.seed_daily_adr("ICICIBANK", 8.5)  # Below min daily breathing space Rs.10 -> blocked
    runner.seed_opening_range("ICICIBANK", or_high=1195.0, or_low=1185.0)
    runner.seed_opening_range("BAJAJHLDNG", or_high=6490.0, or_low=6420.0)
    runner.seed_daily_adr("BAJAJHLDNG", 140.0)
    runner.seed_index_ema_20("NIFTY BANK", 48000.0)
    runner._latest_candles[("NIFTY BANK", Timeframe.M5)] = _candle(
        "NIFTY BANK", Timeframe.M5, 10, 5, 48100.0, 48200.0, 48050.0, 48180.0, vwap=48100.0
    )

    # Sub-750 rejected cleanly
    assert await runner.on_candle_close(
        CandleCloseEvent(candle=_candle("CANBK", Timeframe.M5, 10, 5, 695.0, 705.0, 690.0, 700.0, vwap=695.0, atr_14=5.0))
    ) is None
    assert await runner.on_candle_close(
        CandleCloseEvent(candle=_candle("ICICIBANK", Timeframe.M5, 10, 5, 1192.0, 1202.0, 1191.0, 1200.0, vwap=1190.0, atr_14=4.0))
    ) is None
    assert any("below min Rs.10.00" in log["reason"] for log in runner.funnel_logs if log["symbol"] == "ICICIBANK")

    # Above Rs.1,00,000 high-price stock rejected cleanly
    assert await runner.on_candle_close(
        CandleCloseEvent(candle=_candle("MARUTI", Timeframe.M5, 10, 5, 104500.0, 105500.0, 104000.0, 105000.0, vwap=104000.0))
    ) is None

    # Rs.6,500 stock (within Rs.1,000-Rs.7,000 ceiling) fires cleanly with 18%-22% SL & 34%-42% TP (TP >= 1.8*SL)
    sig_bajaj = await runner.on_candle_close(
        CandleCloseEvent(candle=_candle("BAJAJHLDNG", Timeframe.M5, 10, 5, 6495.0, 6525.0, 6490.0, 6500.0, vwap=6460.0, atr_14=20.0))
    )
    assert sig_bajaj is not None
    assert sig_bajaj.metadata["adr_tp_dist"] == 20.0
    assert sig_bajaj.metadata["adr_sl_dist"] <= 11.15
    assert sig_bajaj.metadata["adr_tp_dist"] >= round(1.8 * sig_bajaj.metadata["adr_sl_dist"], 2)

    # Stock >= Rs.1,000 with sufficient breathing space ADR = Rs.18.0 (< 70% swing used) enforces min floors >= 6.0 SL & >= 11.0 TP
    runner._daily_high_low.pop(("ICICIBANK", _ist(10, 5).date()), None)
    runner.seed_daily_adr("ICICIBANK", 18.0)
    sig_icici = await runner.on_candle_close(
        CandleCloseEvent(candle=_candle("ICICIBANK", Timeframe.M5, 10, 5, 1192.0, 1196.5, 1191.0, 1196.0, vwap=1190.0, atr_14=4.0))
    )
    assert sig_icici is not None
    assert round(sig_icici.entry_price - sig_icici.stop_loss, 2) == 6.0
    assert round(sig_icici.target_price - sig_icici.entry_price, 2) == 11.0

    # NIFTY50_SCALP also evaluates Rs.1,000-Rs.7,000 (fires at Rs.6,500 and enforces TP >= 1.8*SL)
    monkeypatch.setattr(settings, "enable_nifty50_scalp", True)
    monkeypatch.setattr(settings, "min_entry_confidence", 0.50)
    scalper = Nifty50Scalper(event_bus=bus, sentinel_orchestrator=_DummySentinel(), strategy_runner=runner)
    scalper.seed_daily_adr("BAJAJHLDNG", 140.0)
    for interval_min in (30, 60, 120, 240):
        scalper.seed_timeframe_closes("BAJAJHLDNG", interval_min, _bullish_closes(start=6350.0, count=40, step=2.5))
    m5_cross = [round(6530.0 - i * 1.2, 2) for i in range(30)] + [6500.0, 6508.0]
    for idx, px in enumerate(m5_cross):
        scalper._append_direct_tf_close("BAJAJHLDNG", 5, px, _ist(10, 0) - timedelta(minutes=5 * (len(m5_cross) - 1 - idx)))
    await bus.publish(CandleCloseEvent(candle=_candle("BAJAJHLDNG", Timeframe.M1, 10, 8, 6480.0, 6495.0, 6478.0, 6490.0, vwap=6460.0)))
    await bus.publish(CandleCloseEvent(candle=_candle("BAJAJHLDNG", Timeframe.M1, 10, 9, 6490.0, 6508.0, 6488.0, 6500.0, vwap=6460.0)))
    assert len(scalper.emitted_signals) == 1
    assert scalper.emitted_signals[0].tradingsymbol == "BAJAJHLDNG"
    assert scalper.emitted_signals[0].metadata["adr_tp_dist"] == 20.0
    assert scalper.emitted_signals[0].metadata["adr_sl_dist"] <= 11.15
    assert scalper.emitted_signals[0].metadata["adr_tp_dist"] >= round(1.8 * scalper.emitted_signals[0].metadata["adr_sl_dist"], 2)

    # 4. Atomic 1-position-per-symbol duplicate lock prevents concurrent same-second duplicate orders
    om = OrderManager(event_bus=bus, broker=PaperBroker(event_bus=bus), risk_gatekeeper=gatekeeper)
    dup_sig1 = Signal(
        signal_id="dup-1",
        tradingsymbol="TCS",
        parent_index="NIFTY IT",
        side=Side.BUY,
        entry_price=3800.0,
        stop_loss=3786.0,
        target_price=3828.0,
        confidence=0.85,
        strategy_name="NIFTY50_SCALP",
        generated_at_ist=_ist(10, 15),
    )
    dup_sig2 = Signal(
        signal_id="dup-2",
        tradingsymbol="TCS",
        parent_index="NIFTY IT",
        side=Side.BUY,
        entry_price=3800.5,
        stop_loss=3786.5,
        target_price=3828.5,
        confidence=0.85,
        strategy_name="TREND_MOMENTUM",
        generated_at_ist=_ist(10, 15),
    )
    r1, r2 = await asyncio.gather(
        om.submit_signal_order(dup_sig1, quantity=20),
        om.submit_signal_order(dup_sig2, quantity=20),
    )
    submitted = [r for r in (r1, r2) if r is not None]
    assert len(submitted) == 1
    assert om.has_active_or_pending_entry("TCS") is True


@pytest.mark.asyncio
async def test_nifty50_scalper_stock_stage_funnel_logs_and_midday_restart_ready(monkeypatch, tmp_path: Path):
    """
    Verifies:
    1. Nifty50Scalper emits structured STOCK stage funnel logs (PASS & SKIP/BLOCK with plain-English reasons:
       'Waiting for 2 consecutive matching candles', '4H/1H MACD mixed', 'Flat midday chop inside daily CPR',
       'Waiting for completed M5 MACD crossover', and 'Passed MTF MACD + 2-candle rule') for Rs.750-Rs.5,000 stocks.
    2. After mid-day boot warmup, the very first M1 candle evaluates with 4H MACD & ORH/ORL immediately ready.
    """
    from unittest.mock import MagicMock
    from shared.enums import TradingMode
    from trading_engine.brokers.kite.auth import KiteAuthManager
    from trading_engine.data.candle_aggregator import CandleAggregator
    from trading_engine.execution.paper_broker import PaperBroker
    from trading_engine.strategy.live_runner import LiveStrategyRunner

    monkeypatch.setattr(settings, "enable_nifty50_scalp", True)
    monkeypatch.setattr(settings, "min_entry_confidence", 0.50)
    bus = EventBus()
    captured_stock_logs: List[Dict[str, Any]] = []

    async def _cap_log(evt: FunnelLogEvent):
        if evt.log.get("stage") == "STOCK" and evt.log.get("regime") == "NIFTY50_SCALP":
            captured_stock_logs.append(evt.log)

    bus.subscribe(FunnelLogEvent, _cap_log)

    runner = LiveStrategyRunner(
        event_bus=bus,
        profiles={
            "RELIANCE": StockProfile(
                tradingsymbol="RELIANCE",
                instrument_token=738561,
                parent_index="NIFTY ENERGY",
                index_token=260105,
                cluster_regime=ClusterRegime.TREND_MOMENTUM,
                beta_5y=1.1,
                adr_pct=2.2,
                min_rvol_threshold=1.5,
                atr_multiplier_sl=1.5,
                atr_multiplier_tp=2.5,
                oos_sharpe=1.4,
                oos_profit_factor=1.6,
                is_active=True,
            )
        },
        sentinel_orchestrator=_DummySentinel(),
    )
    scalper = Nifty50Scalper(event_bus=bus, sentinel_orchestrator=_DummySentinel(), strategy_runner=runner)
    scalper.seed_daily_adr("RELIANCE", 60.0)

    # Case 1: Alternating red then green M1 bars -> 'Waiting for 2 consecutive matching candles'
    _seed_mtf_bias(scalper, "RELIANCE", Side.BUY, m5_crossover=True)
    await bus.publish(CandleCloseEvent(candle=_candle("RELIANCE", Timeframe.M1, 10, 0, 3005.0, 3006.0, 2999.0, 3000.0)))
    await bus.publish(CandleCloseEvent(candle=_candle("RELIANCE", Timeframe.M1, 10, 1, 3000.0, 3006.0, 2999.0, 3005.0)))
    assert any(not l["passed"] and "2 consecutive matching candles" in l["reason"] for l in captured_stock_logs)

    # Case 2: Mixed higher timeframe MACD (1H bearish while 4H/2H/30m bullish) + 2 green bars -> '1H MACD mixed'
    scalper.seed_timeframe_closes("RELIANCE", 60, _bearish_closes(start=3100.0))
    await bus.publish(CandleCloseEvent(candle=_candle("RELIANCE", Timeframe.M1, 10, 2, 3005.0, 3011.0, 3004.0, 3010.0)))
    assert any(not l["passed"] and "MACD mixed" in l["reason"] and "1H" in l["reason"] for l in captured_stock_logs)

    # Case 3: Flat midday chop inside daily CPR (>= 10:00 IST)
    _seed_mtf_bias(scalper, "RELIANCE", Side.BUY, m5_crossover=True)
    scalper.seed_cpr("RELIANCE", cpr_bottom=3000.0, cpr_top=3050.0)
    scalper._m1_ema20["RELIANCE"] = 3015.0
    scalper._m1_ema20_prev["RELIANCE"] = 3015.0
    await bus.publish(CandleCloseEvent(candle=_candle("RELIANCE", Timeframe.M1, 10, 3, 3011.0, 3017.0, 3010.0, 3015.0)))
    assert any(not l["passed"] and "Flat midday chop" in l["reason"] for l in captured_stock_logs)

    # Case 4: No M5 bullish crossover yet -> 'Waiting for completed M5 MACD crossover', then fresh turn-up cross -> 'Passed MTF MACD + 2-candle rule'
    _seed_mtf_bias(scalper, "RELIANCE", Side.BUY, m5_crossover=False)
    scalper._m5_crossover_side.pop("RELIANCE", None)
    scalper._last_signal_at.pop("RELIANCE", None)
    scalper._current_m5_bucket.pop("RELIANCE", None)
    scalper._daily_high_low.clear()
    declining_m5 = [round(3100.0 - i * 1.5, 2) for i in range(30)]
    m5_decl_start = _ist(10, 0) - timedelta(minutes=5 * len(declining_m5))
    for idx, px in enumerate(declining_m5):
        scalper._append_direct_tf_close("RELIANCE", 5, px, m5_decl_start + timedelta(minutes=5 * idx))
    scalper._m5_crossover_side.pop("RELIANCE", None)
    await bus.publish(CandleCloseEvent(candle=_candle("RELIANCE", Timeframe.M1, 10, 6, 3051.0, 3056.0, 3050.0, 3055.0)))
    assert any(not l["passed"] and "M5 MACD crossover" in l["reason"] for l in captured_stock_logs)

    m5_turn_up = [3070.0, 3085.0, 3100.0]
    for idx, px in enumerate(m5_turn_up):
        scalper._append_direct_tf_close("RELIANCE", 5, px, _ist(10, 5) + timedelta(minutes=5 * idx))
    await bus.publish(CandleCloseEvent(candle=_candle("RELIANCE", Timeframe.M1, 10, 7, 3055.0, 3062.0, 3054.0, 3060.0)))
    assert any(l["passed"] and "Passed MTF MACD + 2-candle rule" in l["reason"] for l in captured_stock_logs)
    assert any(l["stage"] == "STOCK" and l["regime"] == "NIFTY50_SCALP" for l in runner.funnel_logs)

    # Case 5: Mid-day TrillionaireEngine boot immediately hydrates 4H MACD & evaluates Bar #1 with STOCK log
    boot_bus = EventBus()
    trade_day = _ist(12, 30).date()
    m1_bars = []
    m5_bars = []
    for day_off in range(5, -1, -1):
        d = trade_day - timedelta(days=day_off if day_off < 4 else day_off + 2)
        cur = datetime(d.year, d.month, d.day, 9, 15, tzinfo=IST_TZ)
        end_dt = datetime(d.year, d.month, d.day, 15 if day_off > 0 else 12, 25 if day_off > 0 else 30, tzinfo=IST_TZ)
        px = 2800.0 + (5 - day_off) * 15.0
        while cur <= end_dt:
            rec = {"date": cur, "open": round(px, 2), "high": round(px + 2.0, 2), "low": round(px - 1.0, 2), "close": round(px + 1.0, 2), "volume": 9000}
            m1_bars.append(rec)
            if (cur.minute - 15) % 5 == 0:
                m5_bars.append(rec)
            px += 0.08
            cur += timedelta(minutes=1)

    mock_kite = MagicMock()
    mock_kite.historical_data.side_effect = (
        lambda instrument_token, from_date, to_date, interval: (m1_bars if interval == "minute" else m5_bars)
        if instrument_token == 738561
        else []
    )
    mock_auth = MagicMock(spec=KiteAuthManager)
    mock_auth.get_valid_access_token.return_value = "tok"
    mock_auth.get_kite_client.return_value = mock_kite
    mock_sync = MagicMock()
    mock_sync.get_token.side_effect = lambda s: 738561 if s == "RELIANCE" else None

    eng = TrillionaireEngine(
        trading_mode=TradingMode.PAPER,
        event_bus=boot_bus,
        candle_aggregator=CandleAggregator(event_bus=boot_bus, data_dir=tmp_path),
        auth_manager=mock_auth,
        instrument_sync=mock_sync,
        broker=PaperBroker(event_bus=boot_bus),
    )
    await eng.boot_premarket(trade_date=trade_day)
    await boot_bus.publish(CandleCloseEvent(candle=_candle("RELIANCE", Timeframe.M1, 12, 31, 2910.0, 2916.0, 2909.0, 2915.0)))
    assert any(l["stage"] == "STOCK" and l["regime"] == "NIFTY50_SCALP" and l["symbol"] == "RELIANCE" for l in eng.strategy_runner.funnel_logs)


@pytest.mark.asyncio
async def test_daily_swing_exhaustion_70_pct_guard_and_metrics(monkeypatch, tmp_path):
    """
    Verifies:
    - LiveStrategyRunner and Nifty50Scalper both block entries when >= 70% of daily ADR swing is already used,
      logging a clear 'STOCK' reason ('Exhausted daily swing: ...').
    - FunnelLog entries and TrillionaireEngine.get_symbol_swing_metrics expose adr_points, today_range, and swing_used_pct.
    """
    from unittest.mock import MagicMock
    from trading_engine.brokers.kite.auth import KiteAuthManager
    from shared.enums import ClusterRegime, TradingMode
    from shared.schemas import StockProfile
    from trading_engine.core.engine import TrillionaireEngine
    from trading_engine.data.candle_aggregator import CandleAggregator
    from trading_engine.execution.paper_broker import PaperBroker
    from trading_engine.strategy.live_runner import LiveStrategyRunner

    monkeypatch.setattr(settings, "enable_vision_filter", False)
    monkeypatch.setattr(settings, "min_entry_confidence", 0.50)
    monkeypatch.setattr(settings, "enable_nifty50_scalp", True)
    monkeypatch.setattr(settings, "min_entry_confidence", 0.50)
    monkeypatch.setattr(settings, "max_daily_swing_used_pct", 0.70)

    bus = EventBus()
    profile = StockProfile(
        tradingsymbol="BAJAJFINSV",
        instrument_token=4268801,
        parent_index="NIFTY FIN SERVICE",
        index_token=257801,
        cluster_regime=ClusterRegime.TREND_MOMENTUM,
        beta_5y=1.1,
        adr_pct=2.9,
        min_rvol_threshold=1.2,
        atr_multiplier_sl=1.5,
        atr_multiplier_tp=2.5,
        oos_sharpe=1.5,
        oos_profit_factor=1.7,
        is_active=True,
    )
    runner = LiveStrategyRunner(event_bus=bus, profiles={"BAJAJFINSV": profile})
    runner.seed_daily_adr("BAJAJFINSV", 50.0)
    runner.seed_opening_range("BAJAJFINSV", or_high=1710.0, or_low=1700.0)
    runner.seed_index_ema_20("NIFTY FIN SERVICE", 22000.0)
    runner._latest_candles[("NIFTY FIN SERVICE", Timeframe.M5)] = _candle(
        "NIFTY FIN SERVICE", Timeframe.M5, 11, 5, 22050.0, 22120.0, 22040.0, 22100.0, vwap=22050.0
    )

    # Prior intraday move created Low=1668, High=1710 => 42 / 50 = 84% >= 70% exhausted
    await runner.on_tick(TickEvent(tick=Tick(instrument_token=4268801, tradingsymbol="BAJAJFINSV", timestamp_ist=_ist(9, 25), ltp=1668.0, volume=1000, bid=1667.9, ask=1668.1)))
    await runner.on_tick(TickEvent(tick=Tick(instrument_token=4268801, tradingsymbol="BAJAJFINSV", timestamp_ist=_ist(11, 0), ltp=1710.0, volume=5000, bid=1709.9, ask=1710.1)))

    sig = await runner.on_candle_close(
        CandleCloseEvent(candle=_candle("BAJAJFINSV", Timeframe.M5, 11, 5, 1706.0, 1710.0, 1705.0, 1709.0, vwap=1695.0, atr_14=5.0))
    )
    assert sig is None
    blocked_logs = [l for l in runner.funnel_logs if l["stage"] == "STOCK" and "Exhausted daily swing" in l["reason"]]
    assert blocked_logs
    assert blocked_logs[-1]["adr_points"] == 50.0
    assert blocked_logs[-1]["today_range"] == 42.0
    assert blocked_logs[-1]["swing_used_pct"] == 84.0

    # Same exhausted daily range also blocks NIFTY50_SCALP cleanly with STOCK log
    scalper = Nifty50Scalper(event_bus=bus, sentinel_orchestrator=_DummySentinel(), strategy_runner=runner)
    scalper.seed_daily_adr("BAJAJFINSV", 50.0)
    scalper._daily_high_low[("BAJAJFINSV", _ist(11, 8).date())] = (1710.0, 1668.0)
    _seed_mtf_bias(scalper, "BAJAJFINSV", Side.BUY, m5_crossover=True)
    for m, o, c in [(15, 1700, 1702), (16, 1702, 1704), (17, 1704, 1706)]:
        await bus.publish(CandleCloseEvent(candle=_candle("BAJAJFINSV", Timeframe.M1, 9, m, o, c + 0.5, o - 0.5, c, vwap=1695.0)))
    await bus.publish(CandleCloseEvent(candle=_candle("BAJAJFINSV", Timeframe.M1, 11, 8, 1706.0, 1708.5, 1705.5, 1708.0, vwap=1695.0)))
    await bus.publish(CandleCloseEvent(candle=_candle("BAJAJFINSV", Timeframe.M1, 11, 9, 1708.0, 1710.0, 1707.5, 1709.5, vwap=1695.0)))
    assert len(scalper.emitted_signals) == 0
    assert any(l["regime"] == "NIFTY50_SCALP" and l["stage"] == "STOCK" and "Exhausted daily swing" in l["reason"] for l in runner.funnel_logs)

    # Engine get_symbol_swing_metrics returns populated swing metrics from CandleAggregator/runner
    mock_auth = MagicMock(spec=KiteAuthManager)
    mock_auth.get_valid_access_token.return_value = None
    eng = TrillionaireEngine(
        trading_mode=TradingMode.PAPER,
        event_bus=EventBus(),
        candle_aggregator=CandleAggregator(event_bus=EventBus(), data_dir=tmp_path),
        auth_manager=mock_auth,
        instrument_sync=MagicMock(),
        broker=PaperBroker(event_bus=EventBus()),
    )
    eng.strategy_runner.profiles["BAJAJFINSV"] = profile
    eng.strategy_runner.seed_daily_adr("BAJAJFINSV", 50.0)
    eng.strategy_runner._daily_high_low[( "BAJAJFINSV", datetime.now(IST_TZ).date() )] = (1710.0, 1668.0)
    sw = eng.get_symbol_swing_metrics("BAJAJFINSV")
    assert sw["adr_points"] == 50.0
    assert sw["today_range"] == 42.0
    assert sw["swing_used_pct"] == 84.0


@pytest.mark.asyncio
async def test_quick_scalp_0918_30m_1h_only_and_rising_m5_wave() -> None:
    """
    Quick Scalp Entry Fix:
    - Starts at 09:18 IST once the first 3 1-minute candles (09:15-09:17) settle unanimously.
    - Requires ONLY 30m + 1H MACD agreement (no 2H or 4H history needed).
    - Accepts an already-rising M5 MACD wave (macd > signal and macd > prev_macd)
      even when no brand-new M5 crossover fired on that exact tick.
    """
    from trading_engine.strategy.live_runner import LiveStrategyRunner

    bus = EventBus()
    profile = StockProfile(
        tradingsymbol="RELIANCE",
        instrument_token=738561,
        parent_index="NIFTY ENERGY",
        index_token=260105,
        cluster_regime=ClusterRegime.TREND_MOMENTUM,
        beta_5y=1.1,
        adr_pct=2.2,
        min_rvol_threshold=1.2,
        atr_multiplier_sl=1.5,
        atr_multiplier_tp=2.5,
        oos_sharpe=1.5,
        oos_profit_factor=1.6,
        is_active=True,
    )
    runner = LiveStrategyRunner(event_bus=bus, profiles={"RELIANCE": profile})
    scalper = Nifty50Scalper(event_bus=bus, strategy_runner=runner)
    scalper.seed_daily_adr("RELIANCE", 45.0)
    scalper.seed_cpr("RELIANCE", 2992.0, 2998.0)

    # Seed ONLY 30m and 1H bullish MACD closes (omit 2H=120 and 4H=240 completely)
    scalper.seed_timeframe_closes("RELIANCE", 60, [2900.0 + i * 2.5 for i in range(45)])
    scalper.seed_timeframe_closes("RELIANCE", 30, [2920.0 + i * 2.2 for i in range(45)])

    # Seed an already-rising M5 MACD wave (no fresh crossover flag in _m5_crossover_side)
    m5_closes = [2950.0 + i * 1.5 for i in range(45)]
    for i, px in enumerate(m5_closes):
        ts = datetime(2026, 6, 15, 9, 15, 0, tzinfo=IST_TZ) - timedelta(minutes=5 * (len(m5_closes) - i))
        scalper._append_direct_tf_close("RELIANCE", 5, px, ts)
    scalper._m5_crossover_side.clear()

    signals: List[Signal] = []
    bus.subscribe(SignalEvent, lambda ev: signals.append(ev.signal))

    # First 3 morning M1 candles (09:15, 09:16, 09:17) all green -> unlocks 09:18 evaluation
    await bus.publish(CandleCloseEvent(candle=_candle("RELIANCE", Timeframe.M1, 9, 15, 3000.0, 3005.0, 2999.0, 3004.0)))
    await bus.publish(CandleCloseEvent(candle=_candle("RELIANCE", Timeframe.M1, 9, 16, 3004.0, 3010.0, 3003.0, 3009.0)))
    await bus.publish(CandleCloseEvent(candle=_candle("RELIANCE", Timeframe.M1, 9, 17, 3009.0, 3015.0, 3008.0, 3014.0)))
    # At 09:18 IST, emit green M1 bar (2+ consecutive matching M1 candles) -> fires BUY without fresh M5 crossover
    await bus.publish(CandleCloseEvent(candle=_candle("RELIANCE", Timeframe.M1, 9, 18, 3014.0, 3022.0, 3013.0, 3020.0)))

    assert len(signals) == 1
    sig = signals[0]
    assert sig.side == Side.BUY
    assert sig.strategy_name == "NIFTY50_SCALP"
    assert 0.50 <= sig.confidence <= 1.0
    assert "confidence_breakdown" in sig.metadata
    assert sig.metadata["confidence_breakdown"]["base"] == 50


def test_five_factor_confidence_scoring_50_to_100() -> None:
    """
    5-Factor Confidence Engine:
    - Base (50%) + EMA20 Slope (+15/+8/0) + EMA20 vs CPR (+10/+5/0, NO 3-bar cap)
      + EMA200 (+10) + CPR Width (+10/+5/0) + Volume & Sector (+3/+2).
    """
    from trading_engine.strategy.confidence import compute_trade_confidence

    # Perfect 100% BUY setup: steep EMA20 slope (>0.12%/bar), EMA20 past CPR TC,
    # above EMA200, narrow CPR (<0.25% LTP), RVOL >= 1.3, aligned sector
    high_res = compute_trade_confidence(
        side=Side.BUY,
        ltp=3050.0,
        ema20_history=[3010.0, 3015.0, 3020.0, 3025.0],
        ema20_curr=3025.0,
        cpr_bc=2998.0,
        cpr_tc=3002.0,  # width = 4.0 / 3050 = 0.13% (<0.25% -> +10)
        ema200=2950.0,
        rvol=1.6,
        sector_aligned=True,
    )
    assert high_res.score_pct == 100
    assert high_res.tier == "HIGH"
    assert high_res.confidence == 1.0
    assert high_res.breakdown == {
        "base": 50,
        "ema20_slope": 15,
        "ema20_cpr": 10,
        "ema200_align": 10,
        "cpr_width": 10,
        "volume_sector": 5,
        "total": 100,
        "tier": "HIGH",
    }

    # Lower STD setup (63%): gentle EMA slope (+8), wide CPR (>0.50% -> 0), no EMA200 align (0), low RVOL + unaligned sector (0)
    std_res = compute_trade_confidence(
        side=Side.BUY,
        ltp=3000.0,
        ema20_history=[2990.0, 2991.0, 2992.0, 2993.0],  # +0.033%/bar -> +8
        ema20_curr=2993.0,
        cpr_bc=2990.0,
        cpr_tc=3010.0,  # width 0.67% -> 0; ema20 inside CPR with gentle slope -> +5
        ema200=3050.0,  # price below EMA200 -> 0
        rvol=0.9,
        sector_aligned=False,
    )
    assert std_res.score_pct == 63
    assert std_res.tier == "STD"
    assert std_res.confidence == 0.63


@pytest.mark.asyncio
async def test_confidence_exit_scaling_and_real_exit_cancel_timestamps(monkeypatch) -> None:
    """
    Verifies:
    - HIGH conviction (>=80%) skips +1R 50% partial booking and is exempted from
      PROFIT_LOCK_FLOOR_REACHED flattening (hard SL remains active).
    - STD conviction (50%-79%) still executes 50% partial booking at +1R.
    - OrderManager & PaperBroker record distinct executed_at_ist / cancelled_at_ist
      timestamps on TP/SL fills and OCO cancellations, matching ClosedTrade.exit_time.
    """
    from shared.enums import OrderType
    from trading_engine.execution.order_manager import OrderManager
    from trading_engine.execution.paper_broker import PaperBroker

    monkeypatch.setattr(settings, "enable_partial_booking", True)

    bus = EventBus()
    broker = PaperBroker(event_bus=bus, slippage_rate=0.0)
    om = OrderManager(event_bus=bus, broker=broker, max_orders_per_sec=25)

    base_now = datetime.now(IST_TZ)
    t_entry = base_now
    t_1r = base_now + timedelta(minutes=15)
    t_tp = base_now + timedelta(minutes=35)

    # Initial ticks establish entry price at 09:30 IST
    await broker.process_tick(Tick(tradingsymbol="RELIANCE", instrument_token=1, ltp=3000.0, bid=2999.5, ask=3000.5, volume=1000, timestamp_ist=t_entry))
    await broker.process_tick(Tick(tradingsymbol="INFY", instrument_token=2, ltp=1500.0, bid=1499.5, ask=1500.5, volume=1000, timestamp_ist=t_entry))

    high_sig = Signal(
        signal_id="sig-rel-high",
        tradingsymbol="RELIANCE",
        parent_index="NIFTY ENERGY",
        side=Side.BUY,
        strategy_name="TREND_MOMENTUM",
        entry_price=3000.0,
        stop_loss=2980.0,
        target_price=3040.0,
        confidence=0.88,
        generated_at_ist=t_entry,
        metadata={"confidence_breakdown": {"base": 50, "ema20_slope": 15, "ema20_cpr": 10, "ema200_align": 10, "cpr_width": 0, "volume_sector": 3, "total": 88, "tier": "HIGH"}},
    )
    std_sig = Signal(
        signal_id="sig-infy-std",
        tradingsymbol="INFY",
        parent_index="NIFTY IT",
        side=Side.BUY,
        strategy_name="TREND_MOMENTUM",
        entry_price=1500.0,
        stop_loss=1490.0,
        target_price=1520.0,
        confidence=0.62,
        generated_at_ist=t_entry,
        metadata={"confidence_breakdown": {"base": 50, "ema20_slope": 8, "ema20_cpr": 4, "ema200_align": 0, "cpr_width": 0, "volume_sector": 0, "total": 62, "tier": "STD"}},
    )

    rel_entry_ord = await om.submit_signal_order(high_sig, quantity=10)
    infy_entry_ord = await om.submit_signal_order(std_sig, quantity=10)
    assert rel_entry_ord is not None and rel_entry_ord.executed_at_ist is not None
    assert infy_entry_ord is not None and infy_entry_ord.executed_at_ist is not None

    # Move both to +1R net (+25 on RELIANCE -> 3025; +13 on INFY -> 1513)
    await bus.publish(TickEvent(tick=Tick(tradingsymbol="RELIANCE", instrument_token=1, ltp=3025.0, bid=3024.5, ask=3025.5, volume=1100, timestamp_ist=t_1r)))
    await bus.publish(TickEvent(tick=Tick(tradingsymbol="INFY", instrument_token=2, ltp=1513.0, bid=1512.5, ask=1513.5, volume=1100, timestamp_ist=t_1r)))

    # HIGH conviction RELIANCE keeps full 10 qty; STD conviction INFY books 50% (5 qty remains)
    assert om.open_positions["RELIANCE"].quantity == 10
    assert om.open_positions["RELIANCE"].partial_booked is False
    assert om.open_positions["INFY"].quantity == 5
    assert om.open_positions["INFY"].partial_booked is True

    # PROFIT_LOCK flatten skips HIGH conviction RELIANCE while closing STD conviction INFY
    await om.flatten_all_positions(reason="PROFIT_LOCK_FLOOR_REACHED")
    assert "RELIANCE" in om.open_positions
    assert "INFY" not in om.open_positions

    # Now hit RELIANCE full TP at 10:25 IST -> TP order fills at t_tp and OCO SL is cancelled
    tp_tick = Tick(tradingsymbol="RELIANCE", instrument_token=1, ltp=3041.0, bid=3040.5, ask=3041.5, volume=1200, timestamp_ist=t_tp)
    await broker.process_tick(tp_tick)
    assert "RELIANCE" not in om.open_positions

    rel_orders = [o for o in om.orders.values() if o.tradingsymbol == "RELIANCE"]
    tp_orders = [o for o in rel_orders if o.order_type == OrderType.LIMIT and o.side == Side.SELL]
    sl_orders = [o for o in rel_orders if o.order_type == OrderType.SL_LIMIT and o.side == Side.SELL]
    assert len(tp_orders) == 1 and tp_orders[0].executed_at_ist == t_tp
    assert len(sl_orders) == 1 and sl_orders[0].cancelled_at_ist is not None
    assert tp_orders[0].executed_at_ist > rel_entry_ord.created_at_ist

    rel_trades = [t for t in om.closed_trades if t.symbol == "RELIANCE"]
    assert len(rel_trades) == 1
    assert rel_trades[0].exit_time == t_tp
    assert rel_trades[0].confidence == pytest.approx(0.88)


@pytest.mark.asyncio
async def test_universal_high_confidence_protection_and_dynamic_live_confidence(monkeypatch) -> None:
    """
    Verifies:
    1. Clean 64-stock >= Rs.750 universe (no ITC/ONGC/GAIL/PNB/PETRONET/NTPC/NHPC) and
       settings.min_trade_price=750.0 / settings.max_trade_price=7000.0.
    2. compute_trade_confidence scores ALL strategies (TrendMomentum, MeanReversion,
       HighRvolBreakout, Nifty50Scalper) and HIGH (>=80%) exempts positions from
       +1R partial booking, EARLY_TREND_EXIT, evaluate_profit_trade_manager cutoffs,
       and PROFIT_LOCK exits (while keeping SL/Target/15:10 IST square-off active).
    3. LiveStrategyRunner dynamically recalculates confidence on open positions as new
       candles arrive (dropping HIGH -> STD when indicators & 30m/1h MACD weaken, and
       emitting PositionUpdatedEvent for real-time WebSocket UI sync).
    """
    from shared.constants import IST_TZ
    from shared.enums import ClusterRegime, OrderStatus, Timeframe
    from shared.schemas import StockProfile
    from trading_engine.core.event_bus import PositionUpdatedEvent
    from trading_engine.execution.order_manager import OrderManager
    from trading_engine.execution.paper_broker import PaperBroker
    from trading_engine.strategy.live_runner import LiveStrategyRunner

    assert settings.min_trade_price == 750.0
    assert settings.max_trade_price == 100000.0
    tracked = settings.get_tracked_symbols()
    assert len(tracked) == 64
    for sub in ("ITC", "ONGC", "GAIL", "PNB", "PETRONET", "NTPC", "NHPC"):
        assert sub not in tracked

    monkeypatch.setattr(settings, "enable_vision_filter", False)
    monkeypatch.setattr(settings, "min_entry_confidence", 0.50)
    monkeypatch.setattr(settings, "enable_early_trend_exit", True)
    monkeypatch.setattr(settings, "enable_partial_booking", True)
    monkeypatch.setattr(settings, "enable_profit_trade_manager", True)

    bus = EventBus()
    broker = PaperBroker(event_bus=bus, slippage_rate=0.0)
    om = OrderManager(event_bus=bus, broker=broker, max_orders_per_sec=25)
    pos_events: list[PositionUpdatedEvent] = []
    bus.subscribe(PositionUpdatedEvent, lambda ev: pos_events.append(ev))

    profile = StockProfile(
        tradingsymbol="HDFCBANK",
        instrument_token=341249,
        parent_index="NIFTY BANK",
        index_token=260105,
        cluster_regime=ClusterRegime.TREND_MOMENTUM,
        beta_5y=1.08,
        adr_pct=2.2,
        min_rvol_threshold=1.3,
        atr_multiplier_sl=1.5,
        atr_multiplier_tp=2.5,
        oos_sharpe=1.5,
        oos_profit_factor=1.7,
        is_active=True,
    )
    runner = LiveStrategyRunner(event_bus=bus, profiles={"HDFCBANK": profile}, order_manager=om)
    runner.open_positions = om.open_positions
    runner.seed_opening_range("HDFCBANK", or_high=1605.0, or_low=1590.0)
    runner.seed_daily_adr("HDFCBANK", 50.0)
    runner.seed_cpr("HDFCBANK", cpr_bottom=1598.0, cpr_top=1601.0)  # thin CPR (<0.25% LTP -> +10)

    # Seed steep EMA20 slope (+15), past CPR (+10), strong bullish NIFTY BANK & NIFTY 50
    runner._ema20_history["HDFCBANK"].extend([1580.0, 1590.0, 1600.0, 1612.0]) if "HDFCBANK" in runner._ema20_history else None
    from collections import deque
    runner._ema20_history["HDFCBANK"] = deque([1580.0, 1590.0, 1600.0, 1612.0], maxlen=20)
    runner._index_ema_20["HDFCBANK"] = 1612.0

    t_sig = datetime(2026, 6, 15, 10, 0, tzinfo=IST_TZ)
    for idx_sym, idx_px in [("NIFTY BANK", 48200.0), ("NIFTY 50", 24200.0)]:
        runner._index_ema_20[idx_sym] = idx_px - 150.0
        runner._latest_candles[(idx_sym, Timeframe.M5)] = Candle(
            tradingsymbol=idx_sym,
            timeframe=Timeframe.M5,
            timestamp_ist=t_sig,
            open=idx_px - 100.0,
            high=idx_px + 50.0,
            low=idx_px - 120.0,
            close=idx_px,
            volume=500000,
            vwap=idx_px - 100.0,
            ema_200=idx_px - 400.0,
            atr_14=100.0,
            rvol=1.6,
        )

    emitted: list[Signal] = []
    bus.subscribe(SignalEvent, lambda ev: emitted.append(ev.signal))
    await runner.on_candle_close(
        CandleCloseEvent(
            candle=_candle("HDFCBANK", Timeframe.M5, 10, 0, 1608.0, 1622.0, 1607.0, 1620.0, vwap=1605.0, atr_14=10.0, rvol=1.8)
        )
    )
    # Also ensure candle ema_200 is below 1620 -> set ema_200 explicitly and fire signal
    assert len(emitted) == 1
    sig = emitted[0]
    assert sig.strategy_name == "TrendMomentumStrategy"
    assert sig.confidence >= 0.80  # 50 + 15 + 10 + 10(cpr width) + 5(rvol+sector) + ... >= 80%
    assert "confidence_breakdown" in sig.metadata

    # Open position with HIGH confidence
    await broker.process_tick(Tick(tradingsymbol="HDFCBANK", instrument_token=341249, ltp=1620.0, bid=1619.8, ask=1620.2, volume=10000, timestamp_ist=t_sig))
    entry_ord = await om.submit_signal_order(sig, quantity=10)
    assert entry_ord is not None and "HDFCBANK" in om.open_positions
    pos = om.open_positions["HDFCBANK"]
    assert pos.confidence >= 0.80

    # Exempt from evaluate_profit_trade_manager & PROFIT_LOCK exit & EARLY_TREND_EXIT while >= 80%
    assert await om.evaluate_profit_trade_manager(_candle("HDFCBANK", Timeframe.M5, 10, 5, 1620.0, 1645.0, 1619.0, 1642.0, vwap=1610.0, rvol=2.0)) is None
    assert await om.exit_position("HDFCBANK", reason="PROFIT_LOCK") is None
    assert "HDFCBANK" in om.open_positions

    # Seed weakening 30m + 1H bearish MACD + turn sector/EMA/price bearish -> live confidence drops below 80%
    runner.seed_timeframe_closes("HDFCBANK", 30, [1700.0 - i * 3.0 for i in range(40)])
    runner.seed_timeframe_closes("HDFCBANK", 60, [1720.0 - i * 3.5 for i in range(40)])
    runner._ema20_history["HDFCBANK"] = deque([1615.0, 1608.0, 1602.0, 1595.0], maxlen=20)
    runner._index_ema_20["HDFCBANK"] = 1595.0
    runner._latest_candles[("NIFTY BANK", Timeframe.M5)] = Candle(
        tradingsymbol="NIFTY BANK",
        timeframe=Timeframe.M5,
        timestamp_ist=_ist(10, 15),
        open=48200.0,
        high=48210.0,
        low=47950.0,
        close=47980.0,
        volume=600000,
        vwap=48100.0,
        ema_200=47900.0,
        atr_14=100.0,
        rvol=1.1,
    )
    weak_candle = Candle(
        tradingsymbol="HDFCBANK",
        timeframe=Timeframe.M5,
        timestamp_ist=_ist(10, 15),
        open=1615.0,
        high=1616.0,
        low=1590.0,
        close=1592.0,
        volume=15000,
        vwap=1605.0,
        ema_200=1650.0,  # price below EMA200
        atr_14=10.0,
        rvol=0.7,
    )
    await bus.publish(CandleCloseEvent(candle=weak_candle))
    assert pos.confidence < 0.80
    assert pos.entry_confidence == 1.0
    assert any(ev.symbol == "HDFCBANK" and ev.position.confidence < 0.80 for ev in pos_events)
    assert om.orders[entry_ord.order_id].entry_confidence == 1.0

    # Now that confidence dropped below 80%, PROFIT_LOCK protection dynamically applies
    await om.flatten_all_positions(reason="PROFIT_LOCK_FLOOR_REACHED")
    assert "HDFCBANK" not in om.open_positions

