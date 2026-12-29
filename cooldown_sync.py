"""Lightweight cross-process periodic cooldown coordination for the media suite.

Both ``thermal-guard`` and ``media-archive-compressor`` share a single small atomic JSON file
(override with ``MEDIA_SUITE_COOLDOWN_FILE``) so whichever hits its duty limit first runs the
cooldown while the other defers and resets its work clock instead of resting twice.
"""

import json
import os
import sys
import time
from pathlib import Path
from typing import Optional, Tuple

import psutil

MAX_COOLDOWN_SPAN_S = 3600.0


def get_cooldown_path() -> Path:
    env = os.environ.get("MEDIA_SUITE_COOLDOWN_FILE", "").strip()
    if env:
        return Path(env)
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "media-suite" / "cooldown_state.json"
    return Path.home() / ".local" / "share" / "media-suite" / "cooldown_state.json"


def read_cooldown() -> dict:
    path = get_cooldown_path()
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_cooldown(payload: dict) -> None:
    path = get_cooldown_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.stem}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt + 1 >= 5:
                    raise
                time.sleep(0.05 * (attempt + 1))
    except OSError:
        pass


def is_other_cooldown_active(data: dict, self_owner: str, now: float) -> Tuple[bool, float]:
    owner = str(data.get("owner") or "")
    if not owner or owner == self_owner:
        return False, 0.0
    try:
        pid = int(data.get("owner_pid") or 0)
        until = float(data.get("cooldown_until") or 0.0)
    except (TypeError, ValueError):
        return False, 0.0
    rem = until - now
    if pid <= 0 or rem <= 0.0 or rem > MAX_COOLDOWN_SPAN_S:
        return False, 0.0
    try:
        if not psutil.pid_exists(pid):
            return False, 0.0
    except Exception:
        return False, 0.0
    return True, rem


def mark_cooldown_started(owner: str, kind: str, duration_s: float, now: Optional[float] = None) -> None:
    ts = time.time() if now is None else float(now)
    cur = read_cooldown()
    cur.update(
        {
            "owner": owner,
            "owner_pid": os.getpid(),
            "kind": kind,
            "cooldown_until": ts + max(0.0, float(duration_s)),
            "updated_at": ts,
        }
    )
    _write_cooldown(cur)


def mark_cooldown_ended(owner: str, now: Optional[float] = None) -> float:
    ts = time.time() if now is None else float(now)
    cur = read_cooldown()
    cur_owner = str(cur.get("owner") or "")
    cur_pid = int(cur.get("owner_pid") or 0) if str(cur.get("owner_pid") or "").isdigit() else 0
    if cur_owner in ("", owner) and cur_pid in (0, os.getpid()):
        cur["owner"] = ""
        cur["owner_pid"] = 0
        cur["cooldown_until"] = 0.0
    cur["last_cooldown_ended"] = ts
    cur["last_owner"] = owner
    cur["updated_at"] = ts
    _write_cooldown(cur)
    return ts


def clear_owned_cooldown(owner: str) -> None:
    cur = read_cooldown()
    try:
        pid = int(cur.get("owner_pid") or 0)
    except (TypeError, ValueError):
        pid = 0
    if str(cur.get("owner") or "") == owner and pid == os.getpid():
        cur["owner"] = ""
        cur["owner_pid"] = 0
        cur["cooldown_until"] = 0.0
        cur["updated_at"] = time.time()
        _write_cooldown(cur)
