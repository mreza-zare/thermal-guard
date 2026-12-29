"""MCP stdio server for thermal-guard."""

import json
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from mcp.server.fastmcp import FastMCP

APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from guard import ProcessGuard, set_prevent_sleep
from policy import ThermalPolicy, ThermalStateMachine
from sensors import collect_snapshot

DEFAULT_CFG = APP_DIR / "config.example.json"

mcp = FastMCP(
    "thermal-guard",
    instructions=(
        "Monitor Windows hardware temperature/health using reputable read-only sources "
        "(LibreHardwareMonitor loopback JSON, HWiNFO64 CSV log, nvidia-smi, psutil) and "
        "safely suspend/resume explicitly allow-listed processes such as ffmpeg.exe. "
        "Call check_thermal_ok before heavy encoding jobs in media-archive-compressor or "
        "meeting-silence-tool, or start_watch to guard running jobs automatically. "
        "start_watch defaults to dry_run=True for safety."
    ),
)

_lock = threading.Lock()
_running = False
_stop_event: Optional[threading.Event] = None
_state = "IDLE"
_dry_run = True
_last_snapshot: Optional[Dict[str, Any]] = None
_last_decision: Optional[Dict[str, Any]] = None
_last_error: Optional[str] = None
_suspended_pids: List[int] = []


def _load_cfg() -> dict:
    local = APP_DIR / "config.local.json"
    if local.exists():
        return json.loads(local.read_text(encoding="utf-8"))
    return json.loads(DEFAULT_CFG.read_text(encoding="utf-8"))


@mcp.tool()
def get_status(
    lhm_url: Optional[str] = None,
    hwinfo_csv: Optional[str] = None,
) -> dict:
    """Return a live read-only hardware telemetry snapshot."""
    cfg = _load_cfg()
    snap = collect_snapshot(
        lhm_url=lhm_url if lhm_url is not None else cfg.get("lhm_url", ""),
        hwinfo_csv=hwinfo_csv if hwinfo_csv is not None else cfg.get("hwinfo_csv", ""),
    )
    return snap.to_dict()


@mcp.tool()
def check_thermal_ok(
    max_cpu_c: Optional[float] = None,
    max_gpu_c: Optional[float] = None,
    max_ssd_c: Optional[float] = None,
    min_battery_pct: Optional[float] = None,
    lhm_url: Optional[str] = None,
    hwinfo_csv: Optional[str] = None,
) -> dict:
    """Quick pre-flight gate returning ok=True/False before launching heavy ffmpeg jobs."""
    cfg = _load_cfg()
    pol = ThermalPolicy.from_dict(cfg.get("policy"))
    snap = collect_snapshot(
        lhm_url=lhm_url if lhm_url is not None else cfg.get("lhm_url", ""),
        hwinfo_csv=hwinfo_csv if hwinfo_csv is not None else cfg.get("hwinfo_csv", ""),
    )
    cpu_lim = max_cpu_c if max_cpu_c is not None else pol.cpu_pause_c
    gpu_lim = max_gpu_c if max_gpu_c is not None else pol.gpu_pause_c
    ssd_lim = max_ssd_c if max_ssd_c is not None else pol.ssd_pause_c
    batt_lim = min_battery_pct if min_battery_pct is not None else pol.battery_pause_pct

    reasons: List[str] = []
    if snap.cpu_temp_c is not None and snap.cpu_temp_c >= cpu_lim:
        reasons.append(f"CPU {snap.cpu_temp_c:.1f}C >= {cpu_lim:.1f}C")
    if snap.gpu_temp_c is not None and snap.gpu_temp_c >= gpu_lim:
        reasons.append(f"GPU {snap.gpu_temp_c:.1f}C >= {gpu_lim:.1f}C")
    if snap.ssd_temp_c is not None and snap.ssd_temp_c >= ssd_lim:
        reasons.append(f"SSD {snap.ssd_temp_c:.1f}C >= {ssd_lim:.1f}C")
    if snap.on_ac is False and snap.battery_pct is not None and snap.battery_pct <= batt_lim:
        reasons.append(f"Unplugged battery {snap.battery_pct:.0f}% <= {batt_lim:.0f}%")
    if snap.cpu_throttling is True:
        reasons.append("CPU thermal throttling active")

    return {"ok": len(reasons) == 0, "reasons": reasons, "snapshot": snap.to_dict()}


@mcp.tool()
def start_watch(
    watch_processes: Optional[List[str]] = None,
    dry_run: bool = True,
    allow_powercfg: bool = False,
    prevent_sleep: bool = True,
    duty_work_min: Optional[float] = None,
    duty_rest_min: Optional[float] = None,
    poll_seconds: float = 3.0,
    lhm_url: Optional[str] = None,
    hwinfo_csv: Optional[str] = None,
) -> dict:
    """Start background thermal guard watching allow-listed processes (defaults to dry_run=True)."""
    global _running, _stop_event, _state, _dry_run, _last_error
    with _lock:
        if _running:
            return {"started": False, "reason": "thermal-guard watch is already running."}
        cfg = _load_cfg()
        targets = watch_processes if watch_processes is not None else cfg.get("watch_processes", ["ffmpeg.exe"])
        pol = ThermalPolicy.from_dict(cfg.get("policy"))
        if duty_work_min is not None:
            pol.duty_work_min = max(0.0, float(duty_work_min))
        if duty_rest_min is not None:
            pol.duty_rest_min = max(0.0, float(duty_rest_min))
        ev = threading.Event()
        _running = True
        _stop_event = ev
        _state = "NORMAL"
        _dry_run = bool(dry_run)
        _last_error = None

    eff_lhm = lhm_url if lhm_url is not None else cfg.get("lhm_url", "")
    eff_csv = hwinfo_csv if hwinfo_csv is not None else cfg.get("hwinfo_csv", "")
    eff_poll = max(1.0, float(poll_seconds))

    def _run() -> None:
        global _running, _stop_event, _state, _last_snapshot, _last_decision, _last_error, _suspended_pids
        guard = ProcessGuard(
            watch_processes=targets,
            state_path=APP_DIR / cfg.get("state_path", "data/active_suspended.json"),
            log_path=APP_DIR / cfg.get("log_path", "data/thermal_log.jsonl"),
            dry_run=bool(dry_run),
            allow_powercfg=bool(allow_powercfg),
        )
        sm = ThermalStateMachine(pol)
        if prevent_sleep and not dry_run:
            set_prevent_sleep(True)
        try:
            while not ev.is_set():
                snap = collect_snapshot(lhm_url=eff_lhm, hwinfo_csv=eff_csv)
                dec = sm.step(snap, watched_active=guard.has_active_targets())
                acted: List[int] = []
                if dec.action in ("PAUSE", "ALERT_EMERGENCY"):
                    acted = guard.suspend_targets("; ".join(dec.reasons))
                    guard.set_cpu_turbo_cap(True, 99)
                elif dec.action == "RESUME":
                    acted = guard.resume_all(include_ledger=False)
                    guard.set_cpu_turbo_cap(False)
                elif dec.state == "WARNING":
                    guard.set_cpu_turbo_cap(True, 99)
                guard.log_event({
                    **snap.to_dict(),
                    "state": dec.state,
                    "action": dec.action,
                    "reasons": dec.reasons,
                    "acted_pids": acted,
                    "dry_run": bool(dry_run),
                })
                with _lock:
                    _state = dec.state
                    _last_snapshot = snap.to_dict()
                    _last_decision = {"state": dec.state, "action": dec.action, "reasons": dec.reasons}
                    _suspended_pids = list(guard._suspended.keys())
                ev.wait(timeout=eff_poll)
        except Exception as e:
            with _lock:
                _last_error = str(e)
        finally:
            guard.cleanup()
            with _lock:
                _running = False
                _stop_event = None
                _state = "IDLE"
                _suspended_pids = []

    threading.Thread(target=_run, daemon=True).start()
    return {
        "started": True,
        "watch_processes": targets,
        "dry_run": bool(dry_run),
        "duty_work_min": pol.duty_work_min,
        "duty_rest_min": pol.duty_rest_min,
    }


@mcp.tool()
def get_watch_status() -> dict:
    """Return live status of the background thermal-guard watcher."""
    with _lock:
        return {
            "running": _running,
            "dry_run": _dry_run,
            "state": _state,
            "suspended_pids": list(_suspended_pids),
            "last_snapshot": dict(_last_snapshot) if _last_snapshot else None,
            "last_decision": dict(_last_decision) if _last_decision else None,
            "last_error": _last_error,
        }


@mcp.tool()
def stop_watch() -> dict:
    """Stop the background watcher cleanly, resuming all suspended PIDs and restoring settings."""
    with _lock:
        ev = _stop_event
        active = _running
    if not active or ev is None:
        return {"ok": False, "reason": "thermal-guard watch is not running."}
    ev.set()
    return {"ok": True, "stopping": True}


@mcp.tool()
def get_report(log_path: Optional[str] = None) -> dict:
    """Summarize recorded JSONL thermal logs."""
    cfg = _load_cfg()
    p = Path(log_path) if log_path else (APP_DIR / cfg.get("log_path", "data/thermal_log.jsonl"))
    if not p.exists():
        return {"samples": 0, "pauses_triggered": 0, "cpu_max_c": None, "cpu_avg_c": None, "gpu_max_c": None, "ssd_max_c": None}
    rows = [json.loads(ln) for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()]
    cpu_t = [r["cpu_temp_c"] for r in rows if r.get("cpu_temp_c") is not None]
    gpu_t = [r["gpu_temp_c"] for r in rows if r.get("gpu_temp_c") is not None]
    ssd_t = [r["ssd_temp_c"] for r in rows if r.get("ssd_temp_c") is not None]
    pauses = sum(1 for r in rows if r.get("action") in ("PAUSE", "ALERT_EMERGENCY"))
    return {
        "samples": len(rows),
        "pauses_triggered": pauses,
        "cpu_max_c": max(cpu_t) if cpu_t else None,
        "cpu_avg_c": round(sum(cpu_t) / len(cpu_t), 1) if cpu_t else None,
        "gpu_max_c": max(gpu_t) if gpu_t else None,
        "ssd_max_c": max(ssd_t) if ssd_t else None,
    }


@mcp.tool()
def resume_all() -> dict:
    """Resume any PIDs left in active_suspended.json after an interrupted run."""
    cfg = _load_cfg()
    guard = ProcessGuard(
        watch_processes=cfg.get("watch_processes", []),
        state_path=APP_DIR / cfg.get("state_path", "data/active_suspended.json"),
    )
    resumed = guard.resume_all(include_ledger=True)
    return {"resumed_pids": resumed}


if __name__ == "__main__":
    mcp.run(transport="stdio")
