#!/usr/bin/env bash
# Launch the bundled gardecam.py with a Python interpreter that provides bleak.
# Uses exec so signals (such as SIGTERM from Stop & reconnect) reach Python directly.
set -euo pipefail

HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

# Optional GARDECAM_PYTHON from the user's plain KEY=VALUE env file (never eval'd).
if [[ -z "${GARDECAM_PYTHON:-}" ]]; then
  env_file="${GARDECAM_ENV:-${XDG_CONFIG_HOME:-$HOME/.config}/gardecam/env}"
  if [[ -f "$env_file" ]]; then
    line="$(grep -E '^[[:space:]]*GARDECAM_PYTHON=' "$env_file" | tail -n 1 || true)"
    if [[ -n "$line" ]]; then
      val="${line#*=}"
      val="${val%$'\r'}"
      val="${val%\"}"; val="${val#\"}"
      val="${val%\'}"; val="${val#\'}"
      GARDECAM_PYTHON="$val"
    fi
  fi
fi

candidates=()
if [[ -n "${GARDECAM_PYTHON:-}" ]]; then
  candidates+=("$GARDECAM_PYTHON")
fi
candidates+=(
  "${XDG_DATA_HOME:-$HOME/.local/share}/gardecam/venv/bin/python"
  "${XDG_DATA_HOME:-$HOME/.local/share}/gardecam/venv/bin/python3"
  "python3"
)

tried=""
for py in "${candidates[@]}"; do
  [[ -n "$py" ]] || continue
  tried+=" $py"
  if "$py" -c 'import bleak' >/dev/null 2>&1; then
    exec "$py" "$HERE/gardecam.py" "$@"
  fi
done

venv_hint="${XDG_DATA_HOME:-$HOME/.local/share}/gardecam/venv"
printf 'Error: Python package bleak was not found (checked:%s). Create a virtualenv at %s (see README Dependencies) or set GARDECAM_PYTHON.\n' "$tried" "$venv_hint" >&2
exit 1
