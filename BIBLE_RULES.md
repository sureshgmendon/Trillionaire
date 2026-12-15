# Trillionaire Base Bible Rulebook (`BIBLE_RULES.md`)

This document defines the non-negotiable trading, risk, and architecture invariants for the Trillionaire Quantitative Trading Engine. Every code change, runtime override, and git push is automatically audited against these rules by `scripts/check_bible_rules.py`, `.githooks/pre-push`, and the 24/7 runtime `BibleWatchdog`.

If any proposed code or configuration change conflicts with a rule below, **STOP and ask the operator for explicit written approval before modifying or pushing.**

---

## Core Invariants

### R1 — Minimum Entry Confidence Floor (`>= 60%`)
- No new intraday position may ever be entered below `min_entry_confidence` (default `0.60` / `60%`, never `< 60%` by default).
- `compute_trade_confidence(..., is_entry=True)` strictly clamps initial entry confidence to `[0.50, 1.00]`, and `LiveStrategyRunner`, `Nifty50Scalper`, `PortfolioRiskGatekeeper`, and `OrderManager` enforce `min_entry_confidence` (`0.60`) before submitting any order.
- After an entry fills, live open-position recalculation (`is_entry=False`) may drop dynamically below `50%` when `30m`/`1H` MACD, EMA20 slope, or CPR alignment deteriorate.

### R2 — Universal `80%+` (`HIGH`) Conviction Protection Across All Strategies
- Every signal across `TrendMomentumStrategy`, `MeanReversionStrategy`, `HighRvolBreakoutStrategy`, `MORNING_GAP_FILL`, and `Nifty50Scalper` is scored by `compute_trade_confidence` and attaches `confidence` + `confidence_breakdown` to `Signal`, `Order`, `Position`, and `ClosedTrade`.
- Positions at or above `high_confidence_threshold` (default `0.80` / `80%`) **MUST**:
  - Skip `+1R` `50%` partial profit booking (`execute_partial_booking`) so `100%` of shares ride to Target.
  - Skip `EARLY_TREND_EXIT` in `LiveStrategyRunner`.
  - Be exempt from ALL `PROFIT_LOCK` exits and trailing profit-lock cutoffs (`flatten_all_positions`, `exit_position`, `evaluate_profit_trade_manager`, and halfway SL trailing), leaving only protective OCO Stop-Loss, Target, emergency kill switch, and `15:10 IST` square-off active.

### R3 — Clean Watchlist & Price Bounds (`₹750 – ₹1,00,000`)
- Default tradable price bounds in `config/settings.py` are `min_trade_price = 750.0` (`min_stock_price = 750.0`) and `max_trade_price = 100000.0` (`max_stock_price = 100000.0`) so large-cap leaders (`> ₹7,000`) are never silently choked.
- Universe config (`config/sector_map.yaml` and `research_lab/artifacts/stock_profiles.json`) maintains the clean `>= ₹750` stock list without sub-₹750 names (`ITC`, `ONGC`, `GAIL`, `PNB`, `PETRONET`, `NTPC`, `NHPC`, etc.).

### R4 — Daily Trade Capacity & Slot Limits
- Default `max_daily_trades` in `config/settings.py` must remain `>= 15` (default `20`, or `0` for unlimited) and `max_positions >= 5` so valid multi-strategy opportunities are not choked mid-session.

### R5 — Independent Live UI Toggles & Runtime Persistence
- All **5 Strategies** (`Trend Momentum`, `Mean Reversion`, `High-Volume Breakout`, `Morning Gap-Fill`, `Quick Scalp`) and **5 Safety Boosters** (`Profit-Only Watcher`, `50% Partial Booking`, `Early Trend Exit`, `Lunch Volume Filter`, `AI Chart Trap Check`) must remain independently toggleable in **Settings & Keys → Rules & Strategies**, checked live on every candle close, and persisted via `research_lab/artifacts/runtime_rules.json` without editing code or `.env`.

### Rule Audit Sync Invariant (`config/master_rules.yaml`)
- All active Master Rules (`M01`–`M30+`) are defined in a single source of truth at [`config/master_rules.yaml`](config/master_rules.yaml) and loaded dynamically by `BibleWatchdog`, `GET /api/v1/watchdog/violations`, and the Excel `Rule Audit` worksheet.
- Whenever any commit modifies trading rules, risk thresholds, entry/exit gates, or strategy limits in `trading_engine/` or `config/settings.py`, it **MUST** also update the corresponding rule entry (or add a new `M31+` rule entry) in `config/master_rules.yaml` and `BIBLE_RULES.md`.
- Highlights synced in `config/master_rules.yaml`: `M27` (`< 40%` live confidence immediate `CONFIDENCE_STOP` exit), `M28` (dynamic `80%+` live-confidence ride-to-target), `M29` (`1.5x` sizing & notional cap on `80%+` entries), `M30` (`₹20.00` max target cap on `> ₹50` ADR movers), `M31` (`PAIR_TRADING` linked twin-leg execution sharing 1 slot and atomic closeout), `M32` (customizable 10-clue confidence builders across non-scalp strategies), and `M33` (`DEEP_STOCK_FORECAST` opt-in Deep Lab strategy).
