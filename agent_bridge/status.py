"""Optional read-only HTTP status endpoint: GET /pending-tasks returns
{"pending": n, "claimed": n, "stale": n, "device_pending": n, "pairing_pending": n}.
pending/claimed/stale count code/review tasks only.

Off unless MCP_AGENT_BRIDGE_STATUS_PORT is set. Exposes only counts,
never titles, recipes or patches, so credential-free pollers can watch
for work without holding the MCP token.
"""

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

from . import store

DEFAULT_HOST = "127.0.0.1"
STATUS_PATHS = ("/pending-tasks", "/")


def status_port() -> int | None:
    configured = os.environ.get("MCP_AGENT_BRIDGE_STATUS_PORT", "").strip()
    if not configured:
        return None
    try:
        port = int(configured)
    except ValueError as err:
        raise ValueError("MCP_AGENT_BRIDGE_STATUS_PORT must be a valid port (1-65535)") from err
    if not 1 <= port <= 65535:
        raise ValueError("MCP_AGENT_BRIDGE_STATUS_PORT must be a valid port (1-65535)")
    return port


def status_host() -> str:
    return os.environ.get("MCP_AGENT_BRIDGE_STATUS_HOST", "").strip() or DEFAULT_HOST


class StatusHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if urlparse(self.path).path not in STATUS_PATHS:
            self.send_error(404)
            return
        body = json.dumps(store.status_counts()).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def reject_method(self) -> None:
        self.send_error(405)

    do_POST = reject_method
    do_PUT = reject_method
    do_PATCH = reject_method
    do_DELETE = reject_method
    do_HEAD = reject_method
    do_OPTIONS = reject_method

    def log_message(self, format, *args) -> None:
        pass


def start_status_server(host: str, port: int) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((host, port), StatusHandler)
    thread = threading.Thread(target=server.serve_forever, name="bridge-status", daemon=True)
    thread.start()
    return server


def start_status_server_from_env() -> ThreadingHTTPServer | None:
    port = status_port()
    if port is None:
        return None
    return start_status_server(status_host(), port)
