"""Pure, deterministic thermal hysteresis state machine with debounce and duty-cycle cooling."""

from dataclasses import asdict, dataclass
from typing import List, Optional, Tuple

from sensors import SensorSnapshot


@dataclass
class ThermalPolicy:
    cpu_warn_c: float = 86.0
    cpu_pause_c: float = 93.0
    cpu_resume_c: float = 78.0
    cpu_emergency_c: float = 98.0
    gpu_warn_c: float = 80.0
    gpu_pause_c: float = 86.0
    gpu_resume_c: float = 74.0
    gpu_emergency_c: float = 92.0
    ssd_warn_c: float = 65.0
    ssd_pause_c: float = 72.0
    ssd_resume_c: float = 60.0
    sustain_seconds: float = 35.0
    min_cooldown_seconds: float = 60.0
    max_cooldown_seconds: float = 300.0
    battery_pause_pct: float = 20.0
    duty_work_min: float = 45.0
    duty_rest_min: float = 5.0

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Optional[dict]) -> "ThermalPolicy":
        if not data:
            return cls()
        known = {k: data[k] for k in cls.__dataclass_fields__ if k in data}
        return cls(**known)


@dataclass
class PolicyDecision:
    state: str          # NORMAL | WARNING | COOLDOWN | EMERGENCY
    action: str         # NONE | PAUSE | RESUME | ALERT_EMERGENCY
    reasons: List[str]


class ThermalStateMachine:
    """Evaluates SensorSnapshot streams with debounce, hysteresis, and optional duty-cycle rest."""

    def __init__(self, policy: ThermalPolicy):
        self.policy = policy
        self.state = "NORMAL"
        self._hot_accum_s: float = 0.0
        self._cooldown_started: Optional[float] = None
        self._cooldown_kind: str = ""  # "thermal" | "duty" | "battery"
        self._thermal_streak: int = 0
        self._last_thermal_resume: Optional[float] = None
        self._work_accum_s: float = 0.0
        self._last_ts: Optional[float] = None

    def _thermal_cooldown_target(self) -> float:
        p = self.policy
        scale = 2 ** max(0, self._thermal_streak - 1)
        return min(max(p.min_cooldown_seconds, p.max_cooldown_seconds), p.min_cooldown_seconds * scale)

    def sync_external_cooldown(self, now: float, active: bool = False, last_ended: float = 0.0) -> None:
        """Align the periodic duty timer with a peer app's cooldown without bypassing thermal guards."""
        if self.state in ("COOLDOWN", "EMERGENCY"):
            return
        if active:
            self._work_accum_s = 0.0
            return
        work_limit_s = self.policy.duty_work_min * 60.0
        if work_limit_s > 0 and last_ended > 0 and 0.0 <= (now - last_ended) < work_limit_s:
            self._work_accum_s = max(0.0, now - last_ended)

    def _check_levels(self, snap: SensorSnapshot) -> Tuple[List[str], List[str], List[str], bool]:
        p = self.policy
        emerg: List[str] = []
        pause: List[str] = []
        warn: List[str] = []

        if snap.cpu_temp_c is not None:
            if snap.cpu_temp_c >= p.cpu_emergency_c:
                emerg.append(f"CPU {snap.cpu_temp_c:.1f}C >= {p.cpu_emergency_c:.0f}C")
            elif snap.cpu_temp_c >= p.cpu_pause_c:
                pause.append(f"CPU {snap.cpu_temp_c:.1f}C >= {p.cpu_pause_c:.0f}C")
            elif snap.cpu_temp_c >= p.cpu_warn_c:
                warn.append(f"CPU {snap.cpu_temp_c:.1f}C >= {p.cpu_warn_c:.0f}C")

        if snap.gpu_temp_c is not None:
            if snap.gpu_temp_c >= p.gpu_emergency_c:
                emerg.append(f"GPU {snap.gpu_temp_c:.1f}C >= {p.gpu_emergency_c:.0f}C")
            elif snap.gpu_temp_c >= p.gpu_pause_c:
                pause.append(f"GPU {snap.gpu_temp_c:.1f}C >= {p.gpu_pause_c:.0f}C")
            elif snap.gpu_temp_c >= p.gpu_warn_c:
                warn.append(f"GPU {snap.gpu_temp_c:.1f}C >= {p.gpu_warn_c:.0f}C")

        if snap.ssd_temp_c is not None:
            if snap.ssd_temp_c >= p.ssd_pause_c:
                pause.append(f"SSD {snap.ssd_temp_c:.1f}C >= {p.ssd_pause_c:.0f}C")
            elif snap.ssd_temp_c >= p.ssd_warn_c:
                warn.append(f"SSD {snap.ssd_temp_c:.1f}C >= {p.ssd_warn_c:.0f}C")

        if snap.cpu_throttling is True:
            warn.append("CPU thermal throttling active")

        battery_low = (
            snap.on_ac is False
            and snap.battery_pct is not None
            and p.battery_pause_pct > 0
            and snap.battery_pct <= p.battery_pause_pct
        )
        return emerg, pause, warn, battery_low

    def _is_cool_enough(self, snap: SensorSnapshot) -> bool:
        p = self.policy
        if snap.cpu_temp_c is not None and snap.cpu_temp_c > p.cpu_resume_c:
            return False
        if snap.gpu_temp_c is not None and snap.gpu_temp_c > p.gpu_resume_c:
            return False
        if snap.ssd_temp_c is not None and snap.ssd_temp_c > p.ssd_resume_c:
            return False
        return True

    def step(self, snap: SensorSnapshot, watched_active: bool = True) -> PolicyDecision:
        p = self.policy
        now = float(snap.timestamp)
        dt = 0.0 if self._last_ts is None else max(0.0, now - self._last_ts)
        self._last_ts = now

        emerg, pause, warn, battery_low = self._check_levels(snap)

        # 1. Immediate emergency escalation (no debounce)
        if emerg:
            prev = self.state
            if prev != "EMERGENCY":
                if self._last_thermal_resume is not None and (now - self._last_thermal_resume) <= 180.0:
                    self._thermal_streak += 1
                else:
                    self._thermal_streak = 1
            self._cooldown_started = self._cooldown_started or now
            self._cooldown_kind = "thermal"
            self._work_accum_s = 0.0
            self.state = "EMERGENCY"
            return PolicyDecision(
                state="EMERGENCY",
                action="ALERT_EMERGENCY" if prev != "EMERGENCY" else "NONE",
                reasons=emerg,
            )

        # 2. Currently paused (COOLDOWN or recovering from EMERGENCY)
        if self.state in ("COOLDOWN", "EMERGENCY"):
            elapsed_cool = now - (self._cooldown_started or now)
            if self._cooldown_kind == "battery":
                if not battery_low:
                    self._cooldown_started = None
                    self._cooldown_kind = ""
                    self.state = "NORMAL"
                    return PolicyDecision(state="NORMAL", action="RESUME", reasons=["AC restored or battery recovered"])
                return PolicyDecision(state="COOLDOWN", action="NONE", reasons=[f"battery low ({snap.battery_pct:.0f}%)"])

            if self._cooldown_kind == "duty":
                rest_target = max(1.0, p.duty_rest_min * 60.0)
                if elapsed_cool >= rest_target and self._is_cool_enough(snap):
                    self._cooldown_started = None
                    self._cooldown_kind = ""
                    self.state = "NORMAL"
                    return PolicyDecision(state="NORMAL", action="RESUME", reasons=[f"duty cooldown complete ({p.duty_rest_min:g}m)"])
                rem = max(0.0, rest_target - elapsed_cool)
                return PolicyDecision(state="COOLDOWN", action="NONE", reasons=[f"duty cooldown ({rem:.0f}s left)"])

            # Thermal cooldown: exponential backoff on repeat pauses + hysteresis resume temps
            cool_target = self._thermal_cooldown_target()
            if elapsed_cool >= cool_target and self._is_cool_enough(snap) and not battery_low:
                self._cooldown_started = None
                self._cooldown_kind = ""
                self._hot_accum_s = 0.0
                self._last_thermal_resume = now
                self.state = "NORMAL"
                return PolicyDecision(state="NORMAL", action="RESUME", reasons=["temperatures cooled below resume thresholds"])
            rem = max(0.0, cool_target - elapsed_cool)
            if pause:
                return PolicyDecision(state=self.state, action="NONE", reasons=pause)
            return PolicyDecision(state=self.state, action="NONE", reasons=[f"cooling down ({rem:.0f}s left, streak {self._thermal_streak})"])

        # Reset repeat-pause backoff after running cleanly for 3 minutes
        if self._thermal_streak and self._last_thermal_resume is not None and (now - self._last_thermal_resume) >= 180.0:
            self._thermal_streak = 0

        # 3. Battery guard when unplugged
        if battery_low:
            self._cooldown_started = now
            self._cooldown_kind = "battery"
            self._work_accum_s = 0.0
            self.state = "COOLDOWN"
            return PolicyDecision(state="COOLDOWN", action="PAUSE", reasons=[f"unplugged low battery ({snap.battery_pct:.0f}%)"])

        # 4. Sustained thermal pause (leaky-bucket debounce against brief spikes and 1-sample dips)
        if pause:
            self._hot_accum_s += min(dt, 10.0)
            if self._hot_accum_s >= p.sustain_seconds:
                if self._last_thermal_resume is not None and (now - self._last_thermal_resume) <= 180.0:
                    self._thermal_streak += 1
                else:
                    self._thermal_streak = 1
                self._cooldown_started = now
                self._cooldown_kind = "thermal"
                self._work_accum_s = 0.0
                self.state = "COOLDOWN"
                return PolicyDecision(state="COOLDOWN", action="PAUSE", reasons=pause)
            self.state = "WARNING"
            return PolicyDecision(state="WARNING", action="NONE", reasons=pause + [f"sustained {int(self._hot_accum_s)}/{p.sustain_seconds:.0f}s"])
        elif warn:
            self._hot_accum_s = max(0.0, self._hot_accum_s - dt * 0.5)
        else:
            self._hot_accum_s = 0.0

        # 5. Optional periodic duty-cycle cooldown (protects even when CPU temp sensor is unavailable)
        if watched_active and p.duty_work_min > 0 and p.duty_rest_min > 0:
            self._work_accum_s += dt
            if self._work_accum_s >= p.duty_work_min * 60.0:
                self._work_accum_s = 0.0
                self._cooldown_started = now
                self._cooldown_kind = "duty"
                self.state = "COOLDOWN"
                return PolicyDecision(
                    state="COOLDOWN",
                    action="PAUSE",
                    reasons=[f"periodic duty cooldown ({p.duty_rest_min:g}m rest after {p.duty_work_min:g}m work)"],
                )

        if warn:
            self.state = "WARNING"
            return PolicyDecision(state="WARNING", action="NONE", reasons=warn)

        self.state = "NORMAL"
        return PolicyDecision(state="NORMAL", action="NONE", reasons=[])
