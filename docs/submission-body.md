### Repository URL

https://github.com/MoistPalone/omarchy-gardecam

### Category

Widgets

### Tags

bar, media, quickshell

### Suggest a missing tag

_No response_

### Maintainer notes

Includes a Python CLI backend (`gardecam.py`) bundled with the plugin and launched by a small shell wrapper (`run-gardecam.sh`). Uses Python `bleak` for BLE wake-up, NetworkManager (`nmcli`) for temporary hotspot connection, and BlueZ (`bluetoothctl`) for clearing stale BLE links. Never deletes files from the camera SD card or local disk. External Python `bleak` dependency and setup steps are documented in README.

### Submission checklist

- [x] The repository is public and contains installation and removal instructions.
- [x] I have documented the plugin license and any external dependencies.
- [x] I confirm that I own or have permission to submit this plugin and its preview assets.
- [x] The plugin does not overwrite user configuration without explicit consent.
- [x] I understand that approval is for listing and is not a security review.
