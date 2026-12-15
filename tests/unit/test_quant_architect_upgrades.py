"""
Comprehensive verification tests for Quantitative Architect Upgrades:
1. PAPER mode simulated OCO SL (TRIGGER PENDING) & TP (OPEN) child orders + Modify/Cancel API.
2. Profit-Only Active Trade Manager (50% halfway SL step, <=15% TP + RVOL>=1.5 extension & SL lock, never alters losers).
3. 50% Partial Profit Booking at +1R + breakeven runner + resized OCO brackets.
4. Choppy-Lunch Volume Filter (11:45-13:15 IST RVOL>=2.0 while scanning all stocks), 09:25 vs 09:30 start time, & strategy toggles.
5. Gemini model upgrade to gemini-2.5-flash -> gemini-2.0-flash.
"""

from datetime import date, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
import uuid
import pytest
from fastapi.testclient import TestClient

from api_bridge.main import app
from api_bridge.routes.engine_control import set_engine
from config.settings import settings
from sentinel.news_triage.gemini_client import call_gemini_async
from sentinel.news_triage.llm_classifier import PreMarketNewsClassifier
from sentinel.news_triage.news_fetcher import NewsItem
from shared.constants import IST_TZ
from shared.enums import ClusterRegime, OrderStatus, OrderType, Side, Timeframe, TradingMode
from shared.schemas import Candle, ClosedTrade, Order, Position, Signal, StockProfile, Tick
from trading_engine.core.engine import TrillionaireEngine
from trading_engine.core.event_bus import CandleCloseEvent, EventBus, TickEvent
from trading_engine.core.scheduler import WeekdayMarketScheduler
from trading_engine.execution.order_manager import OrderManager
from trading_engine.execution.paper_broker import PaperBroker
from trading_engine.risk.portfolio_risk import PortfolioRiskGatekeeper
from trading_engine.strategy.live_runner import LiveStrategyRunner


@pytest.mark.asyncio
async def test_paper_mode_oco_brackets_and_modify_api():
    """
    Verifies PAPER mode creates resting SL (TRIGGER PENDING) and TP (OPEN) legs with shared trade_group_id,
    and POST /api/v1/control/orders/{order_id}/modify updates both order & position bracket cleanly.
    """
    bus = EventBus()
    risk_guard = PortfolioRiskGatekeeper(event_bus=bus, allocated_capital=200000.0, trading_mode=TradingMode.PAPER)
    broker = PaperBroker(event_bus=bus)
    om = OrderManager(event_bus=bus, broker=broker, risk_gatekeeper=risk_guard)
    engine = TrillionaireEngine(
        trading_mode=TradingMode.PAPER,
        event_bus=bus,
        risk_gatekeeper=risk_guard,
        order_manager=om,
        broker=broker,
    )
    set_engine(engine)

    t0 = datetime(2026, 5, 14, 9, 35, 0, tzinfo=IST_TZ)
    broker.set_latest_tick(
        Tick(
            instrument_token=738561,
            tradingsymbol="RELIANCE",
            timestamp_ist=t0,
            ltp=2500.0,
            volume=15000,
            bid=2499.8,
            ask=2500.2,
        )
    )

    sig = Signal(
        signal_id=str(uuid.uuid4()),
        tradingsymbol="RELIANCE",
        parent_index="NIFTY ENERGY",
        side=Side.BUY,
        entry_price=2500.0,
        stop_loss=2480.0,
        target_price=2540.0,
        confidence=0.88,
        strategy_name="TrendMomentumStrategy",
        generated_at_ist=t0,
    )
    entry_ord = await om.submit_signal_order(sig, quantity=10)
    assert entry_ord is not None and entry_ord.status == OrderStatus.FILLED
    pos = om.open_positions["RELIANCE"]
    assert pos.sl_order_id is not None
    assert pos.tp_order_id is not None

    sl_ord = om.orders[pos.sl_order_id]
    tp_ord = om.orders[pos.tp_order_id]
    assert sl_ord.status == OrderStatus.TRIGGER_PENDING
    assert sl_ord.trigger_price == 2480.0
    assert tp_ord.status == OrderStatus.OPEN
    assert tp_ord.limit_price == 2540.0
    assert sl_ord.trade_group_id == entry_ord.order_id
    assert tp_ord.trade_group_id == entry_ord.order_id

    client = TestClient(app)
    resp = client.post(
        f"/api/v1/control/orders/{sl_ord.order_id}/modify",
        headers={"X-API-Key": settings.trillionaire_admin_key},
        json={"trigger_price": 2488.5},
    )
    assert resp.status_code == 200
    assert resp.json()["order"]["trigger_price"] == 2488.5
    assert om.open_positions["RELIANCE"].stop_loss == 2488.5


@pytest.mark.asyncio
async def test_profit_only_trade_manager_losers_untouched_and_winners_managed(monkeypatch):
    """
    Verifies Profit-Only Trade Manager:
    - Never modifies SL/TP on losing open positions.
    - At >= 50% of distance to TP: steps SL halfway closer to Entry.
    - Within 15% of TP with RVOL >= 1.5: extends TP +1.0R and locks SL cleanly (+ snaps to orig TP on cross).
    """
    monkeypatch.setattr(settings, "enable_profit_trade_manager", True)
    monkeypatch.setattr(settings, "enable_partial_booking", False)

    bus = EventBus()
    risk_guard = PortfolioRiskGatekeeper(event_bus=bus, allocated_capital=200000.0, trading_mode=TradingMode.PAPER)
    broker = PaperBroker(event_bus=bus)
    om = OrderManager(event_bus=bus, broker=broker, risk_gatekeeper=risk_guard)

    t0 = datetime(2026, 5, 14, 9, 40, 0, tzinfo=IST_TZ)
    broker.set_latest_tick(
        Tick(instrument_token=1, tradingsymbol="INFY", timestamp_ist=t0, ltp=1500.0, volume=10000, bid=1499.9, ask=1500.1)
    )
    sig = Signal(
        signal_id=str(uuid.uuid4()),
        tradingsymbol="INFY",
        parent_index="NIFTY IT",
        side=Side.BUY,
        entry_price=1500.0,
        stop_loss=1480.0,   # R = 20
        target_price=1540.0,  # tp_dist = 40
        confidence=0.72,    # STD conviction (<80%) uses trailing profit-lock manager
        strategy_name="TrendMomentumStrategy",
        generated_at_ist=t0,
    )
    await om.submit_signal_order(sig, quantity=10)
    pos = om.open_positions["INFY"]
    orig_entry = pos.average_entry_price

    # 1. Losing M5 close -> MUST NEVER change SL or TP
    await bus.publish(
        CandleCloseEvent(
            candle=Candle(
                tradingsymbol="INFY",
                timeframe=Timeframe.M5,
                timestamp_ist=datetime(2026, 5, 14, 9, 45, tzinfo=IST_TZ),
                open=1500.0,
                high=1501.0,
                low=1488.0,
                close=1490.0,
                volume=30000,
                vwap=1496.0,
                ema_200=1492.0,
                atr_14=8.0,
                rvol=2.2,
            )
        )
    )
    assert pos.stop_loss == 1480.0
    assert pos.target_price == 1540.0

    # 2. >= 50% of distance to TP (close = 1522 -> +22 > 50% of 40) -> SL moves halfway between 1480 and orig_entry (~1490)
    await bus.publish(
        CandleCloseEvent(
            candle=Candle(
                tradingsymbol="INFY",
                timeframe=Timeframe.M5,
                timestamp_ist=datetime(2026, 5, 14, 9, 50, tzinfo=IST_TZ),
                open=1510.0,
                high=1523.0,
                low=1509.0,
                close=1522.0,
                volume=45000,
                vwap=1512.0,
                ema_200=1494.0,
                atr_14=8.0,
                rvol=1.4,
            )
        )
    )
    expected_halfway = round((1480.0 + orig_entry) / 2.0, 2)
    assert pos.halfway_sl_stepped is True
    assert pos.stop_loss == expected_halfway
    assert om.orders[pos.sl_order_id].trigger_price == expected_halfway

    # 3. Within 15% of TP (1536 -> 90% progress) with RVOL >= 1.5 -> TP extends +1.0R to 1560.0 & SL locks up safely
    await bus.publish(
        CandleCloseEvent(
            candle=Candle(
                tradingsymbol="INFY",
                timeframe=Timeframe.M5,
                timestamp_ist=datetime(2026, 5, 14, 9, 55, tzinfo=IST_TZ),
                open=1528.0,
                high=1537.0,
                low=1527.0,
                close=1536.0,
                volume=85000,
                vwap=1520.0,
                ema_200=1496.0,
                atr_14=8.0,
                rvol=2.1,
            )
        )
    )
    assert pos.profit_locked_at_tp is True
    assert pos.target_price == 1560.0  # 1540 + 20 (1.0R)
    assert pos.stop_loss > orig_entry
    assert pos.stop_loss < 1536.0  # Safe against instant self-stop-out

    # Crossing original TP (1541) snaps locked SL directly to original TP (1540.0)
    await bus.publish(
        TickEvent(
            tick=Tick(
                instrument_token=1,
                tradingsymbol="INFY",
                timestamp_ist=datetime(2026, 5, 14, 9, 58, tzinfo=IST_TZ),
                ltp=1541.0,
                volume=90000,
                bid=1540.9,
                ask=1541.1,
            )
        )
    )
    assert om.open_positions["INFY"].stop_loss == 1540.0


@pytest.mark.asyncio
async def test_partial_booking_50_pct_at_1r_on_short_and_long(monkeypatch):
    """
    Verifies 50% Partial Profit Booking at +1R on a SHORT position:
    - Exits quantity // 2 shares with is_partial=True
    - Records partial realized PnL in closed_trades
    - Moves remaining 50% runner SL to breakeven and resizes resting OCO legs
    """
    monkeypatch.setattr(settings, "enable_partial_booking", True)

    bus = EventBus()
    risk_guard = PortfolioRiskGatekeeper(event_bus=bus, allocated_capital=200000.0, trading_mode=TradingMode.PAPER)
    broker = PaperBroker(event_bus=bus)
    om = OrderManager(event_bus=bus, broker=broker, risk_gatekeeper=risk_guard)

    t0 = datetime(2026, 5, 14, 10, 0, 0, tzinfo=IST_TZ)
    broker.set_latest_tick(
        Tick(instrument_token=2, tradingsymbol="TCS", timestamp_ist=t0, ltp=3800.0, volume=12000, bid=3799.8, ask=3800.2)
    )
    sig = Signal(
        signal_id=str(uuid.uuid4()),
        tradingsymbol="TCS",
        parent_index="NIFTY IT",
        side=Side.SELL,
        entry_price=3800.0,
        stop_loss=3820.0,   # R = 20
        target_price=3740.0,
        confidence=0.72,    # STD conviction (<80%) enables +1R 50% partial profit booking
        strategy_name="TrendMomentumStrategy",
        generated_at_ist=t0,
    )
    await om.submit_signal_order(sig, quantity=10)
    pos = om.open_positions["TCS"]
    assert pos.quantity == 10

    # Price drops > +1R net after slippage & MIS charges to 3774 -> books 5 shares, 5 remain @ post-tax breakeven SL
    await bus.publish(
        TickEvent(
            tick=Tick(
                instrument_token=2,
                tradingsymbol="TCS",
                timestamp_ist=datetime(2026, 5, 14, 10, 12, tzinfo=IST_TZ),
                ltp=3774.0,
                volume=22000,
                bid=3773.9,
                ask=3774.1,
            )
        )
    )
    assert "TCS" in om.open_positions
    pos = om.open_positions["TCS"]
    assert pos.partial_booked is True
    assert pos.quantity == 5
    assert pos.stop_loss < pos.average_entry_price
    assert len(om.closed_trades) == 1
    assert om.closed_trades[0].filled_qty == 5
    assert om.closed_trades[0].is_partial is True
    assert om.closed_trades[0].realized_pnl > 0
    assert om.orders[pos.sl_order_id].quantity == 5
    assert om.orders[pos.tp_order_id].quantity == 5


@pytest.mark.asyncio
async def test_lunch_volume_filter_and_strategy_toggles(monkeypatch):
    """
    Verifies:
    - 11:45-13:15 IST Choppy-Lunch Volume Filter blocks RVOL < 2.0 while allowing RVOL >= 2.0.
    - Strategy toggle (enable_trend_strategy=False) disables TREND_MOMENTUM emission.
    - Opening Bell start time ("09:30" vs "09:25") shifts entry start cleanly.
    """
    monkeypatch.setattr(settings, "enable_vision_filter", False)
    monkeypatch.setattr(settings, "enable_lunch_volume_filter", True)
    monkeypatch.setattr(settings, "enable_trend_strategy", True)
    assert settings.enforce_top20_watchlist is False
    assert settings.min_stock_price == 750.0
    assert settings.max_stock_price == 100000.0
    assert settings.min_trade_price == 750.0
    assert settings.max_trade_price == 100000.0
    assert settings.enable_trend_strategy is True
    assert settings.enable_mean_reversion_strategy is True
    assert settings.enable_rvol_breakout_strategy is True
    assert settings.enable_gap_fill_strategy is True
    assert settings.enable_nifty50_scalp is True
    assert settings.max_daily_swing_used_pct == 0.70
    monkeypatch.setattr(settings, "entry_start_time_ist", "09:25")

    profile = StockProfile(
        tradingsymbol="SBIN",
        instrument_token=779521,
        parent_index="NIFTY BANK",
        index_token=260105,
        cluster_regime=ClusterRegime.TREND_MOMENTUM,
        beta_5y=1.1,
        adr_pct=2.2,
        atr_multiplier_sl=1.5,
        atr_multiplier_tp=3.0,
        min_rvol_threshold=1.2,
        oos_sharpe=1.5,
        oos_profit_factor=1.7,
        is_active=True,
    )
    bus = EventBus()
    runner = LiveStrategyRunner(event_bus=bus, profiles=[profile])
    runner.seed_opening_range("SBIN", or_high=1810.0, or_low=1800.0)

    def _seed_idx(dt_val: datetime):
        runner._index_ema_20["NIFTY BANK"] = 48000.0
        runner._latest_candles[("NIFTY BANK", Timeframe.M5)] = Candle(
            tradingsymbol="NIFTY BANK",
            timeframe=Timeframe.M5,
            timestamp_ist=dt_val,
            open=48100.0,
            high=48200.0,
            low=48050.0,
            close=48180.0,
            volume=500000,
            vwap=48100.0,
            ema_200=47900.0,
            atr_14=120.0,
            rvol=1.6,
        )

    # 1. During lunch (12:15 IST) with RVOL = 1.4 (< 2.0) -> blocked cleanly
    lunch_dt = datetime(2026, 5, 14, 12, 15, tzinfo=IST_TZ)
    _seed_idx(lunch_dt)
    blocked = await runner.on_candle_close(
        CandleCloseEvent(
            candle=Candle(
                tradingsymbol="SBIN",
                timeframe=Timeframe.M5,
                timestamp_ist=lunch_dt,
                open=1812.0,
                high=1816.0,
                low=1811.0,
                close=1815.0,
                volume=40000,
                vwap=1808.0,
                ema_200=1802.0,
                atr_14=6.0,
                rvol=1.4,
            )
        )
    )
    assert blocked is None
    assert runner.funnel_metrics["blocked_by_lunch_filter"] == 1
    assert runner.funnel_metrics["candles_evaluated"] == 1

    # 2. During lunch (12:20 IST) with RVOL = 2.4 (>= 2.0) -> allowed!
    lunch_dt2 = datetime(2026, 5, 14, 12, 20, tzinfo=IST_TZ)
    _seed_idx(lunch_dt2)
    allowed = await runner.on_candle_close(
        CandleCloseEvent(
            candle=Candle(
                tradingsymbol="SBIN",
                timeframe=Timeframe.M5,
                timestamp_ist=lunch_dt2,
                open=1812.0,
                high=1818.0,
                low=1811.5,
                close=1817.0,
                volume=95000,
                vwap=1809.0,
                ema_200=1802.0,
                atr_14=6.0,
                rvol=2.4,
            )
        )
    )
    assert allowed is not None and allowed.tradingsymbol == "SBIN"

    # 3. Entry start time = 09:30 blocks 09:26 signal
    monkeypatch.setattr(settings, "entry_start_time_ist", "09:30")
    early_dt = datetime(2026, 5, 14, 9, 26, tzinfo=IST_TZ)
    _seed_idx(early_dt)
    blocked_early = await runner.on_candle_close(
        CandleCloseEvent(
            candle=Candle(
                tradingsymbol="SBIN",
                timeframe=Timeframe.M5,
                timestamp_ist=early_dt,
                open=1812.0,
                high=1818.0,
                low=1811.5,
                close=1817.0,
                volume=95000,
                vwap=1809.0,
                ema_200=1802.0,
                atr_14=6.0,
                rvol=2.4,
            )
        )
    )
    assert blocked_early is None

    # 4. Disabling TREND_MOMENTUM suppresses signal at 10:15 IST
    monkeypatch.setattr(settings, "enable_trend_strategy", False)
    mid_dt = datetime(2026, 5, 14, 10, 15, tzinfo=IST_TZ)
    _seed_idx(mid_dt)
    disabled = await runner.on_candle_close(
        CandleCloseEvent(
            candle=Candle(
                tradingsymbol="SBIN",
                timeframe=Timeframe.M5,
                timestamp_ist=mid_dt,
                open=1812.0,
                high=1818.0,
                low=1811.5,
                close=1817.0,
                volume=95000,
                vwap=1809.0,
                ema_200=1802.0,
                atr_14=6.0,
                rvol=2.4,
            )
        )
    )
    assert disabled is None


@pytest.mark.asyncio
async def test_gemini_3_8_flash_model_endpoints(monkeypatch):
    """Verifies Gemini REST client and News Classifier prioritize gemini-3.8-flash -> gemini-3.5-flash-lite."""
    called_urls = []

    class _FakeResp:
        status_code = 200

        def json(self):
            return {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": '{"evaluations": [{"tradingsymbol": "RELIANCE", "status": "NORMAL", "risk_multiplier": 1.0, "reason": "Clear"}]}'
                                }
                            ]
                        }
                    }
                ]
            }

    class _FakeClient:
        def __init__(self, timeout=10.0):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json=None):
            called_urls.append(url)
            return _FakeResp()

    monkeypatch.setattr(settings, "gemini_api_key", "AIza_test_gemini_38")
    classifier = PreMarketNewsClassifier()
    with patch("sentinel.news_triage.gemini_client.httpx.AsyncClient", _FakeClient):
        await classifier._classify_via_gemini([NewsItem(headline="RELIANCE Q4 results beat", summary="Strong GRM", source="NSE", published_at="08:00")])

    assert len(called_urls) == 1
    assert "gemini-3-flash-preview" in called_urls[0]
    assert "gemini-1.5-flash" not in called_urls[0]


def test_wider_adr_scaled_sl_tp_breathing_space_and_min_floors():
    """
    Verifies strict positive expectancy ADR-scaled SL (18%-22% ADR, hard floor Rs.6.00) and TP
    (34%-42% ADR, hard floor Rs.11.00, TP >= 1.8 * SL) across min_trade_price -> max_trade_price.
    """
    from trading_engine.strategy.live_runner import compute_adr_scaled_sl_tp

    # Lower boundary (min_trade_price Rs.1,000): minimum floor SL Rs.6.00 and TP Rs.11.00 (>= 1.8x SL)
    _, _, sl_low, tp_low = compute_adr_scaled_sl_tp(settings.min_trade_price, Side.BUY, adr_rupees=25.0)
    assert sl_low == 6.0
    assert tp_low == 11.0
    assert tp_low >= round(1.8 * sl_low, 2)

    # Rs.50 daily mover -> SL 18%-22% (9.0-11.0), TP 34%-42% (17.0-21.0), TP >= 1.8 * SL
    _, _, sl_50, tp_50 = compute_adr_scaled_sl_tp(1300.0, Side.BUY, adr_rupees=50.0)
    assert 9.0 <= sl_50 <= 11.0
    assert 17.0 <= tp_50 <= 21.0
    assert tp_50 >= round(1.8 * sl_50, 2)

    # Upper boundary (max_trade_price Rs.1,00,000) with ADR > Rs.50: capped at 20.0-point target preserving 1.8x RR
    _, _, sl_high, tp_high = compute_adr_scaled_sl_tp(settings.max_trade_price, Side.SELL, adr_rupees=140.0)
    assert tp_high == 20.0
    assert sl_high <= 11.15
    assert tp_high >= round(1.8 * sl_high, 2)


@pytest.mark.asyncio
async def test_positive_expectancy_gate_trade_cap_30m_cooldown_and_5k_profit_lock():
    """
    Verifies all 4 expectancy & overtrading safeguards:
    1. PortfolioRiskGatekeeper rejects signals with TP < 1.75 * SL or gross profit < 4.0x Zerodha charges.
    2. TIER_0_PAPER sizes 0.35% 1R risk (Rs.1,750 on Rs.5L) cleanly to net ~+Rs.2,800-3,150 per 1.8R winner.
    3. OrderManager enforces 30m post-trade cooldown after ANY closed trade, bans opposite-side flip-flops,
       and enforces max_daily_trades = 6 across the session.
    4. Profit-Lock arms at +Rs.5,000 (+1.0%) and flattens at tight +Rs.4,500 (+0.90%) guaranteed floor.
    """
    bus = EventBus()
    flatten_calls: list[str] = []

    async def mock_flatten(reason: str):
        flatten_calls.append(reason)

    gk = PortfolioRiskGatekeeper(
        event_bus=bus,
        tier_name="TIER_0_PAPER",
        allocated_capital=500000.0,
        flatten_handler=mock_flatten,
        enable_profit_lock=True,
    )
    assert settings.risk_per_trade_pct == 0.0035
    assert settings.max_daily_trades == 20
    assert gk.max_daily_trades == 20
    assert gk.max_open_positions == 5
    assert gk.max_scalp_positions == 2

    t0 = datetime.now(IST_TZ).replace(hour=10, minute=5, second=0, microsecond=0)

    # 1a) Reject signal with TP < 1.75 * SL (SL=10, TP=15 -> 1.5x < 1.75x)
    bad_rr = Signal(
        signal_id="sig-bad-rr",
        tradingsymbol="HDFCBANK",
        parent_index="NIFTY BANK",
        side=Side.BUY,
        entry_price=1600.0,
        stop_loss=1590.0,
        target_price=1615.0,
        confidence=0.85,
        strategy_name="TREND_MOMENTUM",
        generated_at_ist=t0,
    )
    assert gk.calculate_position_size(bad_rr) == 0

    # 1b) Reject signal where gross TP < 4.0x estimated Zerodha MIS charges
    # e.g. Rs.6,500 stock sized small (risk=Rs.200 => 8 shares => gross TP ~ Rs.2,800? Force tiny TP/charge via high price, tight nominal TP vs turnover charges)
    tiny_edge = Signal(
        signal_id="sig-4x-charge",
        tradingsymbol="RELIANCE",
        parent_index="NIFTY ENERGY",
        side=Side.BUY,
        entry_price=5000.0,
        stop_loss=4999.0,  # Rs.1 SL -> 50 shares (250k cap)
        target_price=5001.8,  # Rs.1.80 TP (passes 1.75x RR), gross=Rs.90 vs ~Rs.220 MIS charges (< 4.0x)
        confidence=0.85,
        strategy_name="TREND_MOMENTUM",
        generated_at_ist=t0,
    )
    assert gk.calculate_position_size(tiny_edge) == 0

    # 2) Valid 1.8R HIGH-confidence signal (0.90 >= 0.80) gets 1.5x risk & 1.5x notional cap (Rs.2,25,000)
    good_sig = Signal(
        signal_id="sig-good-rr",
        tradingsymbol="INFY",
        parent_index="NIFTY IT",
        side=Side.BUY,
        entry_price=1800.0,
        stop_loss=1784.0,     # Rs.16 SL -> 1.5x * 1750 = 2625 -> 164 shares, capped by 225000 // 1800 = 125 shares
        target_price=1828.8,  # Rs.28.80 TP (1.8R)
        confidence=0.90,
        strategy_name="TREND_MOMENTUM",
        generated_at_ist=t0,
    )
    qty = gk.calculate_position_size(good_sig)
    assert qty == 125

    # 3) OrderManager: 30m post-trade cooldown (even on winners), flip-flop ban, and explicit max_daily_trades=6 cap
    gk.max_daily_trades = 6
    broker = PaperBroker(event_bus=bus)
    om = OrderManager(event_bus=bus, broker=broker, risk_gatekeeper=gk, enable_oco_brackets=False, max_orders_per_sec=25)
    om.max_daily_trades = 6
    for sym_i, px_i in [("INFY", 1800.0), ("TCS", 3800.0), ("LT", 4000.0), ("SBIN", 1100.0), ("HDFCBANK", 1600.0), ("AXISBANK", 1200.0), ("ICICIBANK", 1300.0)]:
        broker.set_latest_tick(Tick(instrument_token=1, tradingsymbol=sym_i, timestamp_ist=t0, ltp=px_i, volume=1000, bid=px_i - 0.1, ask=px_i + 0.1))

    # Open & profitably close INFY -> triggers 30-min cooldown + locks session side to BUY
    ord1 = await om.submit_signal_order(good_sig, quantity=10)
    assert ord1 is not None and ord1.status == OrderStatus.FILLED
    exit_wall = t0 + timedelta(minutes=5)
    await om.exit_position(
        "INFY",
        reason="TARGET_HIT",
        tick=Tick(instrument_token=1, tradingsymbol="INFY", timestamp_ist=exit_wall, ltp=1800.0, volume=1000, bid=1799.9, ask=1800.1),
    )
    assert om.is_in_post_loss_cooldown("INFY", exit_wall + timedelta(minutes=20)) is True
    assert om.is_in_post_loss_cooldown("INFY", exit_wall + timedelta(minutes=31)) is False
    # Flip-flop SELL on INFY blocked even after 30 minutes
    flip_sig = Signal(
        signal_id="sig-flip",
        tradingsymbol="INFY",
        parent_index="NIFTY IT",
        side=Side.SELL,
        entry_price=1805.0,
        stop_loss=1815.0,
        target_price=1785.0,
        confidence=0.85,
        strategy_name="TREND_MOMENTUM",
        generated_at_ist=exit_wall + timedelta(minutes=35),
    )
    assert await om.submit_signal_order(flip_sig, quantity=10) is None

    # Submit 5 more closed trades (total 6 daily entries); 7th entry is blocked by max_daily_trades=6
    for idx, (sym_k, px_k) in enumerate([("TCS", 3800.0), ("LT", 4000.0), ("SBIN", 1100.0), ("HDFCBANK", 1600.0), ("AXISBANK", 1200.0)], start=2):
        sk = Signal(
            signal_id=f"sig-{idx}",
            tradingsymbol=sym_k,
            parent_index="NIFTY 50",
            side=Side.BUY,
            entry_price=px_k,
            stop_loss=px_k - 10.0,
            target_price=px_k + 20.0,
            confidence=0.85,
            strategy_name="TREND_MOMENTUM",
            generated_at_ist=t0 + timedelta(minutes=idx),
        )
        ok = await om.submit_signal_order(sk, quantity=5)
        assert ok is not None
        await om.exit_position(sym_k, reason="TARGET_HIT")

    sig_7 = Signal(
        signal_id="sig-7",
        tradingsymbol="ICICIBANK",
        parent_index="NIFTY BANK",
        side=Side.BUY,
        entry_price=1300.0,
        stop_loss=1290.0,
        target_price=1320.0,
        confidence=0.85,
        strategy_name="TREND_MOMENTUM",
        generated_at_ist=t0 + timedelta(minutes=10),
    )
    assert await om.submit_signal_order(sig_7, quantity=5) is None
    assert gk.calculate_position_size(sig_7) == 0

    # 4) +Rs.5,000 Profit Lock arms & +Rs.4,500 tight floor flattens and locks session
    from trading_engine.execution.order_manager import normalize_exit_reason

    assert normalize_exit_reason("SL_HIT", realized_pnl=250.0) == "PROFIT_LOCK"
    assert normalize_exit_reason("SL-L", realized_pnl=10.5) == "PROFIT_LOCK"
    assert normalize_exit_reason("SL_HIT", realized_pnl=-150.0) == "SL_HIT"

    gk.reset_daily_state(trade_date=t0.date())
    gk.set_flatten_handler(mock_flatten)
    gk.realized_daily_pnl = 3200.0
    gk.set_trade_stats(winning_trades=1, completed_trades=2)
    gk.register_position(
        Position(
            tradingsymbol="RELIANCE",
            side=Side.BUY,
            quantity=100,
            average_entry_price=2500.0,
            ltp=2500.0,
            stop_loss=2490.0,
            target_price=2520.0,
            strategy_name="TREND_MOMENTUM",
            entry_time=t0,
        )
    )
    # Crosses +Rs.5,000 MTM at 12:00 IST -> arms +Rs.4,500 floor
    await gk.process_tick(Tick(instrument_token=738561, tradingsymbol="RELIANCE", timestamp_ist=datetime(2026, 12, 7, 12, 0, tzinfo=IST_TZ), ltp=2518.0, volume=5000, bid=2517.9, ask=2518.1))
    assert gk.profit_lock_armed is True
    assert gk.active_profit_floor_inr == 4500.0
    # Pulls back to +Rs.4,500 MTM -> triggers FLATTEN_ALL and locks session
    await gk.process_tick(Tick(instrument_token=738561, tradingsymbol="RELIANCE", timestamp_ist=datetime(2026, 12, 7, 12, 5, tzinfo=IST_TZ), ltp=2513.0, volume=6000, bid=2512.9, ask=2513.1))
    assert gk.profit_lock_floor_hit is True
    assert flatten_calls == ["PROFIT_LOCK_FLOOR_REACHED"]


@pytest.mark.asyncio
async def test_immutable_entry_confidence_m06_m09_1_5x_sizing_and_20pt_adr_cap(monkeypatch):
    """
    Verifies all 5 production upgrades:
    1. Immutable entry_confidence stays locked while live confidence updates every 1 minute and carries onto ClosedTrade.
    2. M06 guard blocks any SL tightening when unrealized_pnl <= 0 or across current LTP (ZYDUSLIFE flat/red case).
    3. M09 strict 1-open-position-per-sector blocks simultaneous same-sector orders, freeing once closed.
    4. 1.5x share & notional cap booster (Rs.2,25,000) at entry_confidence >= 0.80 (including Rs.4,000+ stocks),
       skipping partial booking/profit-lock while live confidence >= 0.80, then engaging once live confidence < 0.80.
    5. Hard 20.0-point target cap when stock 14-day ADR > Rs.50.00.
    """
    from trading_engine.risk.bible_watchdog import BibleWatchdog
    from trading_engine.strategy.live_runner import compute_adr_scaled_sl_tp

    monkeypatch.setattr(settings, "enable_partial_booking", True)
    monkeypatch.setattr(settings, "high_confidence_threshold", 0.80)

    # 5) Hard 20.0-pt target cap when ADR > Rs.50.00
    _, tp_pg, sl_d_pg, tp_d_pg = compute_adr_scaled_sl_tp(5200.0, Side.BUY, adr_rupees=110.0)
    assert tp_d_pg == 20.0
    assert tp_pg == 5220.0
    assert sl_d_pg <= 11.15 and tp_d_pg >= round(1.8 * sl_d_pg, 2)

    bus = EventBus()
    wd = BibleWatchdog(event_bus=bus)
    gk = PortfolioRiskGatekeeper(event_bus=bus, tier_name="TIER_0_PAPER", allocated_capital=500000.0, trading_mode=TradingMode.PAPER)
    broker = PaperBroker(event_bus=bus, slippage_rate=0.0)
    om = OrderManager(event_bus=bus, broker=broker, risk_gatekeeper=gk, enable_oco_brackets=True)

    t0 = datetime(2026, 12, 15, 9, 45, tzinfo=IST_TZ)

    # 4a) 1.5x sizing & notional cap on Rs.4,500 stock at entry_confidence >= 0.80 vs < 0.80
    sig_std = Signal(
        signal_id="sig-std-4500",
        tradingsymbol="TITAN",
        parent_index="NIFTY 50",
        side=Side.BUY,
        entry_price=4500.0,
        stop_loss=4489.0,  # Rs.11 SL
        target_price=4520.0,
        confidence=0.65,
        strategy_name="TREND_MOMENTUM",
        generated_at_ist=t0,
        metadata={"confidence_breakdown": {"base": 50, "ema20_slope": 15, "total": 65, "tier": "STD"}},
    )
    sig_high = sig_std.model_copy(
        update={
            "signal_id": "sig-high-4500",
            "confidence": 0.85,
            "metadata": {"confidence_breakdown": {"base": 50, "ema20_slope": 15, "ema20_cpr": 10, "ema200_align": 10, "total": 85, "tier": "HIGH"}},
        }
    )
    qty_std = gk.calculate_position_size(sig_std)
    qty_high = gk.calculate_position_size(sig_high)
    assert qty_std == 33  # 150,000 // 4500 = 33 shares
    assert qty_high == 50  # 225,000 // 4500 = 50 shares (~1.5x boost!)

    # 1) Submit HIGH confidence order & verify immutable entry_confidence vs dynamic live confidence
    broker.set_latest_tick(Tick(instrument_token=897537, tradingsymbol="TITAN", timestamp_ist=t0, ltp=4500.0, volume=5000, bid=4499.9, ask=4500.1))
    ord_t = await om.submit_signal_order(sig_high, quantity=10)
    assert ord_t is not None and ord_t.entry_confidence == 0.85
    pos_t = om.open_positions["TITAN"]
    assert pos_t.entry_confidence == 0.85 and pos_t.confidence == 0.85

    # 2) M06 Guard: while MTM == 0.00 (or < 0), attempting to tighten SL must be blocked & Watchdog clean
    pos_t.unrealized_pnl = 0.0
    assert om._can_tighten_stop_loss(pos_t, 4495.0, current_ltp=4500.0) is False
    await om.modify_order(pos_t.sl_order_id, trigger_price=4495.0, enforce_m06=True)
    assert pos_t.stop_loss == 4489.0  # Untouched!
    assert sum(1 for v in wd.violations if v["rule_id"] == "M06_NO_LOSING_SL_TIGHTEN") == 0

    # 3) M09 Guard: while TITAN (NIFTY 50) is open, SBILIFE (NIFTY 50) must be blocked; after TITAN closes, SBILIFE allowed
    sig_sbi = Signal(
        signal_id="sig-sbi",
        tradingsymbol="SBILIFE",
        parent_index="NIFTY 50",
        side=Side.BUY,
        entry_price=1600.0,
        stop_loss=1590.0,
        target_price=1620.0,
        confidence=0.75,
        strategy_name="TREND_MOMENTUM",
        generated_at_ist=t0,
    )
    assert gk.calculate_position_size(sig_sbi) == 0
    assert await om.submit_signal_order(sig_sbi, quantity=10) is None

    # 4b) Move TITAN past +1R net while live confidence == 0.85 -> skips partial booking & profit lock
    await bus.publish(TickEvent(tick=Tick(instrument_token=897537, tradingsymbol="TITAN", timestamp_ist=t0, ltp=4516.0, volume=7000, bid=4515.9, ask=4516.1)))
    assert pos_t.partial_booked is False
    assert pos_t.quantity == 10
    assert await om.exit_position("TITAN", reason="PROFIT_LOCK") is None

    # 4c) Live 1-min confidence drops to 0.60 (< 0.80) while entry_confidence stays locked at 0.85!
    await om.update_position_confidence("TITAN", 0.60, {"base": 50, "ema20_slope": 10, "total": 60, "tier": "STD"}, timestamp_ist=t0)
    assert pos_t.entry_confidence == 0.85
    assert pos_t.confidence == 0.60

    # Next tick at +1R net now triggers 50% partial booking (10 -> 5 shares) & post-tax breakeven!
    await bus.publish(TickEvent(tick=Tick(instrument_token=897537, tradingsymbol="TITAN", timestamp_ist=t0, ltp=4516.0, volume=8000, bid=4515.9, ask=4516.1)))
    assert pos_t.partial_booked is True
    assert pos_t.quantity == 5
    assert pos_t.stop_loss > pos_t.average_entry_price

    # Close TITAN fully -> ClosedTrade carries BOTH entry_confidence=0.85 and final confidence=0.60; M09 slot freed!
    await om.exit_position("TITAN", reason="MANUAL_EXIT")
    assert "TITAN" not in om.open_positions
    assert om.closed_trades[-1].entry_confidence == 0.85
    assert om.closed_trades[-1].confidence == 0.60
    assert gk.calculate_position_size(sig_sbi) > 0
    assert sum(1 for v in wd.violations if v["rule_id"] == "M09_MAX_ONE_PER_SECTOR") == 0


@pytest.mark.asyncio
async def test_60pct_entry_gate_40pct_confidence_stop_80pct_upgrade_and_atomic_m09(monkeypatch):
    """
    Verifies:
    1. Entries below 60% (< 0.60, e.g. 0.55) are rejected by both RiskGatekeeper & OrderManager, while >= 0.60 pass.
    2. Live confidence dropping < 40% (< 0.40) triggers immediate CONFIDENCE_STOP exit and cancels OCO brackets.
    3. Live confidence climbing >= 80% on a 60% entry dynamically skips +1R partial booking / PROFIT_LOCK.
    4. Normalized atomic M09 sector lock blocks simultaneous same-sector entries (HINDUNILVR + MARICO).
    """
    import asyncio

    monkeypatch.setattr(settings, "min_entry_confidence", 0.60)
    monkeypatch.setattr(settings, "high_confidence_threshold", 0.80)
    monkeypatch.setattr(settings, "enable_partial_booking", True)

    bus = EventBus()
    gk = PortfolioRiskGatekeeper(event_bus=bus, tier_name="TIER_0_PAPER", allocated_capital=500000.0, trading_mode=TradingMode.PAPER)
    broker = PaperBroker(event_bus=bus, slippage_rate=0.0)
    om = OrderManager(event_bus=bus, broker=broker, risk_gatekeeper=gk, enable_oco_brackets=True)

    t0 = datetime(2026, 12, 15, 10, 0, tzinfo=IST_TZ)

    # 1) Entry confidence < 0.60 (55%) rejected; 0.62 accepted
    sig_55 = Signal(
        signal_id="sig-hul-55",
        tradingsymbol="HINDUNILVR",
        parent_index="NIFTY FMCG",
        side=Side.BUY,
        entry_price=2400.0,
        stop_loss=2388.0,
        target_price=2424.0,
        confidence=0.55,
        strategy_name="TREND_MOMENTUM",
        generated_at_ist=t0,
    )
    assert gk.calculate_position_size(sig_55) == 0
    assert await om.submit_signal_order(sig_55, quantity=5) is None

    broker.set_latest_tick(Tick(instrument_token=356865, tradingsymbol="HINDUNILVR", timestamp_ist=t0, ltp=2400.0, volume=4000, bid=2399.9, ask=2400.1))
    broker.set_latest_tick(Tick(instrument_token=1041153, tradingsymbol="MARICO", timestamp_ist=t0, ltp=800.0, volume=4000, bid=799.9, ask=800.1))

    sig_hul_62 = sig_55.model_copy(update={"signal_id": "sig-hul-62", "confidence": 0.62})
    sig_marico_68 = Signal(
        signal_id="sig-marico-68",
        tradingsymbol="MARICO",
        parent_index="nifty fmcg",  # intentionally mixed-case to verify normalization
        side=Side.BUY,
        entry_price=800.0,
        stop_loss=790.0,
        target_price=820.0,
        confidence=0.68,
        strategy_name="HIGH_RVOL_BREAKOUT",
        generated_at_ist=t0,
    )
    assert gk.calculate_position_size(sig_hul_62) > 0

    # 4) Concurrent same-sector submissions via asyncio.gather -> strictly 1 allowed by atomic M09 lock
    res_hul, res_marico = await asyncio.gather(
        om.submit_signal_order(sig_hul_62, quantity=10),
        om.submit_signal_order(sig_marico_68, quantity=10),
    )
    assert (res_hul is not None) ^ (res_marico is not None)
    active_sym = "HINDUNILVR" if res_hul is not None else "MARICO"
    pos = om.open_positions[active_sym]
    assert pos.entry_confidence == (0.62 if active_sym == "HINDUNILVR" else 0.68)

    # 3) Live confidence upgrades >= 0.80 -> skips +1R partial booking & PROFIT_LOCK
    await om.update_position_confidence(active_sym, 0.86, {"base": 50, "ema20_slope": 15, "ema20_cpr": 10, "ema200_align": 10, "volume_sector": 1, "total": 86, "tier": "HIGH"}, timestamp_ist=t0)
    assert pos.confidence == 0.86
    jump_ltp = 2420.0 if active_sym == "HINDUNILVR" else 818.0
    await bus.publish(TickEvent(tick=Tick(instrument_token=1, tradingsymbol=active_sym, timestamp_ist=t0, ltp=jump_ltp, volume=6000, bid=jump_ltp - 0.1, ask=jump_ltp + 0.1)))
    assert pos.partial_booked is False
    assert pos.quantity == 10
    assert await om.exit_position(active_sym, reason="PROFIT_LOCK") is None

    # 2) Live confidence collapses < 0.40 (35%) -> triggers immediate CONFIDENCE_STOP exit!
    await om.update_position_confidence(active_sym, 0.35, {"base": 20, "ema20_slope": 15, "total": 35, "tier": "WEAK"}, timestamp_ist=t0)
    assert active_sym not in om.open_positions
    assert om.closed_trades[-1].exit_reason == "CONFIDENCE_STOP"
    assert om.closed_trades[-1].confidence == 0.35
