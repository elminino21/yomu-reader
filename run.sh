#!/bin/sh
# Start the reader on http://127.0.0.1:8790
# First run creates .venv and installs the requirements.
cd "$(dirname "$0")"
if [ ! -x .venv/bin/python ]; then
  echo "Setting up .venv (first run only)…"
  python3 -m venv .venv && .venv/bin/pip install -q -r requirements.txt || exit 1
fi
# Optional: start a local VOICEVOX engine if you have one (set VOICEVOX_DIR)
if [ -n "$VOICEVOX_DIR" ] && ! curl -s -m 2 http://127.0.0.1:50021/version >/dev/null; then
  (cd "$VOICEVOX_DIR" && nohup ./run --host 127.0.0.1 --port 50021 >/dev/null 2>&1 &)
fi
exec .venv/bin/python -W ignore server.py
