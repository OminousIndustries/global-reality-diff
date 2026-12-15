#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

if [[ ! -x .venv/bin/python ]]; then
  # The system Python on macOS can be older than a separately installed one.
  for python in python3 python3.14 python3.13 python3.12 python3.11; do
    if command -v "$python" >/dev/null && "$python" -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
      "$python" -m venv .venv
      break
    fi
  done
fi

if [[ ! -x .venv/bin/python ]] || ! .venv/bin/python -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
  echo "Install Python 3.11 or newer and create .venv with that version." >&2
  exit 1
fi
if [[ ! -x .venv/bin/uvicorn || requirements.txt -nt .venv/.installed ]]; then
  .venv/bin/python -m pip install -r requirements.txt
  touch .venv/.installed
fi
exec .venv/bin/python -m uvicorn app.asgi:app --host 127.0.0.1 --port "${PORT:-8000}"
