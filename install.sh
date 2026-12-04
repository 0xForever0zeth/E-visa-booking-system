#!/usr/bin/env bash
# install.sh — sets up api_bot.py on Linux: Python venv, pip deps, patchright's
# driver/browser assets, and a real Google Chrome install (the bot launches with
# channel="chrome" for patchright's stealth — see api_bot.py's launch_persistent_context
# calls — so a genuine Chrome binary has to be on the system, not just a bundled Chromium).
set -euo pipefail
cd "$(dirname "$0")"

echo "== api_bot.py installer (Linux) =="

PYTHON_BIN="${PYTHON_BIN:-python3}"
if ! command -v "$PYTHON_BIN" >/dev/null 2>&1; then
  echo "ERROR: $PYTHON_BIN not found. Install Python 3.9+ first, e.g.:" >&2
  echo "  sudo apt install -y python3 python3-venv python3-pip" >&2
  exit 1
fi

PY_VER=$("$PYTHON_BIN" -c 'import sys; print("%d.%d" % sys.version_info[:2])')
PY_OK=$("$PYTHON_BIN" -c 'import sys; print(1 if sys.version_info >= (3, 9) else 0)')
if [ "$PY_OK" != "1" ]; then
  echo "ERROR: Python $PY_VER found, but 3.9+ is required (the bot uses zoneinfo)." >&2
  exit 1
fi
echo "Python $PY_VER OK"

if [ ! -d venv ]; then
  echo "Creating virtual environment (venv/)..."
  "$PYTHON_BIN" -m venv venv
else
  echo "venv/ already exists — reusing it."
fi

echo "Upgrading pip..."
venv/bin/pip install --quiet --upgrade pip

echo "Installing Python dependencies (requirements.txt, includes patchright)..."
venv/bin/pip install --quiet -r requirements.txt

echo "Installing patchright's driver + bundled Chromium fallback..."
venv/bin/patchright install chromium

echo "Checking for a real Google Chrome install..."
if command -v google-chrome >/dev/null 2>&1 || command -v google-chrome-stable >/dev/null 2>&1; then
  echo "Google Chrome already installed."
else
  echo "Google Chrome not found — attempting to install it (needs apt + sudo)..."
  if command -v apt-get >/dev/null 2>&1; then
    SUDO=""
    if [ "$(id -u)" -ne 0 ]; then
      if command -v sudo >/dev/null 2>&1; then
        SUDO="sudo"
      else
        echo "WARNING: not root and no 'sudo' available — skipping Chrome install." >&2
        echo "Install it yourself: https://www.google.com/chrome/" >&2
        SUDO=""
      fi
    fi
    if [ -n "$SUDO" ] || [ "$(id -u)" -eq 0 ]; then
      $SUDO bash -c '
        set -e
        curl -fsSL https://dl.google.com/linux/linux_signing_key.pub | gpg --dearmor -o /usr/share/keyrings/google-chrome.gpg
        echo "deb [arch=amd64 signed-by=/usr/share/keyrings/google-chrome.gpg] http://dl.google.com/linux/chrome/deb/ stable main" > /etc/apt/sources.list.d/google-chrome.list
        apt-get update -qq
        apt-get install -y google-chrome-stable
      '
    fi
  else
    echo "WARNING: apt-get not found (non-Debian system) — install Chrome manually:" >&2
    echo "  https://www.google.com/chrome/" >&2
  fi
fi

echo "Installing Linux system libraries Chrome needs to actually run (fonts, GTK, etc.)..."
if [ "$(id -u)" -eq 0 ]; then
  venv/bin/patchright install-deps chromium || echo "WARNING: install-deps failed — Chrome may be missing a system library." >&2
elif command -v sudo >/dev/null 2>&1; then
  sudo venv/bin/patchright install-deps chromium || echo "WARNING: install-deps failed — Chrome may be missing a system library." >&2
else
  echo "WARNING: not root and no 'sudo' available — skipping install-deps." >&2
fi

echo
if [ ! -f .env ]; then
  echo "WARNING: no .env file found in $(pwd)." >&2
  echo "Create one before running the bot — see README.md for the required keys" >&2
  echo "(CAPSOLVER_API_KEY / ANTICAPTCHA_API_KEYS, CREDS_FILE, PROXY_LIST_FILE, ...)." >&2
else
  echo ".env found."
fi
for f in creds_2.csv verified_proxies.txt; do
  [ -f "$f" ] || echo "NOTE: $f not found yet — add it before running the bot."
done

echo
echo "== Install complete. =="
echo "Run the bot with:"
echo "  venv/bin/python api_bot.py"
