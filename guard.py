"""Safe allow-list process guard with OS deny-list, recovery ledger, and optional powercfg clamping."""

import ctypes
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional, Set

import psutil

CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0

PROTECTED_PROCESS_NAMES: Set[str] = {
    "system",
    "system idle process",
    "registry",
    "smss.exe",
    "csrss.exe",
    "wininit.exe",
    "winlogon.exe",
    "services.exe",
    "lsass.exe",
    "svchost.exe",
    "explorer.exe",
    "dwm.exe",
    "spoolsv.exe",
    "fontdrvhost.exe",
    "audiodg.exe",
    "msmpeng.exe",
    "taskmgr.exe",
}

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_AWAYMODE_REQUIRED = 0x00000040


def set_prevent_sleep(enable: bool) -> bool:
    if sys.platform != "win32":
        return False
    try:
        fn = ctypes.windll.kernel32.SetThreadExecutionState
        fn.argtypes = [ctypes.c_uint32]
        fn.restype = ctypes.c_uint32
        if enable:
            if fn(ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_AWAYMODE_REQUIRED) != 0:
                return True
            return fn(ES_CONTINUOUS | ES_SYSTEM_REQUIRED) != 0
        return fn(ES_CONTINUOUS) != 0
    except Exception:
        return False


def _atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp.json")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    for attempt in range(6):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt + 1 >= 6:
                raise
            time.sleep(0.15 * (1.5 ** attempt))


def _ancestor_pids() -> Set[int]:
    pids: Set[int] = {os.getpid()}
    try:
        cur = psutil.Process(os.getpid())
        for anc in cur.parents():
            pids.add(anc.pid)
    except Exception:
        pass
    return pids


def _is_safe_target(proc: psutil.Process, allow_names: Set[str], protected_pids: Set[int]) -> bool:
    if proc.pid in protected_pids:
        return False
    try:
        name = (proc.name() or "").lower()
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return False
    if not name or name in PROTECTED_PROCESS_NAMES:
        return False
    return name in allow_names


class ProcessGuard:
    """Suspends/resumes explicitly allow-listed processes with crash-safe recovery ledger."""

    def __init__(
        self,
        watch_processes: List[str],
        state_path: Path,
        log_path: Optional[Path] = None,
        dry_run: bool = False,
        allow_powercfg: bool = False,
    ):
        self.allow_names: Set[str] = {n.strip().lower() for n in watch_processes if n and n.strip()}
        self.state_path = Path(state_path)
        self.log_path = Path(log_path) if log_path else None
        self.dry_run = bool(dry_run)
        self.allow_powercfg = bool(allow_powercfg)
        self._protected_pids = _ancestor_pids()
        self._suspended: Dict[int, dict] = {}
        self._saved_ac_max: Optional[int] = None
        self._power_clamped = False

    def _save_ledger(self) -> None:
        if self.dry_run:
            return
        payload = {"pids": {str(pid): meta for pid, meta in self._suspended.items()}, "updated_at": time.time()}
        if self._suspended:
            _atomic_write_json(self.state_path, payload)
        elif self.state_path.exists():
            try:
                self.state_path.unlink()
            except OSError:
                pass

    def load_stale_ledger(self) -> Dict[int, dict]:
        if not self.state_path.exists():
            return {}
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            return {int(k): v for k, v in (data.get("pids") or {}).items()}
        except Exception:
            return {}

    def find_matching_processes(self) -> List[psutil.Process]:
        if not self.allow_names:
            return []
        found: List[psutil.Process] = []
        for proc in psutil.process_iter(["pid", "name"]):
            if _is_safe_target(proc, self.allow_names, self._protected_pids):
                found.append(proc)
        return found

    def has_active_targets(self) -> bool:
        return bool(self.find_matching_processes())

    def suspend_targets(self, reason: str = "") -> List[int]:
        targets = self.find_matching_processes()
        acted: List[int] = []
        for proc in targets:
            if proc.pid in self._suspended:
                continue
            try:
                name = proc.name()
                create_time = proc.create_time()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
            if self.dry_run:
                acted.append(proc.pid)
                continue
            try:
                proc.suspend()
                self._suspended[proc.pid] = {"name": name, "create_time": create_time, "reason": reason}
                acted.append(proc.pid)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        if acted:
            self._save_ledger()
        return acted

    def resume_all(self, include_ledger: bool = True) -> List[int]:
        merged = dict(self._suspended)
        if include_ledger:
            for pid, meta in self.load_stale_ledger().items():
                merged.setdefault(pid, meta)
        resumed: List[int] = []
        for pid, meta in list(merged.items()):
            if pid in self._protected_pids:
                continue
            if self.dry_run:
                resumed.append(pid)
                self._suspended.pop(pid, None)
                continue
            try:
                proc = psutil.Process(pid)
                # Guard against PID reuse via create_time when available
                expected_ct = meta.get("create_time")
                if expected_ct and abs(proc.create_time() - float(expected_ct)) > 1.0:
                    self._suspended.pop(pid, None)
                    continue
                if (proc.name() or "").lower() in PROTECTED_PROCESS_NAMES:
                    self._suspended.pop(pid, None)
                    continue
                proc.resume()
                resumed.append(pid)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
            finally:
                self._suspended.pop(pid, None)
        if not self.dry_run and self.state_path.exists() and not self._suspended:
            try:
                self.state_path.unlink()
            except OSError:
                pass
        return resumed

    def _query_ac_proc_max(self) -> Optional[int]:
        if sys.platform != "win32":
            return None
        kwargs = {"creationflags": CREATE_NO_WINDOW}
        try:
            res = subprocess.run(
                ["powercfg", "/query", "SCHEME_CURRENT", "SUB_PROCESSOR", "PROCTHROTTLEMAX"],
                capture_output=True, text=True, timeout=5, **kwargs,
            )
            for ln in res.stdout.splitlines():
                if "Current AC Power Setting Index:" in ln:
                    hex_val = ln.split(":")[-1].strip()
                    return int(hex_val, 16)
        except Exception:
            pass
        return None

    def set_cpu_turbo_cap(self, enable_cap: bool, cap_pct: int = 99) -> bool:
        if not self.allow_powercfg or self.dry_run or sys.platform != "win32":
            return False
        kwargs = {"creationflags": CREATE_NO_WINDOW}
        try:
            if enable_cap and not self._power_clamped:
                cur = self._query_ac_proc_max()
                if cur is not None:
                    self._saved_ac_max = cur
                subprocess.run(["powercfg", "/setacvalueindex", "SCHEME_CURRENT", "SUB_PROCESSOR", "PROCTHROTTLEMAX", str(int(cap_pct))], check=True, **kwargs)
                subprocess.run(["powercfg", "/setactive", "SCHEME_CURRENT"], check=True, **kwargs)
                self._power_clamped = True
                return True
            if not enable_cap and self._power_clamped:
                restore = self._saved_ac_max if self._saved_ac_max is not None else 100
                subprocess.run(["powercfg", "/setacvalueindex", "SCHEME_CURRENT", "SUB_PROCESSOR", "PROCTHROTTLEMAX", str(int(restore))], check=True, **kwargs)
                subprocess.run(["powercfg", "/setactive", "SCHEME_CURRENT"], check=True, **kwargs)
                self._power_clamped = False
                return True
        except Exception:
            return False
        return False

    def log_event(self, payload: dict) -> None:
        if not self.log_path:
            return
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.log_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(payload, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def cleanup(self) -> None:
        self.resume_all(include_ledger=False)
        self.set_cpu_turbo_cap(False)
        set_prevent_sleep(False)
