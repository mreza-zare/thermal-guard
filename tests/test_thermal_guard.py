"""Isolated unit tests for thermal-guard sensors, policy, safety invariants, and recovery."""

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from guard import PROTECTED_PROCESS_NAMES, ProcessGuard, _is_safe_target
from policy import ThermalPolicy, ThermalStateMachine
from sensors import SensorSnapshot, _is_loopback_url, parse_hwinfo_csv_tail, parse_lhm_tree


class _FakeProc:
    def __init__(self, pid: int, name: str):
        self.pid = pid
        self._name = name

    def name(self) -> str:
        return self._name


class TestThermalGuard(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="tg_test_"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_loopback_security_check(self):
        self.assertTrue(_is_loopback_url("http://127.0.0.1:8085/data.json"))
        self.assertTrue(_is_loopback_url("http://localhost:8085/data.json"))
        self.assertFalse(_is_loopback_url("http://example.com:8085/data.json"))
        self.assertFalse(_is_loopback_url("file:///etc/passwd"))

    def test_lhm_json_and_hwinfo_csv_parsers(self):
        lhm_fixture = {
            "Text": "Sensor",
            "Children": [
                {
                    "Text": "Intel Core i5-10300H",
                    "Type": "Hardware",
                    "Children": [
                        {"Text": "Temperatures", "Children": [
                            {"Text": "CPU Package", "Value": "84.5 °C"},
                            {"Text": "Core #1", "Value": "82.0 °C"},
                            {"Text": "CPU Core #1 Distance to TjMax", "Value": "18.0 °C"},
                        ]}
                    ],
                },
                {
                    "Text": "NVMe SSD",
                    "Type": "Hardware",
                    "Children": [
                        {"Text": "Temperatures", "Children": [
                            {"Text": "Drive Temperature", "Value": "49.0 °C"},
                            {"Text": "Warning Temperature", "Value": "86.0 °C"},
                            {"Text": "Critical Temperature", "Value": "89.0 °C"},
                        ]}
                    ],
                },
                {
                    "Text": "NVIDIA GPU",
                    "Type": "Hardware",
                    "Children": [
                        {"Text": "Temperatures", "Children": [
                            {"Text": "GPU Core", "Value": "56.0 °C"},
                            {"Text": "GPU Hot Spot", "Value": "69.5 °C"},
                        ]}
                    ],
                },
            ],
        }
        parsed = parse_lhm_tree(lhm_fixture)
        self.assertEqual(parsed["cpu_temp_c"], 84.5)
        self.assertEqual(parsed["ssd_temp_c"], 49.0)
        self.assertEqual(parsed["gpu_temp_c"], 56.0)
        self.assertFalse(parsed["cpu_throttling"])

        lhm_fixture["Children"][0]["Children"][0]["Children"][2]["Value"] = "1.0 °C"
        self.assertTrue(parse_lhm_tree(lhm_fixture)["cpu_throttling"])

        csv_file = self.tmp / "hwinfo.csv"
        csv_file.write_text(
            "Date,Time,CPU Package [°C],Drive Temperature [°C],GPU Temperature [°C],Core Thermal Throttling [Yes/No]\n"
            "29.12.2026,19:30:00,72.0,45.0,50.0,No\n"
            "29.12.2026,19:30:03,89.5,51.0,61.0,Yes\n",
            encoding="utf-8",
        )
        hw = parse_hwinfo_csv_tail(csv_file)
        self.assertEqual(hw["cpu_temp_c"], 89.5)
        self.assertEqual(hw["ssd_temp_c"], 51.0)
        self.assertEqual(hw["gpu_temp_c"], 61.0)
        self.assertTrue(hw["cpu_throttling"])

    def test_debounce_hysteresis_emergency_and_duty_cycle(self):
        pol = ThermalPolicy(
            cpu_warn_c=86, cpu_pause_c=93, cpu_resume_c=78, cpu_emergency_c=98,
            sustain_seconds=10, min_cooldown_seconds=60, duty_work_min=45, duty_rest_min=5,
        )
        sm = ThermalStateMachine(pol)

        # Brief 2s spike above pause_c must NOT pause (debounce)
        d1 = sm.step(SensorSnapshot(timestamp=0, cpu_temp_c=94.0))
        d2 = sm.step(SensorSnapshot(timestamp=2, cpu_temp_c=94.0))
        self.assertEqual(d1.state, "WARNING")
        self.assertEqual(d2.action, "NONE")

        # Sustained >= 10s triggers PAUSE -> COOLDOWN
        d3 = sm.step(SensorSnapshot(timestamp=11, cpu_temp_c=94.0))
        self.assertEqual(d3.state, "COOLDOWN")
        self.assertEqual(d3.action, "PAUSE")

        # Still within min_cooldown_seconds even if cool -> stays COOLDOWN
        d4 = sm.step(SensorSnapshot(timestamp=30, cpu_temp_c=70.0))
        self.assertEqual(d4.state, "COOLDOWN")
        self.assertEqual(d4.action, "NONE")

        # Past min_cooldown_seconds, but temp still above resume_c (78) -> stays COOLDOWN
        d5 = sm.step(SensorSnapshot(timestamp=80, cpu_temp_c=82.0))
        self.assertEqual(d5.state, "COOLDOWN")
        self.assertEqual(d5.action, "NONE")

        # Drops below resume_c after min_cooldown_seconds -> RESUME
        d6 = sm.step(SensorSnapshot(timestamp=85, cpu_temp_c=77.0))
        self.assertEqual(d6.state, "NORMAL")
        self.assertEqual(d6.action, "RESUME")

        # Emergency triggers immediately without debounce
        d7 = sm.step(SensorSnapshot(timestamp=90, cpu_temp_c=98.5))
        self.assertEqual(d7.state, "EMERGENCY")
        self.assertEqual(d7.action, "ALERT_EMERGENCY")

        # Periodic duty-cycle works even when cpu_temp_c is None
        sm2 = ThermalStateMachine(ThermalPolicy(duty_work_min=10, duty_rest_min=2))
        self.assertEqual(sm2.step(SensorSnapshot(timestamp=0), watched_active=True).action, "NONE")
        self.assertEqual(sm2.step(SensorSnapshot(timestamp=601), watched_active=True).action, "PAUSE")
        self.assertEqual(sm2.step(SensorSnapshot(timestamp=650), watched_active=True).state, "COOLDOWN")
        self.assertEqual(sm2.step(SensorSnapshot(timestamp=725), watched_active=True).action, "RESUME")

    def test_leaky_bucket_jitter_and_cooldown_backoff(self):
        pol = ThermalPolicy(
            cpu_warn_c=86, cpu_pause_c=93, cpu_resume_c=78, cpu_emergency_c=98,
            sustain_seconds=10, min_cooldown_seconds=60, max_cooldown_seconds=300,
            duty_work_min=0, duty_rest_min=0,
        )
        sm = ThermalStateMachine(pol)
        # Brief 1-sample dip into WARNING (91C) must decay, not reset sustained counter to 0
        sm.step(SensorSnapshot(timestamp=0, cpu_temp_c=95.0))
        sm.step(SensorSnapshot(timestamp=4, cpu_temp_c=95.0))
        sm.step(SensorSnapshot(timestamp=8, cpu_temp_c=95.0))
        d_dip = sm.step(SensorSnapshot(timestamp=11, cpu_temp_c=91.0))
        self.assertEqual(d_dip.state, "WARNING")
        d_pause = sm.step(SensorSnapshot(timestamp=15, cpu_temp_c=95.0))
        self.assertEqual(d_pause.action, "PAUSE")  # 8 - 1.5 + 4 = 10.5s >= 10s

        # 1st cooldown resumes after 60s
        self.assertEqual(sm.step(SensorSnapshot(timestamp=76, cpu_temp_c=70.0)).action, "RESUME")

        # Repeat pause within 180s escalates cooldown to 120s
        sm.step(SensorSnapshot(timestamp=80, cpu_temp_c=95.0))
        self.assertEqual(sm.step(SensorSnapshot(timestamp=90, cpu_temp_c=95.0)).action, "PAUSE")
        self.assertEqual(sm.step(SensorSnapshot(timestamp=160, cpu_temp_c=60.0)).state, "COOLDOWN")  # 70s < 120s
        self.assertEqual(sm.step(SensorSnapshot(timestamp=211, cpu_temp_c=60.0)).action, "RESUME")  # 121s >= 120s

        # After 180s clean running, streak resets back to 60s
        sm.step(SensorSnapshot(timestamp=400, cpu_temp_c=75.0))
        sm.step(SensorSnapshot(timestamp=405, cpu_temp_c=95.0))
        self.assertEqual(sm.step(SensorSnapshot(timestamp=415, cpu_temp_c=95.0)).action, "PAUSE")
        self.assertEqual(sm.step(SensorSnapshot(timestamp=476, cpu_temp_c=60.0)).action, "RESUME")

    def test_protected_os_and_self_pid_never_targeted(self):
        my_pid = os.getpid()
        protected_pids = {my_pid, 1}
        allow = {"python.exe", "explorer.exe", "ffmpeg.exe"}
        self.assertFalse(_is_safe_target(_FakeProc(my_pid, "python.exe"), allow, protected_pids))
        self.assertFalse(_is_safe_target(_FakeProc(999, "explorer.exe"), allow, protected_pids))
        self.assertFalse(_is_safe_target(_FakeProc(999, "csrss.exe"), set(PROTECTED_PROCESS_NAMES), protected_pids))
        self.assertTrue(_is_safe_target(_FakeProc(12345, "ffmpeg.exe"), allow, protected_pids))

    def test_battery_guard_and_dry_run_ledger_safety(self):
        sm = ThermalStateMachine(ThermalPolicy(battery_pause_pct=20.0))
        self.assertEqual(sm.step(SensorSnapshot(timestamp=0, on_ac=False, battery_pct=18.0)).action, "PAUSE")
        self.assertEqual(sm.step(SensorSnapshot(timestamp=5, on_ac=False, battery_pct=15.0)).state, "COOLDOWN")
        self.assertEqual(sm.step(SensorSnapshot(timestamp=10, on_ac=True, battery_pct=16.0)).action, "RESUME")

        ledger = self.tmp / "active_suspended.json"
        ledger.write_text(json.dumps({"pids": {"999999": {"name": "ffmpeg.exe", "create_time": 1.0}}}), encoding="utf-8")
        guard = ProcessGuard(["ffmpeg.exe"], state_path=ledger, dry_run=False)
        stale = guard.load_stale_ledger()
        self.assertIn(999999, stale)
        # Resuming non-existent stale PID clears ledger safely without raising
        guard.resume_all(include_ledger=True)
        self.assertFalse(ledger.exists())

    def test_mcp_server_tools_and_preflight_gate(self):
        try:
            import mcp_server
        except ImportError:
            return
        st = mcp_server.get_status(lhm_url="", hwinfo_csv="")
        self.assertIn("psutil", st["sources"])
        self.assertFalse(mcp_server.get_watch_status()["running"])
        self.assertFalse(mcp_server.stop_watch()["ok"])
        ok_res = mcp_server.check_thermal_ok(max_gpu_c=200.0, min_battery_pct=0.0, lhm_url="", hwinfo_csv="")
        self.assertTrue(ok_res["ok"])
        self.assertEqual(ok_res["reasons"], [])
        if st.get("gpu_temp_c") is not None:
            bad = mcp_server.check_thermal_ok(max_gpu_c=1.0, lhm_url="", hwinfo_csv="")
            self.assertFalse(bad["ok"])
            self.assertTrue(bad["reasons"])
        self.assertIsInstance(mcp_server.resume_all()["resumed_pids"], list)

    def test_cross_app_cooldown_coordination(self):
        import cooldown_sync

        coord_file = self.tmp / "cooldown_state.json"
        old_env = os.environ.get("MEDIA_SUITE_COOLDOWN_FILE")
        os.environ["MEDIA_SUITE_COOLDOWN_FILE"] = str(coord_file)
        try:
            cooldown_sync.mark_cooldown_started("media-archive-compressor", "duty", 120.0, now=1000.0)
            active, rem = cooldown_sync.is_other_cooldown_active(cooldown_sync.read_cooldown(), "thermal-guard", 1030.0)
            self.assertTrue(active)
            self.assertAlmostEqual(rem, 90.0, places=1)
            # Same owner never treats itself as a peer
            self.assertFalse(cooldown_sync.is_other_cooldown_active(cooldown_sync.read_cooldown(), "media-archive-compressor", 1030.0)[0])

            # Dead PID is treated as stale, never blocks
            stale = {"owner": "media-archive-compressor", "owner_pid": 999999, "cooldown_until": 2000.0}
            self.assertFalse(cooldown_sync.is_other_cooldown_active(stale, "thermal-guard", 1000.0)[0])

            # State machine defers duty timer while peer cools, yet keeps emergency active
            sm = ThermalStateMachine(ThermalPolicy(duty_work_min=10, duty_rest_min=2))
            sm.step(SensorSnapshot(timestamp=0.0), watched_active=True)
            sm.step(SensorSnapshot(timestamp=550.0), watched_active=True)
            sm.sync_external_cooldown(560.0, active=True)
            self.assertEqual(sm.step(SensorSnapshot(timestamp=600.0), watched_active=True).action, "NONE")
            self.assertEqual(sm.step(SensorSnapshot(timestamp=605.0, cpu_temp_c=99.0), watched_active=True).action, "ALERT_EMERGENCY")

            # After peer finishes, duty timer aligns to elapsed time since last_cooldown_ended
            sm2 = ThermalStateMachine(ThermalPolicy(duty_work_min=10, duty_rest_min=2))
            sm2.sync_external_cooldown(1060.0, active=False, last_ended=1000.0)
            self.assertAlmostEqual(sm2._work_accum_s, 60.0, places=1)

            cooldown_sync.mark_cooldown_ended("media-archive-compressor", now=1120.0)
            self.assertEqual(cooldown_sync.read_cooldown()["cooldown_until"], 0.0)
            self.assertEqual(cooldown_sync.read_cooldown()["last_cooldown_ended"], 1120.0)
        finally:
            if old_env is None:
                os.environ.pop("MEDIA_SUITE_COOLDOWN_FILE", None)
            else:
                os.environ["MEDIA_SUITE_COOLDOWN_FILE"] = old_env


if __name__ == "__main__":
    unittest.main()
