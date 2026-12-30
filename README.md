# GardePro Camera (`io.github.moistpalone.gardecam`)

An [Omarchy](https://omarchy.org) bar widget and self-contained Python CLI that downloads photos and videos from the **GardePro E8 2.0 Pro** trail camera over Bluetooth Low Energy and Wi-Fi — no phone app required.

![GardePro Camera bar widget and popup](preview.png)

## What it does

- Adds a camera icon to your Omarchy bar (default section: right).
- **Left click:** opens a detail card with live connection/download status, progress bar, last known battery percentage and SD card usage, card file counts, recent log output, and action buttons.
  - **Sync now** — downloads new originals into your media folder, restores home Wi-Fi, and sends a desktop notification when finished.
  - **Check camera** — reads battery, SD usage, and pending file count without downloading files.
  - **Stop & reconnect** — appears while running; stops the transfer cleanly and restores Wi-Fi.
  - **Open folder** — opens your download directory.
- **Right click the bar icon:** start a sync immediately.
- **Middle click the bar icon:** open your download folder.
- Shows `done/total` next to the icon while syncing, and highlights in your theme's urgent color after a failed run.

Your media is safe:

- Files are **never deleted** from the camera's SD card.
- Already-downloaded local files are **never deleted**.
- Downloads go to `.part` files first and are renamed only when complete.
- A per-media-folder ledger (`.gardecam-downloaded.json`) tracks completed downloads.
- GardePro's secondary 320×180 preview video track is stripped losslessly from MP4s with `ffmpeg` stream copy so players like VLC play them smoothly (skipped if `ffmpeg` is unavailable).

Hard byte ceilings protect your disk:

- **Per-file ceiling** (default `2048 MB`, `--max-file-mb` / `GARDECAM_MAX_FILE_MB`): a file whose advertised or streaming size exceeds it is skipped, and any in-flight partial transfer is aborted and its `.part` file removed.
- **Per-pass total ceiling** (default `65536 MB`, `--max-total-mb` / `GARDECAM_MAX_TOTAL_MB`): once the pass has written this many bytes, no new downloads start (`0` disables).
- **Free-space floor** (default `1024 MB`, `--min-free-mb` / `GARDECAM_MIN_FREE_MB`): downloads stop before your disk can be filled (`0` disables).

## Important behavior

- **Single Wi-Fi radio:** the computer joins the camera's Wi-Fi hotspot to download, so **home Wi-Fi and internet pause during transfers**. Wi-Fi reconnects automatically afterward via `try/finally` cleanup plus an independent watchdog process that also restores Wi-Fi if the script is killed or hangs.
- **One Bluetooth connection at a time:** close the GardePro phone app or turn off Bluetooth on your phone before syncing.
- **Trail monitoring:** while connected to the camera hotspot the camera stays in app/playback mode and does not motion-record; it resumes normal monitoring about a minute after disconnecting.
- **No overlapping runs:** an exclusive `flock` lock at `~/.cache/gardecam/session.lock` makes simultaneous terminal and bar runs fail fast with a clear message instead of fighting over Wi-Fi.

## Dependencies

External dependencies (not bundled):

| Dependency | Purpose | Required |
| --- | --- | --- |
| Omarchy (Quattro shell) | Bar, popup card, theme, and notifications | Yes |
| Python 3.10+ | Runs `gardecam.py` | Yes |
| Python package [`bleak`](https://pypi.org/project/bleak/) | Bluetooth Low Energy wake-up and handshake | Yes |
| NetworkManager (`nmcli`) | Joins camera hotspot and restores your Wi-Fi | Yes |
| BlueZ tools (`bluetoothctl`, `bluez-utils` package) | Clears stale BLE links to the camera | Yes |
| `iw` and `ip` (`iw` and `iproute2` packages) | Checks Wi-Fi link state and IP address | Yes |
| `ffmpeg` and `ffprobe` (`ffmpeg` package) | Strips secondary preview track from MP4s | Optional (recommended) |

The plugin and CLI run entirely as your normal user account and require no elevated privileges; NetworkManager and BlueZ policy rules handle Wi-Fi and Bluetooth access.

## Installation

### 1. Set up Python `bleak`

The bundled launcher (`run-gardecam.sh`) looks for an interpreter with `bleak` in this order:

1. `$GARDECAM_PYTHON` (if set)
2. `~/.local/share/gardecam/venv/bin/python` (respects `XDG_DATA_HOME`)
3. `python3` on `PATH` (for example if you installed your distribution's `python-bleak` package)

If you do not already have `bleak` available, the easiest options are:

- **System package (Arch/Omarchy):** install the `python-bleak` package with your system package manager (for example `python-bleak` via pacman or Omarchy's *Install Package* menu), so `python3` on `PATH` can import `bleak` directly.
- **Dedicated virtualenv (recommended, isolated):** create a virtualenv at the exact path `run-gardecam.sh` checks by default:

  ```bash
  python3 -m venv ~/.local/share/gardecam/venv
  ```

  Then use `~/.local/share/gardecam/venv/bin/python -m pip` with `requirements.txt` from this repository (pass its `install` subcommand together with `-r requirements.txt`, which installs the exact pinned dependency versions from the reviewed lockfile). See the [bleak installation guide](https://bleak.readthedocs.io/en/latest/installation.html) for details.

If you already keep `bleak` in another virtualenv, set `GARDECAM_PYTHON` to its Python binary (in your environment or in `~/.config/gardecam/env`). Note that `~` in `GARDECAM_PYTHON` is not expanded, so use an absolute path there (or leave it unset to auto-detect the default `~/.local/share/gardecam/venv`). You can also override `commandPath` in the widget settings to point at any wrapper script that launches `gardecam.py` with your preferred Python.

### 2. Configure your camera's Bluetooth MAC and Wi-Fi interface

Create a user config file at `~/.config/gardecam/env` from the included template:

```bash
mkdir -p ~/.config/gardecam
cp .env.example ~/.config/gardecam/env
```

Edit `~/.config/gardecam/env` and set:

- `GARDECAM_BLE_MAC` (required): your camera's Bluetooth MAC address. You can find it in the hotspot SSID broadcast by the camera: SSID `CAM8Z8_A1B2C3D4E5F6` corresponds to MAC `A1:B2:C3:D4:E5:F6` (replace with your own suffix). You can also list nearby Bluetooth devices with `bluetoothctl devices` while the camera is awake.
- `GARDECAM_IFACE`: your Wi-Fi network interface name (default `wlan0`; many Intel/AMD cards use `wlp3s0`). List interfaces with `ip -br link`.
- Optional: `GARDECAM_WIFI_PASS`, `GARDECAM_SSID_PREFIX`, `GARDECAM_MEDIA` (default `~/Pictures/GardePro`), `GARDECAM_HOME_SSID` (preferred Wi-Fi profile for `gardecam disconnect`).

Environment variables you export in your shell override values in `~/.config/gardecam/env`. You can also set `bleMac`, `iface`, `mediaDir`, and `maxSeconds` directly in the bar widget's settings (via the Omarchy bar settings UI or `omarchy bar set`).

### 3. Install and place the bar widget

From the root of this repository's GitHub URL:

```bash
omarchy plugin add https://github.com/MoistPalone/omarchy-gardecam.git --enable
```

That clones the repository into `~/.config/omarchy/plugins/io.github.moistpalone.gardecam/` and enables the widget on the right section of your bar. To move it next to a specific widget, use:

```bash
omarchy bar move io.github.moistpalone.gardecam --section right --after omarchy.bluetooth
```

You can also install it from the Omarchy bar editor once listed on [omarchyplugins.com](https://omarchyplugins.com).

### Updating

Because Omarchy clones a git checkout into `~/.config/omarchy/plugins/io.github.moistpalone.gardecam/`, updates are a normal plugin update:

```bash
omarchy plugin update io.github.moistpalone.gardecam
```

It fetches from the plugin checkout's git `origin`, shows you the pending commit diff, and asks for confirmation before fast-forwarding (pass `--yes` to skip the prompt). If you installed from a local path and later pushed to GitHub, point the installed checkout at GitHub with:

```bash
git -C ~/.config/omarchy/plugins/io.github.moistpalone.gardecam remote set-url origin https://github.com/MoistPalone/omarchy-gardecam.git
```

### Removal

```bash
omarchy plugin remove io.github.moistpalone.gardecam
```

This disables and unloads the widget from the bar and deletes its git checkout under `~/.config/omarchy/plugins/`. It intentionally leaves your downloaded photos/videos (`~/Pictures/GardePro`), your config (`~/.config/gardecam/env`), and your Python virtualenv (`~/.local/share/gardecam/venv`) untouched — delete those folders yourself in a file manager only if you no longer want them.

## Terminal CLI usage

The Python backend works on its own from a terminal or cron script. With the repo checked out:

```bash
./run-gardecam.sh inspect          # battery, SD usage, file list, plus 1 sample photo + 1 sample video
./run-gardecam.sh list             # list files on the SD card without downloading originals
./run-gardecam.sh sync             # download everything not yet downloaded
./run-gardecam.sh disconnect       # drop a leftover camera hotspot and reconnect Wi-Fi
```

Useful flags:

- `--out DIR` (or `--out=DIR`): choose download directory (default `~/Pictures/GardePro`)
- `--ble-mac MAC`, `--iface IFACE`: override `GARDECAM_BLE_MAC` / `GARDECAM_IFACE` per run
- `sync --max-seconds N` (default `900`, `0` = unlimited): stop starting new download waves after N seconds
- `sync --max-files N`: download at most N files this pass
- `sync --max-file-mb N` / `--max-total-mb N` / `--min-free-mb N`: transfer size ceilings and the free-space floor (defaults `2048`, `65536`, `1024`; `0` disables a ceiling)
- `inspect --samples N` (default `2`): sample files to download during inspect (`0` = none)
- `--json-progress`: emit structured `@@GARDECAM@@ {"event": ...}` JSON lines (`stage`, `status`, `plan`, `progress`, `complete`) for UI wrappers

## How it works

1. Connects over BLE (Nordic UART service) and writes `AT+WAKEPULSE=10\r\n` / `AT+WAKEPULSE=50\r\n` pulses to wake the camera's Wi-Fi hotspot, holding BLE open while joining and reading hotspot credentials from BLE notifications.
2. Connects `IFACE` to the camera hotspot via a temporary NetworkManager profile (`gardecam`, `autoconnect=no`, `ipv4.never-default=yes`) so it never hijacks default internet routes permanently. The hotspot password is supplied to `nmcli` **over stdin** (`connection up ... passwd-file /dev/fd/0`, with `--ask` as fallback) so it never appears in a command line that other local users could read from `/proc/*/cmdline`.
3. Keeps the camera hotspot awake via `http://192.168.8.1:8080/cmd/standby/reset` and lists files through `/list/detail/JPG/<startId>/500` and video endpoints.
4. Downloads originals from `http://192.168.8.1:8080/file/<id>/<JPG|MP4>` to `.part` files, verifies them, records them in `.gardecam-downloaded.json`, and remuxes MP4s without the preview track when `ffmpeg` is present.
5. Restores your previous Wi-Fi connection on exit, on SIGTERM/SIGINT, or via the independent watchdog if the process is killed.

## Development and tests

All tests run offline without touching Wi-Fi, Bluetooth, or a camera:

```bash
node tests/model.test.js
python3 tests/test_backend.py
omarchy plugin validate .
```

## License

MIT — see [LICENSE](LICENSE).
