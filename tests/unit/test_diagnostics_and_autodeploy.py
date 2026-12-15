"""
Unit tests for Zero-SSH Cloud Operations:
1. GET /api/v1/diagnostics/bundle (X-API-Key auth, JSON & text export, Git SHA,
   milestones, funnel metrics, positions/orders/risk state, 150-line non-healthcheck log tail,
   autodeploy.log inclusion, and strict secret redaction).
2. TelegramNotifier /check and /diag commands + sendDocument attachment + webhook route.
3. scripts/auto_deploy_watcher.sh & deploy/trillionaire-autodeploy.service syntax & invariants.
"""

from datetime import datetime
import json
from pathlib import Path
import shutil
import subprocess
import uuid
import httpx
import pytest
from fastapi.testclient import TestClient

from api_bridge.main import app
from api_bridge.routes.diagnostics import (
    build_diagnostic_bundle,
    collect_recent_logs,
    redact_secrets,
    set_telegram_notifier,
)
from api_bridge.routes.engine_control import set_engine
from config.settings import settings
from shared.constants import IST_TZ
from shared.enums import OrderStatus, OrderType, Side, TradingMode
from shared.schemas import ClosedTrade, Order, Position, StockProfile
from trading_engine.core.engine import TrillionaireEngine
from trading_engine.core.event_bus import EventBus
from trading_engine.core.telegram_bot import TelegramNotifier
from trading_engine.execution.paper_broker import PaperBroker


REPO_ROOT = Path(__file__).resolve().parents[2]


def _make_seeded_engine() -> TrillionaireEngine:
    bus = EventBus(enable_redis_mirror=False)
    eng = TrillionaireEngine(
        trading_mode=TradingMode.PAPER,
        event_bus=bus,
        broker=PaperBroker(event_bus=bus),
    )
    eng.is_running = True
    eng.is_booted = True
    eng.strategy_runner.profiles["RELIANCE"] = StockProfile(
        tradingsymbol="RELIANCE",
        instrument_token=738561,
        parent_index="NIFTY ENERGY",
        index_token=260105,
        cluster_regime="TREND_MOMENTUM",
        beta_5y=1.1,
        adr_pct=2.2,
        min_rvol_threshold=1.3,
        atr_multiplier_sl=1.5,
        atr_multiplier_tp=2.5,
        oos_sharpe=1.5,
        oos_profit_factor=1.6,
        is_active=True,
    )
    eng.strategy_runner.funnel_metrics = {
        "candles_evaluated": 42,
        "passed_stock_rule": 5,
        "passed_sector_filter": 3,
        "signals_emitted": 1,
    }
    now_ist = datetime.now(IST_TZ)
    eng.order_manager.open_positions["RELIANCE"] = Position(
        tradingsymbol="RELIANCE",
        side=Side.BUY,
        quantity=10,
        average_entry_price=3000.0,
        ltp=3025.0,
        unrealized_pnl=250.0,
        realized_pnl=0.0,
        stop_loss=2980.0,
        target_price=3045.0,
        strategy_name="NIFTY50_SCALP",
        entry_time=now_ist,
        confidence=0.88,
    )
    pending_ord = Order(
        order_id=str(uuid.uuid4()),
        tradingsymbol="RELIANCE",
        side=Side.SELL,
        product="MIS",
        order_type=OrderType.SL_LIMIT,
        quantity=10,
        trigger_price=2980.0,
        limit_price=2977.0,
        status=OrderStatus.TRIGGER_PENDING,
        created_at_ist=now_ist,
    )
    eng.order_manager.orders[pending_ord.order_id] = pending_ord
    eng.order_manager.closed_trades.append(
        ClosedTrade(
            order_id="closed-1",
            symbol="TCS",
            product="MIS",
            side=Side.BUY,
            filled_qty=5,
            entry_price=3800.0,
            sl_price=3780.0,
            target_price=3840.0,
            actual_exit_price=3840.0,
            realized_pnl=190.5,
            pnl_pct=1.0,
            exit_reason="TARGET_HIT",
            strategy_name="TREND_MOMENTUM",
            entry_time=now_ist,
            exit_time=now_ist,
        )
    )
    eng.risk_gatekeeper.realized_daily_pnl = 190.5
    return eng


def test_redact_secrets_scrubs_credentials_and_tokens(monkeypatch) -> None:
    """Verifies redact_secrets strictly scrubs Kite, Gemini, Telegram, and admin credentials."""
    monkeypatch.setattr(settings, "kite_api_key", "kite_live_key_9988")
    monkeypatch.setattr(settings, "kite_access_token", "kite_sess_tok_7766")
    monkeypatch.setattr(settings, "gemini_api_key", "AIzaSyFakeGeminiKeyForUnitTesting123456")
    monkeypatch.setattr(settings, "telegram_bot_token", "987654321:AAH_FakeTelegramBotTokenValue123456")
    monkeypatch.setattr(settings, "trillionaire_admin_key", "super-secret-admin-key-xyz")

    raw = (
        "kite_api_key=kite_live_key_9988 token kite_live_key_9988:kite_sess_tok_7766\n"
        "POST https://api.telegram.org/bot987654321:AAH_FakeTelegramBotTokenValue123456/sendMessage\n"
        "Authorization: Bearer header-secret-token-abc\n"
        "gemini_api_key=AIzaSyFakeGeminiKeyForUnitTesting123456\n"
        "X-API-Key: super-secret-admin-key-xyz\n"
    )
    redacted = redact_secrets(raw)
    assert "kite_live_key_9988" not in redacted
    assert "kite_sess_tok_7766" not in redacted
    assert "AIzaSyFakeGeminiKeyForUnitTesting123456" not in redacted
    assert "AAH_FakeTelegramBotTokenValue123456" not in redacted
    assert "header-secret-token-abc" not in redacted
    assert "super-secret-admin-key-xyz" not in redacted
    assert "***REDACTED***" in redacted


def test_collect_recent_logs_filters_healthchecks_and_caps_150_lines(tmp_path: Path, monkeypatch) -> None:
    """Verifies log collection keeps trailing 150 non-healthcheck lines and reads autodeploy.log."""
    monkeypatch.setattr(settings, "kite_access_token", "secret_kite_tok_1234")
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir(parents=True)

    engine_lines = ['INFO | GET /api/v1/health HTTP/1.1 200'] * 40
    engine_lines.extend(
        f"INFO | Engine line #{i} kite_access_token=secret_kite_tok_1234"
        for i in range(180)
    )
    (logs_dir / "trillionaire.log").write_text("\n".join(engine_lines), encoding="utf-8")
    (logs_dir / "autodeploy.log").write_text(
        "2026-12-08 20:00:00 IST | INFO | AUTO-DEPLOY SUCCESS | Commit=fc0e240\n",
        encoding="utf-8",
    )

    eng_tail, deploy_tail = collect_recent_logs(logs_dir=logs_dir, max_lines=150)
    assert len(eng_tail) == 150
    assert all("/api/v1/health" not in ln for ln in eng_tail)
    assert "Engine line #30" in eng_tail[0]
    assert "Engine line #179" in eng_tail[-1]
    assert all("secret_kite_tok_1234" not in ln for ln in eng_tail)
    assert any("AUTO-DEPLOY SUCCESS" in ln for ln in deploy_tail)


def test_diagnostics_bundle_endpoint_auth_json_and_text_redaction(tmp_path: Path, monkeypatch) -> None:
    """Verifies GET /api/v1/diagnostics/bundle enforces X-API-Key and returns redacted JSON/text."""
    monkeypatch.setattr(settings, "trillionaire_admin_key", "unit-test-admin-secret-99")
    monkeypatch.setattr(settings, "kite_api_key", "kite_key_alpha_1122")
    monkeypatch.setattr(settings, "gemini_api_key", "AIzaSyMockGeminiSecretKey9988776655")

    logs_dir = tmp_path / "logs"
    logs_dir.mkdir(parents=True)
    (logs_dir / "trillionaire.log").write_text(
        "INFO | Started engine with kite_api_key=kite_key_alpha_1122\n"
        "INFO | GET /api/v1/health 200 OK\n",
        encoding="utf-8",
    )
    (logs_dir / "autodeploy.log").write_text(
        "2026-12-08 20:10:00 IST | INFO | AUTO-DEPLOY SUCCESS | Commit=abc1234\n",
        encoding="utf-8",
    )

    # Patch build_diagnostic_bundle logs_dir default cleanly for isolated route test
    import api_bridge.routes.diagnostics as diag_mod

    orig_collect = diag_mod.collect_recent_logs
    monkeypatch.setattr(
        diag_mod,
        "collect_recent_logs",
        lambda logs_dir=None, max_lines=150: orig_collect(logs_dir=tmp_path / "logs", max_lines=max_lines),
    )

    engine = _make_seeded_engine()
    set_engine(engine)
    client = TestClient(app)

    # 1. Missing / wrong X-API-Key rejected
    assert client.get("/api/v1/diagnostics/bundle").status_code == 403
    assert client.get("/api/v1/diagnostics/bundle", headers={"X-API-Key": "wrong-key"}).status_code == 403

    # 2. Authorized JSON bundle
    res_json = client.get("/api/v1/diagnostics/bundle", headers={"X-API-Key": "unit-test-admin-secret-99"})
    assert res_json.status_code == 200
    body = res_json.json()
    assert body["filename"].startswith("trillionaire_diagnostics_")
    assert body["git_commit"]
    assert body["engine"]["funnel_metrics"]["candles_evaluated"] == 42
    assert body["risk_gatekeeper"]["realized_pnl"] == 190.5
    assert body["risk_gatekeeper"]["daily_mtm"] == 440.5
    assert len(body["open_positions"]) == 1
    assert len(body["active_orders"]) == 1
    assert body["closed_trades_summary"]["count"] == 1
    assert "kite_key_alpha_1122" not in res_json.text
    assert "unit-test-admin-secret-99" not in res_json.text
    assert "***REDACTED***" in res_json.text
    assert any("AUTO-DEPLOY SUCCESS" in ln for ln in body["logs"]["autodeploy_logs"])
    assert all("/api/v1/health" not in ln for ln in body["logs"]["engine_logs"])

    # 3. Authorized downloadable text bundle
    res_txt = client.get(
        "/api/v1/diagnostics/bundle?format=text",
        headers={"X-API-Key": "unit-test-admin-secret-99"},
    )
    assert res_txt.status_code == 200
    assert "text/plain" in res_txt.headers.get("content-type", "")
    assert "attachment; filename=\"trillionaire_diagnostics_" in res_txt.headers.get("content-disposition", "")
    assert "TRILLIONAIRE DIAGNOSTIC BUNDLE" in res_txt.text
    assert "kite_key_alpha_1122" not in res_txt.text


@pytest.mark.asyncio
async def test_telegram_check_and_diag_commands_send_summary_and_document() -> None:
    """Verifies /check and /diag send concise summary + diagnostic .txt attachment via Telegram API."""
    sent_messages = []
    sent_docs = []

    def mock_transport(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/sendMessage" in url:
            sent_messages.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 201}})
        if "/sendDocument" in url:
            sent_docs.append(request.content)
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 202}})
        return httpx.Response(404)

    mock_http = httpx.AsyncClient(transport=httpx.MockTransport(mock_transport))
    eng = _make_seeded_engine()
    bot = TelegramNotifier(
        bot_token="12345678:ABC-MockTelegramBotToken000111222",
        chat_id="55443322",
        engine=eng,
        event_bus=eng.bus,
        http_client=mock_http,
    )

    reply = await bot.handle_command("/check", sender_chat_id="55443322")
    assert "Zero-SSH Health Check" in reply
    assert "EVAL=42" in reply
    assert "Rs.440.50" in reply
    assert len(sent_docs) == 1
    assert b"trillionaire_diagnostics_" in sent_docs[0]
    assert b"TRILLIONAIRE DIAGNOSTIC BUNDLE" in sent_docs[0]

    # Test /diag alias through webhook update flow
    set_engine(eng)
    set_telegram_notifier(bot)
    client = TestClient(app)
    wh_res = client.post(
        "/api/v1/telegram/webhook",
        json={"update_id": 9001, "message": {"text": "/diag", "chat": {"id": "55443322"}}},
    )
    assert wh_res.status_code == 200
    assert wh_res.json()["handled"] is True
    assert len(sent_docs) == 2
    assert len(sent_messages) == 1
    assert "Zero-SSH Health Check" in sent_messages[0]["text"]

    set_telegram_notifier(None)
    await mock_http.aclose()


def test_auto_deploy_watcher_script_syntax_and_invariants() -> None:
    """Verifies scripts/auto_deploy_watcher.sh and systemd unit use LF line endings and valid syntax."""
    watcher_path = REPO_ROOT / "scripts" / "auto_deploy_watcher.sh"
    service_path = REPO_ROOT / "deploy" / "trillionaire-autodeploy.service"
    installer_path = REPO_ROOT / "deploy" / "scripts" / "install_autodeploy.sh"

    assert watcher_path.exists()
    assert service_path.exists()
    assert installer_path.exists()

    watcher_raw = watcher_path.read_bytes()
    assert b"\r\n" not in watcher_raw, "auto_deploy_watcher.sh must use LF line endings for Ubuntu Linux"
    watcher_txt = watcher_raw.decode("utf-8")
    assert "git fetch origin main" in watcher_txt
    assert "chown -R" in watcher_txt
    assert "git checkout -- logs/ research_lab/ sentinel/" in watcher_txt
    assert "git checkout -- ." in watcher_txt
    assert "git pull --ff-only origin main" in watcher_txt
    assert "docker compose" in watcher_txt
    assert "up -d --build" in watcher_txt
    assert "docker restart" in watcher_txt
    assert "autodeploy.log" in watcher_txt
    assert "15" in watcher_txt

    service_txt = service_path.read_text(encoding="utf-8")
    assert "auto_deploy_watcher.sh" in service_txt
    assert "TRILLIONAIRE_AUTODEPLOY_INTERVAL=15" in service_txt
    assert "Restart=always" in service_txt

    # Validate bash syntax cleanly if bash is available (skip WSL bash shim that fails without distro)
    bash_bin = shutil.which("bash")
    if bash_bin and "system32" not in bash_bin.lower():
        res = subprocess.run([bash_bin, "-n", str(watcher_path)], capture_output=True, text=True, check=False)
        assert res.returncode == 0, f"bash -n failed: {res.stderr}"
