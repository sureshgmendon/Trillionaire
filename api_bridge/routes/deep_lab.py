"""
Trillionaire API Bridge - Single-Stock Deep Core AI Lab Endpoints (`/api/v1/deep-lab/*`)
All endpoints protected by X-API-Key admin auth.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from api_bridge.routes.engine_control import get_engine, verify_admin_api_key
from research_lab.deep_stock_lab import get_symbol_lab_dir
from research_lab.deep_stock_lab.analyzer import run_deep_stock_research
from research_lab.deep_stock_lab.backtester import run_forecast_backtest
from research_lab.deep_stock_lab.filings_fetcher import parse_uploaded_report_with_gemini
from research_lab.deep_stock_lab.forecaster import (
    generate_10day_forecast,
    run_evening_self_learning,
)
from trading_engine.core.engine import TrillionaireEngine

router = APIRouter(prefix="/deep-lab", tags=["Deep Stock Lab"])


class ResearchRequest(BaseModel):
    symbol: str = Field(..., min_length=1, description="NSE tradingsymbol (e.g. RELIANCE)")
    offline: bool = Field(default=False, description="Skip external network calls when True")


class MonitorToggleRequest(BaseModel):
    live_monitor_enabled: bool = Field(..., description="Enable/disable 15:35 IST self-learning monitor")


class BacktestRequest(BaseModel):
    capital: float = Field(default=500000.0, gt=0)
    risk_pct: float = Field(default=0.0035, gt=0, le=0.05)


class LearnNowRequest(BaseModel):
    actual_high: Optional[float] = None
    actual_low: Optional[float] = None
    actual_open: Optional[float] = None
    actual_close: Optional[float] = None


def _load_symbol_bundle(symbol: str) -> Dict[str, Any]:
    sym = symbol.strip().upper()
    sym_dir = get_symbol_lab_dir(sym)
    dna_path = sym_dir / "dna_profile.json"
    if not dna_path.exists():
        raise HTTPException(status_code=404, detail=f"No Deep Lab research found for {sym}. Run 5-Year Research first.")
    dna = json.loads(dna_path.read_text(encoding="utf-8"))
    filings = {}
    filings_path = sym_dir / "filings_summary.json"
    if filings_path.exists():
        filings = json.loads(filings_path.read_text(encoding="utf-8"))
    latest_forecast = None
    fc_path = sym_dir / "forecast_history.jsonl"
    if fc_path.exists():
        lines = [ln.strip() for ln in fc_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        if lines:
            latest_forecast = json.loads(lines[-1])
    learning_reports: List[Dict[str, Any]] = []
    lr_path = sym_dir / "learning_reports.jsonl"
    if lr_path.exists():
        for ln in lr_path.read_text(encoding="utf-8").splitlines():
            if ln.strip():
                learning_reports.append(json.loads(ln))
    return {
        "symbol": sym,
        "dna_profile": dna,
        "filings_summary": filings,
        "latest_forecast": latest_forecast,
        "learning_reports": list(reversed(learning_reports[-20:])),
    }


@router.post("/research", dependencies=[Depends(verify_admin_api_key)])
async def run_research(
    req: ResearchRequest,
    engine: TrillionaireEngine = Depends(get_engine),
) -> Dict[str, Any]:
    sym = req.symbol.strip().upper()
    kite_client = getattr(getattr(engine, "broker", None), "kite", None)
    inst_sync = getattr(engine, "instrument_sync", None)
    token = inst_sync.get_token(sym) if inst_sync is not None and hasattr(inst_sync, "get_token") else None
    res = run_deep_stock_research(
        symbol=sym,
        kite_client=kite_client,
        instrument_token=token,
        offline=req.offline,
    )
    forecast = generate_10day_forecast(
        symbol=sym,
        dna_profile=res["dna_profile"],
        filings_summary=res["filings_summary"],
    )
    bundle = _load_symbol_bundle(sym)
    bundle["latest_forecast"] = forecast
    return bundle


@router.get("/{symbol}", dependencies=[Depends(verify_admin_api_key)])
async def get_deep_lab_symbol(symbol: str) -> Dict[str, Any]:
    return _load_symbol_bundle(symbol)


@router.post("/{symbol}/monitor", dependencies=[Depends(verify_admin_api_key)])
async def toggle_live_monitor(symbol: str, req: MonitorToggleRequest) -> Dict[str, Any]:
    sym = symbol.strip().upper()
    sym_dir = get_symbol_lab_dir(sym)
    dna_path = sym_dir / "dna_profile.json"
    if not dna_path.exists():
        raise HTTPException(status_code=404, detail=f"Research {sym} before enabling Live Monitor.")
    dna = json.loads(dna_path.read_text(encoding="utf-8"))
    dna["live_monitor_enabled"] = bool(req.live_monitor_enabled)
    dna_path.write_text(json.dumps(dna, indent=2) + "\n", encoding="utf-8")
    return {"symbol": sym, "live_monitor_enabled": dna["live_monitor_enabled"], "dna_profile": dna}


@router.post("/{symbol}/upload-report", dependencies=[Depends(verify_admin_api_key)])
async def upload_report_pdf(symbol: str, request: Request) -> Dict[str, Any]:
    sym = symbol.strip().upper()
    sym_dir = get_symbol_lab_dir(sym)
    content_type = (request.headers.get("content-type") or "").lower()
    filename = request.headers.get("x-filename") or "report.pdf"
    raw_bytes = b""

    if "multipart/form-data" in content_type:
        try:
            form = await request.form()
            up = form.get("file")
            if up is not None and hasattr(up, "read"):
                filename = getattr(up, "filename", None) or filename
                raw_bytes = await up.read()
        except Exception:
            raw_bytes = await request.body()
    elif "application/json" in content_type:
        import base64
        body = await request.json()
        filename = body.get("filename") or filename
        b64 = body.get("content_base64") or ""
        raw_bytes = base64.b64decode(b64) if b64 else str(body.get("text") or "").encode("utf-8")
    else:
        raw_bytes = await request.body()

    extracted = parse_uploaded_report_with_gemini(
        symbol=sym,
        filename=filename,
        file_bytes=raw_bytes,
    )
    filings_path = sym_dir / "filings_summary.json"
    filings = json.loads(filings_path.read_text(encoding="utf-8")) if filings_path.exists() else {"symbol": sym, "uploaded_reports": []}
    filings.setdefault("uploaded_reports", []).append(extracted)
    filings_path.write_text(json.dumps(filings, indent=2) + "\n", encoding="utf-8")
    return {"symbol": sym, "extracted_report": extracted, "filings_summary": filings}


@router.post("/{symbol}/learn-now", dependencies=[Depends(verify_admin_api_key)])
async def trigger_learn_now(symbol: str, req: Optional[LearnNowRequest] = None) -> Dict[str, Any]:
    sym = symbol.strip().upper()
    actual_bar = None
    if req is not None and req.actual_high is not None and req.actual_low is not None:
        actual_bar = {
            "open": req.actual_open or req.actual_low,
            "high": req.actual_high,
            "low": req.actual_low,
            "close": req.actual_close or req.actual_high,
        }
    report = run_evening_self_learning(sym, actual_bar=actual_bar)
    bundle = _load_symbol_bundle(sym)
    bundle["latest_learning_report"] = report
    return bundle


@router.post("/{symbol}/backtest", dependencies=[Depends(verify_admin_api_key)])
async def run_symbol_backtest(symbol: str, req: Optional[BacktestRequest] = None) -> Dict[str, Any]:
    sym = symbol.strip().upper()
    cap = req.capital if req is not None else 500000.0
    rpct = req.risk_pct if req is not None else 0.0035
    return run_forecast_backtest(symbol=sym, capital=cap, risk_pct=rpct)
