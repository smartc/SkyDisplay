#!/bin/sh
# Install the forecast verification timer (collect every 20 minutes) as a systemd user unit. No sudo needed.
#
#   sh install.sh [python]
#
#   python  interpreter with Pillow, default: CloudRoll's (.venv in the cloudroll service's folder)
#
# Needs config.json here (copy config.example.json). For the timer to run without you logged in, your account
# needs lingering: check with "loginctl show-user $USER -p Linger"; turn on with "sudo loginctl enable-linger $USER".
set -e
cd "$(dirname "$0")"
DIR=$(pwd)
CR_DIR=$(systemctl show -p WorkingDirectory --value cloudroll 2>/dev/null || true)
PY=${1:-${CR_DIR:-/nonexistent}/.venv/bin/python}
[ -x "$PY" ] || { echo "No Python at $PY; pass one with Pillow installed."; exit 1; }
[ -f config.json ] || { echo "Copy config.example.json to config.json and edit it first."; exit 1; }
"$PY" -I -c "import PIL, zoneinfo" || { echo "$PY needs Pillow (pip install pillow)."; exit 1; }
[ "$(loginctl show-user "$(id -un)" -p Linger --value 2>/dev/null)" = yes ] ||
    echo "Note: lingering is off, so the timer only runs while you're logged in (sudo loginctl enable-linger $(id -un))."

UNIT_DIR=${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user
mkdir -p "$UNIT_DIR"
sed -e "s#@DIR@#$DIR#g" -e "s#@PYTHON@#$PY#g" forecast-verify.service > "$UNIT_DIR/forecast-verify.service"
cp forecast-verify.timer "$UNIT_DIR/"
systemctl --user daemon-reload
systemctl --user enable --now forecast-verify.timer
systemctl --user start forecast-verify.service
sleep 3; tail -n 5 collect.log 2>/dev/null || true
systemctl --user list-timers forecast-verify.timer --no-pager
