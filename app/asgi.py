"""ASGI entrypoint.

Single-command startup:

    .venv/bin/uvicorn app.asgi:app --host 127.0.0.1 --port 8000

(or simply ``./run.sh``). Configuration is read from ``.env`` / environment
at import time; see ``.env.example``.
"""

from .main import create_app

app = create_app()
