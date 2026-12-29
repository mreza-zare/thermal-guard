"""Command-line interface for thermal-guard."""

import argparse
import atexit
import json
import signal
import sys
import time
from pathlib import Path

from cooldown_sync import (
    clear_owned_cooldown,
    is_other_cooldown_active,
    mark_cooldown_ended,
    mark_cooldown_started,
    read_cooldown,
)
from guard import ProcessGuard, set_prevent_sleep
from policy import ThermalPolicy, ThermalStateMachine
from sensors import collect_snapshot

DEFAULT_CFG = Path(__file__).resolve().parent / "config.example.json"


def _load_config(path: str) -> dict:
    if path:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    local = Path(__file__).resolve().parent / "config.local.json"
    if local.exists():
        return json.loads(local.read_text(encoding="utf-8"))
    return json.loads(DEFAULT_CFG.read_text(encoding="utf-8"))


def _fmt_temp(v) -> str:
    return f"{v:.1f}C" if v is not None else "n/a"


def cmd_status(args) -> None:
    cfg = _load_config(args.config)
    lhm_url = args.lhm_url if args.lhm_url is not None else cfg.get("lhm_url", "")
    hwinfo_csv = args.hwinfo_csv if args.hwinfo_csv is not None else cfg.get("hwinfo_csv", "")
    snap = collect_snapshot(lhm_url=lhm_url, hwinfo_csv=hwinfo_csv)
    if args.json:
        print(json.dumps(snap.to_dict(), ensure_ascii=False, indent=2))
        return
    print(
        f"CPU={_fmt_temp(snap.cpu_temp_c)} (load {snap.cpu_load_pct}%) | "
        f"GPU={_fmt_temp(snap.gpu_temp_c)} ({snap.gpu_util_pct}% / {snap.gpu_power_w}W) | "
        f"SSD={_fmt_temp(snap.ssd_temp_c)} | RAM={snap.ram_used_pct}% | "
        f"AC={snap.on_ac} Batt={snap.battery_pct}% | sources={','.join(snap.sources)}"
    )
    if snap.cpu_temp_c is None:
        print("Note: CPU temp unavailable. Start LibreHardwareMonitor (Web Server :8085) or pass --hwinfo-csv.")


def cmd_watch(args) -> None:
    cfg = _load_config(args.config)
    watch_list = args.watch if args.watch else cfg.get("watch_processes", ["ffmpeg.exe"])
    lhm_url = args.lhm_url if args.lhm_url is not None else cfg.get("lhm_url", "")
    hwinfo_csv = args.hwinfo_csv if args.hwinfo_csv is not None else cfg.get("hwinfo_csv", "")
    poll_s = max(1.0, float(args.poll_seconds or cfg.get("poll_seconds", 3)))
    policy = ThermalPolicy.from_dict(cfg.get("policy"))
    if args.duty_work_min is not None:
        policy.duty_work_min = float(args.duty_work_min)
    if args.duty_rest_min is not None:
        policy.duty_rest_min = float(args.duty_rest_min)

    guard = ProcessGuard(
        watch_processes=watch_list,
        state_path=Path(cfg.get("state_path", "data/active_suspended.json")),
        log_path=Path(cfg.get("log_path", "data/thermal_log.jsonl")),
        dry_run=bool(args.dry_run),
        allow_powercfg=bool(args.allow_powercfg),
    )
    stale = guard.load_stale_ledger()
    if stale:
        resumed = guard.resume_all(include_ledger=True)
        print(f"Recovered stale ledger; resumed PIDs: {resumed}")

    sm = ThermalStateMachine(policy)
    running = True

    def _stop(_sig=None, _frame=None):
        nonlocal running
        running = False

    signal.signal(signal.SIGINT, _stop)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _stop)
    atexit.register(guard.cleanup)

    if args.prevent_sleep and not args.dry_run:
        set_prevent_sleep(True)

    print(
        f"thermal-guard watching={watch_list} dry_run={args.dry_run} "
        f"duty={policy.duty_work_min:g}m/{policy.duty_rest_min:g}m powercfg={args.allow_powercfg}"
    )
    warned_no_cpu = False
    last_seen_ext_end = 0.0
    announced_peer_cool = False
    try:
        while running:
            snap = collect_snapshot(lhm_url=lhm_url, hwinfo_csv=hwinfo_csv)
            if snap.cpu_temp_c is None and not warned_no_cpu:
                warned_no_cpu = True
                print("Warning: no CPU temp source active; guarding GPU/SSD/battery/duty-cycle only.")
            ext = read_cooldown()
            peer_active, peer_rem = is_other_cooldown_active(ext, "thermal-guard", snap.timestamp)
            if peer_active:
                sm.sync_external_cooldown(snap.timestamp, active=True)
                if not announced_peer_cool:
                    announced_peer_cool = True
                    peer_name = ext.get("owner") or "peer"
                    print(f"[{time.strftime('%H:%M:%S')}] Cooldown active in {peer_name} (~{peer_rem:.0f}s left); deferring duty timer.")
            else:
                announced_peer_cool = False
                try:
                    ext_end = float(ext.get("last_cooldown_ended") or 0.0)
                except (TypeError, ValueError):
                    ext_end = 0.0
                if ext_end > last_seen_ext_end:
                    last_seen_ext_end = ext_end
                    sm.sync_external_cooldown(snap.timestamp, active=False, last_ended=ext_end)

            active = guard.has_active_targets()
            dec = sm.step(snap, watched_active=active)

            acted = []
            if dec.action == "PAUSE" or dec.action == "ALERT_EMERGENCY":
                acted = guard.suspend_targets("; ".join(dec.reasons))
                guard.set_cpu_turbo_cap(True, 99)
                if not args.dry_run and sm._cooldown_kind in ("duty", "thermal"):
                    dur_s = (policy.duty_rest_min * 60.0) if sm._cooldown_kind == "duty" else sm._thermal_cooldown_target()
                    mark_cooldown_started("thermal-guard", sm._cooldown_kind, dur_s, now=snap.timestamp)
                if dec.action == "ALERT_EMERGENCY":
                    print(f"[{time.strftime('%H:%M:%S')}] EMERGENCY: {dec.reasons} | suspended={acted}")
                    if sys.platform == "win32":
                        sys.stdout.write("\a")
                        sys.stdout.flush()
            elif dec.action == "RESUME":
                acted = guard.resume_all(include_ledger=False)
                guard.set_cpu_turbo_cap(False)
                if not args.dry_run:
                    last_seen_ext_end = mark_cooldown_ended("thermal-guard", now=snap.timestamp)
            elif dec.state == "WARNING":
                guard.set_cpu_turbo_cap(True, 99)

            entry = {
                **snap.to_dict(),
                "state": dec.state,
                "action": dec.action,
                "reasons": dec.reasons,
                "acted_pids": acted,
                "dry_run": bool(args.dry_run),
            }
            guard.log_event(entry)
            print(
                f"[{time.strftime('%H:%M:%S')}] {dec.state:9s} | CPU={_fmt_temp(snap.cpu_temp_c)} "
                f"GPU={_fmt_temp(snap.gpu_temp_c)} SSD={_fmt_temp(snap.ssd_temp_c)} "
                f"load={snap.cpu_load_pct}% {'| ' + ', '.join(dec.reasons) if dec.reasons else ''}"
            )
            time.sleep(poll_s)
    finally:
        if not args.dry_run:
            clear_owned_cooldown("thermal-guard")
        guard.cleanup()
        print("thermal-guard stopped; all suspended processes resumed and settings restored.")


def cmd_report(args) -> None:
    cfg = _load_config(args.config)
    log_path = Path(args.log_path or cfg.get("log_path", "data/thermal_log.jsonl"))
    if not log_path.exists():
        print("No log file found.")
        return
    rows = [json.loads(ln) for ln in log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    cpu_t = [r["cpu_temp_c"] for r in rows if r.get("cpu_temp_c") is not None]
    gpu_t = [r["gpu_temp_c"] for r in rows if r.get("gpu_temp_c") is not None]
    ssd_t = [r["ssd_temp_c"] for r in rows if r.get("ssd_temp_c") is not None]
    pauses = sum(1 for r in rows if r.get("action") in ("PAUSE", "ALERT_EMERGENCY"))
    summary = {
        "samples": len(rows),
        "pauses_triggered": pauses,
        "cpu_max_c": max(cpu_t) if cpu_t else None,
        "cpu_avg_c": round(sum(cpu_t) / len(cpu_t), 1) if cpu_t else None,
        "gpu_max_c": max(gpu_t) if gpu_t else None,
        "ssd_max_c": max(ssd_t) if ssd_t else None,
    }
    if args.json:
        print(json.dumps(summary, indent=2))
    else:
        for k, v in summary.items():
            print(f"{k}: {v}")


def cmd_resume_all(args) -> None:
    cfg = _load_config(args.config)
    guard = ProcessGuard(
        watch_processes=cfg.get("watch_processes", []),
        state_path=Path(cfg.get("state_path", "data/active_suspended.json")),
    )
    resumed = guard.resume_all(include_ledger=True)
    print(f"Resumed PIDs: {resumed}")


def cmd_init_config(args) -> None:
    dst = Path(args.output)
    if dst.exists() and not args.force:
        raise FileExistsError(f"{dst} already exists (pass --force to overwrite)")
    dst.write_text(DEFAULT_CFG.read_text(encoding="utf-8"), encoding="utf-8")
    print(f"Wrote {dst}")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="thermal-guard", description="Safe Windows hardware thermal monitor and allow-list process guard.")
    p.add_argument("--config", default="", help="Path to JSON config file")
    p.add_argument("--json", action="store_true", help="Output JSON (where supported)")
    sub = p.add_subparsers(dest="cmd", required=True)

    ps = sub.add_parser("status", help="Show a one-shot hardware telemetry snapshot")
    ps.add_argument("--lhm-url", default=None)
    ps.add_argument("--hwinfo-csv", default=None)
    ps.set_defaults(func=cmd_status)

    pw = sub.add_parser("watch", help="Monitor sensors and pause/resume allow-listed processes safely")
    pw.add_argument("--watch", nargs="+", default=None, help="Process names to guard (e.g. ffmpeg.exe)")
    pw.add_argument("--lhm-url", default=None)
    pw.add_argument("--hwinfo-csv", default=None)
    pw.add_argument("--poll-seconds", type=float, default=None)
    pw.add_argument("--duty-work-min", type=float, default=None)
    pw.add_argument("--duty-rest-min", type=float, default=None)
    pw.add_argument("--dry-run", action="store_true", help="Log decisions without suspending processes")
    pw.add_argument("--allow-powercfg", action="store_true", help="Allow temporary PROCTHROTTLEMAX clamp (restored on exit)")
    pw.add_argument("--prevent-sleep", action="store_true", help="Prevent Windows sleep while guarding")
    pw.set_defaults(func=cmd_watch)

    pr = sub.add_parser("report", help="Summarize recorded JSONL thermal logs")
    pr.add_argument("--log-path", default=None)
    pr.set_defaults(func=cmd_report)

    pa = sub.add_parser("resume-all", help="Resume any PIDs recorded in active_suspended.json")
    pa.set_defaults(func=cmd_resume_all)

    pi = sub.add_parser("init-config", help="Write config.local.json from config.example.json")
    pi.add_argument("--output", default="config.local.json")
    pi.add_argument("--force", action="store_true")
    pi.set_defaults(func=cmd_init_config)
    return p


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
