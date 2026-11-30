"""WSGI entry point for the PythonAnywhere free web app."""

from __future__ import annotations

import asyncio
import os
import sys
import threading
from pathlib import Path
from typing import Any, Callable, Iterable

APP_ROOT = Path(__file__).resolve().parent
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))
os.chdir(APP_ROOT)
os.environ.setdefault("DATA_DIR", str(APP_ROOT / "data"))

from dotenv import load_dotenv

load_dotenv(APP_ROOT / ".env", override=False)

from app.config import settings

if (
    not settings.auth_secret
    or settings.auth_secret == "change-me-to-a-long-random-string"
    or not settings.auth_password
    or settings.auth_password == "admin1234"
):
    raise RuntimeError(
        "Set a unique AUTH_SECRET and a strong AUTH_PASSWORD in the project .env "
        "before loading the PythonAnywhere WSGI entry point."
    )

if not settings.auth_cookie_secure:
    raise RuntimeError("Set AUTH_COOKIE_SECURE=true in the project .env.")

from a2wsgi import ASGIMiddleware
from app.main import app

# The WSGI-to-ASGI adapter handles HTTP requests but not ASGI lifespan events.
asyncio.run(app.router._startup())

_asgi_application: ASGIMiddleware | None = None
_asgi_application_lock = threading.Lock()


def application(
    environ: dict[str, Any],
    start_response: Callable[..., Any],
) -> Iterable[bytes]:
    global _asgi_application

    if _asgi_application is None:
        with _asgi_application_lock:
            if _asgi_application is None:
                # Start the adapter's event-loop thread after uWSGI forks its worker.
                _asgi_application = ASGIMiddleware(app)

    return _asgi_application(environ, start_response)
