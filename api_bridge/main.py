"""
Trillionaire API Bridge - FastAPI Main Application Gateway
Coordinates REST telemetry, operator control commands, and live WebSocket broadcasting:
1. Lifespan: Boots TrillionaireEngine, wires TelemetryManager, and manages graceful shutdown.
2. CORS: Configured for local Next.js Cockpit (http://localhost:3000).
3. Routing: Exposes /api/v1/status, /positions, /orders, /control/kill-switch, and /ws/stream.
"""

from contextlib import asynccontextmanager
import os
from pathlib import Path
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse
from loguru import logger

from api_bridge.routes.diagnostics import router as diagnostics_router, set_telegram_notifier
from api_bridge.routes.deep_lab import router as deep_lab_router
from api_bridge.routes.engine_control import router as control_router, set_engine
from api_bridge.routes.health import router as health_router
from api_bridge.routes.settings_control import router as settings_router
from api_bridge.routes.watchdog import router as watchdog_router
from api_bridge.ws.telemetry_manager import telemetry_manager
from config.settings import settings
from shared.constants import APP_NAME, APP_VERSION
from trading_engine.core.engine import TrillionaireEngine
from trading_engine.core.scheduler import WeekdayMarketScheduler
from trading_engine.core.telegram_bot import TelegramNotifier

# Engine singleton for API bridge
_engine_instance: TrillionaireEngine | None = None
_scheduler_instance: WeekdayMarketScheduler | None = None
_telegram_instance: TelegramNotifier | None = None
_log_sink_id: int | None = None


def get_scheduler() -> WeekdayMarketScheduler | None:
    """Dependency provider for WeekdayMarketScheduler instance."""
    return _scheduler_instance


@asynccontextmanager
async def lifespan(app: FastAPI):
    """FastAPI Lifespan: Initializes TrillionaireEngine, starts scheduler, and sets up WebSocket telemetry."""
    global _engine_instance, _scheduler_instance, _telegram_instance, _log_sink_id
    logger.info("Initializing Trillionaire API Bridge Lifespan...")

    if os.getenv("PYTEST_CURRENT_TEST") is None and _log_sink_id is None:
        try:
            logs_dir = Path(__file__).resolve().parents[1] / "logs"
            logs_dir.mkdir(parents=True, exist_ok=True)
            _log_sink_id = logger.add(
                str(logs_dir / "trillionaire.log"),
                rotation="20 MB",
                retention=5,
                level="INFO",
                enqueue=True,
            )
        except Exception as log_err:
            logger.debug(f"File logger sink skipped: {log_err}")

    from api_bridge.routes.engine_control import _global_engine
    if _global_engine is not None:
        _engine_instance = _global_engine
    else:
        _engine_instance = TrillionaireEngine(event_bus=telemetry_manager.bus)
        set_engine(_engine_instance)

    telemetry_manager.set_engine(_engine_instance)

    # Wire Telegram command/diagnostic bot
    _telegram_instance = TelegramNotifier(
        engine=_engine_instance,
        event_bus=telemetry_manager.bus,
    )
    set_telegram_notifier(_telegram_instance)
    if (
        os.getenv("PYTEST_CURRENT_TEST") is None
        and settings.telegram_bot_token
        and settings.telegram_chat_id
    ):
        _telegram_instance.start_polling()

    # Initialize and arm automated weekday market scheduler
    _scheduler_instance = WeekdayMarketScheduler(engine=_engine_instance)
    _scheduler_instance.start()

    # Boot engine premarket routine if not already booted
    if not _engine_instance.is_booted:
        try:
            await _engine_instance.boot_premarket()
            await _engine_instance.start()
        except Exception as e:
            logger.warning(f"Engine auto-start encountered issue during boot (safe in test/dev): {e}")

    yield

    # Graceful shutdown
    logger.info("Shutting down Trillionaire API Bridge Lifespan...")
    if _telegram_instance:
        await _telegram_instance.stop_polling()
    if _scheduler_instance:
        await _scheduler_instance.stop()
    if _engine_instance and _engine_instance.is_running:
        await _engine_instance.stop()
    if _log_sink_id is not None:
        try:
            logger.remove(_log_sink_id)
        except Exception:
            pass
        _log_sink_id = None


app = FastAPI(
    title=APP_NAME,
    version=APP_VERSION,
    description="Asynchronous Telemetry & Operator Control Gateway for Trillionaire Algo Engine",
    lifespan=lifespan,
)

# CORS configuration for Next.js 14 Dashboard
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://localhost:8000",
        "*",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Mount REST Routers
app.include_router(health_router, prefix="/api/v1")
app.include_router(control_router, prefix="/api/v1")
app.include_router(settings_router, prefix="/api/v1")
app.include_router(diagnostics_router, prefix="/api/v1")
app.include_router(watchdog_router, prefix="/api/v1")
app.include_router(deep_lab_router, prefix="/api/v1")


@app.get("/callback")
@app.get("/auth/callback")
@app.get("/kite/callback")
async def root_kite_oauth_callback(request: Request) -> RedirectResponse:
    """Forwards root-level Kite OAuth callback to /api/v1/kite/callback preserving query params."""
    qs = f"?{request.url.query}" if request.url.query else ""
    return RedirectResponse(url=f"/api/v1/kite/callback{qs}", status_code=307)


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """Ensures unhandled server errors always return structured JSON with detail message."""
    logger.error(f"[SERVER ERROR 500] Unhandled exception on {request.method} {request.url.path}: {exc}")
    return JSONResponse(
        status_code=500,
        content={"detail": f"Internal Server Error: {str(exc)}"},
    )


@app.websocket("/ws/stream")
async def websocket_stream_endpoint(websocket: WebSocket):
    """
    Real-Time WebSocket stream endpoint.
    Emits initial full-session SNAPSHOT packet upon connection, then streams
    live TICK, CANDLE, SIGNAL, ORDER, ANOMALY, and RISK packets.
    """
    await telemetry_manager.connect(websocket)
    try:
        while True:
            # Keep alive and receive any client pings / messages
            _ = await websocket.receive_text()
    except WebSocketDisconnect:
        telemetry_manager.disconnect(websocket)
    except Exception as e:
        logger.debug(f"WebSocket client loop exited: {e}")
        telemetry_manager.disconnect(websocket)


@app.get("/")
async def root():
    """Root metadata discovery endpoint."""
    return {
        "engine": APP_NAME,
        "version": APP_VERSION,
        "mode": settings.trading_mode.value,
        "active_tier": settings.active_capital_tier,
        "docs_url": "/docs",
        "ws_url": "/ws/stream",
    }
