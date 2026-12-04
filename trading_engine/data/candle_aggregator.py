"""
Trillionaire Trading Engine - Real-Time Candle & Indicator Aggregator
Consumes Level-1 Tick streams and aggregates M1, M5, and M15 bars aligned strictly
to IST market clock boundaries (09:15:00, 09:20:00, etc.).
Maintains zero look-ahead incremental indicator state:
- Daily VWAP resetting at 09:15 IST
- Incremental EMA(20) and EMA(200)
- Wilder's ATR(14)
- Time-of-day RVOL against historical 20-day baselines
- 09:15-09:30 Opening Range tracking
"""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
import os
from pathlib import Path
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple
import httpx
from loguru import logger
import numpy as np
import polars as pl

from config.settings import settings
from shared.constants import IST_TZ
from shared.enums import Timeframe
from shared.schemas import Candle, Tick
from trading_engine.core.event_bus import CandleCloseEvent, EventBus, TickEvent, bus

YAHOO_INDEX_MAP: Dict[str, str] = {
    "NIFTY 50": "^NSEI",
    "NIFTY BANK": "^NSEBANK",
    "NIFTY IT": "^CNXIT",
    "NIFTY AUTO": "^CNXAUTO",
    "NIFTY PHARMA": "^CNXPHARMA",
    "NIFTY ENERGY": "^CNXENERGY",
    "NIFTY FMCG": "^CNXFMCG",
    "NIFTY METAL": "^CNXMETAL",
}

YAHOO_SYMBOL_OVERRIDES: Dict[str, str] = {
    "TMPV": "TMPV.NS",
    "TATAMOTORS": "TMPV.NS",
    "MCDOWELL-N": "UNITDSPR.NS",
    "LTIM": "LTM.NS",
}


@dataclass
class TimeframeState:
    """Incremental streaming state for a specific (symbol, timeframe) pair."""
    symbol: str
    timeframe: Timeframe
    current_bucket_start: Optional[datetime] = None
    open: float = 0.0
    high: float = 0.0
    low: float = 0.0
    close: float = 0.0
    volume: int = 0
    ticks_count: int = 0

    # Incremental Technical Indicators
    current_trade_date: Optional[date] = None
    vwap_cum_pv: float = 0.0
    vwap_cum_vol: float = 0.0
    ema_20: Optional[float] = None
    ema_200: Optional[float] = None
    atr_14: float = 5.0
    prev_close: Optional[float] = None
    atr_warmup_count: int = 0

    # Time-of-day historical volume baselines (time_slot -> mean volume)
    rvol_baselines: Dict[time, float] = field(default_factory=dict)

    # Opening Range tracking (09:15 - 09:30 IST)
    or_high: Optional[float] = None
    or_low: Optional[float] = None
    or_frozen: bool = False


class CandleAggregator:
    """Real-time aggregator producing multi-timeframe candles with streaming indicators."""

    def __init__(
        self,
        event_bus: Optional[EventBus] = None,
        timeframes: Optional[List[Timeframe]] = None,
        data_dir: Optional[Path] = None,
    ):
        self.bus = event_bus or bus
        self.timeframes = timeframes or [Timeframe.M1, Timeframe.M3, Timeframe.M5, Timeframe.M15]
        self.data_dir = data_dir
        # (symbol, timeframe) -> TimeframeState
        self._states: Dict[Tuple[str, Timeframe], TimeframeState] = {}
        # symbol -> last cumulative volume from broker tick
        self._last_tick_volumes: Dict[str, int] = {}
        # symbol -> latest closed candles per timeframe
        self._latest_closed_candles: Dict[Tuple[str, Timeframe], Candle] = {}
        # (symbol, timeframe) -> rolling list of intraday closed candles
        self.candle_history: Dict[Tuple[str, Timeframe], List[Candle]] = {}
        # symbol -> previous completed trading session Central Pivot Range {tc, pivot, bc}
        self._daily_cpr: Dict[str, Dict[str, float]] = {}
        # symbol -> 14-day Average Daily Range (High - Low) in INR
        self._daily_adr_rupees: Dict[str, float] = {}
        # (symbol, interval_min) -> chronological closing prices for 1m, 5m, 15m, 30m, 1H, 2H, 4H
        self._resampled_closes: Dict[Tuple[str, int], List[float]] = {}
        # (symbol, date) -> session open price & first-3 M1 bar polarities & intraday high/low
        self._session_opens: Dict[Tuple[str, date], float] = {}
        self._opening_bar_dirs: Dict[Tuple[str, date], List[int]] = {}
        self._daily_high_low: Dict[Tuple[str, date], Tuple[float, float]] = {}
        # symbol -> time-of-day RVOL baselines
        self._daily_rvol_baselines: Dict[str, Dict[Any, float]] = {}

        # Register EventBus subscribers
        self.bus.subscribe(TickEvent, self.on_tick_event)

    def get_state(self, symbol: str, timeframe: Timeframe) -> TimeframeState:
        key = (symbol, timeframe)
        if key not in self._states:
            self._states[key] = TimeframeState(symbol=symbol, timeframe=timeframe)
        return self._states[key]

    def seed_historical_baselines(
        self,
        symbol: str,
        initial_ema_200: Optional[float] = None,
        initial_ema_20: Optional[float] = None,
        initial_atr_14: Optional[float] = None,
        rvol_baselines: Optional[Dict[time, float]] = None,
    ) -> None:
        """Seeds initial indicator values and time-of-day RVOL baselines for an instrument."""
        for tf in self.timeframes:
            state = self.get_state(symbol, tf)
            if initial_ema_200 is not None:
                state.ema_200 = initial_ema_200
            if initial_ema_20 is not None:
                state.ema_20 = initial_ema_20
            if initial_atr_14 is not None:
                state.atr_14 = initial_atr_14
            if rvol_baselines is not None:
                state.rvol_baselines.update(rvol_baselines)

    @staticmethod
    def _parse_bar_timestamp(raw_ts: Any) -> Optional[datetime]:
        """Normalizes datetime/timestamp/epoch/ISO strings to IST-aware datetime."""
        if raw_ts is None:
            return None
        dt: Optional[datetime] = None
        if isinstance(raw_ts, datetime):
            dt = raw_ts
        elif hasattr(raw_ts, "to_pydatetime"):
            try:
                dt = raw_ts.to_pydatetime()
            except Exception:
                return None
        elif isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool):
            try:
                dt = datetime.fromtimestamp(float(raw_ts), tz=IST_TZ)
            except Exception:
                return None
        elif isinstance(raw_ts, str):
            text = raw_ts.strip()
            if not text:
                return None
            try:
                dt = datetime.fromisoformat(text)
            except Exception:
                return None
        else:
            return None

        if dt is None:
            return None
        return dt.replace(tzinfo=IST_TZ) if dt.tzinfo is None else dt.astimezone(IST_TZ)

    @staticmethod
    def _bucket_start_minutes(dt_ist: datetime, interval_min: int) -> datetime:
        """Maps an IST timestamp cleanly to market-open (09:15 IST) aligned multi-minute buckets."""
        if interval_min <= 1:
            return dt_ist.replace(second=0, microsecond=0)
        total_mins = dt_ist.hour * 60 + dt_ist.minute
        open_mins = 9 * 60 + 15
        if total_mins < open_mins:
            bucket_mins = (total_mins // interval_min) * interval_min
        else:
            bucket_mins = open_mins + ((total_mins - open_mins) // interval_min) * interval_min
        return dt_ist.replace(hour=bucket_mins // 60, minute=bucket_mins % 60, second=0, microsecond=0)

    def _normalize_bars(
        self,
        raw_bars: Sequence[Dict[str, Any]],
        step_minutes: int = 1,
    ) -> List[Dict[str, Any]]:
        """Parses raw OHLCV bar dicts into sorted IST records, synthesizing timestamps only when absent."""
        if not raw_bars:
            return []
        has_any_valid_ts = any(
            self._parse_bar_timestamp(
                b.get("timestamp") or b.get("date") or b.get("datetime") or b.get("timestamp_ist")
            ) is not None
            for b in raw_bars
        )
        ref_end = datetime.now(IST_TZ).replace(second=0, microsecond=0)
        n = len(raw_bars)
        parsed: List[Dict[str, Any]] = []
        by_ts: Dict[datetime, Dict[str, Any]] = {}

        for idx, b in enumerate(raw_bars):
            cl = float(b.get("close") or 0.0)
            op = float(b.get("open") if b.get("open") is not None else cl)
            hi = float(b.get("high") if b.get("high") is not None else max(op, cl))
            lo = float(b.get("low") if b.get("low") is not None else min(op, cl))
            vol = int(b.get("volume") if b.get("volume") is not None else 1)
            if cl <= 0 or op <= 0:
                continue

            raw_ts = b.get("timestamp") or b.get("date") or b.get("datetime") or b.get("timestamp_ist")
            ts_dt = self._parse_bar_timestamp(raw_ts)
            if ts_dt is None:
                if has_any_valid_ts:
                    continue
                ts_dt = ref_end - timedelta(minutes=step_minutes * (n - 1 - idx))

            rec = {
                "timestamp": ts_dt,
                "open": op,
                "high": max(hi, op, cl),
                "low": min(lo, op, cl),
                "close": cl,
                "volume": max(1, vol),
            }
            by_ts[ts_dt] = rec

        if by_ts:
            parsed = [by_ts[k] for k in sorted(by_ts.keys())]
        return parsed

    @staticmethod
    def _can_query_yahoo_fallback() -> bool:
        """Avoids unmocked external HTTP requests during offline pytest runs."""
        if not os.getenv("PYTEST_CURRENT_TEST"):
            return True
        if sys.modules.get("yfinance") is not None:
            return True
        # Allow unit tests that explicitly mock httpx.Client
        return getattr(httpx.Client, "__module__", "httpx._client") != "httpx._client" and "httpx" not in str(
            getattr(httpx.Client, "__module__", "")
        )

    @staticmethod
    def _resolve_yahoo_symbol(sym: str) -> str:
        if sym in YAHOO_INDEX_MAP:
            return YAHOO_INDEX_MAP[sym]
        return YAHOO_SYMBOL_OVERRIDES.get(sym, f"{sym}.NS")

    def _fetch_interval_bars(
        self,
        sym: str,
        interval: str,
        from_dt: datetime,
        to_dt: datetime,
        days: int,
        kite_client: Optional[Any] = None,
        instrument_sync: Optional[Any] = None,
    ) -> Tuple[Optional[List[Dict[str, Any]]], str]:
        """Fetches OHLCV bars for `interval` ('minute' or '5minute') via Kite first, then yfinance/Yahoo."""
        # 1. Attempt KiteConnect historical_data if authenticated
        if kite_client is not None and instrument_sync is not None and hasattr(kite_client, "historical_data"):
            token = instrument_sync.get_token(sym)
            valid_token = (
                int(token)
                if (isinstance(token, (int, float)) and not isinstance(token, bool))
                or (isinstance(token, str) and token.isdigit())
                else None
            )
            if valid_token:
                try:
                    records = kite_client.historical_data(
                        instrument_token=valid_token,
                        from_date=from_dt,
                        to_date=to_dt,
                        interval=interval,
                    )
                    if isinstance(records, (list, tuple)) and len(records) > 0:
                        logger.debug(
                            f"[WARMUP KITE] Retrieved {len(records)} {interval} bars for {sym} (Token {valid_token})"
                        )
                        return list(records), "kite"
                except Exception as e:
                    logger.debug(f"[WARMUP KITE] Could not fetch {interval} bars for {sym}: {e}")

        # 2. Fallback to yfinance library or Yahoo Finance Chart API
        if not self._can_query_yahoo_fallback():
            return None, "none"

        ysym = self._resolve_yahoo_symbol(sym)
        yf_interval = "1m" if interval == "minute" else "5m"
        yf_range_days = min(7, max(5, days)) if yf_interval == "1m" else max(5, days)

        # 2a. Try yfinance package if installed or injected in sys.modules
        yf_mod = sys.modules.get("yfinance")
        if yf_mod is None:
            try:
                import yfinance as yf  # type: ignore

                yf_mod = yf
            except Exception:
                yf_mod = None

        if yf_mod is not None and hasattr(yf_mod, "Ticker"):
            try:
                hist = yf_mod.Ticker(ysym).history(
                    period=f"{yf_range_days}d",
                    interval=yf_interval,
                    auto_adjust=False,
                )
                if hist is not None and len(hist) > 0:
                    parsed_yf: List[Dict[str, Any]] = []
                    for ts_idx, row in hist.iterrows():
                        dt_bar = self._parse_bar_timestamp(ts_idx) or datetime.now(IST_TZ)
                        cl_v = row.get("Close")
                        if cl_v is None or (isinstance(cl_v, float) and np.isnan(cl_v)):
                            continue
                        op_v = float(row.get("Open") if row.get("Open") is not None else cl_v)
                        hi_v = float(row.get("High") if row.get("High") is not None else max(op_v, float(cl_v)))
                        lo_v = float(row.get("Low") if row.get("Low") is not None else min(op_v, float(cl_v)))
                        vol_v = int(row.get("Volume") if row.get("Volume") is not None else 1)
                        parsed_yf.append(
                            {
                                "timestamp": dt_bar,
                                "date": dt_bar,
                                "open": op_v,
                                "high": hi_v,
                                "low": lo_v,
                                "close": float(cl_v),
                                "volume": max(1, vol_v),
                            }
                        )
                    if parsed_yf:
                        return parsed_yf, "yfinance"
            except Exception as e:
                logger.debug(f"[WARMUP YFINANCE] Could not fetch {yf_interval} for {sym} ({ysym}): {e}")

        # 2b. Fallback to Yahoo Finance v8 Chart HTTP endpoint
        try:
            url = f"https://query2.finance.yahoo.com/v8/finance/chart/{ysym}?interval={yf_interval}&range={yf_range_days}d"
            with httpx.Client(timeout=4.0, headers={"User-Agent": "Mozilla/5.0"}) as client:
                resp = client.get(url)
                if resp.status_code == 200:
                    chart_data = resp.json().get("chart", {}).get("result", [])
                    if chart_data:
                        res_obj = chart_data[0]
                        timestamps = res_obj.get("timestamp", [])
                        quote = res_obj.get("indicators", {}).get("quote", [{}])[0]
                        c_list = quote.get("close", [])
                        h_list = quote.get("high", [])
                        l_list = quote.get("low", [])
                        v_list = quote.get("volume", [])
                        o_list = quote.get("open", [])

                        parsed_bars: List[Dict[str, Any]] = []
                        for i in range(len(timestamps)):
                            if i < len(c_list) and c_list[i] is not None:
                                ts_val = timestamps[i]
                                bar_dt = (
                                    datetime.fromtimestamp(ts_val, tz=IST_TZ)
                                    if isinstance(ts_val, (int, float))
                                    else datetime.now(IST_TZ)
                                )
                                op = (
                                    float(o_list[i])
                                    if o_list and i < len(o_list) and o_list[i] is not None
                                    else float(c_list[i])
                                )
                                parsed_bars.append(
                                    {
                                        "timestamp": bar_dt,
                                        "date": bar_dt,
                                        "open": op,
                                        "close": float(c_list[i]),
                                        "high": float(h_list[i] if i < len(h_list) and h_list[i] is not None else max(op, float(c_list[i]))),
                                        "low": float(l_list[i] if i < len(l_list) and l_list[i] is not None else min(op, float(c_list[i]))),
                                        "volume": int(v_list[i] if i < len(v_list) and v_list[i] is not None else 1),
                                    }
                                )
                        if parsed_bars:
                            return parsed_bars, "yahoo"
        except Exception as e:
            logger.debug(f"[WARMUP YAHOO] Could not fetch {yf_interval} chart for {sym} ({ysym}): {e}")

        return None, "none"

    @staticmethod
    def _coerce_canonical_ohlcv_df(df: pl.DataFrame, sym: str) -> pl.DataFrame:
        """Casts any parquet OHLCV DataFrame cleanly to the canonical IST Float64 schema."""
        if "timestamp" not in df.columns:
            return pl.DataFrame()
        ts_dtype = df.schema.get("timestamp")
        if ts_dtype == pl.String:
            df = df.with_columns(pl.col("timestamp").str.to_datetime(strict=False))
        if isinstance(df.schema.get("timestamp"), pl.Datetime):
            if df.schema["timestamp"].time_zone is None:
                df = df.with_columns(
                    pl.col("timestamp").cast(pl.Datetime("us")).dt.replace_time_zone("Asia/Kolkata")
                )
            else:
                df = df.with_columns(
                    pl.col("timestamp").cast(pl.Datetime("us", time_zone=df.schema["timestamp"].time_zone)).dt.convert_time_zone("Asia/Kolkata")
                )

        exprs = [
            pl.col("timestamp"),
            (pl.col("tradingsymbol").cast(pl.String) if "tradingsymbol" in df.columns else pl.lit(sym).cast(pl.String).alias("tradingsymbol")),
            pl.col("open").cast(pl.Float64),
            pl.col("high").cast(pl.Float64),
            pl.col("low").cast(pl.Float64),
            pl.col("close").cast(pl.Float64),
            (pl.col("volume").cast(pl.Int64) if "volume" in df.columns else pl.lit(1, dtype=pl.Int64).alias("volume")),
            (pl.col("oi").cast(pl.Int64) if "oi" in df.columns else pl.lit(0, dtype=pl.Int64).alias("oi")),
        ]
        return df.select(exprs)

    def _persist_bars_parquet(
        self,
        sym: str,
        bars: Sequence[Dict[str, Any]],
        store_path: Path,
        suffix: str = "1m",
    ) -> Optional[Path]:
        """Persists bars to research_lab/data_store/<SYMBOL>_<suffix>.parquet using canonical Float64 schema."""
        if not bars or not store_path.exists():
            return None
        step_min = 5 if suffix == "5m" else 1
        norm = self._normalize_bars(bars, step_minutes=step_min)
        if not norm:
            return None

        clean_sym = sym.replace(":", "_").replace(" ", "_")
        parquet_target = store_path / f"{clean_sym}_{suffix}.parquet"
        new_df = pl.DataFrame(
            {
                "timestamp": [b["timestamp"] for b in norm],
                "tradingsymbol": [sym] * len(norm),
                "open": [float(b["open"]) for b in norm],
                "high": [float(b["high"]) for b in norm],
                "low": [float(b["low"]) for b in norm],
                "close": [float(b["close"]) for b in norm],
                "volume": [int(b["volume"]) for b in norm],
                "oi": [0] * len(norm),
            },
            strict=False,
        )
        new_df = self._coerce_canonical_ohlcv_df(new_df, sym)

        try:
            if parquet_target.exists():
                old_raw = pl.read_parquet(parquet_target)
                old_df = self._coerce_canonical_ohlcv_df(old_raw, sym)
                if len(old_df) > 0:
                    # Only merge existing archive if dates/prices share coherent recent range (avoid keeping stale dummy files)
                    last_old_ts = old_df["timestamp"].max()
                    first_new_ts = new_df["timestamp"].min()
                    if last_old_ts is not None and first_new_ts is not None and abs((first_new_ts - last_old_ts).days) <= 60:
                        combined = pl.concat([old_df, new_df], how="vertical")
                        new_df = combined.unique(subset=["timestamp"], keep="last").sort("timestamp")
            new_df.write_parquet(parquet_target)
            return parquet_target
        except Exception as e:
            logger.debug(f"[WARMUP] Could not write cached {suffix} parquet for {sym}: {e}")
            return None

    def hydrate_bars(
        self,
        sym: str,
        m1_bars: Optional[Sequence[Dict[str, Any]]] = None,
        m5_bars: Optional[Sequence[Dict[str, Any]]] = None,
        trade_date: Optional[date] = None,
        bars_count: Optional[int] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Hydrates streaming TimeframeStates, CandleHistory, VWAP, 09:15-09:30 ORH/ORL,
        14-day ADR, CPR, and 1m/5m/15m/30m/1H/2H/4H close waves from multi-day + today's intraday bars.
        """
        raw_primary = m1_bars or m5_bars
        if not raw_primary:
            return None

        raw_m1 = self._normalize_bars(m1_bars or [], step_minutes=1)
        raw_m5_direct = self._normalize_bars(m5_bars or [], step_minutes=5)
        raw_combined = raw_m1 or raw_m5_direct

        if raw_combined:
            self._cache_cpr_from_rows(sym, raw_combined)

        # Build bucketed M5 bars by resampling M1 bars first, then overlaying explicit M5 bars
        m5_buckets: Dict[datetime, Dict[str, Any]] = {}
        for b in raw_m1:
            b_start = self._bucket_start_minutes(b["timestamp"], 5)
            if b_start not in m5_buckets:
                m5_buckets[b_start] = {
                    "timestamp": b_start,
                    "open": b["open"],
                    "high": b["high"],
                    "low": b["low"],
                    "close": b["close"],
                    "volume": b["volume"],
                }
            else:
                bk = m5_buckets[b_start]
                bk["high"] = max(bk["high"], b["high"])
                bk["low"] = min(bk["low"], b["low"])
                bk["close"] = b["close"]
                bk["volume"] += b["volume"]
        for b in raw_m5_direct:
            b_start = self._bucket_start_minutes(b["timestamp"], 5)
            m5_buckets[b_start] = {
                "timestamp": b_start,
                "open": b["open"],
                "high": b["high"],
                "low": b["low"],
                "close": b["close"],
                "volume": b["volume"],
            }
        all_m5 = [m5_buckets[k] for k in sorted(m5_buckets.keys())]
        all_m1 = raw_m1

        indicator_bars = all_m5 if len(all_m5) >= 2 else raw_combined
        if bars_count is not None and bars_count > 0:
            eval_bars = raw_combined[-bars_count:]
        else:
            eval_bars = indicator_bars

        n_eval = len(eval_bars)
        if n_eval == 0:
            return None

        alpha_200 = 2.0 / (200 + 1)
        alpha_20 = 2.0 / (20 + 1)
        alpha_atr = 1.0 / 14.0

        ema_200 = float(eval_bars[0]["close"])
        ema_20 = float(eval_bars[0]["close"])
        atr_14 = float(max(0.05, eval_bars[0]["high"] - eval_bars[0]["low"]))
        prev_c = float(eval_bars[0]["close"])

        for bar in eval_bars[1:]:
            c = float(bar["close"])
            h = float(bar["high"])
            l = float(bar["low"])
            ema_200 = c * alpha_200 + ema_200 * (1.0 - alpha_200)
            ema_20 = c * alpha_20 + ema_20 * (1.0 - alpha_20)
            tr = max(h - l, abs(h - prev_c), abs(l - prev_c))
            atr_14 = atr_14 * (1.0 - alpha_atr) + tr * alpha_atr
            prev_c = c

        # Identify target trading session date to reconstruct ORH/ORL & session VWAP
        today_ist = trade_date or datetime.now(IST_TZ).date()
        available_dates = sorted({b["timestamp"].date() for b in raw_combined})
        session_date: Optional[date] = today_ist if today_ist in available_dates else (available_dates[-1] if available_dates else None)

        # Build time-of-day RVOL baselines from prior dates
        slot_vols: Dict[time, List[int]] = {}
        all_vols: List[int] = []
        for b in indicator_bars:
            v = int(b.get("volume", 1))
            all_vols.append(v)
            if session_date is None or b["timestamp"].date() < session_date:
                slot_vols.setdefault(b["timestamp"].time(), []).append(v)

        rvol_map: Dict[Any, float] = {
            slot: round(sum(vals) / len(vals), 1)
            for slot, vals in slot_vols.items()
            if vals
        }
        avg_vol = round(sum(all_vols) / len(all_vols), 1) if all_vols else 1000.0
        rvol_map["DEFAULT"] = avg_vol
        self._daily_rvol_baselines[sym] = rvol_map

        # Reconstruct true 09:15-09:30 IST ORH/ORL, session VWAP, session open, and M1 opening polarity
        or_bars_source = all_m1 if (all_m1 and session_date and any(b["timestamp"].date() == session_date for b in all_m1)) else all_m5
        session_bars = [
            b
            for b in or_bars_source
            if session_date is not None
            and b["timestamp"].date() == session_date
            and time(9, 15) <= b["timestamp"].time() <= time(15, 30)
        ]

        or_high: Optional[float] = None
        or_low: Optional[float] = None
        or_frozen = False
        vwap_pv = 0.0
        vwap_vol = 0.0
        session_open: Optional[float] = None

        if session_bars:
            session_open = round(float(session_bars[0]["open"]), 2)
            self._session_opens[(sym, session_date)] = session_open
            sess_hi = round(max(float(b["high"]) for b in session_bars), 2)
            sess_lo = round(min(float(b["low"]) for b in session_bars), 2)
            self._daily_high_low[(sym, session_date)] = (sess_hi, sess_lo)

            or_window_bars = [
                b for b in session_bars if time(9, 15) <= b["timestamp"].time() < time(9, 30)
            ]
            if or_window_bars:
                or_high = round(max(float(b["high"]) for b in or_window_bars), 2)
                or_low = round(min(float(b["low"]) for b in or_window_bars), 2)
                or_frozen = session_bars[-1]["timestamp"].time() >= time(9, 30)

            for b in session_bars:
                tp = (float(b["high"]) + float(b["low"]) + float(b["close"])) / 3.0
                vol = max(1, int(b.get("volume", 1)))
                vwap_pv += tp * vol
                vwap_vol += vol

            # Track 09:15-09:17 M1 polarities for 09:18 quick scalp unlock after restart
            m1_open_3 = [
                b
                for b in all_m1
                if session_date is not None
                and b["timestamp"].date() == session_date
                and time(9, 15) <= b["timestamp"].time() < time(9, 18)
            ]
            if m1_open_3:
                self._opening_bar_dirs[(sym, session_date)] = [
                    1 if b["close"] > b["open"] else (-1 if b["close"] < b["open"] else 0)
                    for b in m1_open_3[:3]
                ]

        # Hydrate CandleHistory across M1, M3, M5, M15 with accurate cumulative VWAP / EMA200 / ATR / RVOL
        def _build_tf_candles(src_bars: Sequence[Dict[str, Any]], tf: Timeframe, max_models: int = 60) -> List[Candle]:
            buckets: Dict[datetime, Dict[str, Any]] = {}
            for b in src_bars:
                b_ts = self._bucket_start_minutes(b["timestamp"], tf.minutes)
                if b_ts not in buckets:
                    buckets[b_ts] = dict(b, timestamp=b_ts)
                else:
                    bk = buckets[b_ts]
                    bk["high"] = max(bk["high"], b["high"])
                    bk["low"] = min(bk["low"], b["low"])
                    bk["close"] = b["close"]
                    bk["volume"] += b["volume"]
            sorted_ts = sorted(buckets.keys())[-300:]
            emit_from = max(0, len(sorted_ts) - max_models)
            out: List[Candle] = []
            c_ema200: Optional[float] = None
            c_atr: Optional[float] = None
            c_prev: Optional[float] = None
            c_date: Optional[date] = None
            c_vpv = 0.0
            c_vv = 0.0
            for idx_b, b_ts in enumerate(sorted_ts):
                b = buckets[b_ts]
                if c_date != b_ts.date():
                    c_date = b_ts.date()
                    c_vpv = 0.0
                    c_vv = 0.0
                tp = (b["high"] + b["low"] + b["close"]) / 3.0
                v = max(1, int(b["volume"]))
                c_vpv += tp * v
                c_vv += v
                c_ema200 = b["close"] if c_ema200 is None else round(b["close"] * alpha_200 + c_ema200 * (1.0 - alpha_200), 2)
                tr_v = (b["high"] - b["low"]) if c_prev is None else max(
                    b["high"] - b["low"], abs(b["high"] - c_prev), abs(b["low"] - c_prev)
                )
                c_atr = tr_v if c_atr is None else round(c_atr * (1.0 - alpha_atr) + tr_v * alpha_atr, 2)
                c_prev = b["close"]
                if idx_b < emit_from:
                    continue
                vwap_val = round(c_vpv / c_vv, 2) if c_vv > 0 else round(b["close"], 2)
                base_v = rvol_map.get(b_ts.time(), avg_vol)
                rvol_val = round(v / base_v, 2) if base_v > 0 else 1.0
                out.append(
                    Candle(
                        tradingsymbol=sym,
                        timeframe=tf,
                        timestamp_ist=b_ts + timedelta(minutes=tf.minutes),
                        open=round(b["open"], 2),
                        high=round(b["high"], 2),
                        low=round(b["low"], 2),
                        close=round(b["close"], 2),
                        volume=v,
                        vwap=vwap_val,
                        ema_200=c_ema200,
                        atr_14=c_atr,
                        rvol=rvol_val,
                    )
                )
            return out

        for tf in self.timeframes:
            src = all_m1 if (tf in (Timeframe.M1, Timeframe.M3) and all_m1) else all_m5
            if src:
                hist_candles = _build_tf_candles(src, tf, max_models=(60 if tf in (Timeframe.M1, Timeframe.M5) else 15))
                if hist_candles:
                    self.candle_history[(sym, tf)] = hist_candles
                    self._latest_closed_candles[(sym, tf)] = hist_candles[-1]

        # Seed multi-timeframe resampled close waves (1m, 5m, 15m, 30m, 1H, 2H, 4H) for instant MACD readiness
        htf_source = all_m1 or all_m5
        for interval_min in (1, 5, 15, 30, 60, 120, 240):
            src_list = all_m5 if (interval_min >= 5 and len(all_m5) >= len(htf_source) // 5) else htf_source
            buckets_close: Dict[datetime, float] = {}
            for b in src_list:
                b_ts = self._bucket_start_minutes(b["timestamp"], interval_min)
                buckets_close[b_ts] = float(b["close"])
            if buckets_close:
                ordered_ts = sorted(buckets_close.keys())[-300:]
                self._resampled_closes[(sym, interval_min)] = [buckets_close[t] for t in ordered_ts]

        # Seed TimeframeState across all timeframes
        for tf in self.timeframes:
            st = self.get_state(sym, tf)
            st.ema_200 = round(ema_200, 2)
            st.ema_20 = round(ema_20, 2)
            st.atr_14 = round(atr_14, 2)
            st.prev_close = round(prev_c, 2)
            st.rvol_baselines.update(rvol_map)
            if session_date is not None:
                st.current_trade_date = session_date
            if vwap_vol > 0:
                st.vwap_cum_pv = vwap_pv
                st.vwap_cum_vol = vwap_vol
            if or_high is not None and or_low is not None:
                st.or_high = or_high
                st.or_low = or_low
                st.or_frozen = or_frozen

        return {
            "ema_200": round(ema_200, 2),
            "ema_20": round(ema_20, 2),
            "atr_14": round(atr_14, 2),
            "prev_close": round(prev_c, 2),
            "adr_rupees": self._daily_adr_rupees.get(sym),
            "or_high": or_high,
            "or_low": or_low,
            "or_frozen": or_frozen,
            "session_open": session_open,
            "session_date": session_date.isoformat() if session_date else None,
            "session_vwap": round(vwap_pv / vwap_vol, 2) if vwap_vol > 0 else None,
            "bars_loaded": len(raw_combined[-bars_count:]) if bars_count else len(raw_combined),
        }

    def get_timeframe_closes(self, symbol: str, interval_min: int) -> List[float]:
        """Returns hydrated closing prices for 1m(1), 5m(5), 15m(15), 30m(30), 1H(60), 2H(120), or 4H(240)."""
        return list(self._resampled_closes.get((symbol, interval_min), []))

    def get_macd(self, symbol: str, interval_min: int) -> Any:
        """Computes MacdSnapshot immediately from hydrated multi-timeframe close history."""
        from trading_engine.strategy.nifty50_scalper import compute_macd

        return compute_macd(self._resampled_closes.get((symbol, interval_min), []))

    def warmup_from_parquet(
        self,
        symbols: Optional[List[str]] = None,
        data_dir: Optional[Path] = None,
        bars_count: int = 250,
        kite_client: Optional[Any] = None,
        instrument_sync: Optional[Any] = None,
        fetch_live_fallback: bool = True,
        trade_date: Optional[date] = None,
    ) -> Dict[str, Dict[str, Any]]:
        """
        Loads historical bars per symbol from research_lab/data_store/*.parquet
        with automatic live history fallback (via KiteConnect historical data or yfinance/Yahoo)
        for any missing instruments, warming EMA(200), EMA(20), ATR(14), ORH/ORL, VWAP, and 1m-4H closes.
        """
        store_path = data_dir or self.data_dir or (Path(__file__).resolve().parent.parent.parent / "research_lab" / "data_store")
        target_symbols = list(symbols) if symbols is not None else settings.get_tracked_symbols()
        sector_data = settings.load_sector_map()
        indices = list(sector_data.get("benchmark_indices", {}).keys())
        all_to_warm = list(dict.fromkeys(target_symbols + indices))

        warmed: Dict[str, Dict[str, Any]] = {}

        if not store_path.exists():
            logger.warning(f"[WARMUP] Historical data store directory not found: {store_path}. Falling back to live history...")
            if fetch_live_fallback:
                return self.warmup_from_live_history(
                    symbols=all_to_warm,
                    kite_client=kite_client,
                    instrument_sync=instrument_sync,
                    data_dir=store_path,
                    trade_date=trade_date,
                )
            return {}

        for sym in all_to_warm:
            clean = sym.replace(":", "_").replace(" ", "_")
            candidates_1m = [
                store_path / f"{sym}_1m.parquet",
                store_path / f"{clean}_1m.parquet",
                store_path / f"{sym.replace('-', '_')}_1m.parquet",
            ]
            candidates_5m = [
                store_path / f"{sym}_5m.parquet",
                store_path / f"{clean}_5m.parquet",
                store_path / f"{sym.replace('-', '_')}_5m.parquet",
            ]
            parquet_1m = next((f for f in candidates_1m if f.exists()), None)
            parquet_5m = next((f for f in candidates_5m if f.exists()), None)
            if parquet_1m is None and parquet_5m is None:
                continue

            try:
                m1_rows: List[Dict[str, Any]] = []
                m5_rows: List[Dict[str, Any]] = []
                if parquet_1m is not None:
                    try:
                        df1 = pl.read_parquet(parquet_1m, columns=["timestamp", "open", "high", "low", "close", "volume"])
                    except Exception:
                        try:
                            df1 = pl.read_parquet(parquet_1m, columns=["timestamp", "open", "high", "low", "close"])
                        except Exception:
                            df1 = pl.read_parquet(parquet_1m, columns=["close", "high", "low"])
                    if len(df1) > 0:
                        m1_rows = df1.tail(max(bars_count, 5250)).to_dicts()
                if parquet_5m is not None:
                    try:
                        df5 = pl.read_parquet(parquet_5m, columns=["timestamp", "open", "high", "low", "close", "volume"])
                        if len(df5) > 0:
                            m5_rows = df5.tail(max(bars_count, 1500)).to_dicts()
                    except Exception:
                        pass

                hydrated = self.hydrate_bars(
                    sym,
                    m1_bars=m1_rows,
                    m5_bars=m5_rows,
                    trade_date=trade_date,
                    bars_count=bars_count,
                )
                if hydrated:
                    hydrated["source"] = "parquet"
                    warmed[sym] = hydrated
            except Exception as e:
                name_ref = parquet_1m.name if parquet_1m else (parquet_5m.name if parquet_5m else sym)
                logger.warning(f"[WARMUP] Error warming up {sym} from {name_ref}: {e}")

        missing = [s for s in all_to_warm if s not in warmed]
        if missing and fetch_live_fallback:
            logger.info(f"[WARMUP] {len(missing)} instruments missing local parquet data. Initiating live history fallback...")
            live_warmed = self.warmup_from_live_history(
                symbols=missing,
                kite_client=kite_client,
                instrument_sync=instrument_sync,
                data_dir=store_path,
                trade_date=trade_date,
            )
            warmed.update(live_warmed)

        logger.info(f"[WARMUP COMPLETE] Pre-warmed indicators for {len(warmed)} instruments (Total requested: {len(all_to_warm)})")
        return warmed

    def warmup_from_live_history(
        self,
        symbols: List[str],
        kite_client: Optional[Any] = None,
        instrument_sync: Optional[Any] = None,
        days: int = 5,
        save_to_parquet: bool = True,
        data_dir: Optional[Path] = None,
        trade_date: Optional[date] = None,
    ) -> Dict[str, Dict[str, Any]]:
        """
        Fetches today's real intraday 1-minute ('minute') and 5-minute ('5minute') bars from 09:15 IST
        up to the current IST minute alongside the prior 5 trading days via KiteConnect or yfinance fallback,
        hydrates EMA(200), EMA(20), ATR(14), RVOL baselines, VWAP, ORH/ORL, and 1m-4H MACD close waves,
        and persists both M1 & M5 archives cleanly to research_lab/data_store/ (Float64 schema).
        """
        warmed: Dict[str, Dict[str, Any]] = {}
        if not symbols:
            return warmed

        days = max(5, days)
        logger.info(
            f"[LIVE HISTORY WARMUP] Fetching real M1+M5 intraday & {days}d baseline bars for {len(symbols)} instruments..."
        )

        now_ist = datetime.now(IST_TZ)
        if trade_date is not None and trade_date != now_ist.date():
            ref_end = datetime.combine(trade_date, time(15, 30), tzinfo=IST_TZ)
        else:
            ref_end = now_ist.replace(second=0, microsecond=0)

        from_dt = (ref_end - timedelta(days=days + 4)).replace(hour=9, minute=15, second=0, microsecond=0)
        to_dt = ref_end

        store_path = data_dir or self.data_dir or (Path(__file__).resolve().parent.parent.parent / "research_lab" / "data_store")
        if save_to_parquet:
            try:
                store_path.mkdir(parents=True, exist_ok=True)
            except Exception:
                pass

        def _fetch_for_symbol(sym: str) -> Tuple[str, Optional[List[Dict[str, Any]]], Optional[List[Dict[str, Any]]], str]:
            m1_raw, src1 = self._fetch_interval_bars(
                sym=sym,
                interval="minute",
                from_dt=from_dt,
                to_dt=to_dt,
                days=days,
                kite_client=kite_client,
                instrument_sync=instrument_sync,
            )
            m5_raw, src5 = self._fetch_interval_bars(
                sym=sym,
                interval="5minute",
                from_dt=from_dt,
                to_dt=to_dt,
                days=days,
                kite_client=kite_client,
                instrument_sync=instrument_sync,
            )
            src_label = src1 if src1 != "none" else src5
            return sym, m1_raw, m5_raw, src_label

        fetched_results: List[Tuple[str, Optional[List[Dict[str, Any]]], Optional[List[Dict[str, Any]]], str]] = []
        if len(symbols) > 3 and not os.getenv("PYTEST_CURRENT_TEST"):
            max_workers = 4 if kite_client is not None else 8
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                fetched_results = list(pool.map(_fetch_for_symbol, symbols))
        else:
            fetched_results = [_fetch_for_symbol(sym) for sym in symbols]

        for sym, m1_raw, m5_raw, src_label in fetched_results:
            if not m1_raw and not m5_raw:
                continue

            # Preserve exact count reported when raw bars include synthetic-timestamp rows
            raw_primary = m1_raw or m5_raw or []
            hydrated = self.hydrate_bars(
                sym,
                m1_bars=m1_raw,
                m5_bars=m5_raw,
                trade_date=trade_date,
            )
            if not hydrated:
                continue

            hydrated["bars_loaded"] = max(int(hydrated.get("bars_loaded", 0)), len(raw_primary))
            hydrated["source"] = "live_history"
            hydrated["data_source"] = src_label
            hydrated["m1_bars"] = len(m1_raw) if m1_raw else 0
            hydrated["m5_bars"] = len(m5_raw) if m5_raw else 0
            warmed[sym] = hydrated

            if save_to_parquet and store_path.exists():
                if raw_primary:
                    self._persist_bars_parquet(sym, raw_primary, store_path, suffix="1m")
                if m5_raw:
                    self._persist_bars_parquet(sym, m5_raw, store_path, suffix="5m")

        logger.info(f"[LIVE HISTORY COMPLETE] Pre-warmed & persisted {len(warmed)} instruments via live history")
        return warmed

    def _get_bucket_start_time(self, dt: datetime, timeframe: Timeframe) -> datetime:
        """
        Calculates IST market-aligned candle bucket start time.
        09:15 is the reference market open anchor.
        """
        dt_ist = dt.astimezone(IST_TZ) if dt.tzinfo else dt.replace(tzinfo=IST_TZ)
        mins_step = timeframe.minutes

        if mins_step == 1:
            return dt_ist.replace(second=0, microsecond=0)

        # Anchor to 09:15:00
        ref_minute = 15
        total_mins_since_midnight = dt_ist.hour * 60 + dt_ist.minute
        open_mins = 9 * 60 + ref_minute

        if total_mins_since_midnight < open_mins:
            # Pre-market: anchor to standard minute modulo
            bucket_min = (dt_ist.minute // mins_step) * mins_step
            return dt_ist.replace(minute=bucket_min, second=0, microsecond=0)

        elapsed = total_mins_since_midnight - open_mins
        bucket_index = elapsed // mins_step
        bucket_total_mins = open_mins + bucket_index * mins_step

        b_hour = bucket_total_mins // 60
        b_min = bucket_total_mins % 60
        return dt_ist.replace(hour=b_hour, minute=b_min, second=0, microsecond=0)

    async def on_tick_event(self, event: TickEvent) -> None:
        """Async event bus listener for TickEvent."""
        await self.process_tick(event.tick)

    async def process_tick(self, tick: Tick) -> List[CandleCloseEvent]:
        """
        Processes a Level-1 tick across all subscribed timeframes.
        Returns list of CandleCloseEvents emitted due to bar rollovers.
        """
        symbol = tick.tradingsymbol
        dt_ist = tick.timestamp_ist
        if dt_ist.tzinfo is None:
            dt_ist = dt_ist.replace(tzinfo=IST_TZ)
        else:
            dt_ist = dt_ist.astimezone(IST_TZ)

        if dt_ist.time() >= time(9, 15) and tick.ltp > 0:
            hl_key = (symbol, dt_ist.date())
            prev_hl = self._daily_high_low.get(hl_key)
            if prev_hl is None:
                self._daily_high_low[hl_key] = (float(tick.ltp), float(tick.ltp))
            else:
                self._daily_high_low[hl_key] = (max(prev_hl[0], float(tick.ltp)), min(prev_hl[1], float(tick.ltp)))

        # Calculate incremental tick volume
        last_cum_vol = self._last_tick_volumes.get(symbol)
        if last_cum_vol is not None and tick.volume >= last_cum_vol:
            tick_incremental_vol = tick.volume - last_cum_vol
        else:
            tick_incremental_vol = max(1, tick.volume if tick.volume > 0 else 1)
        self._last_tick_volumes[symbol] = tick.volume

        closed_events: List[CandleCloseEvent] = []

        for tf in self.timeframes:
            state = self.get_state(symbol, tf)
            bucket_start = self._get_bucket_start_time(dt_ist, tf)

            # Check if previous bar closed (rollover)
            if state.current_bucket_start is not None and bucket_start > state.current_bucket_start:
                # Finalize closed bar
                closed_candle = self._finalize_candle(state)
                close_event = CandleCloseEvent(candle=closed_candle)
                closed_events.append(close_event)
                self._latest_closed_candles[(symbol, tf)] = closed_candle
                hist = self.candle_history.setdefault((symbol, tf), [])
                hist.append(closed_candle)
                if len(hist) > 300:
                    del hist[:-300]

                # Publish onto EventBus immediately
                await self.bus.publish(close_event)

                # Initialize new bar
                state.current_bucket_start = bucket_start
                state.open = tick.ltp
                state.high = tick.ltp
                state.low = tick.ltp
                state.close = tick.ltp
                state.volume = tick_incremental_vol
                state.ticks_count = 1
            elif state.current_bucket_start is None:
                # First bar
                state.current_bucket_start = bucket_start
                state.open = tick.ltp
                state.high = tick.ltp
                state.low = tick.ltp
                state.close = tick.ltp
                state.volume = tick_incremental_vol
                state.ticks_count = 1
            else:
                # Update ongoing bar
                state.high = max(state.high, tick.ltp)
                state.low = min(state.low, tick.ltp)
                state.close = tick.ltp
                state.volume += tick_incremental_vol
                state.ticks_count += 1

            # Update Opening Range (09:15 - 09:30)
            self._update_opening_range(state, dt_ist, tick.ltp)

        return closed_events

    async def finalize_active_candles(self) -> List[CandleCloseEvent]:
        """
        Finalizes and publishes any active ongoing candles across all tracked states.
        Useful at the end of session replays or trading day square-offs.
        """
        closed_events: List[CandleCloseEvent] = []
        for (symbol, tf), state in list(self._states.items()):
            if state.current_bucket_start is not None and state.ticks_count > 0:
                closed_candle = self._finalize_candle(state)
                close_event = CandleCloseEvent(candle=closed_candle)
                closed_events.append(close_event)
                self._latest_closed_candles[(symbol, tf)] = closed_candle
                await self.bus.publish(close_event)
                state.current_bucket_start = None
                state.ticks_count = 0
        return closed_events

    def _finalize_candle(self, state: TimeframeState) -> Candle:
        """Finalizes closed bar and updates streaming technical indicators."""
        bar_close_time = state.current_bucket_start + timedelta(minutes=state.timeframe.minutes)
        trade_date = bar_close_time.date()

        # 1. VWAP Reset & Accumulation
        if state.current_trade_date != trade_date:
            state.current_trade_date = trade_date
            state.vwap_cum_pv = 0.0
            state.vwap_cum_vol = 0.0
            state.or_high = None
            state.or_low = None
            state.or_frozen = False

        typical_price = (state.high + state.low + state.close) / 3.0
        bar_vol = max(1, state.volume)
        state.vwap_cum_pv += typical_price * bar_vol
        state.vwap_cum_vol += bar_vol
        vwap = round(state.vwap_cum_pv / state.vwap_cum_vol, 2)

        # 2. Incremental EMA(200)
        alpha_200 = 2.0 / (200 + 1)
        if state.ema_200 is None:
            state.ema_200 = state.close
        else:
            state.ema_200 = round(state.close * alpha_200 + state.ema_200 * (1.0 - alpha_200), 2)

        # 3. Incremental EMA(20)
        alpha_20 = 2.0 / (20 + 1)
        if state.ema_20 is None:
            state.ema_20 = state.close
        else:
            state.ema_20 = round(state.close * alpha_20 + state.ema_20 * (1.0 - alpha_20), 2)

        # 4. Wilder's ATR(14)
        if state.prev_close is None:
            tr = state.high - state.low
        else:
            tr = max(
                state.high - state.low,
                abs(state.high - state.prev_close),
                abs(state.low - state.prev_close),
            )
        state.prev_close = state.close

        alpha_atr = 1.0 / 14.0
        state.atr_14 = round(state.atr_14 * (1.0 - alpha_atr) + tr * alpha_atr, 2)

        # 5. Time-of-Day RVOL
        slot_time = state.current_bucket_start.time()
        baseline_vol = state.rvol_baselines.get(slot_time, 50_000.0)
        rvol = round(bar_vol / baseline_vol, 2) if baseline_vol > 0 else 1.0

        return Candle(
            tradingsymbol=state.symbol,
            timeframe=state.timeframe,
            timestamp_ist=bar_close_time,
            open=round(state.open, 2),
            high=round(state.high, 2),
            low=round(state.low, 2),
            close=round(state.close, 2),
            volume=bar_vol,
            vwap=vwap,
            ema_200=state.ema_200,
            atr_14=state.atr_14,
            rvol=rvol,
        )

    def _update_opening_range(self, state: TimeframeState, dt: datetime, price: float) -> None:
        """Tracks the 09:15-09:30 Opening Range High and Low, locking it after 09:30."""
        bar_time = dt.time()
        if bar_time < time(9, 15):
            return

        if bar_time <= time(9, 30):
            if state.or_high is None or price > state.or_high:
                state.or_high = price
            if state.or_low is None or price < state.or_low:
                state.or_low = price
        else:
            state.or_frozen = True

    def get_latest_candle(self, symbol: str, timeframe: Timeframe) -> Optional[Candle]:
        """Returns the most recent finalized candle for an instrument."""
        return self._latest_closed_candles.get((symbol, timeframe))

    def get_opening_range(self, symbol: str) -> Tuple[Optional[float], Optional[float]]:
        """Returns current Opening Range (OR_High, OR_Low) for symbol."""
        state = self.get_state(symbol, Timeframe.M1)
        return state.or_high, state.or_low

    @staticmethod
    def compute_cpr_levels(high: float, low: float, close: float) -> Dict[str, float]:
        """Computes daily Central Pivot Range (TC, Pivot, BC) from prior day High/Low/Close."""
        pivot = (float(high) + float(low) + float(close)) / 3.0
        bc_raw = (float(high) + float(low)) / 2.0
        tc_raw = 2.0 * pivot - bc_raw
        return {
            "tc": round(max(tc_raw, bc_raw), 2),
            "pivot": round(pivot, 2),
            "bc": round(min(tc_raw, bc_raw), 2),
        }

    def _cache_cpr_from_rows(self, symbol: str, rows: List[Dict[str, Any]]) -> Optional[Dict[str, float]]:
        """Extracts the previous completed IST session High/Low/Close from rows and caches daily CPR."""
        if not rows:
            return None

        by_date: Dict[date, List[Tuple[datetime, float, float, float]]] = {}
        for row in rows:
            raw_ts = row.get("timestamp") or row.get("date") or row.get("datetime") or row.get("timestamp_ist")
            if isinstance(raw_ts, str):
                try:
                    dt = datetime.fromisoformat(raw_ts)
                except Exception:
                    continue
            elif isinstance(raw_ts, datetime):
                dt = raw_ts
            elif isinstance(raw_ts, (int, float)):
                dt = datetime.fromtimestamp(raw_ts, tz=IST_TZ)
            else:
                continue

            dt_ist = dt.replace(tzinfo=IST_TZ) if dt.tzinfo is None else dt.astimezone(IST_TZ)
            hi = float(row.get("high") or 0.0)
            lo = float(row.get("low") or 0.0)
            cl = float(row.get("close") or 0.0)
            if hi > 0 and lo > 0 and cl > 0:
                by_date.setdefault(dt_ist.date(), []).append((dt_ist, hi, lo, cl))

        if not by_date:
            return None

        dates = sorted(by_date.keys())
        today_ist = datetime.now(IST_TZ).date()
        prior_to_today = [d for d in dates if d < today_ist]

        # Cache 14-day Average Daily Range (High - Low) in INR
        adr_dates = prior_to_today[-14:] if prior_to_today else dates[-14:]
        day_ranges = [
            max(item[1] for item in by_date[d]) - min(item[2] for item in by_date[d])
            for d in adr_dates
            if by_date.get(d)
        ]
        if day_ranges:
            avg_adr = round(sum(day_ranges) / len(day_ranges), 2)
            if avg_adr > 0:
                self._daily_adr_rupees[symbol] = avg_adr

        if today_ist in by_date and prior_to_today:
            target_date = prior_to_today[-1]
        elif prior_to_today and (today_ist - prior_to_today[-1]).days <= 4:
            # Before market open (no bars yet today), most recent completed trading session is yesterday
            target_date = prior_to_today[-1]
        elif len(dates) >= 2:
            target_date = dates[-2]
        else:
            target_date = dates[-1]

        prev_bars = sorted(by_date[target_date], key=lambda item: item[0])
        prev_high = max(item[1] for item in prev_bars)
        prev_low = min(item[2] for item in prev_bars)
        prev_close = prev_bars[-1][3]
        cpr = self.compute_cpr_levels(prev_high, prev_low, prev_close)
        self._daily_cpr[symbol] = cpr
        return cpr

    def get_daily_adr_rupees(self, symbol: str) -> Optional[float]:
        """Returns cached 14-day Average Daily Range (INR) for an instrument if warmed up."""
        return self._daily_adr_rupees.get(symbol)

    def get_today_high_low(self, symbol: str, trade_date: Optional[date] = None) -> Optional[Tuple[float, float]]:
        """Returns reconstructed (today_high, today_low) for `symbol` on `trade_date` (or latest hydrated session)."""
        target_d = trade_date or datetime.now(IST_TZ).date()
        return self._daily_high_low.get((symbol, target_d))

    def get_daily_cpr(
        self,
        symbol: str,
        kite_client: Optional[Any] = None,
        instrument_sync: Optional[Any] = None,
    ) -> Optional[Dict[str, float]]:
        """Returns cached daily CPR {tc, pivot, bc}, resolving from multi-day history/parquet/Kite if needed."""
        if symbol in self._daily_cpr:
            return self._daily_cpr[symbol]

        # Check combined multi-timeframe cached candle history first (takes precedence over stale disk parquet)
        combined_rows: List[Dict[str, Any]] = []
        for tf in (Timeframe.M5, Timeframe.M15, Timeframe.M3, Timeframe.M1):
            for b in self.candle_history.get((symbol, tf), []):
                combined_rows.append(
                    {
                        "timestamp": b.timestamp_ist,
                        "high": b.high,
                        "low": b.low,
                        "close": b.close,
                    }
                )
        if combined_rows:
            combined_dates = {
                (r["timestamp"].astimezone(IST_TZ).date() if r["timestamp"].tzinfo else r["timestamp"].date())
                for r in combined_rows
            }
            if len(combined_dates) >= 2:
                cpr = self._cache_cpr_from_rows(symbol, combined_rows)
                if cpr:
                    return cpr

        # Check local parquet archive
        store_path = Path(__file__).resolve().parent.parent.parent / "research_lab" / "data_store"
        clean_sym = symbol.replace(":", "_").replace(" ", "_")
        candidates = [
            store_path / f"{clean_sym}_1m.parquet",
            store_path / f"{symbol}_1m.parquet",
            store_path / f"{symbol.replace('-', '_')}_1m.parquet",
        ]
        parquet_file = next((f for f in candidates if f.exists()), None)
        if parquet_file is not None:
            try:
                df = pl.read_parquet(parquet_file).tail(1000)
                cpr = self._cache_cpr_from_rows(symbol, df.to_dicts())
                if cpr:
                    return cpr
            except Exception:
                pass

        # Fallback to Kite daily historical data if authenticated
        if kite_client is not None and instrument_sync is not None and hasattr(kite_client, "historical_data"):
            tok = instrument_sync.get_token(symbol)
            if tok:
                try:
                    now_ist = datetime.now(IST_TZ)
                    recs = kite_client.historical_data(
                        instrument_token=tok,
                        from_date=(now_ist - timedelta(days=10)).date(),
                        to_date=now_ist.date(),
                        interval="day",
                    )
                    if recs:
                        cpr = self._cache_cpr_from_rows(symbol, recs)
                        if cpr:
                            return cpr
                except Exception:
                    pass

        return None

    def get_candles_for_symbol(
        self,
        symbol: str,
        timeframe: Timeframe = Timeframe.M5,
        limit: int = 150,
        kite_client: Optional[Any] = None,
        instrument_sync: Optional[Any] = None,
    ) -> List[Candle]:
        """
        Returns sorted intraday candles for `(symbol, timeframe)` combining historical Parquet/API
        lookback across both previous and current IST sessions with live aggregated bars.
        """
        live_bars = list(self.candle_history.get((symbol, timeframe), []))
        live_dates = {
            (b.timestamp_ist.astimezone(IST_TZ).date() if b.timestamp_ist.tzinfo else b.timestamp_ist.date())
            for b in live_bars
        }
        if len(live_bars) >= limit and len(live_dates) >= 2:
            self._cache_cpr_from_rows(
                symbol,
                [{"timestamp": b.timestamp_ist, "high": b.high, "low": b.low, "close": b.close} for b in live_bars],
            )
            return live_bars[-limit:]

        historical_bars: List[Candle] = []
        store_path = Path(__file__).resolve().parent.parent.parent / "research_lab" / "data_store"
        clean_sym = symbol.replace(":", "_").replace(" ", "_")
        candidates = [
            store_path / f"{clean_sym}_1m.parquet",
            store_path / f"{symbol}_1m.parquet",
            store_path / f"{symbol.replace('-', '_')}_1m.parquet",
        ]
        parquet_file = next((f for f in candidates if f.exists()), None)

        raw_1m_rows: List[Dict[str, Any]] = []
        if parquet_file is not None:
            try:
                # Ensure >= 2 full NSE sessions (at least 900 1m rows) so prior-day H/L/C for CPR is always loaded
                df = pl.read_parquet(parquet_file).tail(max(limit * timeframe.minutes, 900))
                raw_1m_rows = df.to_dicts()
            except Exception as e:
                logger.debug(f"[CANDLES API] Failed reading parquet {parquet_file}: {e}")

        # Live Kite / Yahoo intraday fallback if parquet has no data
        if not raw_1m_rows:
            if kite_client is not None and instrument_sync is not None:
                tok = instrument_sync.get_token(symbol)
                if tok:
                    try:
                        now_ist = datetime.now(IST_TZ)
                        interval = f"{timeframe.minutes}minute" if timeframe.minutes > 1 else "minute"
                        recs = kite_client.historical_data(
                            instrument_token=tok,
                            from_date=(now_ist - timedelta(days=5)).date(),
                            to_date=now_ist.date(),
                            interval=interval,
                        )
                        for r in recs or []:
                            raw_1m_rows.append({
                                "timestamp": r.get("date") or r.get("timestamp"),
                                "open": float(r["open"]),
                                "high": float(r["high"]),
                                "low": float(r["low"]),
                                "close": float(r["close"]),
                                "volume": int(r.get("volume", 1)),
                            })
                    except Exception as e:
                        logger.debug(f"[CANDLES API] Kite historical skipped for {symbol}: {e}")

        if raw_1m_rows:
            # Bucket rows into target timeframe
            buckets: Dict[datetime, Dict[str, Any]] = {}
            for row in raw_1m_rows:
                raw_ts = row.get("timestamp") or row.get("date")
                if isinstance(raw_ts, str):
                    try:
                        dt = datetime.fromisoformat(raw_ts)
                    except Exception:
                        continue
                elif isinstance(raw_ts, datetime):
                    dt = raw_ts
                else:
                    continue
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=IST_TZ)
                else:
                    dt = dt.astimezone(IST_TZ)

                b_start = self._get_bucket_start_time(dt, timeframe)
                op = float(row.get("open", row.get("close", 0.0)))
                hi = float(row.get("high", op))
                lo = float(row.get("low", op))
                cl = float(row.get("close", op))
                vol = int(row.get("volume", 1))
                if cl <= 0 or op <= 0:
                    continue
                if b_start not in buckets:
                    buckets[b_start] = {
                        "open": op,
                        "high": hi,
                        "low": lo,
                        "close": cl,
                        "volume": max(1, vol),
                    }
                else:
                    b = buckets[b_start]
                    b["high"] = max(b["high"], hi)
                    b["low"] = min(b["low"], lo)
                    b["close"] = cl
                    b["volume"] += max(0, vol)

            sorted_times = sorted(buckets.keys())
            ema_200: Optional[float] = None
            alpha_200 = 2.0 / 201.0
            vwap_pv = 0.0
            vwap_v = 0.0
            cur_date: Optional[date] = None

            for b_ts in sorted_times[-limit:]:
                b = buckets[b_ts]
                if cur_date != b_ts.date():
                    cur_date = b_ts.date()
                    vwap_pv = 0.0
                    vwap_v = 0.0
                tp = (b["high"] + b["low"] + b["close"]) / 3.0
                v = max(1, b["volume"])
                vwap_pv += tp * v
                vwap_v += v
                vwap_val = round(vwap_pv / vwap_v, 2)
                ema_200 = b["close"] if ema_200 is None else round(b["close"] * alpha_200 + ema_200 * (1.0 - alpha_200), 2)

                historical_bars.append(
                    Candle(
                        tradingsymbol=symbol,
                        timeframe=timeframe,
                        timestamp_ist=b_ts + timedelta(minutes=timeframe.minutes),
                        open=round(b["open"], 2),
                        high=round(b["high"], 2),
                        low=round(b["low"], 2),
                        close=round(b["close"], 2),
                        volume=v,
                        vwap=vwap_val,
                        ema_200=ema_200,
                        atr_14=round(max(0.05, b["high"] - b["low"]), 2),
                        rvol=1.0,
                    )
                )

        # Discard stale cached historical bars > 14 days older than live bars so synthetic archives never pollute live charts
        if historical_bars and live_bars:
            oldest_live_date = min(
                (b.timestamp_ist.astimezone(IST_TZ).date() if b.timestamp_ist.tzinfo else b.timestamp_ist.date())
                for b in live_bars
            )
            historical_bars = [
                hb
                for hb in historical_bars
                if abs(
                    (
                        oldest_live_date
                        - (hb.timestamp_ist.astimezone(IST_TZ).date() if hb.timestamp_ist.tzinfo else hb.timestamp_ist.date())
                    ).days
                )
                <= 14
            ]

        # Merge live session bars cleanly over historical bars by timestamp
        merged: Dict[datetime, Candle] = {c.timestamp_ist: c for c in historical_bars}
        for lc in live_bars:
            merged[lc.timestamp_ist] = lc

        # Also include ongoing partial bar if active ticks exist
        st = self._states.get((symbol, timeframe))
        if st is not None and st.current_bucket_start is not None and st.close > 0:
            partial_ts = st.current_bucket_start + timedelta(minutes=timeframe.minutes)
            tp = (st.high + st.low + st.close) / 3.0
            p_vol = max(1, st.volume)
            p_vwap = round(
                (st.vwap_cum_pv + tp * p_vol) / (st.vwap_cum_vol + p_vol), 2
            ) if (st.vwap_cum_vol + p_vol) > 0 else round(st.close, 2)
            merged[partial_ts] = Candle(
                tradingsymbol=symbol,
                timeframe=timeframe,
                timestamp_ist=partial_ts,
                open=round(st.open, 2),
                high=round(st.high, 2),
                low=round(st.low, 2),
                close=round(st.close, 2),
                volume=p_vol,
                vwap=p_vwap,
                ema_200=round(st.ema_200 or st.close, 2),
                atr_14=round(st.atr_14, 2),
                rvol=1.0,
            )

        ordered = [merged[k] for k in sorted(merged.keys())]
        ordered_dates = {
            (b.timestamp_ist.astimezone(IST_TZ).date() if b.timestamp_ist.tzinfo else b.timestamp_ist.date())
            for b in ordered
        }
        if symbol not in self._daily_cpr and len(ordered_dates) >= 2:
            self._cache_cpr_from_rows(
                symbol,
                [{"timestamp": b.timestamp_ist, "high": b.high, "low": b.low, "close": b.close} for b in ordered],
            )
        return ordered[-limit:]
