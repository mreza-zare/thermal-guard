# Product

Status: current. Quick start lives in [README](../README.md); technical details live in [architecture.md](architecture.md); index lives in [index.md](index.md).

## Purpose and audience

`thermal-guard` protects laptops and desktops from sustained overheating during long, unattended compute workloads (e.g., `libx265` video encoding, builds, rendering) by pairing **reputable read-only hardware monitors** with an **allow-list process guard**.

## Scope

**In scope (implemented):**
- Read-only telemetry aggregation from `psutil`, `nvidia-smi`, LibreHardwareMonitor HTTP JSON (`127.0.0.1:8085/data.json`), and HWiNFO64 CSV sensor logs.
- Hysteresis thermal state machine (`NORMAL`, `WARNING`, `COOLDOWN`, `EMERGENCY`) with leaky-bucket spike debounce (`35 s`, clearing typical `PL2` turbo bursts), adaptive repeat-pause cooldown backoff (`60 s → 300 s`), battery unplugged guard (`<= 20%`), and optional periodic duty-cycle cooling (`45 / 5 min`).
- Safe allow-list process `suspend()` / `resume()` with OS critical-process deny-list, own/ancestor PID protection, PID-reuse `create_time` guard, `--dry-run`, and `active_suspended.json` crash recovery (`resume-all`).
- Optional Windows `PROCTHROTTLEMAX` clamp (`--allow-powercfg`, off by default; restores original value on exit) and `SetThreadExecutionState` sleep prevention (`--prevent-sleep`).
- JSONL telemetry logging and summary reporting (`report`).

**Out of scope:**
- Custom kernel drivers, BIOS/EC fan-curve hacks, voltage/undervolt manipulation, or bundling third-party monitor binaries.
- Suspending processes not explicitly listed in `--watch` / `watch_processes`.
- Sending sensor data over the network.

## Observable rules

- **Missing CPU temp honesty:** when no CPU temperature provider is active, `cpu_temp_c` is `None` (never fabricated), and GPU/SSD/battery/duty-cycle protection continue normally.
- **No flapping:** brief spikes and typical `PL2` turbo bursts below `sustain_seconds` (`35 s`) trigger `WARNING` only, never `COOLDOWN`; 1-sample dips into `WARNING` decay gradually rather than resetting the debounce timer, and display counts truncate via `int(...)` so `N/N` never prints prior to pausing. Resuming requires both `elapsed >= cooldown_target` (`min_cooldown_seconds=60 s`, doubling up to `max_cooldown_seconds=300 s` on repeat thermal pauses within `180 s`) and temperatures below `resume_c`.
- **Immediate emergency:** hitting `cpu_emergency_c` (`98°C`) or `gpu_emergency_c` (`92°C`) suspends immediately without debounce and emits an alert.
- **Guaranteed resume:** `SIGINT`, `SIGTERM`, `atexit`, and `resume-all` resume every PID suspended by the guard.

## Limitations

- On Windows, CPU core temperatures require running either LibreHardwareMonitor (Remote Web Server on port `8085`) or HWiNFO64 (CSV logging enabled).
- `powercfg` clamping (`--allow-powercfg`) is opt-in and Windows-only; it cannot override a physical laptop lid-close sleep trigger.
- CLI-focused MVP; no desktop GUI window is bundled.
