#!/usr/bin/env bash
# muse-fluxer installer: checks Python, makes a .venv with websockets
# (the only non-stdlib dependency), and prepares the private config
# dir. Safe to rerun.
set -euo pipefail
PKG_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CONFIG_DIR="${MUSE_FLUXER_CONFIG_DIR:-$HOME/.config/muse-fluxer}"

fail() { echo "INSTALL FAILED: $1" >&2; exit 1; }

command -v python3 >/dev/null 2>&1 || fail "python3 not found"
python3 - <<'PY' || fail "Python 3.10+ required"
import sys
sys.exit(0 if sys.version_info >= (3, 10) else 1)
PY
echo "OK python3 $(python3 -c 'import platform; print(platform.python_version())')"

command -v jq >/dev/null 2>&1 || fail "jq not found (the wake hook needs it)"
echo "OK jq"

if [ ! -x "$PKG_DIR/.venv/bin/python3" ]; then
    python3 -m venv "$PKG_DIR/.venv" \
        || fail "could not create .venv (install python3-venv?)"
fi
"$PKG_DIR/.venv/bin/pip" install --quiet --upgrade pip websockets \
    || fail "pip install websockets failed (network?)"
"$PKG_DIR/.venv/bin/python3" -c 'import websockets' \
    || fail "websockets does not import in .venv"
touch "$PKG_DIR/.venv/.muse-ok"
echo "OK Python packages installed in $PKG_DIR/.venv"

mkdir -p "$CONFIG_DIR/incoming"
chmod 700 "$CONFIG_DIR" "$CONFIG_DIR/incoming"
echo "OK $CONFIG_DIR/incoming (only this account can read it)"

chmod +x "$PKG_DIR/monitor.py" "$PKG_DIR/watchdog.sh" \
    "$PKG_DIR/bin/"*.py "$PKG_DIR/bin/install.sh" \
    "$PKG_DIR/hooks/mention-watch.sh" 2>/dev/null || true

echo "INSTALL OK"
