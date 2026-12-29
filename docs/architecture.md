# Architecture

Status: current. See [product.md](product.md) for policy rules and [README](../README.md) for setup; all docs are indexed in [index.md](index.md).

## Module layout

- [`sensors.py`](../sensors.py) — read-only pluggable telemetry (`SensorSnapshot`, `collect_snapshot`, `parse_lhm_tree`, `read_libre_hardware_monitor`, `parse_hwinfo_csv_tail`, `read_nvidia_smi`).
- [`policy.py`](../policy.py) — pure state machine (`ThermalPolicy`, `ThermalStateMachine`, `PolicyDecision`) with zero OS side effects for easy testing.
- [`guard.py`](../guard.py) — allow-list process controller (`ProcessGuard`), OS deny-list + ancestor PID chain protection, atomic `active_suspended.json` ledger, PID-reuse `create_time` check, optional `powercfg` clamp/restore, and `SetThreadExecutionState` sleep guard.
- [`cli.py`](../cli.py) — `argparse` interface (`status`, `watch`, `report`, `resume-all`, `init-config`) with `SIGINT`/`SIGTERM`/`atexit` cleanup hooks and cross-app cooldown sync.
- [`cooldown_sync.py`](../cooldown_sync.py) — lightweight shared JSON coordination (`cooldown_state.json`, override with `MEDIA_SUITE_COOLDOWN_FILE`) so `thermal-guard` and `media-archive-compressor` coordinate periodic cooldowns without double-resting (PID-liveness guarded against stale owners).
- [`launcher.cs`](../launcher.cs) / `ThermalGuard.exe` — tiny native Windows console launcher (`csc.exe`, zero external dependencies) offering an interactive menu when double-clicked (auto-starting `LibreHardwareMonitor.exe` on `status`/`watch` if port `8085` is not yet active, plus manual open option `6`) and forwarding CLI arguments and `Ctrl+C` cleanly to `cli.py`.
- [`mcp_server.py`](../mcp_server.py) — optional `FastMCP("thermal-guard")` `stdio` server exposing 7 tools including `check_thermal_ok()` pre-flight gate (`requirements-mcp.txt`).
- [`tests/test_thermal_guard.py`](../tests/test_thermal_guard.py) — isolated `unittest` suite.

## Dependencies & trust boundaries

- **Single Python dependency:** `psutil>=5.9` ([`requirements.txt`](../requirements.txt)).
- **Trusted external telemetry sources:** LibreHardwareMonitor (`MPL-2.0`), HWiNFO64 CSV logs, and `nvidia-smi`. No kernel drivers or third-party DLLs are bundled.
- **Loopback enforcement:** `read_libre_hardware_monitor()` rejects non-loopback hosts (allows only `127.0.0.1`, `localhost`, `::1`). Note that LibreHardwareMonitor `0.9.6` binds `HTTP://+:8085/` on HTTP.sys regardless of `listenerIp`, so rely on Windows Firewall blocking inbound traffic on port `8085`.
- **Sensor filtering:** `parse_lhm_tree()` ignores `Warning Temperature` and `Critical Temperature` pseudo-sensors, prefers `GPU Core` over `GPU Hot Spot`, and derives `cpu_throttling` from `Distance to TjMax <= 2°C`.
- **Subprocess safety:** `nvidia-smi` and `powercfg` are invoked with argument lists (never `shell=True`) and bounded timeouts.
- **Process safety:** `ProcessGuard` checks explicit allow-list **and** hard-coded `PROTECTED_PROCESS_NAMES` **and** `_ancestor_pids()` before suspending or resuming.

## Persistence

No database is used. Local files under `data/` (gitignored):
- `active_suspended.json` — tracks PIDs and `create_time` suspended by `thermal-guard`; removed once all are resumed.
- `thermal_log.jsonl` — append-only structured sensor/decision log.

## Verification

- `python -m unittest discover -s tests -v` (8 unit tests covering loopback enforcement, LibreHardwareMonitor JSON & HWiNFO64 CSV parsing including pseudo-sensor filtering, `GPU Core` preference, and `TjMax` throttling, debounce/hysteresis/emergency/duty-cycle state transitions, leaky-bucket jitter and cooldown backoff, cross-app cooldown coordination, OS/self PID safety guards, battery guard, stale ledger recovery, and MCP server tools).
- Live read-only `python cli.py status` verified against this machine (`psutil` + `nvidia-smi`).
