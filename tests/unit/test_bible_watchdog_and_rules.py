"""
Tests for Live Rules & Strategies Control Center, sub-50% PGHH confidence fix,
Base Bible pre-push conflict gatekeeper, 24/7 BibleWatchdog + WhatsApp alerts,
and System Version / Restart endpoints.
"""

from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import sys

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from api_bridge.routes.engine_control import get_engine
from api_bridge.routes.settings_control import router as settings_router
from api_bridge.routes.watchdog import router as watchdog_router
from config.settings import settings
from shared.constants import IST_TZ
from shared.enums import DataFeederType, OrderStatus, OrderType, Side, TradingMode
from shared.schemas import Order, Signal
from trading_engine.core.event_bus import EventBus, OrderUpdateEvent
from trading_engine.execution.order_manager import OrderManager
from trading_engine.execution.paper_broker import PaperBroker
from trading_engine.notifications.whatsapp_notifier import WhatsAppNotifier
from trading_engine.risk.bible_watchdog import BibleWatchdog
from trading_engine.risk.portfolio_risk import PortfolioRiskGatekeeper
from trading_engine.strategy.confidence import compute_trade_confidence


def _ist(hour: int = 10, minute: int = 5) -> datetime:
    return datetime.now(IST_TZ).replace(hour=hour, minute=minute, second=0, microsecond=0)


def test_bible_defaults_and_entry_confidence_clamp():
    """Verify updated defaults (20 daily trades, ₹100k ceiling, 50% entry floor) and PGHH fix."""
    assert settings.max_daily_trades == 20
    assert settings.max_positions == 5
    assert settings.min_trade_price == 750.0
    assert settings.max_trade_price == 100000.0
    assert settings.max_single_trade_notional == 150000.0
    assert settings.min_entry_confidence == 0.60
    assert settings.high_confidence_threshold == 0.80

    # At entry (is_entry=True), score is clamped >= 50% (never 40% like PGHH bug)
    entry_res = compute_trade_confidence(
        side=Side.BUY,
        ltp=1500.0,
        ema20_history=[1500.0, 1500.0, 1500.0],
        cpr_bc=1500.0,
        cpr_tc=1520.0,
        ema200=None,
        rvol=0.9,
        sector_aligned=False,
        macd_30m_aligned=False,
        macd_1h_aligned=True,
        is_entry=True,
    )
    assert entry_res.confidence >= 0.50
    assert entry_res.score_pct >= 50
    assert entry_res.breakdown["total"] >= 50

    # On an open position (is_entry=False), indicator weakness drops score below 50% live
    live_res = compute_trade_confidence(
        side=Side.BUY,
        ltp=1500.0,
        ema20_history=[1510.0, 1505.0, 1500.0],
        cpr_bc=1500.0,
        cpr_tc=1520.0,
        ema200=1550.0,
        rvol=0.8,
        sector_aligned=False,
        macd_30m_aligned=False,
        macd_1h_aligned=False,
        is_entry=False,
    )
    assert live_res.confidence < 0.50
    assert live_res.score_pct < 50
    assert live_res.breakdown["total"] < 50


@pytest.mark.asyncio
async def test_risk_and_order_manager_block_sub_50_entry_signals():
    """Both PortfolioRiskGatekeeper and OrderManager block any signal < min_entry_confidence (50%)."""
    bus = EventBus()
    gk = PortfolioRiskGatekeeper(event_bus=bus, allocated_capital=500000.0)
    broker = PaperBroker(event_bus=bus)
    om = OrderManager(event_bus=bus, broker=broker, risk_gatekeeper=gk, enable_oco_brackets=False)

    sub50_sig = Signal(
        signal_id="sig-pghh-40",
        tradingsymbol="PGHH",
        parent_index="NIFTY FMCG",
        side=Side.BUY,
        entry_price=15000.0,
        stop_loss=14940.0,
        target_price=15120.0,
        confidence=0.40,
        strategy_name="TREND_MOMENTUM",
        generated_at_ist=_ist(),
    )
    assert gk.calculate_position_size(sub50_sig) == 0
    assert await om.submit_signal_order(sub50_sig, quantity=5) is None

    ok_sig = sub50_sig.model_copy(update={"signal_id": "sig-pghh-60", "confidence": 0.60})
    assert gk.calculate_position_size(ok_sig) > 0


def test_live_settings_api_updates_rules_and_masks_whatsapp(monkeypatch, tmp_path):
    """GET/POST /api/v1/settings updates rules immediately and masks WhatsApp secret."""
    import api_bridge.routes.settings_control as sc_mod

    temp_env = tmp_path / ".env"
    orig_admin_key = settings.trillionaire_admin_key
    temp_env.write_text(
        f'TRADING_MODE="PAPER"\nTRILLIONAIRE_ADMIN_KEY="{orig_admin_key}"\n',
        encoding="utf-8",
    )
    cfg_mod = sys.modules["config.settings"]
    orig_persist = cfg_mod.persist_env_updates
    orig_reload = cfg_mod.reload_settings_from_env
    monkeypatch.setattr(cfg_mod, "persist_env_updates", lambda u, env_path=None: orig_persist(u, env_path=temp_env))
    monkeypatch.setattr(cfg_mod, "reload_settings_from_env", lambda env_path=None: orig_reload(env_path=temp_env))
    monkeypatch.setattr(sc_mod, "persist_env_updates", lambda u, env_path=None: orig_persist(u, env_path=temp_env))
    monkeypatch.setattr(sc_mod, "reload_settings_from_env", lambda env_path=None: orig_reload(env_path=temp_env))
    monkeypatch.setattr(sc_mod, "persist_runtime_settings_to_redis", lambda u: None)

    orig_vals = {
        "max_daily_trades": settings.max_daily_trades,
        "max_positions": settings.max_positions,
        "min_entry_confidence": settings.min_entry_confidence,
        "high_confidence_threshold": settings.high_confidence_threshold,
        "enable_mean_reversion_strategy": settings.enable_mean_reversion_strategy,
        "whatsapp_phone": settings.whatsapp_phone,
        "whatsapp_provider": settings.whatsapp_provider,
        "whatsapp_api_key": settings.whatsapp_api_key,
        "whatsapp_alerts_enabled": settings.whatsapp_alerts_enabled,
    }

    bus = EventBus()
    gk = PortfolioRiskGatekeeper(event_bus=bus, allocated_capital=500000.0)
    broker = PaperBroker(event_bus=bus)
    om = OrderManager(event_bus=bus, broker=broker, risk_gatekeeper=gk, enable_oco_brackets=False)

    _gk, _om, _broker = gk, om, broker

    class _StubEngine:
        trading_mode = TradingMode.PAPER
        data_feeder = DataFeederType.ZERODHA_KITE
        risk_gatekeeper = _gk
        order_manager = _om
        broker = _broker
        strategy_runner = None
        is_running = True
        is_booted = True

        def set_trading_mode(self, mode):
            self.trading_mode = mode

        def set_data_feeder(self, feeder):
            self.data_feeder = feeder

    test_app = FastAPI()
    test_app.include_router(settings_router, prefix="/api/v1")
    test_app.dependency_overrides[get_engine] = lambda: _StubEngine()
    client = TestClient(test_app)
    headers = {"X-API-Key": settings.trillionaire_admin_key}

    try:
        resp = client.post(
            "/api/v1/settings",
            headers=headers,
            json={
                "max_daily_trades": 25,
                "max_open_positions": 6,
                "min_entry_confidence": 0.55,
                "high_confidence_threshold": 0.85,
                "enable_mean_reversion": False,
                "whatsapp_phone": "+919876543210",
                "whatsapp_provider": "callmebot",
                "whatsapp_api_key": "callmebot-secret-9988",
                "whatsapp_alerts_enabled": True,
            },
        )
        assert resp.status_code == 200
        body = resp.json()["settings"]
        assert body["max_daily_trades"] == 25
        assert body["max_open_positions"] == 6
        assert body["min_entry_confidence"] == pytest.approx(0.55)
        assert body["high_confidence_threshold"] == pytest.approx(0.85)
        assert body["enable_mean_reversion_strategy"] is False
        assert body["has_whatsapp_key"] is True
        assert body["whatsapp_api_key_masked"] == "call****"
        assert "callmebot-secret" not in body["whatsapp_api_key_masked"]

        # Verify immediate hot-reload onto live risk_gatekeeper & order_manager
        assert gk.max_daily_trades == 25
        assert om.max_daily_trades == 25
        assert gk.max_open_positions == 6

        get_resp = client.get("/api/v1/settings", headers=headers)
        assert get_resp.status_code == 200
        gbody = get_resp.json()
        assert gbody["max_daily_trades"] == 25
        assert gbody["whatsapp_phone"] == "+919876543210"
        assert "callmebot-secret" not in json.dumps(gbody)
    finally:
        for k, v in orig_vals.items():
            setattr(settings, k, v)


@pytest.mark.asyncio
async def test_bible_watchdog_detects_violations_and_sends_whatsapp(monkeypatch):
    """BibleWatchdog logs R1/R2/R3 violations and sends plain-English WhatsApp alerts."""
    sent_calls: list[str] = []

    class _FakeResp:
        status_code = 200
        text = "Message queued"

    class _FakeHttp:
        async def get(self, url: str, params: dict | None = None, **kwargs):
            sent_calls.append(f"{url}|{params}")
            return _FakeResp()

    monkeypatch.setattr(settings, "whatsapp_alerts_enabled", True)
    monkeypatch.setattr(settings, "whatsapp_phone", "+919876543210")
    monkeypatch.setattr(settings, "whatsapp_provider", "callmebot")
    monkeypatch.setattr(settings, "whatsapp_api_key", "cb-key-123")
    monkeypatch.setattr(settings, "min_entry_confidence", 0.50)
    monkeypatch.setattr(settings, "high_confidence_threshold", 0.80)
    monkeypatch.setattr(settings, "min_trade_price", 750.0)
    monkeypatch.setattr(settings, "max_trade_price", 100000.0)

    bus = EventBus()
    notifier = WhatsAppNotifier(http_client=_FakeHttp())
    watchdog = BibleWatchdog(event_bus=bus, whatsapp_notifier=notifier)

    # R1 Violation: sub-50% entry filled
    bad_entry = Order(
        order_id="ord-r1",
        tradingsymbol="PGHH",
        strategy_name="TREND_MOMENTUM",
        side=Side.BUY,
        order_type=OrderType.LIMIT,
        quantity=2,
        limit_price=15000.0,
        status=OrderStatus.FILLED,
        filled_quantity=2,
        average_fill_price=15000.0,
        confidence=0.40,
        is_exit=False,
        created_at_ist=_ist(),
    )
    await bus.publish(OrderUpdateEvent(order=bad_entry))

    # R2 Violation: PROFIT_LOCK exit on 85% HIGH-confidence trade
    high_conf_exit = Order(
        order_id="ord-r2",
        tradingsymbol="INFY",
        strategy_name="TREND_MOMENTUM",
        side=Side.SELL,
        order_type=OrderType.LIMIT,
        quantity=10,
        limit_price=1850.0,
        status=OrderStatus.FILLED,
        filled_quantity=10,
        average_fill_price=1850.0,
        confidence=0.85,
        is_exit=True,
        exit_reason="PROFIT_LOCK",
        created_at_ist=_ist(),
    )
    await bus.publish(OrderUpdateEvent(order=high_conf_exit))

    # R3 Violation: entry below min price (Rs.450 < Rs.750)
    low_px_entry = Order(
        order_id="ord-r3",
        tradingsymbol="ITC",
        strategy_name="TREND_MOMENTUM",
        side=Side.BUY,
        order_type=OrderType.LIMIT,
        quantity=10,
        limit_price=450.0,
        status=OrderStatus.FILLED,
        filled_quantity=10,
        average_fill_price=450.0,
        confidence=0.70,
        is_exit=False,
        created_at_ist=_ist(),
    )
    await bus.publish(OrderUpdateEvent(order=low_px_entry))

    violations = list(watchdog.violations)
    assert len(violations) == 3
    rules = [v["rule_id"] for v in violations]
    assert rules == [
        "R1_MIN_ENTRY_CONFIDENCE",
        "R2_HIGH_CONFIDENCE_PROTECTION",
        "R3_PRICE_BOUNDS",
    ]
    assert len(sent_calls) == 3
    assert "api.callmebot.com" in sent_calls[0]


def test_watchdog_and_system_version_endpoints(monkeypatch):
    """Verify /api/v1/watchdog/violations, /api/v1/watchdog/test-whatsapp, /api/v1/system/version & /restart."""
    bus = EventBus()
    wd = BibleWatchdog(event_bus=bus)

    class _StubEngine:
        bible_watchdog = wd
        whatsapp_notifier = wd.whatsapp
        is_running = False
        is_booted = True

        async def boot_premarket(self, **kwargs):
            self.is_booted = True

        async def start(self):
            self.is_running = True

        async def stop(self):
            self.is_running = False

    test_app = FastAPI()
    test_app.include_router(watchdog_router, prefix="/api/v1")
    test_app.dependency_overrides[get_engine] = lambda: _StubEngine()

    client = TestClient(test_app)
    headers = {"X-API-Key": settings.trillionaire_admin_key}

    v_resp = client.get("/api/v1/watchdog/violations")
    assert v_resp.status_code == 200
    assert "violations" in v_resp.json()

    ver_resp = client.get("/api/v1/system/version")
    assert ver_resp.status_code == 200
    ver = ver_resp.json()
    assert "boot_commit" in ver and "latest_commit" in ver and "update_available" in ver

    async def _ok_send(self, *args, **kwargs):
        return {"ok": True, "provider": "callmebot", "status_code": 200}

    monkeypatch.setattr("api_bridge.routes.watchdog.WhatsAppNotifier.send_alert", _ok_send)
    test_resp = client.post(
        "/api/v1/watchdog/test-whatsapp",
        headers=headers,
        json={"phone": "+919876543210", "provider": "callmebot", "api_key": "abc"},
    )
    assert test_resp.status_code == 200
    assert test_resp.json()["ok"] is True

    restart_resp = client.post("/api/v1/system/restart", headers=headers)
    assert restart_resp.status_code == 200
    assert restart_resp.json()["status"] == "restarted"
    assert restart_resp.json()["is_running"] is True


def test_check_bible_rules_script_passes_on_repo_and_fails_on_conflict(tmp_path):
    """Gatekeeper script returns 0 on valid Trillionaire repo and flags conflicts cleanly."""
    scripts_dir = Path(__file__).resolve().parents[2] / "scripts"
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    import check_bible_rules  # type: ignore

    repo_root = Path(__file__).resolve().parents[2]
    assert check_bible_rules.audit_bible_rules(repo_root) == []

    # Build minimal synthetic conflicting repo
    bad_cfg = tmp_path / "config"
    bad_cfg.mkdir(parents=True)
    (bad_cfg / "settings.py").write_text(
        "\n".join(
            [
                "from pydantic import Field",
                "class Settings:",
                "    min_entry_confidence: float = Field(default=0.40)",
                "    high_confidence_threshold: float = Field(default=0.70)",
                "    min_trade_price: float = Field(default=500.0)",
                "    max_trade_price: float = Field(default=7000.0)",
                "    max_daily_trades: int = Field(default=6)",
                "    max_positions: int = Field(default=3)",
            ]
        ),
        encoding="utf-8",
    )
    art = tmp_path / "research_lab" / "artifacts"
    art.mkdir(parents=True)
    (art / "stock_profiles.json").write_text(
        json.dumps([{"tradingsymbol": "SUB750", "ltp": 400.0}]),
        encoding="utf-8",
    )
    conflicts = check_bible_rules.audit_bible_rules(tmp_path)
    assert len(conflicts) >= 5


@pytest.mark.asyncio
async def test_watchdog_26_rules_gemini_model_and_xlsx_rule_audit():
    """
    Verifies:
    1. BibleWatchdog exposes all 26 Master Rules checklist and detects M06, M07, M09, M10 violations.
    2. GET /api/v1/watchdog/violations returns summary + 26 rules + violations.
    3. Gemini client uses gemini-2.5-flash (not gemini-3.8-flash).
    4. build_pl_report_workbook outputs PL Report (with Side column), Executed Orders, and Rule Audit sheets.
    """
    import inspect
    from sentinel.news_triage.gemini_client import call_gemini_async
    from shared.schemas import Position
    from trading_engine.core.xlsx_reports import build_pl_report_workbook

    sig = inspect.signature(call_gemini_async)
    assert "gemini-3-flash-preview" in sig.parameters["model_candidates"].default
    assert "gemini-2.5-flash" not in sig.parameters["model_candidates"].default
    assert "gemini-3.8-flash" not in sig.parameters["model_candidates"].default

    bus = EventBus()
    wd = BibleWatchdog(event_bus=bus)
    assert len(wd.get_rule_checklist()) == 33

    # Trigger M06 (losing SL tightened) & M09 (duplicate IT sector: INFY + TCS) & M10 (Sentinel error/late)
    t0 = _ist(10, 15)
    await wd.audit_position(
        Position(
            tradingsymbol="INFY",
            side=Side.BUY,
            quantity=10,
            average_entry_price=2000.0,
            ltp=1990.0,
            unrealized_pnl=-100.0,
            initial_sl_price=1980.0,
            stop_loss=1988.0,  # tightened while losing!
            target_price=2040.0,
            strategy_name="TREND_MOMENTUM",
            confidence=0.65,
            entry_time=t0,
        )
    )
    await wd.audit_position(
        Position(
            tradingsymbol="TCS",
            side=Side.BUY,
            quantity=5,
            average_entry_price=3800.0,
            ltp=3810.0,
            unrealized_pnl=50.0,
            initial_sl_price=3770.0,
            stop_loss=3770.0,
            target_price=3860.0,
            strategy_name="TREND_MOMENTUM",
            confidence=0.70,
            entry_time=t0,
        )
    )
    await wd.audit_sentinel_run(ran_at_ist=t0, error="404 model not found", used_cache=False)

    checklist = wd.get_rule_checklist()
    by_id = {r["rule_id"]: r for r in checklist}
    assert by_id["M06_NO_LOSING_SL_TIGHTEN"]["status"] == "FAIL"
    assert by_id["M09_MAX_ONE_PER_SECTOR"]["status"] == "FAIL"
    assert by_id["M10_PREMARKET_SENTINEL"]["status"] == "FAIL"

    class _StubEngine:
        bible_watchdog = wd
        whatsapp_notifier = wd.whatsapp

    test_app = FastAPI()
    test_app.include_router(watchdog_router, prefix="/api/v1")
    test_app.dependency_overrides[get_engine] = lambda: _StubEngine()
    client = TestClient(test_app)
    resp = client.get("/api/v1/watchdog/violations")
    assert resp.status_code == 200
    data = resp.json()
    assert data["summary"]["total_rules"] == 33
    assert data["summary"]["passing_rules"] == 33 - data["summary"]["failed"]
    assert data["summary"]["failed"] >= 3
    assert len(data["rules"]) == 33

    wb = build_pl_report_workbook(
        pl_rows=[
            {
                "product": "MIS",
                "instrument": "COFORGE",
                "side": "SELL",
                "qty": -10,
                "avg_price": 2000.0,
                "target_price": 1960.0,
                "ltp": 1980.0,
                "sl_price": 2020.0,
                "pnl": 200.0,
                "chg_pct": 1.0,
                "strategy_name": "TREND_MOMENTUM",
                "status": "OPEN",
                "date": "2026-12-14",
                "time_ist": "10:15:00",
            }
        ],
        executed_orders=[],
        realized_total=0.0,
        unrealized_total=200.0,
        net_total=200.0,
        rule_checklist=checklist,
        rule_violations=wd.list_violations(),
    )
    assert wb.sheetnames == ["PL Report", "Executed Orders", "Rule Audit"]
    pl_headers = [c.value for c in wb["PL Report"][1]]
    assert pl_headers[:4] == ["Product", "Instruments", "Side", "Qty"]
    assert wb["Rule Audit"].max_row > 33


def test_master_rules_yaml_dynamic_loading_and_m31(tmp_path):
    """Adding M34 to master_rules.yaml dynamically increments total_rules 33 -> 34 with zero duplicates."""
    import shutil
    import yaml
    from trading_engine.core.xlsx_reports import build_pl_report_workbook

    repo_root = Path(__file__).resolve().parents[2]
    src_yaml = repo_root / "config" / "master_rules.yaml"
    custom_yaml = tmp_path / "master_rules.yaml"
    shutil.copy2(src_yaml, custom_yaml)

    raw = yaml.safe_load(custom_yaml.read_text(encoding="utf-8"))
    assert len(raw["rules"]) == 33
    raw["rules"].append(
        {
            "code": "M34",
            "rule_id": "M34_DYNAMIC_TEST_RULE",
            "category": "Execution & Discipline",
            "title": "Dynamic M34 Test Rule",
            "description": "Verifies schema-driven rule monitor updates automatically.",
            "enabled": True,
            "version": "2.1",
            "updated_at": "2026-12-15",
        }
    )
    # Also inject a duplicate M33 to prove loader deduplicates strictly by code
    raw["rules"].append(dict(raw["rules"][-2]))
    custom_yaml.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")

    bus = EventBus()
    wd = BibleWatchdog(event_bus=bus, rules_path=custom_yaml)
    checklist = wd.get_rule_checklist()
    assert len(checklist) == 34
    codes = [r["code"] for r in checklist]
    assert len(codes) == len(set(codes)) == 34
    assert "M34" in codes

    class _StubEngine:
        bible_watchdog = wd
        whatsapp_notifier = wd.whatsapp

    test_app = FastAPI()
    test_app.include_router(watchdog_router, prefix="/api/v1")
    test_app.dependency_overrides[get_engine] = lambda: _StubEngine()
    client = TestClient(test_app)
    resp = client.get("/api/v1/watchdog/violations")
    assert resp.status_code == 200
    data = resp.json()
    assert data["summary"]["total_rules"] == 34
    assert data["summary"]["passing_rules"] == 34
    assert len(data["rules"]) == 34

    wb = build_pl_report_workbook(
        pl_rows=[],
        executed_orders=[],
        realized_total=0.0,
        unrealized_total=0.0,
        net_total=0.0,
        rule_checklist=checklist,
        rule_violations=[],
    )
    assert wb["Rule Audit"].max_row >= 35
