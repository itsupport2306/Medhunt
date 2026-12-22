"""Share the CA store across concurrent HTTPX calls, never authentication state."""
from __future__ import annotations

import ssl
import threading

import httpx

_lock = threading.Lock()
_context: ssl.SSLContext | None = None


def verified_context() -> ssl.SSLContext:
    # Serialise only initialisation. Concurrent first requests would otherwise
    # each load an entire CA bundle. Keep cookies and headers request-local.
    global _context
    with _lock:
        if _context is None:
            _context = httpx.create_ssl_context()
        return _context
