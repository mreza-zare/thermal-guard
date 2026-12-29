"""Read-only pluggable telemetry collectors reusing reputable open-source/official sources.

Supported backends (no bundled kernel drivers, no untrusted wrappers):
- psutil (system CPU load, RAM, battery/AC, disk free)
- nvidia-smi (NVIDIA GPU temperature, utilization, power draw)
- LibreHardwareMonitor local HTTP JSON API (MPL-2.0, loopback-only: 127.0.0.1:8085/data.json)
- HWiNFO64 CSV sensor log (tail reader; works past the 12h free Shared Memory limit)
"""

import csv
import io
import json
import re
import shutil
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

import psutil

CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
NUM_RE = re.compile(r"[-+]?\d+(?:[.,]\d+)?")


@dataclass
class SensorSnapshot:
    timestamp: float
    cpu_temp_c: Optional[float] = None
    gpu_temp_c: Optional[float] = None
    ssd_temp_c: Optional[float] = None
    cpu_throttling: Optional[bool] = None
    cpu_load_pct: Optional[float] = None
    ram_used_pct: Optional[float] = None
    gpu_util_pct: Optional[float] = None
    gpu_power_w: Optional[float] = None
    on_ac: Optional[bool] = None
    battery_pct: Optional[float] = None
    sources: List[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


def _parse_number(raw: object) -> Optional[float]:
    if raw is None:
        return None
    txt = str(raw).strip()
    if not txt:
        return None
    m = NUM_RE.search(txt)
    if not m:
        return None
    try:
        return float(m.group(0).replace(",", "."))
    except ValueError:
        return None


def _is_loopback_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(url)
        return parsed.scheme in ("http", "https") and (parsed.hostname or "").lower() in LOOPBACK_HOSTS
    except Exception:
        return False


def parse_lhm_tree(data: dict) -> Dict[str, Optional[object]]:
    """Extract CPU package, GPU core, active SSD temperature, and TjMax throttling from LibreHardwareMonitor JSON."""
    cpu_temps: List[float] = []
    cpu_pkg: List[float] = []
    gpu_core: List[float] = []
    gpu_temps: List[float] = []
    ssd_temps: List[float] = []
    tjmax_margins: List[float] = []

    def walk(node: dict, hw_ctx: str) -> None:
        text = str(node.get("Text") or "")
        low = text.lower()
        val_str = str(node.get("Value") or "")
        node_type = str(node.get("Type") or "").lower()

        ctx = hw_ctx
        if node_type == "hardware" or any(k in low for k in ("intel", "amd ryzen", "cpu", "nvidia", "radeon", "nvme", "ssd")):
            if not node.get("SensorId") and text:
                ctx = f"{hw_ctx} {low}".strip()

        if "°c" in val_str.lower() or node_type == "temperature":
            if "distance to tjmax" in low:
                mv = _parse_number(val_str)
                if mv is not None and -5.0 <= mv <= 120.0:
                    tjmax_margins.append(mv)
            elif any(skip in low for skip in ("warning temperature", "critical temperature")):
                pass
            else:
                v = _parse_number(val_str)
                if v is not None and 0.0 < v < 130.0:
                    if "package" in low and ("cpu" in ctx or "intel" in ctx or "ryzen" in ctx):
                        cpu_pkg.append(v)
                    elif "cpu" in low or ("core" in low and ("cpu" in ctx or "intel" in ctx or "ryzen" in ctx)):
                        cpu_temps.append(v)
                    elif "gpu" in low or "nvidia" in ctx or "radeon" in ctx:
                        if "gpu core" in low or ("hot spot" not in low and "hotspot" not in low and "junction" not in low):
                            gpu_core.append(v)
                        else:
                            gpu_temps.append(v)
                    elif any(k in low or k in ctx for k in ("nvme", "ssd", "drive", "composite", "disk")):
                        ssd_temps.append(v)

        for ch in node.get("Children") or []:
            if isinstance(ch, dict):
                walk(ch, ctx)

    walk(data, "")
    return {
        "cpu_temp_c": max(cpu_pkg) if cpu_pkg else (max(cpu_temps) if cpu_temps else None),
        "gpu_temp_c": max(gpu_core) if gpu_core else (max(gpu_temps) if gpu_temps else None),
        "ssd_temp_c": max(ssd_temps) if ssd_temps else None,
        "cpu_throttling": (min(tjmax_margins) <= 2.0) if tjmax_margins else None,
    }


def read_libre_hardware_monitor(url: str = "http://127.0.0.1:8085/data.json", timeout: float = 1.5) -> Optional[dict]:
    """Read LibreHardwareMonitor Remote Web Server JSON strictly over loopback."""
    if not url or not _is_loopback_url(url):
        return None
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            if resp.status != 200:
                return None
            raw = resp.read(2 * 1024 * 1024)
        data = json.loads(raw.decode("utf-8", errors="replace"))
        if not isinstance(data, dict):
            return None
        parsed = parse_lhm_tree(data)
        if any(v is not None for v in parsed.values()):
            return parsed
        return None
    except Exception:
        return None


def parse_hwinfo_csv_tail(csv_path: Path) -> Optional[dict]:
    """Parse the header and latest non-empty row of an HWiNFO64 CSV sensor log."""
    p = Path(csv_path)
    if not p.exists() or not p.is_file():
        return None
    try:
        with p.open("rb") as f:
            header_raw = f.readline()
            if not header_raw:
                return None
            f.seek(0, io.SEEK_END)
            size = f.tell()
            read_from = max(0, size - 16384)
            f.seek(read_from)
            tail = f.read().decode("utf-8-sig", errors="replace")
        header = next(csv.reader([header_raw.decode("utf-8-sig", errors="replace").strip()]))
        rows = [ln.strip() for ln in tail.splitlines() if ln.strip()]
        if not rows:
            return None
        last_vals = next(csv.reader([rows[-1]]))
        if len(last_vals) < 3 or last_vals[0].lower() == "date":
            return None
    except Exception:
        return None

    cpu_pkg: List[float] = []
    cpu_any: List[float] = []
    gpu_t: List[float] = []
    ssd_t: List[float] = []
    throttling: Optional[bool] = None

    for name, val in zip(header, last_vals):
        low = name.lower()
        if "cpu package" in low and "[°c]" in low or ("cpu package" in low and "c]" in low):
            v = _parse_number(val)
            if v is not None and 0.0 < v < 130.0:
                cpu_pkg.append(v)
        elif ("core temperatures" in low or "cpu (tctl" in low or "core max" in low) and "c]" in low:
            v = _parse_number(val)
            if v is not None and 0.0 < v < 130.0:
                cpu_any.append(v)
        elif "gpu temperature" in low and "c]" in low:
            v = _parse_number(val)
            if v is not None and 0.0 < v < 130.0:
                gpu_t.append(v)
        elif ("drive temperature" in low or "ssd" in low) and "c]" in low:
            v = _parse_number(val)
            if v is not None and 0.0 < v < 130.0:
                ssd_t.append(v)
        elif "core thermal throttling" in low or "package/ring thermal throttling" in low:
            sval = str(val).strip().lower()
            if sval in ("yes", "1", "true"):
                throttling = True
            elif sval in ("no", "0", "false") and throttling is None:
                throttling = False

    return {
        "cpu_temp_c": max(cpu_pkg) if cpu_pkg else (max(cpu_any) if cpu_any else None),
        "gpu_temp_c": max(gpu_t) if gpu_t else None,
        "ssd_temp_c": max(ssd_t) if ssd_t else None,
        "cpu_throttling": throttling,
    }


def read_nvidia_smi() -> Optional[dict]:
    """Read NVIDIA GPU telemetry via official nvidia-smi CLI if present."""
    bin_path = shutil.which("nvidia-smi")
    if not bin_path:
        return None
    kwargs = {"creationflags": CREATE_NO_WINDOW} if sys.platform == "win32" else {}
    try:
        res = subprocess.run(
            [bin_path, "--query-gpu=temperature.gpu,utilization.gpu,power.draw", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=3, **kwargs,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return None
        temps: List[float] = []
        utils: List[float] = []
        powers: List[float] = []
        for ln in res.stdout.strip().splitlines():
            parts = [x.strip() for x in ln.split(",")]
            if len(parts) >= 2:
                t = _parse_number(parts[0])
                u = _parse_number(parts[1])
                pw = _parse_number(parts[2]) if len(parts) >= 3 else None
                if t is not None:
                    temps.append(t)
                if u is not None:
                    utils.append(u)
                if pw is not None:
                    powers.append(pw)
        return {
            "gpu_temp_c": max(temps) if temps else None,
            "gpu_util_pct": max(utils) if utils else None,
            "gpu_power_w": round(sum(powers), 2) if powers else None,
        }
    except Exception:
        return None


def collect_snapshot(
    lhm_url: str = "http://127.0.0.1:8085/data.json",
    hwinfo_csv: str = "",
) -> SensorSnapshot:
    snap = SensorSnapshot(timestamp=time.time())

    # 1. psutil baseline (always available)
    snap.cpu_load_pct = round(psutil.cpu_percent(interval=None), 1)
    snap.ram_used_pct = round(psutil.virtual_memory().percent, 1)
    batt = psutil.sensors_battery()
    if batt is not None:
        snap.on_ac = bool(batt.power_plugged)
        snap.battery_pct = round(float(batt.percent), 1)
    snap.sources.append("psutil")

    # 2. HWiNFO64 CSV log (if configured)
    if hwinfo_csv:
        hw = parse_hwinfo_csv_tail(Path(hwinfo_csv))
        if hw:
            snap.sources.append("hwinfo_csv")
            if hw.get("cpu_temp_c") is not None:
                snap.cpu_temp_c = hw["cpu_temp_c"]
            if hw.get("gpu_temp_c") is not None:
                snap.gpu_temp_c = hw["gpu_temp_c"]
            if hw.get("ssd_temp_c") is not None:
                snap.ssd_temp_c = hw["ssd_temp_c"]
            if hw.get("cpu_throttling") is not None:
                snap.cpu_throttling = hw["cpu_throttling"]

    # 3. LibreHardwareMonitor local JSON API (fills any missing temps/throttling)
    if lhm_url and (snap.cpu_temp_c is None or snap.ssd_temp_c is None or snap.gpu_temp_c is None or snap.cpu_throttling is None):
        lhm = read_libre_hardware_monitor(lhm_url)
        if lhm:
            snap.sources.append("librehardwaremonitor")
            if snap.cpu_temp_c is None and lhm.get("cpu_temp_c") is not None:
                snap.cpu_temp_c = lhm["cpu_temp_c"]
            if snap.gpu_temp_c is None and lhm.get("gpu_temp_c") is not None:
                snap.gpu_temp_c = lhm["gpu_temp_c"]
            if snap.ssd_temp_c is None and lhm.get("ssd_temp_c") is not None:
                snap.ssd_temp_c = lhm["ssd_temp_c"]
            if snap.cpu_throttling is None and lhm.get("cpu_throttling") is not None:
                snap.cpu_throttling = lhm["cpu_throttling"]

    # 4. nvidia-smi (official NVIDIA telemetry)
    nv = read_nvidia_smi()
    if nv:
        snap.sources.append("nvidia-smi")
        if snap.gpu_temp_c is None and nv.get("gpu_temp_c") is not None:
            snap.gpu_temp_c = nv["gpu_temp_c"]
        snap.gpu_util_pct = nv.get("gpu_util_pct")
        snap.gpu_power_w = nv.get("gpu_power_w")

    return snap
