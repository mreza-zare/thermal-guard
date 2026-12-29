# Thermal Guard

A safe, lightweight Windows hardware thermal monitor and allow-list process guard. It reuses **reputable open-source and official telemetry sources** — never bundling custom kernel drivers — and protects laptops during long multi-hour jobs (such as `libx265` video encoding or compiling) by alerting and pausing explicitly watched processes with hysteresis and optional periodic cooldowns.

- **Reputable sensor backends:**
  - [**LibreHardwareMonitor**](https://github.com/LibreHardwareMonitor/LibreHardwareMonitor) (`MPL-2.0`) via its local HTTP JSON API (`http://127.0.0.1:8085/data.json`, strictly loopback-only)
  - [**HWiNFO64**](https://www.hwinfo.com/) CSV sensor log tail reader (works past the 12-hour free Shared Memory limit)
  - **`nvidia-smi`** (official NVIDIA CLI) for GPU temperature, utilization, and power draw
  - **`psutil`** for CPU load, RAM, battery/AC state, and OS-level process `suspend()` / `resume()`
- **Hard safety invariants:** explicit allow-list only (`--watch ffmpeg.exe`), built-in OS critical-process deny-list, own/ancestor PID protection, atomic `active_suspended.json` recovery ledger, automatic resume on `Ctrl+C` / `SIGTERM` / exit, and `--dry-run` testing mode.

---

## Quick Start

```bash
pip install -r requirements.txt

# One-shot live telemetry check
python cli.py status

# Dry-run watch (logs decisions without suspending anything)
python cli.py watch --watch ffmpeg.exe --dry-run

# Active guard with HWiNFO64 CSV log + periodic 45m/5m duty-cycle cooling
python cli.py watch --watch ffmpeg.exe --hwinfo-csv path/to/hwinfo.csv --prevent-sleep

# Recover any PIDs left suspended after an unexpected exit
python cli.py resume-all

# Summarize recorded JSONL logs
python cli.py report
```

### Enabling CPU Temperature Sources (Recommended)

- **Option A — HWiNFO64:** open `HWiNFO64` → check **Sensors-only** → click **Start Logging** (save CSV) → pass `--hwinfo-csv <file>` (or set `"hwinfo_csv"` in `config.local.json`).
- **Option B — LibreHardwareMonitor (`MPL-2.0`):** run LibreHardwareMonitor → **Options → Remote Web Server → Run** (port `8085`, bound locally on `127.0.0.1`). `thermal-guard` auto-detects `http://127.0.0.1:8085/data.json`.

---

## Default Thermal Policy (H-Series Laptop Baseline)

| Metric | Warn | Pause (`COOLDOWN`) | Resume | Emergency |
| --- | --- | --- | --- | --- |
| CPU Package | `86°C` | `93°C` (sustained `10 s`) | `78°C` (after min `60 s`) | `98°C` (immediate) |
| GPU | `80°C` | `86°C` (sustained `10 s`) | `74°C` (after min `60 s`) | `92°C` (immediate) |
| NVMe SSD | `65°C` | `72°C` (sustained `10 s`) | `60°C` (after min `60 s`) | — |
| Battery (unplugged) | — | `<= 20%` | AC plugged / `> 20%` | — |
| Duty-cycle (optional) | — | `45 min` work | `5 min` rest | — |

---

## Testing

```bash
python -m unittest discover -s tests -v
```

---

## خلاصه فارسی

ابزار سبک و ایمن برای **پایش دما و محافظت از سلامت سخت‌افزار** در ویندوز هنگام پردازش‌های سنگین و طولانی (مثل انکود `libx265`):
- به‌جای نوشتن یا باندل کردن درایور ناشناخته، از منابع معتبر و رسمی استفاده می‌کند: **LibreHardwareMonitor** (`MPL-2.0` از طریق API محلی `127.0.0.1:8085`)، لاگ CSV برنامه **HWiNFO64**، **`nvidia-smi`** و **`psutil`**.
- با منطق **debounce + hysteresis** (مکث روی `93°C` به‌مدت `10s`، ازسرگیری زیر `78°C` پس از حداقل `60s`) و **استراحت دوره‌ای `45 / 5`** تنها پروسه‌های مجاز مشخص‌شده (`--watch ffmpeg.exe`) را موقتاً معلق می‌کند.
- هرگز به پروسه‌های حیاتی ویندوز یا PID خودش/والدش دست نمی‌زند، و با `Ctrl+C` یا دستور `resume-all` همه‌چیز را امن بازمی‌گرداند.

## Documentation

- [Documentation Index](docs/index.md) — map of all project documentation
- [Product](docs/product.md) — purpose, scope, thresholds, safety rules, and limitations
- [Architecture](docs/architecture.md) — sensor backends, state machine, trust boundaries, and verification

## License

[MIT](LICENSE)
