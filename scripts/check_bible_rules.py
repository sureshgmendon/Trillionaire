#!/usr/bin/env python3
"""
Trillionaire Base Bible Conflict Gatekeeper (`scripts/check_bible_rules.py`)
Audits repository code, defaults, and persisted runtime configuration against BIBLE_RULES.md.
Exits 0 cleanly when compliant; exits 1 with plain-English violation details on conflict.
"""

from __future__ import annotations

import argparse
import ast
import json
from pathlib import Path
import sys
from typing import Any, Dict, List


FORBIDDEN_SUB750_SYMBOLS = {"ITC", "ONGC", "GAIL", "PNB", "PETRONET", "NTPC", "NHPC"}


def _extract_settings_defaults(settings_py: Path) -> Dict[str, Any]:
    """Parses Field(default=...) values directly from Settings class AST without side effects."""
    defaults: Dict[str, Any] = {}
    tree = ast.parse(settings_py.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "Settings":
            for stmt in node.body:
                if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                    field_name = stmt.target.id
                    call = stmt.value
                    if isinstance(call, ast.Call):
                        for kw in call.keywords:
                            if kw.arg == "default":
                                try:
                                    defaults[field_name] = ast.literal_eval(kw.value)
                                except Exception:
                                    pass
    return defaults


def audit_bible_rules(repo_root: Path) -> List[str]:
    """Audits BIBLE_RULES.md invariants R1-R5 and returns plain-English violations."""
    violations: List[str] = []

    settings_py = repo_root / "config" / "settings.py"
    if not settings_py.exists():
        return [f"Missing required config file: {settings_py}"]

    defaults = _extract_settings_defaults(settings_py)

    # R1: Minimum Entry Confidence >= 50%
    min_conf = float(defaults.get("min_entry_confidence", 0.0))
    if min_conf < 0.50:
        violations.append(
            f"[R1 CONFLICT] config/settings.py min_entry_confidence={min_conf} is below mandatory Base Bible floor 0.50 (50%)."
        )

    confidence_py = repo_root / "trading_engine" / "strategy" / "confidence.py"
    if not confidence_py.exists():
        violations.append(f"[R1 CONFLICT] Missing confidence engine: {confidence_py}")
    else:
        conf_txt = confidence_py.read_text(encoding="utf-8")
        if "is_entry" not in conf_txt or "min_floor = 50" not in conf_txt:
            violations.append(
                "[R1 CONFLICT] trading_engine/strategy/confidence.py must enforce 50% floor clamp for is_entry=True."
            )

    # R2: Universal 80%+ High-Confidence Protection
    high_thresh = float(defaults.get("high_confidence_threshold", 0.0))
    if high_thresh < 0.80:
        violations.append(
            f"[R2 CONFLICT] config/settings.py high_confidence_threshold={high_thresh} is below Base Bible threshold 0.80 (80%)."
        )

    om_py = repo_root / "trading_engine" / "execution" / "order_manager.py"
    if om_py.exists():
        om_txt = om_py.read_text(encoding="utf-8")
        for required_token in ("PROFIT_LOCK", "execute_partial_booking", "evaluate_profit_trade_manager", "high_confidence_threshold"):
            if required_token not in om_txt:
                violations.append(
                    f"[R2 CONFLICT] trading_engine/execution/order_manager.py missing high-confidence protection guard '{required_token}'."
                )

    # R3: Watchlist Price Range >= 750 and >= 100,000 ceiling + clean >=750 universe
    min_tp = float(defaults.get("min_trade_price", 0.0))
    max_tp = float(defaults.get("max_trade_price", 0.0))
    if min_tp != 750.0 or max_tp < 100000.0:
        violations.append(
            f"[R3 CONFLICT] config/settings.py price bounds (min_trade_price={min_tp}, max_trade_price={max_tp}) "
            "must cover Rs.750.0 to Rs.100000.0."
        )

    profiles_path = repo_root / "research_lab" / "artifacts" / "stock_profiles.json"
    if profiles_path.exists():
        try:
            profs = json.loads(profiles_path.read_text(encoding="utf-8"))
            syms = {p.get("tradingsymbol") for p in profs if p.get("is_active", True)}
            bad_syms = sorted(syms & FORBIDDEN_SUB750_SYMBOLS)
            if bad_syms:
                violations.append(
                    f"[R3 CONFLICT] Active universe in stock_profiles.json contains sub-Rs.750 stocks: {', '.join(bad_syms)}"
                )
        except Exception as exc:
            violations.append(f"[R3 CONFLICT] Failed parsing stock_profiles.json: {exc}")

    # R4: Daily trade cap >= 15 (or 0=unlimited) & max_positions >= 5
    max_daily = defaults.get("max_daily_trades")
    if max_daily is None or (int(max_daily) != 0 and int(max_daily) < 15):
        violations.append(
            f"[R4 CONFLICT] config/settings.py max_daily_trades={max_daily} conflicts with Base Bible (>= 15 or 0=unlimited)."
        )
    max_pos = defaults.get("max_positions")
    if max_pos is None or int(max_pos) < 5:
        violations.append(
            f"[R4 CONFLICT] config/settings.py max_positions={max_pos} conflicts with Base Bible (>= 5 concurrent positions)."
        )

    # R5: All 5 strategy switches must exist
    required_flags = (
        "enable_trend_strategy",
        "enable_mean_reversion_strategy",
        "enable_rvol_breakout_strategy",
        "enable_gap_fill_strategy",
        "enable_nifty50_scalp",
        "enable_profit_trade_manager",
        "enable_partial_booking",
        "enable_early_trend_exit",
        "enable_lunch_volume_filter",
        "enable_vision_filter",
    )
    missing_flags = [f for f in required_flags if f not in defaults]
    if missing_flags:
        violations.append(
            f"[R5 CONFLICT] config/settings.py is missing required toggle fields: {', '.join(missing_flags)}"
        )

    # Also validate persisted runtime_rules.json if present
    runtime_rules_path = repo_root / "research_lab" / "artifacts" / "runtime_rules.json"
    if runtime_rules_path.exists():
        try:
            rr = json.loads(runtime_rules_path.read_text(encoding="utf-8"))
            if isinstance(rr, dict):
                if "min_entry_confidence" in rr and float(rr["min_entry_confidence"]) < 0.50:
                    violations.append(
                        f"[R1 RUNTIME CONFLICT] runtime_rules.json sets min_entry_confidence={rr['min_entry_confidence']} < 0.50"
                    )
        except Exception as exc:
            violations.append(f"[R5 CONFLICT] Invalid JSON in runtime_rules.json: {exc}")

    return violations


def main() -> int:
    parser = argparse.ArgumentParser(description="Audit Trillionaire repo against BIBLE_RULES.md")
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parents[1],
        help="Path to Trillionaire repository root",
    )
    args = parser.parse_args()

    violations = audit_bible_rules(args.repo_root.resolve())
    if violations:
        print("=================================================================")
        print(" BASE BIBLE RULEBOOK CONFLICT DETECTED - PUSH / DEPLOY BLOCKED!")
        print("=================================================================")
        for v in violations:
            print(f" * {v}")
        print("\nResolve conflicts or obtain explicit operator approval before pushing.")
        return 1

    print("[BIBLE GATEKEEPER PASS] All Base Bible Rules (R1-R5) verified clean.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
