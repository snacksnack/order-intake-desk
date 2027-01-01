"""Waking an idle worker (RC1-887, ADR 0052), so an idle deployment stops querying its database.

The API rings after a write under /api; the worker listens on a private port and polls at once. The signal carries no
data and is only a hint: the jobs table is still the queue. A lost signal delays a job until the worker's next
scheduled wake (harbor.worker.next_due_seconds, IDLE_SECONDS) and never loses it.
"""

import logging
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx

log = logging.getLogger("harbor.wake")

PATH = "/wake"
RING_TIMEOUT_S = 2.0
RING_BACKOFF_S = (0.5, 1.0)   # between attempts: three attempts in all


class _Handler(BaseHTTPRequestHandler):
    timeout = 5   # a stalled client cannot hold its thread

    def do_POST(self) -> None:
        known = self.path == PATH
        if known:
            self.server.bell.set()
        self.send_response(204 if known else 404)
        self.end_headers()

    def log_message(self, format: str, *args) -> None:
        pass   # one line per write would be noise


class _Server(ThreadingHTTPServer):
    address_family = socket.AF_INET6   # Fly's private network is IPv6; "::" also accepts IPv4
    daemon_threads = True


def listen(port: int, bell: threading.Event) -> ThreadingHTTPServer:
    """Serve POST /wake on `port` from a daemon thread, setting `bell`. Port 0 picks a free one (tests)."""
    server = _Server(("::", port), _Handler)
    server.bell = bell
    threading.Thread(target=server.serve_forever, name="wake-listener", daemon=True).start()
    return server


def ring(url: str) -> bool:
    """Signal the worker. Never raises; True when a worker answered."""
    for pause in (*RING_BACKOFF_S, None):
        try:
            httpx.post(url, timeout=RING_TIMEOUT_S).raise_for_status()
            return True
        except httpx.HTTPError as exc:
            failure = type(exc).__name__
        if pause is not None:
            time.sleep(pause)
    log.warning("WORKER_WAKE_FAILED %s: queued work waits for the worker's next scheduled wake", failure)
    return False


def ring_soon(url: str) -> None:
    """Ring off the request path, so a slow or missing worker never delays or fails a write."""
    threading.Thread(target=ring, args=(url,), name="wake-ring", daemon=True).start()
