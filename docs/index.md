# Documentation Index

Audience: users, contributors, and coding agents. All documents below are **current**; keep this index complete whenever documents are added, renamed, removed, or change status.

| Document | Covers | Audience / When to read | Status |
| --- | --- | --- | --- |
| [README](../README.md) | Overview, trusted open-source sensor setup (LibreHardwareMonitor, HWiNFO64 CSV), CLI quick start, default thresholds, tests, and Persian summary | Users and operators | Current |
| [product.md](product.md) | Purpose, scope, policy thresholds, safety invariants, recovery behavior, and limitations | Users and contributors evaluating behavior | Current |
| [architecture.md](architecture.md) | Module layout, sensor adapters, loopback security, hysteresis state machine, recovery ledger, and verification | Contributors and coding agents before changing code | Current |
| [MIT License](../LICENSE) | Reuse and distribution terms | Anyone copying or distributing this repository | Current |

Notes:
- **No `docs/database.md`:** telemetry logs and recovery state are local JSON/JSONL files (`data/`), not a database.
- **Runtime/private data:** `config.local.json`, `active_suspended.json`, `thermal_log*.jsonl`, `*.csv`, and `data/` are excluded via `.gitignore`.
