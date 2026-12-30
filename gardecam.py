#!/usr/bin/env python3
"""
gardecam - safe Linux CLI for GardePro E8 / E8 2.0 Wi-Fi trail cameras.

Wakes the camera over BLE (Nordic UART AT+WAKEPULSE), joins its WPA2 hotspot,
talks to its HTTP API on 192.168.8.1:8080, downloads media, and restores the
previous home Wi-Fi connection on exit.

Safety properties:
  * Never deletes files from the camera SD card.
  * Never prunes/deletes downloaded files from disk.
  * Never changes camera settings or clock.
  * Restores home Wi-Fi in finally blocks, backed by an independent watchdog
    process that restores Wi-Fi if this process is killed or hangs.
  * Disables HTTP proxy env vars for camera requests.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.request

HERE = Path(__file__).resolve().parent


def load_env(path: Path) -> None:
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


DEFAULT_USER_ENV = Path(
    os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config"))
) / "gardecam" / "env"
USER_ENV = Path(os.environ.get("GARDECAM_ENV", str(DEFAULT_USER_ENV))).expanduser()

# Precedence: real environment > GARDECAM_ENV / ~/.config/gardecam/env > bundled .env
# (load_env uses setdefault, so loading user config first keeps it higher priority.)
load_env(USER_ENV)
load_env(HERE / ".env")


def normalize_ble_mac(value: str) -> str:
    hexpart = re.sub(r"[^0-9A-Fa-f]", "", value or "")
    if len(hexpart) != 12:
        raise ValueError(f"Invalid camera Bluetooth MAC address {value!r}; expected 12 hex digits like AA:BB:CC:DD:EE:FF")
    return ":".join(hexpart[i:i + 2].upper() for i in range(0, 12, 2))


def normalize_iface(value: str) -> str:
    name = (value or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,32}", name):
        raise ValueError(f"Invalid Wi-Fi interface name {value!r}")
    return name


BLE_MAC = os.environ.get("GARDECAM_BLE_MAC", "").strip().upper()
MAC_HEX = re.sub(r"[^0-9A-F]", "", BLE_MAC.upper())
IFACE = os.environ.get("GARDECAM_IFACE", "wlp3s0").strip()
WIFI_PASS = os.environ.get("GARDECAM_WIFI_PASS", "1234567890")
SSID_PREFIX = os.environ.get("GARDECAM_SSID_PREFIX", "CAM8Z8_")
EXPECTED_SSID = SSID_PREFIX + MAC_HEX if MAC_HEX else ""
MEDIA_DIR = Path(os.environ.get("GARDECAM_MEDIA", str(Path.home() / "Pictures" / "GardePro"))).expanduser()
PROFILE = "gardecam"
BASE = "http://192.168.8.1:8080"
STATE_DIR = Path(os.environ.get("XDG_CACHE_HOME", str(Path.home() / ".cache"))) / "gardecam"

NUS_RX = "6e400002-b5a3-f393-e0a9-e50e24dcca9e"
NUS_TX = "6e400003-b5a3-f393-e0a9-e50e24dcca9e"
NUS_ALT = "6e400004-b5a3-f393-e0a9-e50e24dcca9e"

# Discovered dynamically from BLE notifications, if the firmware sends them.
DISCOVERED: dict[str, str] = {}

# urllib opener that never uses http_proxy / https_proxy environment variables.
NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


JSON_PROGRESS = False
EVENT_PREFIX = "@@GARDECAM@@ "


def log(msg: str) -> None:
    print(msg, flush=True)


def emit_event(kind: str, **fields) -> None:
    """Emit a structured JSONL event line for UI wrappers (e.g. the shell plugin)."""
    if not JSON_PROGRESS:
        return
    payload = {"event": kind, **fields}
    print(EVENT_PREFIX + json.dumps(payload, ensure_ascii=True, separators=(",", ":")), flush=True)


def battery_status(pw: dict) -> tuple[float, int]:
    """Return (percent, millivolts) from /cmd/info/2 across firmware layouts.

    E6P-style layout: {"voltage": 62, "vol_value": 4040} where voltage is %.
    Alternative layout: {"voltage": 4108, ...} where voltage is mV.
    """
    mv = -1
    pct = -1.0
    for key in ("vol_value", "millivolt", "mv"):
        v = pw.get(key)
        if isinstance(v, (int, float)) and v > 1000:
            mv = int(v)
            break
    v = pw.get("voltage")
    if isinstance(v, (int, float)):
        if 0 <= v <= 100:
            pct = float(v)
        elif v > 1000:
            mv = int(v)
    if pct < 0:
        for key in ("percent", "battery", "battery_pct", "soc", "level"):
            b = pw.get(key)
            if isinstance(b, (int, float)) and 0 <= b <= 100:
                pct = float(b)
                break
    if pct < 0 and mv > 0:
        pct = float(max(0, min(100, round((mv - 3300) * 100 / 900))))
    return pct, mv


def sd_mb(kib) -> float:
    return round(kib / 1024, 1) if isinstance(kib, (int, float)) and kib > 0 else 0.0


def acquire_instance_lock():
    """Hold an exclusive flock for one camera session so runs cannot overlap."""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    fh = open(STATE_DIR / "session.lock", "a+")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fh.close()
        raise RuntimeError("Another gardecam session is already running. Wait for it to finish before starting another.")
    return fh


# ---------------------------------------------------------------- subprocess


def run(cmd: list[str], timeout: float = 30, input: str | None = None) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout, errors="replace", input=input
        )
    except subprocess.TimeoutExpired as e:
        return subprocess.CompletedProcess(cmd, 124, e.stdout or "", (e.stderr or "") + " (timed out)")


def nm(*args: str, timeout: float = 30) -> subprocess.CompletedProcess:
    return run(["nmcli", *args], timeout=timeout)


def activate_wifi_profile(
    profile: str, iface: str, password: str, wait: int = 30, timeout: float = 45
) -> subprocess.CompletedProcess:
    """Activate a Wi-Fi profile whose PSK is not stored, feeding the secret to
    nmcli via stdin so it never appears on a command line (where any local
    user could read it from /proc/*/cmdline while the connection is created).

    Primary path: `nmcli connection up ... passwd-file /dev/fd/0` — the
    documented way to supply secrets during activation; nmcli reads the
    passwd file from its own stdin. Fallback: `--ask`, which prompts for the
    missing secret and likewise reads it from stdin.
    """
    if "\n" in password or "\r" in password:
        raise ValueError("Wi-Fi password contains a newline; refusing to pass it to nmcli")
    attempts = [
        (
            ["--wait", str(wait), "connection", "up", profile, "ifname", iface, "passwd-file", "/dev/fd/0"],
            f"wifi-sec.psk:{password}\n",
        ),
        (
            ["--wait", str(wait), "--ask", "connection", "up", profile, "ifname", iface],
            f"{password}\n",
        ),
    ]
    last: subprocess.CompletedProcess | None = None
    for args, stdin_data in attempts:
        result = run(["nmcli", *args], timeout=timeout, input=stdin_data)
        if result.returncode == 0:
            return result
        last = result
    assert last is not None
    return last


# ---------------------------------------------------------------- nmcli / wifi helpers


def split_terse(line: str) -> list[str]:
    """Split nmcli -t output on unescaped ':' and unescape '\\:' and '\\\\'."""
    parts: list[str] = []
    cur: list[str] = []
    i = 0
    while i < len(line):
        c = line[i]
        if c == "\\" and i + 1 < len(line):
            cur.append(line[i + 1])
            i += 2
            continue
        if c == ":":
            parts.append("".join(cur))
            cur = []
            i += 1
            continue
        cur.append(c)
        i += 1
    parts.append("".join(cur))
    return parts


def current_ssid() -> str:
    r = run(["iw", "dev", IFACE, "link"], timeout=10)
    for line in r.stdout.splitlines():
        s = line.strip()
        if s.startswith("SSID:"):
            return s[5:].strip()
    return ""


def current_connection() -> str:
    r = nm("-t", "-f", "GENERAL.CONNECTION", "device", "show", IFACE, timeout=10)
    for line in r.stdout.splitlines():
        parts = split_terse(line)
        if len(parts) >= 2 and parts[0] == "GENERAL.CONNECTION":
            return parts[1]
    return ""


def ipv4_addrs() -> list[str]:
    r = run(["ip", "-o", "-4", "addr", "show", "dev", IFACE], timeout=10)
    return re.findall(r"\binet (\d+\.\d+\.\d+\.\d+)\b", r.stdout)


def on_camera_subnet() -> bool:
    return any(ip.startswith("192.168.8.") for ip in ipv4_addrs())


def is_camera_ssid(ssid: str) -> bool:
    if not ssid:
        return False
    u = ssid.upper()
    disc = DISCOVERED.get("ssid", "").upper()
    if u == EXPECTED_SSID.upper() or (disc and u == disc):
        return True
    return bool(MAC_HEX) and u.startswith("CAM") and u.endswith("_" + MAC_HEX)


def on_camera_wifi() -> bool:
    return on_camera_subnet() and is_camera_ssid(current_ssid())


def find_hotspot() -> tuple[str, int] | None:
    nm("device", "wifi", "rescan", "ifname", IFACE, timeout=25)
    time.sleep(1.0)
    r = nm("-t", "-f", "SSID,SIGNAL", "device", "wifi", "list", "ifname", IFACE, timeout=25)
    best: tuple[str, int] | None = None
    for line in r.stdout.splitlines():
        parts = split_terse(line)
        if len(parts) < 2:
            continue
        ssid = parts[0]
        if not is_camera_ssid(ssid):
            continue
        try:
            sig = int(parts[1])
        except ValueError:
            sig = 0
        if best is None or sig > best[1]:
            best = (ssid, sig)
    return best


# ---------------------------------------------------------------- camera HTTP API


class ApiError(RuntimeError):
    pass


class SizeCapExceeded(ApiError):
    """A transfer was skipped or aborted because it exceeded a configured
    byte ceiling (per-file, per-pass total, or free-disk-space floor)."""
    pass


def api_bytes(path: str, timeout: float = 20, stall: float = 30, max_bytes: int | None = 64 * 1024 * 1024) -> bytes:
    url = BASE + path
    deadline = time.monotonic() + timeout
    chunks: list[bytes] = []
    total = 0
    with NO_PROXY_OPENER.open(url, timeout=timeout) as r:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"{path}: exceeded {timeout:.0f}s budget ({total} bytes received)")
            try:
                sock = r.fp.raw._sock  # type: ignore[attr-defined]
                sock.settimeout(max(1.0, min(remaining, stall)))
            except Exception:
                pass
            chunk = r.read(65536)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if max_bytes is not None and total > max_bytes:
                raise ValueError(f"{path}: response exceeded {max_bytes} bytes")
    return b"".join(chunks)


def api_json(path: str, timeout: float = 20):
    data = api_bytes(path, timeout=timeout)
    try:
        return json.loads(data.decode("utf-8", "replace"))
    except json.JSONDecodeError:
        return data.decode("utf-8", "replace")


def entries_of(listing) -> list[dict]:
    if isinstance(listing, dict):
        for k in ("data", "list", "files", "detail"):
            if isinstance(listing.get(k), list):
                return [x for x in listing[k] if isinstance(x, dict)]
        for v in listing.values():
            if isinstance(v, list):
                return [x for x in v if isinstance(x, dict)]
    if isinstance(listing, list):
        return [x for x in listing if isinstance(x, dict)]
    return []


def list_all_files() -> list[dict]:
    items: dict[int, dict] = {}
    start = 999999
    for _page in range(500):
        batch = entries_of(api_json(f"/list/detail/JPG/{start}/500", timeout=40))
        fresh = [
            it for it in batch
            if isinstance(it.get("id"), int) and it["id"] not in items
        ]
        if not fresh:
            break
        for it in fresh:
            items[it["id"]] = it
        new_start = min(it["id"] for it in fresh)
        if new_start >= start:
            break
        start = new_start
    return sorted(items.values(), key=lambda it: it["id"], reverse=True)


# ---------------------------------------------------------------- BLE wake


class BleWaker(threading.Thread):
    def __init__(self, seconds: float = 110):
        super().__init__(daemon=True)
        self.seconds = seconds
        self.stop_flag = threading.Event()
        self.ready = threading.Event()
        self.error: Exception | None = None

    async def _run(self) -> None:
        from bleak import BleakClient, BleakScanner

        # Clear any stale OS-level BLE connection so the camera is free to accept ours.
        run(["bluetoothctl", "disconnect", BLE_MAC], timeout=10)
        await asyncio.sleep(1.5)

        found = await BleakScanner.find_device_by_address(BLE_MAC, timeout=20)
        if found is None:
            raise RuntimeError(
                f"Camera {BLE_MAC} is not advertising BLE (phone connected? camera off? out of range?)"
            )

        def on_notify(_char, data: bytearray) -> None:
            txt = bytes(data).decode("utf-8", "replace").strip()
            if not txt:
                return
            log(f"  [BLE] camera said: {txt[:300]}")
            try:
                obj = json.loads(txt)
                if isinstance(obj, dict):
                    body = obj.get("data") if isinstance(obj.get("data"), dict) else obj
                    if isinstance(body.get("ssid"), str) and body["ssid"]:
                        DISCOVERED["ssid"] = body["ssid"]
                    if isinstance(body.get("pwd"), str) and body["pwd"]:
                        DISCOVERED["pwd"] = body["pwd"]
            except Exception:
                pass

        async with BleakClient(found, timeout=30) as client:
            log(f"  BLE connected to {found.name or BLE_MAC} ({BLE_MAC})")
            for uuid in (NUS_TX, NUS_ALT):
                try:
                    await client.start_notify(uuid, on_notify)
                except Exception as e:
                    log(f"  (notify subscribe on {uuid[:8]} skipped: {e})")
            self.ready.set()

            end = time.monotonic() + self.seconds
            while time.monotonic() < end and not self.stop_flag.is_set():
                if not client.is_connected:
                    raise RuntimeError("BLE link dropped during wake")
                # AT+WAKEPULSE to 6e400004 is the exact app-captured command; also write
                # 6e400002 like the proven Linux tool, repeating until Wi-Fi is up.
                for char in (NUS_ALT, NUS_RX):
                    for cmd in (b"AT+WAKEPULSE=10\r\n", b"AT+WAKEPULSE=50\r\n"):
                        if self.stop_flag.is_set():
                            break
                        try:
                            await client.write_gatt_char(char, cmd, response=True)
                        except Exception:
                            try:
                                await client.write_gatt_char(char, cmd, response=False)
                            except Exception:
                                pass
                        await asyncio.sleep(0.35)
                await asyncio.sleep(1.5)

    def run(self) -> None:
        try:
            asyncio.run(self._run())
        except Exception as e:
            self.error = e
        finally:
            self.ready.set()

    def stop(self) -> None:
        self.stop_flag.set()


# ---------------------------------------------------------------- keep-alive + lease


class KeepAlive(threading.Thread):
    def __init__(self, lease_path: Path, every: float = 4.0):
        super().__init__(daemon=True)
        self.lease_path = lease_path
        self.every = every
        self.stop_flag = threading.Event()
        self.failures = 0

    def touch_lease(self) -> None:
        try:
            self.lease_path.touch()
        except OSError:
            pass

    def run(self) -> None:
        self.touch_lease()
        while not self.stop_flag.is_set():
            try:
                api_json("/cmd/standby/reset", timeout=8)
                self.failures = 0
            except Exception:
                self.failures += 1
            self.touch_lease()
            self.stop_flag.wait(self.every)

    def stop(self) -> None:
        self.stop_flag.set()


# ---------------------------------------------------------------- independent Wi-Fi watchdog


WATCHDOG_CODE = r"""
import os, subprocess, sys, time

lease, iface, profile, home_conn, hard_deadline = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4], float(sys.argv[5])

def run(cmd, timeout=30):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).returncode
    except Exception:
        return 1

def on_cam():
    try:
        out = subprocess.run(["iw", "dev", iface, "link"], capture_output=True, text=True, timeout=10).stdout
        ssid = ""
        for ln in out.splitlines():
            if ln.strip().startswith("SSID:"):
                ssid = ln.split(":", 1)[1].strip()
        ip = subprocess.run(["ip", "-o", "-4", "addr", "show", "dev", iface], capture_output=True, text=True, timeout=10).stdout
        return ("192.168.8." in ip) and ssid.upper().startswith("CAM")
    except Exception:
        return False

while True:
    time.sleep(5)
    if not os.path.exists(lease):
        sys.exit(0)
    try:
        stale = (time.time() - os.path.getmtime(lease)) > 75
    except OSError:
        sys.exit(0)
    if stale or time.time() > hard_deadline:
        # Lease stopped updating or hard session limit hit: ensure we leave camera Wi-Fi.
        conn_out = subprocess.run(["nmcli", "-t", "-f", "GENERAL.CONNECTION", "device", "show", iface], capture_output=True, text=True).stdout
        if on_cam() or (profile + "\n" in conn_out or conn_out.strip().endswith(":" + profile)):
            run(["nmcli", "connection", "delete", profile])
            if home_conn and not home_conn.upper().startswith("CAM"):
                run(["nmcli", "--wait", "25", "connection", "up", home_conn, "ifname", iface], 35)
            run(["nmcli", "device", "disconnect", iface])
            run(["nmcli", "device", "connect", iface], 45)
        sys.exit(0)
"""


# ---------------------------------------------------------------- session management


class CameraSession:
    def __init__(self, session_timeout: float = 320, retries: int = 3):
        self.session_timeout = session_timeout
        self.retries = retries
        self.home_conn = ""
        self.wifi_touched = False
        self.lease_path = STATE_DIR / f"lease-{os.getpid()}"
        self.ka: KeepAlive | None = None
        self.watchdog: subprocess.Popen | None = None
        self.lock_file = None
        self.closed = False

    def __enter__(self) -> "CameraSession":
        self.lock_file = acquire_instance_lock()
        try:
            STATE_DIR.mkdir(parents=True, exist_ok=True)
            self.home_conn = current_connection()
            if self.home_conn == PROFILE:
                self.home_conn = ""
                self.wifi_touched = True

            # Start independent watchdog before touching Wi-Fi.
            self.lease_path.touch()
            hard_deadline = time.time() + self.session_timeout
            self.watchdog = subprocess.Popen(
                [
                    sys.executable, "-u", "-c", WATCHDOG_CODE,
                    str(self.lease_path), IFACE, PROFILE, self.home_conn, str(hard_deadline),
                ],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
            )
            self._connect_with_retries()
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def _connect_with_retries(self) -> None:
        last_err = ""
        for attempt in range(1, self.retries + 1):
            log(f"--- Connection attempt {attempt}/{self.retries} ---")
            waker: BleWaker | None = None
            try:
                if on_camera_wifi():
                    log(f"Already on camera hotspot {current_ssid()}")
                    self.wifi_touched = True
                else:
                    # If the hotspot is already up, no BLE wake needed.
                    hs = find_hotspot()
                    if hs is None:
                        log(f"Waking {BLE_MAC} over Bluetooth (holding BLE link open)...")
                        emit_event("stage", stage="waking")
                        waker = BleWaker(seconds=110)
                        waker.start()
                        if not waker.ready.wait(timeout=45):
                            raise RuntimeError("Timed out connecting to camera BLE")
                        if waker.error:
                            raise RuntimeError(f"BLE connect failed: {waker.error}")

                    emit_event("stage", stage="joining")
                    if not self._join_hotspot(time.monotonic() + 65):
                        raise RuntimeError("Camera hotspot never appeared or Wi-Fi join failed")

                # KeepAlive begins immediately so hotspot does not idle-timeout
                # before BLE waker stops pulsing.
                self.ka = KeepAlive(self.lease_path)
                self.ka.start()

                ok = False
                for _ in range(12):
                    try:
                        api_json("/cmd/standby/reset", timeout=6)
                        ok = True
                        break
                    except Exception:
                        time.sleep(1.5)
                if not ok:
                    raise RuntimeError("Joined Wi-Fi but camera HTTP API at 192.168.8.1:8080 did not answer")

                if waker is not None:
                    waker.stop()
                    waker.join(timeout=8)
                log(f"Camera link is up ({current_ssid()}, IP {', '.join(ipv4_addrs())})")
                emit_event("stage", stage="connected")
                return
            except Exception as e:
                last_err = str(e)
                log(f"  attempt {attempt} failed: {e}")
                if self.ka is not None:
                    self.ka.stop()
                    self.ka.join(timeout=10)
                    self.ka = None
                if waker is not None:
                    waker.stop()
                    waker.join(timeout=8)
                # Drop partial camera Wi-Fi between attempts, without bouncing
                # home Wi-Fi if we never touched it.
                if self.wifi_touched:
                    nm("connection", "delete", PROFILE, timeout=10)
                    time.sleep(3)
            finally:
                # Keep lease fresh during inter-attempt work.
                self.lease_path.touch()

        raise RuntimeError(f"Could not establish camera link after {self.retries} attempts: {last_err}")

    def _join_hotspot(self, deadline: float) -> bool:
        while time.monotonic() < deadline:
            self.lease_path.touch()
            hs = find_hotspot()
            if hs is not None:
                ssid, sig = hs
                pwd = DISCOVERED.get("pwd") or WIFI_PASS
                log(f"Hotspot {ssid} visible (signal {sig}%), joining...")
                nm("connection", "delete", PROFILE, timeout=10)
                add = nm(
                    "connection", "add", "type", "wifi", "ifname", IFACE,
                    "con-name", PROFILE, "ssid", ssid,
                    "wifi-sec.key-mgmt", "wpa-psk",
                    "connection.autoconnect", "no",
                    "ipv4.never-default", "yes", "ipv4.ignore-auto-dns", "yes",
                    "ipv6.method", "disabled",
                    timeout=20,
                )
                if add.returncode != 0:
                    log(f"  nmcli profile create failed: {add.stderr.strip() or add.stdout.strip()}")
                    time.sleep(3)
                    continue
                self.wifi_touched = True  # bringing this up drops single-radio home Wi-Fi
                # The PSK is handed to nmcli over stdin (never on the command
                # line); NetworkManager stores it in the profile on success.
                up = activate_wifi_profile(PROFILE, IFACE, pwd, wait=30, timeout=45)
                if on_camera_wifi() or (on_camera_subnet() and not current_ssid()):
                    return True
                log(f"  Wi-Fi join not complete: {(up.stderr or up.stdout).strip()[:200]}")
            time.sleep(2.5)
        return False

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        if self.ka is not None:
            self.ka.stop()
            self.ka.join(timeout=12)
            self.ka = None

        try:
            # Remove our temporary NetworkManager profile only.
            nm("connection", "delete", PROFILE, timeout=10)
            touched = self.wifi_touched or on_camera_wifi() or current_connection() == PROFILE
            if touched:
                self._restore_home_wifi()
        finally:
            # Lease removal tells the watchdog we shut down cleanly. Do it only
            # after Wi-Fi restoration has been attempted.
            try:
                self.lease_path.unlink(missing_ok=True)
            except OSError:
                pass
            if self.watchdog is not None:
                try:
                    self.watchdog.wait(timeout=8)
                except Exception:
                    self.watchdog.terminate()
            if self.lock_file is not None:
                try:
                    fcntl.flock(self.lock_file.fileno(), fcntl.LOCK_UN)
                    self.lock_file.close()
                except OSError:
                    pass
                self.lock_file = None
            emit_event("stage", stage="restored")

    def _restore_home_wifi(self) -> None:
        log("Restoring home Wi-Fi...")
        emit_event("stage", stage="restoring")
        cur_conn = current_connection()
        if cur_conn and cur_conn != PROFILE and not on_camera_wifi() and ipv4_addrs():
            log(f"Wi-Fi already on normal network: {current_ssid() or cur_conn} ({', '.join(ipv4_addrs())})")
            return

        if self.home_conn and self.home_conn != PROFILE:
            nm("--wait", "25", "connection", "up", self.home_conn, "ifname", IFACE, timeout=35)
            self._wait_home_ip(15)

        if not ipv4_addrs() or on_camera_wifi():
            nm("device", "disconnect", IFACE, timeout=15)
            nm("device", "connect", IFACE, timeout=45)
            self._wait_home_ip(20)

        if not ipv4_addrs() or on_camera_wifi():
            log("  Standard reconnect did not get an address; power-cycling Wi-Fi radio...")
            nm("radio", "wifi", "off", timeout=10)
            time.sleep(2)
            nm("radio", "wifi", "on", timeout=10)
            time.sleep(2)
            nm("device", "connect", IFACE, timeout=45)
            self._wait_home_ip(20)

        ssid = current_ssid()
        ips = ipv4_addrs()
        if ssid and not is_camera_ssid(ssid) and ips:
            log(f"Home Wi-Fi restored: {ssid} ({', '.join(ips)})")
        else:
            log(f"WARNING: Wi-Fi may still be reconnecting (SSID={ssid!r}, IPs={ips}); watchdog status: lease removed")

    def _wait_home_ip(self, seconds: float) -> None:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if ipv4_addrs() and not on_camera_wifi():
                return
            time.sleep(1)


# ---------------------------------------------------------------- downloads & remux


LEDGER_FILE = ".gardecam-downloaded.json"


def _ledger_path(outdir: Path) -> Path:
    return outdir / LEDGER_FILE


def read_ledger(outdir: Path) -> dict:
    p = _ledger_path(outdir)
    if not p.exists():
        return {}
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def write_ledger(outdir: Path, ledger: dict) -> None:
    tmp = _ledger_path(outdir).with_suffix(".tmp")
    tmp.write_text(json.dumps(ledger, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, _ledger_path(outdir))


def entry_key(it: dict) -> str:
    digits = re.sub(r"\D", "", str(it.get("date", "")))
    stamp = f"{digits[:8]}_{digits[8:14]}" if len(digits) >= 14 else (digits or "nodate")
    return f"{int(it['id'])}_{stamp}"


def entry_kind(it: dict) -> str:
    return "MP4" if it.get("type") == 2 else "JPG"


def local_path_for(it: dict, outdir: Path, ledger: dict) -> Path:
    rec = ledger.get(entry_key(it))
    if isinstance(rec, dict) and rec.get("file"):
        return outdir / rec["file"]
    return outdir / f"{entry_key(it)}.{entry_kind(it).lower()}"


def is_downloaded(it: dict, outdir: Path, ledger: dict) -> bool:
    p = local_path_for(it, outdir, ledger)
    if p.is_file() and p.stat().st_size > 0:
        return True
    # Also honour files fetched by upstream scripts.
    alt = outdir / f"cam1_{entry_key(it)}.{entry_kind(it).lower()}"
    return alt.is_file() and alt.stat().st_size > 0


def remux_if_needed(path: Path) -> bool:
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        return False
    probe = run(
        ["ffprobe", "-v", "error", "-select_streams", "v", "-show_entries", "stream=index", "-of", "csv=p=0", str(path)],
        timeout=30,
    )
    n_v = len([ln for ln in probe.stdout.splitlines() if ln.strip()])
    if n_v < 2:
        return False
    tmp = path.with_suffix(".remux.mp4")
    r = run(
        ["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(path), "-map", "0:v:0", "-map", "0:a?", "-c", "copy", str(tmp)],
        timeout=300,
    )
    if r.returncode == 0 and tmp.is_file() and tmp.stat().st_size > 0:
        os.replace(tmp, path)
        return True
    tmp.unlink(missing_ok=True)
    log(f"  (remux warning on {path.name}: {r.stderr.strip()[:160]})")
    return False


class DownloadTotals:
    """Thread-safe accumulator for bytes written this pass, used to enforce
    the per-pass total byte ceiling."""

    def __init__(self, max_total_bytes: int | None):
        self.lock = threading.Lock()
        self.bytes = 0
        self.max_total_bytes = max_total_bytes

    def add(self, n: int) -> None:
        with self.lock:
            self.bytes += n

    def reached(self) -> bool:
        with self.lock:
            return self.max_total_bytes is not None and self.bytes >= self.max_total_bytes


def disk_has_room(outdir: Path, min_free_bytes: int | None) -> bool:
    if min_free_bytes is None:
        return True
    try:
        return shutil.disk_usage(str(outdir)).free >= min_free_bytes
    except OSError:
        return True


def download_one(
    it: dict,
    outdir: Path,
    ledger: dict,
    max_file_bytes: int | None = None,
    totals: DownloadTotals | None = None,
    min_free_bytes: int | None = None,
) -> tuple[Path, bool, str]:
    fid = int(it["id"])
    kind = entry_kind(it)
    key = entry_key(it)
    outdir.mkdir(parents=True, exist_ok=True)
    final = outdir / f"{key}.{kind.lower()}"
    if is_downloaded(it, outdir, ledger) and local_path_for(it, outdir, ledger).is_file():
        return local_path_for(it, outdir, ledger), False, "already had"

    expected_size = it.get("size") if isinstance(it.get("size"), int) else None
    # Hard ceilings: never let a hostile/buggy camera response write an
    # unbounded amount of data to disk.
    if max_file_bytes is not None and expected_size is not None and expected_size > max_file_bytes:
        raise SizeCapExceeded(
            f"{key}: advertised size {expected_size} bytes exceeds the per-file ceiling "
            f"of {max_file_bytes} bytes; skipping"
        )
    if not disk_has_room(outdir, min_free_bytes):
        raise SizeCapExceeded(
            f"{key}: free disk space is below the safety floor; stopping downloads"
        )
    tmp = final.with_suffix(final.suffix + ".part")
    tmp.unlink(missing_ok=True)

    t0 = time.monotonic()
    received = 0
    first_bytes = b""
    url = f"{BASE}/file/{fid}/{kind}"
    deadline = time.monotonic() + 1800

    try:
        with NO_PROXY_OPENER.open(url, timeout=60) as resp, open(tmp, "wb") as f:
            content_length = None
            try:
                content_length = int(resp.headers.get("Content-Length", ""))
            except (ValueError, TypeError):
                content_length = None
            if max_file_bytes is not None and content_length is not None and content_length > max_file_bytes:
                raise SizeCapExceeded(
                    f"{key}: Content-Length {content_length} bytes exceeds the per-file "
                    f"ceiling of {max_file_bytes} bytes; skipping"
                )
            while True:
                if time.monotonic() > deadline:
                    raise TimeoutError(f"{key}: exceeded 30 min transfer ceiling")
                try:
                    sock = resp.fp.raw._sock  # type: ignore[attr-defined]
                    if sock:
                        sock.settimeout(60)
                except Exception:
                    pass
                chunk = resp.read(65536)
                if not chunk:
                    break
                if len(first_bytes) < 64:
                    first_bytes += chunk[: 64 - len(first_bytes)]
                f.write(chunk)
                received += len(chunk)
                if max_file_bytes is not None and received > max_file_bytes:
                    raise SizeCapExceeded(
                        f"{key}: received {received} bytes, exceeding the per-file "
                        f"ceiling of {max_file_bytes} bytes; aborting partial transfer"
                    )
    except SizeCapExceeded:
        tmp.unlink(missing_ok=True)
        raise
    except TimeoutError:
        tmp.unlink(missing_ok=True)
        raise

    if received == 0:
        tmp.unlink(missing_ok=True)
        raise ApiError(f"{key}: server returned 0 bytes")

    # Guard against embedded server returning HTTP 200 with a JSON/text error body.
    looks_jpg = first_bytes.startswith(b"\xff\xd8")
    looks_mp4 = b"ftyp" in first_bytes[:32]
    if (kind == "JPG" and not looks_jpg) or (kind == "MP4" and not looks_mp4):
        head = first_bytes[:120]
        tmp.unlink(missing_ok=True)
        raise ApiError(f"{key}: unexpected content header (not {kind}): {head!r}")

    os.replace(tmp, final)
    dt = max(0.001, time.monotonic() - t0)
    mbps = received / 1048576 / dt
    if totals is not None:
        totals.add(received)

    note = f"{received / 1048576:.1f} MB in {dt:.1f}s ({mbps:.1f} MB/s)"
    if expected_size and expected_size != received:
        note += f" [camera listed {expected_size} bytes]"

    if kind == "MP4" and os.environ.get("GARDECAM_NO_REMUX", "") not in ("1", "true", "yes"):
        if remux_if_needed(final):
            note += ", preview track stripped"

    ledger[key] = {"file": final.name, "bytes": received}
    write_ledger(outdir, ledger)
    return final, True, note


# ---------------------------------------------------------------- commands


def print_summary(items: list[dict], outdir: Path, ledger: dict) -> None:
    photos = [it for it in items if entry_kind(it) == "JPG"]
    videos = [it for it in items if entry_kind(it) == "MP4"]
    p_mb = sum(it.get("size", 0) or 0 for it in photos) / 1048576
    v_mb = sum(it.get("size", 0) or 0 for it in videos) / 1048576
    todo = [it for it in items if not is_downloaded(it, outdir, ledger)]
    todo_mb = sum(it.get("size", 0) or 0 for it in todo) / 1048576
    log(f"\nMedia on camera: {len(items)} total ({len(photos)} photos [{p_mb:.1f} MB], {len(videos)} videos [{v_mb / 1024:.2f} GB])")
    if items:
        dates = sorted(str(it.get("date", "")) for it in items if it.get("date"))
        if dates:
            log(f"Date range: {dates[0]}  ->  {dates[-1]}")
        log("Newest 10:")
        for it in items[:10]:
            kind = "video" if entry_kind(it) == "MP4" else "photo"
            mb = (it.get("size", 0) or 0) / 1048576
            log(f"  id={it['id']:<6} {kind:5}  {it.get('date', ''):19}  {mb:7.1f} MB")
    log(f"Not yet downloaded: {len(todo)} file(s), ~{todo_mb / 1024:.2f} GB ({todo_mb:.1f} MB)")


def cmd_inspect(args) -> int:
    outdir = Path(args.out or MEDIA_DIR).expanduser()
    with CameraSession(session_timeout=340, retries=args.retries) as cam:
        info: dict[str, dict] = {}
        for n, label in ((1, "device"), (2, "power"), (3, "storage"), (4, "clock"), (5, "version")):
            try:
                d = api_json(f"/cmd/info/{n}", timeout=12)
                body = d.get("data", d) if isinstance(d, dict) else d
                if isinstance(body, dict):
                    info[label] = body
                print(f"--- {label} ---")
                print(json.dumps(body, indent=2, ensure_ascii=False), flush=True)
            except Exception as e:
                log(f"  ({label} info failed: {e})")

        log("\nFetching full file listing...")
        items = list_all_files()
        ledger = read_ledger(outdir)
        print_summary(items, outdir, ledger)

        power = info.get("power", {})
        storage = info.get("storage", {})
        photos = sum(1 for it in items if entry_kind(it) == "JPG")
        videos = sum(1 for it in items if entry_kind(it) == "MP4")
        pending = sum(1 for it in items if not is_downloaded(it, outdir, ledger))
        b_pct, b_mv = battery_status(power)
        emit_event(
            "status",
            batteryPct=b_pct,
            batteryMv=b_mv,
            sdUsedMb=sd_mb(storage.get("used")),
            sdTotalMb=sd_mb(storage.get("total")),
            photos=photos,
            videos=videos,
            pending=pending,
        )

        if args.samples and items:
            log(f"\nDownloading up to {args.samples} sample file(s) to verify transfers...")
            p_sample = next((it for it in items if entry_kind(it) == "JPG"), None)
            v_sample = next((it for it in items if entry_kind(it) == "MP4"), None)
            chosen = [x for x in (p_sample, v_sample) if x is not None][: max(1, args.samples)]
            s_max_file = args.max_file_mb * 1048576 if args.max_file_mb > 0 else None
            s_min_free = args.min_free_mb * 1048576 if args.min_free_mb > 0 else None
            for it in chosen:
                try:
                    path, fetched, note = download_one(
                        it, outdir, ledger, max_file_bytes=s_max_file, min_free_bytes=s_min_free
                    )
                    log(f"  {'Saved' if fetched else 'Have'}: {path} ({note})")
                except SizeCapExceeded as e:
                    log(f"  ~ sample skipped: {e}")
                except Exception as e:
                    log(f"  ! sample id={it['id']} failed: {e}")
    return 0


def cmd_list(args) -> int:
    with CameraSession(session_timeout=300, retries=args.retries):
        items = list_all_files()
        outdir = Path(args.out or MEDIA_DIR).expanduser()
        print_summary(items, outdir, read_ledger(outdir))
    return 0


def cmd_sync(args) -> int:
    outdir = Path(args.out or MEDIA_DIR).expanduser()
    outdir.mkdir(parents=True, exist_ok=True)
    budget = args.max_seconds
    hard_timeout = max(120, budget + 150) if budget > 0 else 6 * 3600
    from concurrent.futures import ThreadPoolExecutor, as_completed

    max_file_bytes = args.max_file_mb * 1048576 if args.max_file_mb > 0 else None
    max_total_bytes = args.max_total_mb * 1048576 if args.max_total_mb > 0 else None
    min_free_bytes = args.min_free_mb * 1048576 if args.min_free_mb > 0 else None
    totals = DownloadTotals(max_total_bytes)

    with CameraSession(session_timeout=hard_timeout, retries=args.retries) as cam:
        st: dict = {}
        pw: dict = {}
        try:
            st = api_json("/cmd/info/3", timeout=10).get("data", {})
            pw = api_json("/cmd/info/2", timeout=10).get("data", {})
            log(f"SD card: {st} | battery: {pw}")
        except Exception:
            pass

        items = list_all_files()
        ledger = read_ledger(outdir)
        already = sum(1 for it in items if is_downloaded(it, outdir, ledger))
        todo = [it for it in items if not is_downloaded(it, outdir, ledger)]
        photos = sum(1 for it in items if entry_kind(it) == "JPG")
        videos = sum(1 for it in items if entry_kind(it) == "MP4")
        b_pct, b_mv = battery_status(pw)
        emit_event(
            "status",
            batteryPct=b_pct,
            batteryMv=b_mv,
            sdUsedMb=sd_mb(st.get("used")),
            sdTotalMb=sd_mb(st.get("total")),
            photos=photos,
            videos=videos,
            pending=len(todo),
        )
        # Oldest first so partial passes make steady chronological progress.
        todo.sort(key=lambda it: int(it["id"]))
        if args.max_files > 0:
            todo = todo[: args.max_files]

        total_mb = sum(it.get("size", 0) or 0 for it in todo) / 1048576
        log(f"Sync plan: {len(todo)} file(s), ~{total_mb:.1f} MB -> {outdir} (jobs={args.jobs}, max_seconds={budget or 'unlimited'})")
        emit_event("plan", files=len(todo), megabytes=round(total_mb, 1), already=already)
        start = time.monotonic()
        if not todo:
            log(f"Pass complete: 0 new file(s) downloaded into {outdir} in 0s")
            emit_event("complete", downloaded=0, failed=0, planned=0, done=0, seconds=0)
            return 0

        lock = threading.Lock()
        done_count = 0
        fetched_count = 0
        failed: list[dict] = []
        skipped: list[dict] = []

        def work(it):
            return download_one(
                it, outdir, ledger,
                max_file_bytes=max_file_bytes, totals=totals, min_free_bytes=min_free_bytes,
            )

        # Submit in waves so --max-seconds actually bounds the session.
        remaining = list(todo)
        wave_size = max(args.jobs * 4, args.jobs)
        with ThreadPoolExecutor(max_workers=max(1, args.jobs)) as pool:
            while remaining:
                if budget > 0 and time.monotonic() - start > budget:
                    log("Time budget for this pass reached; finishing in-flight downloads and reconnecting Wi-Fi...")
                    break
                if totals.reached():
                    log(f"Total ceiling reached ({totals.bytes} bytes downloaded this pass); stopping new downloads.")
                    break
                if not disk_has_room(outdir, min_free_bytes):
                    log("Free disk space dropped below the safety floor; stopping new downloads.")
                    break
                wave = remaining[:wave_size]
                remaining = remaining[wave_size:]
                futs = {pool.submit(work, it): it for it in wave}
                for fut in as_completed(futs):
                    it = futs[fut]
                    with lock:
                        done_count += 1
                    try:
                        path, fetched, note = fut.result()
                        if fetched:
                            with lock:
                                fetched_count += 1
                            log(f"[{done_count}/{len(todo)}] + {path.name} ({note})")
                        emit_event("progress", done=done_count, total=len(todo), downloaded=fetched_count, ok=True, name=path.name)
                    except SizeCapExceeded as e:
                        log(f"[{done_count}/{len(todo)}] ~ skipped id={it['id']}: {e}")
                        emit_event("progress", done=done_count, total=len(todo), downloaded=fetched_count, ok=False, name=f"id={it['id']}")
                        skipped.append(it)
                    except Exception as e:
                        log(f"[{done_count}/{len(todo)}] ! id={it['id']} failed: {e}")
                        emit_event("progress", done=done_count, total=len(todo), downloaded=fetched_count, ok=False, name=f"id={it['id']}")
                        failed.append(it)
                        if cam.ka is not None and cam.ka.failures > 6:
                            log("Camera keep-alive failing repeatedly; stopping pass early.")
                            break

        # One gentle serial retry for failures if time remains and link is alive.
        if failed and (budget <= 0 or (time.monotonic() - start) < budget) and cam.ka is not None and cam.ka.failures <= 6:
            log(f"Retrying {len(failed)} failed file(s) serially...")
            still_failed: list[dict] = []
            for it in failed:
                if budget > 0 and time.monotonic() - start > budget:
                    still_failed.append(it)
                    continue
                try:
                    path, fetched, note = download_one(
                        it, outdir, ledger,
                        max_file_bytes=max_file_bytes, totals=totals, min_free_bytes=min_free_bytes,
                    )
                    if fetched:
                        fetched_count += 1
                        log(f"  retry + {path.name} ({note})")
                    else:
                        still_failed.append(it)
                except Exception as e:
                    log(f"  retry failed id={it['id']}: {e}")
                    still_failed.append(it)
            failed = still_failed

        seconds = int(round(time.monotonic() - start))
        log(f"Pass complete: {fetched_count} new file(s) downloaded into {outdir} in {seconds}s"
            + (f" ({len(skipped)} skipped by byte ceiling)" if skipped else ""))
        emit_event(
            "complete", downloaded=fetched_count, failed=len(failed), planned=len(todo),
            done=done_count, seconds=seconds, skipped=len(skipped),
        )
    return 0


def default_home_connection() -> str:
    preferred = os.environ.get("GARDECAM_HOME_SSID", "").strip()
    if preferred and nm("connection", "show", preferred).returncode == 0:
        return preferred
    cur = current_connection()
    if cur and cur != PROFILE and not is_camera_ssid(cur):
        return cur
    return ""


def cmd_disconnect(_args) -> int:
    nm("connection", "delete", PROFILE, timeout=10)
    cs = CameraSession()
    cs.wifi_touched = True
    cs.home_conn = default_home_connection()
    cs._restore_home_wifi()
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--ble-mac", help="Camera BLE MAC address (overrides GARDECAM_BLE_MAC)")
    common.add_argument("--iface", help="Wi-Fi interface name (overrides GARDECAM_IFACE, e.g. wlan0)")
    common.add_argument(
        "--max-file-mb", type=int,
        default=int(os.environ.get("GARDECAM_MAX_FILE_MB", "2048")),
        help="Per-file download ceiling in MB (0 = unlimited; default from GARDECAM_MAX_FILE_MB)",
    )
    common.add_argument(
        "--max-total-mb", type=int,
        default=int(os.environ.get("GARDECAM_MAX_TOTAL_MB", "65536")),
        help="Total bytes downloaded per pass, in MB (0 = unlimited; default from GARDECAM_MAX_TOTAL_MB)",
    )
    common.add_argument(
        "--min-free-mb", type=int,
        default=int(os.environ.get("GARDECAM_MIN_FREE_MB", "1024")),
        help="Stop downloads when free disk space drops below this, in MB (0 = off; default from GARDECAM_MIN_FREE_MB)",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    for name in ("inspect", "list", "sync"):
        sp = sub.add_parser(name, parents=[common])
        sp.add_argument("--out", help=f"Download directory (default: {MEDIA_DIR})")
        sp.add_argument("--retries", type=int, default=3)
        sp.add_argument("--json-progress", action="store_true", help="Emit @@GARDECAM@@ JSON event lines for UI wrappers")
        if name == "inspect":
            sp.add_argument("--samples", type=int, default=2, help="Sample files (1 photo + 1 video) to fetch (default: 2)")
        if name == "sync":
            sp.add_argument("--jobs", type=int, default=3)
            sp.add_argument("--max-files", type=int, default=0, help="Max files this pass (0 = unlimited)")
            sp.add_argument("--max-seconds", type=float, default=900, help="Stop starting new waves after this many seconds; 0 = no limit (default: 900)")

    sub.add_parser("disconnect", parents=[common])

    args = p.parse_args()
    global JSON_PROGRESS, BLE_MAC, MAC_HEX, EXPECTED_SSID, IFACE
    JSON_PROGRESS = bool(getattr(args, "json_progress", False))

    # Turn SIGTERM into KeyboardInterrupt so context manager finally blocks run.
    def on_term(_signum, _frame):
        raise KeyboardInterrupt("terminated")

    signal.signal(signal.SIGTERM, on_term)
    signal.signal(signal.SIGINT, on_term)

    try:
        raw_mac = getattr(args, "ble_mac", None) or BLE_MAC
        if raw_mac:
            BLE_MAC = normalize_ble_mac(raw_mac)
        else:
            BLE_MAC = ""
        MAC_HEX = re.sub(r"[^0-9A-F]", "", BLE_MAC)
        EXPECTED_SSID = (SSID_PREFIX + MAC_HEX) if MAC_HEX else ""
        if getattr(args, "iface", None):
            IFACE = normalize_iface(args.iface)
        else:
            IFACE = normalize_iface(IFACE)
        if args.cmd in ("inspect", "list", "sync") and not BLE_MAC:
            raise RuntimeError(
                "Camera Bluetooth MAC is not configured. Set GARDECAM_BLE_MAC in "
                f"{USER_ENV} or pass --ble-mac (widget setting: bleMac). "
                "It usually matches the suffix of the camera hotspot SSID CAM8Z8_XXXXXXXXXXXX."
            )
        if args.cmd == "inspect":
            return cmd_inspect(args)
        if args.cmd == "list":
            return cmd_list(args)
        if args.cmd == "sync":
            return cmd_sync(args)
        if args.cmd == "disconnect":
            return cmd_disconnect(args)
        return 2
    except KeyboardInterrupt:
        print("Stopped by user; Wi-Fi cleanup complete.", file=sys.stderr, flush=True)
        return 130
    except Exception as e:
        if os.environ.get("GARDECAM_DEBUG") == "1":
            raise
        print(f"Error: {e}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
