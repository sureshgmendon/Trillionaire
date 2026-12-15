# Trillionaire Repository Agent Instructions (`AGENTS.md`)

- **Base Bible Enforcement:** Always read [BIBLE_RULES.md](BIBLE_RULES.md) and [config/master_rules.yaml](config/master_rules.yaml) before modifying `config/`, `trading_engine/`, `api_bridge/`, or `web_dashboard/`.
- **Rule Audit Sync Invariant:** Whenever any commit modifies trading rules, risk thresholds, entry/exit gates, or strategy limits in `trading_engine/` or `config/settings.py`, you MUST also update the corresponding rule entry (or add a new `M31+` rule entry) in `config/master_rules.yaml` and `BIBLE_RULES.md`.
- **Pre-Push Gatekeeper:** Before running `git push`, always execute `python scripts/check_bible_rules.py` and verify exit code `0`. If any rule conflict appears, ask the operator for explicit approval instead of overriding or bypassing `.githooks/pre-push`.
- **Verification:** Ensure `python -m pytest tests/ -v` and `npm --prefix web_dashboard run build` pass cleanly before pushing to `main`.
