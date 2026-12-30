#!/usr/bin/env python3
"""Offline unit tests for gardecam.py — never touch Wi-Fi, Bluetooth, or the camera."""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "gardecam.py"


def load_module(env_file: Path):
    name = "gardecam_under_test"
    spec = importlib.util.spec_from_file_location(name, SCRIPT)
    module = importlib.util.module_from_spec(spec)
    with mock.patch.dict(os.environ, {"GARDECAM_ENV": str(env_file)}, clear=False):
        os.environ.pop("GARDECAM_BLE_MAC", None)
        spec.loader.exec_module(module)
    return module


class BackendHelpersTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="gardecam-test-")
        cls.cfg = Path(cls.tmp.name) / "env"
        cls.cfg.write_text("GARDECAM_BLE_MAC=AA:BB:CC:DD:EE:FF\nGARDECAM_IFACE=wlp9s0\n", encoding="utf-8")
        cls.gc = load_module(cls.cfg)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_normalize_ble_mac_formats(self):
        for raw in ("02:11:22:33:44:55", "021122334455", "02-11-22-33-44-55"):
            self.assertEqual(self.gc.normalize_ble_mac(raw), "02:11:22:33:44:55")
        for bad in ("", "1234", "GG:GG:GG:GG:GG:GG", "AA:BB:CC"):
            with self.assertRaises(ValueError):
                self.gc.normalize_ble_mac(bad)

    def test_normalize_iface(self):
        self.assertEqual(self.gc.normalize_iface(" wlp3s0 "), "wlp3s0")
        for bad in ("", "wlan0; reboot", "eth0 -f", "a" * 33):
            with self.assertRaises(ValueError):
                self.gc.normalize_iface(bad)

    def test_load_env_precedence_and_user_env(self):
        # User env file loaded before HERE/.env and using setdefault wins over it,
        # while explicit process environment always wins.
        self.assertEqual(self.gc.BLE_MAC, "AA:BB:CC:DD:EE:FF")
        self.assertEqual(self.gc.IFACE, "wlp9s0")
        with mock.patch.dict(os.environ, {"CUSTOM_KEY": "from_process"}, clear=False):
            f1 = Path(self.tmp.name) / "first.env"
            f2 = Path(self.tmp.name) / "second.env"
            f1.write_text("CUSTOM_KEY=from_first\nONLY_FIRST=yes\n", encoding="utf-8")
            f2.write_text("CUSTOM_KEY=from_second\nONLY_FIRST=no\n", encoding="utf-8")
            self.gc.load_env(f1)
            self.gc.load_env(f2)
            self.assertEqual(os.environ["CUSTOM_KEY"], "from_process")
            self.assertEqual(os.environ["ONLY_FIRST"], "yes")

    def test_sd_mb(self):
        self.assertEqual(self.gc.sd_mb(61790720), 60342.5)
        self.assertEqual(self.gc.sd_mb(0), 0.0)
        self.assertEqual(self.gc.sd_mb("bad"), 0.0)
        self.assertEqual(self.gc.sd_mb(None), 0.0)

    def test_battery_status(self):
        pct, mv = self.gc.battery_status({"voltage": 99, "vol_value": 4108})
        self.assertEqual(pct, 99.0)
        self.assertEqual(mv, 4108)
        pct, mv = self.gc.battery_status({"voltage": 3950})
        self.assertEqual(mv, 3950)
        self.assertTrue(70 <= pct <= 78)

    def test_default_home_connection_no_hardcoded_ssid(self):
        def fake_nm(*args, timeout=30):
            # "nm connection show <name>"
            name = args[-1] if len(args) >= 3 else ""
            exists = name == "Home Wi-Fi"
            return types.SimpleNamespace(returncode=0 if exists else 10, stdout="", stderr="")

        with mock.patch.object(self.gc, "nm", side_effect=fake_nm):
            with mock.patch.dict(os.environ, {"GARDECAM_HOME_SSID": "Home Wi-Fi"}, clear=False):
                with mock.patch.object(self.gc, "current_connection", return_value="gardecam"):
                    self.assertEqual(self.gc.default_home_connection(), "Home Wi-Fi")

            with mock.patch.dict(os.environ, {"GARDECAM_HOME_SSID": "Missing SSID"}, clear=False):
                with mock.patch.object(self.gc, "current_connection", return_value="Other Wi-Fi"):
                    self.assertEqual(self.gc.default_home_connection(), "Other Wi-Fi")
                with mock.patch.object(self.gc, "current_connection", return_value="CAM8Z8_AABBCCDDEEFF"):
                    self.assertEqual(self.gc.default_home_connection(), "")
                with mock.patch.object(self.gc, "current_connection", return_value="gardecam"):
                    self.assertEqual(self.gc.default_home_connection(), "")


class WifiSecretHandlingTest(unittest.TestCase):
    """The camera hotspot password must never appear on a command line."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="gardecam-wifi-")
        cls.cfg = Path(cls.tmp.name) / "env"
        cls.cfg.write_text("GARDECAM_BLE_MAC=AA:BB:CC:DD:EE:FF\n", encoding="utf-8")
        cls.gc = load_module(cls.cfg)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_password_never_on_command_line(self):
        calls = []

        def fake_run(cmd, timeout=30, input=None):
            calls.append((list(cmd), input))
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")

        with mock.patch.object(self.gc, "run", side_effect=fake_run):
            self.gc.activate_wifi_profile("gardecam", "wlan0", "S3cretPass!99")
        self.assertEqual(len(calls), 1)
        cmd, stdin_data = calls[0]
        self.assertNotIn("S3cretPass!99", " ".join(cmd), "password must never appear in argv")
        self.assertEqual(cmd[0], "nmcli")
        self.assertIn("passwd-file", cmd)
        self.assertEqual(stdin_data, "wifi-sec.psk:S3cretPass!99\n")

    def test_fallback_uses_ask_stdin_without_leaking_argv(self):
        calls = []
        results = iter([
            types.SimpleNamespace(returncode=1, stdout="", stderr="no"),
            types.SimpleNamespace(returncode=0, stdout="", stderr=""),
        ])

        def fake_run(cmd, timeout=30, input=None):
            calls.append((list(cmd), input))
            return next(results)

        with mock.patch.object(self.gc, "run", side_effect=fake_run):
            r = self.gc.activate_wifi_profile("gardecam", "wlan0", "AnotherPass42")
        self.assertEqual(r.returncode, 0)
        self.assertEqual(len(calls), 2)
        for cmd, _stdin in calls:
            self.assertNotIn("AnotherPass42", " ".join(cmd))
        self.assertEqual(calls[0][1], "wifi-sec.psk:AnotherPass42\n")
        self.assertIn("--ask", calls[1][0])
        self.assertEqual(calls[1][1], "AnotherPass42\n")

    def test_newline_password_rejected_before_any_call(self):
        with mock.patch.object(self.gc, "run", side_effect=AssertionError("should not run")):
            with self.assertRaises(ValueError):
                self.gc.activate_wifi_profile("gardecam", "wlan0", "bad\npass")

    def test_join_hotspot_profile_has_no_psk_argument(self):
        """`connection add` must not carry the PSK; secrets arrive via stdin only."""
        src = (ROOT / "gardecam.py").read_text(encoding="utf-8")
        self.assertNotIn('"wifi-sec.psk", pwd', src)


class FakeResponse:
    def __init__(self, data: bytes, headers: dict | None = None):
        self._data = data
        self._pos = 0
        self.headers = headers if headers is not None else {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, n: int) -> bytes:
        if self._pos >= len(self._data):
            return b""
        chunk = self._data[self._pos:self._pos + n]
        self._pos += len(chunk)
        return chunk


class DownloadCapTest(unittest.TestCase):
    """Per-file / total byte ceilings and the free-space floor."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="gardecam-cap-")
        cls.cfg = Path(cls.tmp.name) / "env"
        cls.cfg.write_text("GARDECAM_BLE_MAC=AA:BB:CC:DD:EE:FF\n", encoding="utf-8")
        cls.gc = load_module(cls.cfg)
        cls.outdir = Path(cls.tmp.name) / "media"

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def item(self, size=None, fid=7):
        return {"id": fid, "date": "20261230091500", "type": 1, "size": size}

    def test_advertised_size_over_cap_skips_without_network(self):
        with mock.patch.object(self.gc.NO_PROXY_OPENER, "open", side_effect=AssertionError("network used")):
            with self.assertRaises(self.gc.SizeCapExceeded):
                self.gc.download_one(self.item(size=999_999_999), self.outdir, {}, max_file_bytes=1024)
        self.assertEqual(list(self.outdir.glob("*")), [])

    def test_content_length_over_cap_skips_before_streaming(self):
        resp = FakeResponse(b"", headers={"Content-Length": "999999"})
        with mock.patch.object(self.gc.NO_PROXY_OPENER, "open", return_value=resp):
            with self.assertRaises(self.gc.SizeCapExceeded):
                self.gc.download_one(self.item(size=None), self.outdir, {}, max_file_bytes=1024)
        self.assertEqual(list(self.outdir.glob("*")), [])

    def test_midstream_overrun_aborts_and_removes_part(self):
        # No Content-Length advertised: the cap must stop the write loop itself.
        data = b"\xff\xd8" + b"\x00" * (64 * 1024)
        resp = FakeResponse(data)  # headers empty
        totals = self.gc.DownloadTotals(max_total_bytes=None)
        with mock.patch.object(self.gc.NO_PROXY_OPENER, "open", return_value=resp):
            with self.assertRaises(self.gc.SizeCapExceeded):
                self.gc.download_one(self.item(size=None), self.outdir, {}, max_file_bytes=1024, totals=totals)
        self.assertEqual(list(self.outdir.glob("*.part")), [])
        self.assertFalse((self.outdir / "7_20261230_091500.jpg").exists())
        self.assertEqual(totals.bytes, 0, "aborted partials must not count toward totals")

    def test_normal_download_counts_totals(self):
        data = b"\xff\xd8" + b"\xa0" * 4096
        resp = FakeResponse(data, headers={"Content-Length": str(len(data))})
        totals = self.gc.DownloadTotals(max_total_bytes=1024 * 1024)
        with mock.patch.object(self.gc.NO_PROXY_OPENER, "open", return_value=resp):
            path, fetched, note = self.gc.download_one(self.item(size=len(data)), self.outdir, {}, totals=totals)
        self.assertTrue(fetched)
        self.assertTrue(path.is_file())
        self.assertEqual(path.read_bytes(), data)
        self.assertEqual(totals.bytes, len(data))
        self.assertIn("MB", note)

    def test_second_call_is_cached_without_network(self):
        with mock.patch.object(self.gc.NO_PROXY_OPENER, "open", side_effect=AssertionError("network used")):
            path, fetched, note = self.gc.download_one(self.item(size=None), self.outdir, {})
        self.assertFalse(fetched)
        self.assertEqual(note, "already had")

    def test_total_ceiling_reached(self):
        totals = self.gc.DownloadTotals(max_total_bytes=100)
        totals.add(100)
        self.assertTrue(totals.reached())
        totals2 = self.gc.DownloadTotals(None)
        totals2.add(999_999_999)
        self.assertFalse(totals2.reached())

    def test_low_free_space_stops_before_network(self):
        usage = mock.Mock(free=1)
        with mock.patch.object(self.gc.shutil, "disk_usage", return_value=usage):
            with mock.patch.object(self.gc.NO_PROXY_OPENER, "open", side_effect=AssertionError("network used")):
                with self.assertRaises(self.gc.SizeCapExceeded):
                    self.gc.download_one(self.item(size=None), self.outdir, {}, min_free_bytes=1024 * 1048576)
        self.assertEqual(list(self.outdir.glob("*")), [])

    def test_disk_has_room(self):
        usage = mock.Mock(free=2048 * 1048576)
        with mock.patch.object(self.gc.shutil, "disk_usage", return_value=usage):
            self.assertTrue(self.gc.disk_has_room(self.outdir, 1024 * 1048576))
            usage.free = 512 * 1048576
            self.assertFalse(self.gc.disk_has_room(self.outdir, 1024 * 1048576))
            self.assertTrue(self.gc.disk_has_room(self.outdir, None))


class CliPreflightTest(unittest.TestCase):
    def run_isolated(self, args, extra_env=None):
        with tempfile.TemporaryDirectory(prefix="gardecam-cli-") as tmp:
            isolated_script = Path(tmp) / "gardecam.py"
            shutil.copy2(SCRIPT, isolated_script)
            env = {
                k: v for k, v in os.environ.items()
                if k not in ("GARDECAM_BLE_MAC",)
            }
            env["GARDECAM_ENV"] = str(Path(tmp) / "nonexistent-env")
            if extra_env:
                env.update(extra_env)
            return subprocess.run(
                [sys.executable, str(isolated_script), *args],
                capture_output=True, text=True, timeout=15, env=env,
            )

    def test_missing_ble_mac_fails_before_touching_wifi(self):
        for cmd in ("inspect", "list", "sync"):
            r = self.run_isolated([cmd, "--json-progress"])
            self.assertEqual(r.returncode, 1, r.stderr)
            self.assertIn("Camera Bluetooth MAC is not configured", r.stderr)
            # No JSON stage/waking events should be emitted when preflight fails
            self.assertNotIn('"stage"', r.stdout)

    def test_invalid_cli_overrides_rejected_cleanly(self):
        r = self.run_isolated(["sync", "--ble-mac=not-a-mac"])
        self.assertEqual(r.returncode, 1)
        self.assertIn("Invalid camera Bluetooth MAC", r.stderr)

        r = self.run_isolated(["sync", "--ble-mac=AA:BB:CC:DD:EE:FF", "--iface=wlan0;bad"])
        self.assertEqual(r.returncode, 1)
        self.assertIn("Invalid Wi-Fi interface", r.stderr)

    def test_help_succeeds(self):
        r = self.run_isolated(["--help"])
        self.assertEqual(r.returncode, 0)
        r = self.run_isolated(["sync", "--help"])
        self.assertEqual(r.returncode, 0)
        self.assertIn("--ble-mac", r.stdout)
        self.assertIn("--iface", r.stdout)


class LauncherScriptTest(unittest.TestCase):
    def test_wrapper_uses_gardecam_python_from_user_env_file(self):
        launcher = ROOT / "run-gardecam.sh"
        self.assertTrue(launcher.exists(), "run-gardecam.sh missing")
        with tempfile.TemporaryDirectory(prefix="gardecam-launcher-") as tmp:
            tmp_path = Path(tmp)
            marker = tmp_path / "stub-used"
            stub_py = tmp_path / "my-python"
            stub_py.write_text(
                "#!/bin/sh\n"
                'if [ "$1" = "-c" ]; then exit 0; fi\n'
                f'printf "called\\n" >> "{marker}"\n'
                f'exec "{sys.executable}" "$@"\n',
                encoding="utf-8",
            )
            stub_py.chmod(0o755)
            env_file = tmp_path / "env"
            env_file.write_text(f'GARDECAM_PYTHON="{stub_py}"\n', encoding="utf-8")
            r = subprocess.run(
                [str(launcher), "--help"],
                capture_output=True, text=True, timeout=15,
                env={**os.environ, "GARDECAM_ENV": str(env_file), "GARDECAM_PYTHON": ""},
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertTrue(marker.exists(), "wrapper did not use GARDECAM_PYTHON from env file")
            self.assertIn("inspect", r.stdout)

    def test_wrapper_missing_bleak_message_is_clean(self):
        launcher = ROOT / "run-gardecam.sh"
        with tempfile.TemporaryDirectory(prefix="gardecam-nobleak-") as tmp:
            tmp_path = Path(tmp)
            fake_py = tmp_path / "fake-python"
            fake_py.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            fake_py.chmod(0o755)
            r = subprocess.run(
                [str(launcher), "--help"],
                capture_output=True, text=True, timeout=15,
                env={
                    **os.environ,
                    "GARDECAM_PYTHON": str(fake_py),
                    "GARDECAM_ENV": str(tmp_path / "none"),
                    "XDG_DATA_HOME": str(tmp_path / "xdg"),
                },
            )
            # python3 on PATH may or may not have bleak; if all candidates fail it must explain why.
            if r.returncode != 0:
                self.assertIn("Error: Python package bleak was not found", r.stderr)
                self.assertIn(str(fake_py), r.stderr)


if __name__ == "__main__":
    unittest.main()
