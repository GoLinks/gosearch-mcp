"""Completed /mcp requests must not leave sessions behind.

The process started by ``python -m gosearch_mcp`` is the hosted Streamable
HTTP server. These tests send the same short requests an unauthenticated
client can send: an Authorization header whose value starts with ``Bearer ``
followed by arbitrary token text, a new connection each time, and no reused
session id. They fail while each of those requests retains a session after
the response has been sent and the connection has closed.
"""

from __future__ import annotations

import gc
import os
import socket
import sys
import threading
import time
import unittest
from pathlib import Path

import httpx
import uvicorn

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from gosearch_mcp.__main__ import main  # noqa: E402
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager  # noqa: E402

# Not a credential. Any text after the prefix is enough for the current check.
_PLACEHOLDER_BEARER = "Bearer placeholder-token"
_SETTLE_SECONDS = 0.5


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _retained_session_ids() -> set[str]:
    """Session ids the running server still holds after the response is done."""
    gc.collect()
    retained: set[str] = set()
    for manager in gc.get_objects():
        if not isinstance(manager, StreamableHTTPSessionManager):
            continue
        instances = getattr(manager, "_server_instances", None)
        if isinstance(instances, dict):
            retained.update(instances)
    return retained


class UnreclaimedSessionTests(unittest.TestCase):
    """Drive the server ``main`` starts, not a substitute transport."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.port = _free_port()
        os.environ["MCP_HOST"] = "127.0.0.1"
        os.environ["MCP_PORT"] = str(cls.port)
        cls._thread = threading.Thread(target=main, name="gosearch-mcp-test", daemon=True)
        cls._thread.start()
        deadline = time.monotonic() + 15
        last_error: Exception | None = None
        while time.monotonic() < deadline:
            try:
                response = httpx.get(cls._url("/health"), timeout=0.5)
                if response.status_code == 200:
                    break
            except Exception as exc:  # server still binding
                last_error = exc
            time.sleep(0.05)
        else:
            raise RuntimeError(f"server did not start: {last_error}")

    @classmethod
    def tearDownClass(cls) -> None:
        for obj in gc.get_objects():
            if isinstance(obj, uvicorn.Server):
                obj.should_exit = True
        cls._thread.join(timeout=5)

    @classmethod
    def _url(cls, path: str) -> str:
        return f"http://127.0.0.1:{cls.port}{path}"

    def _send(self, method: str, headers: dict[str, str], content: bytes | None = None) -> httpx.Response:
        request_headers = {"Connection": "close", **headers}
        with httpx.Client(timeout=5.0) as client:
            return client.request(method, self._url("/mcp"), headers=request_headers, content=content)

    def _arbitrary_bearer_requests(self) -> None:
        """One shot of each request shape that reaches the session manager."""
        common = {"Authorization": _PLACEHOLDER_BEARER}
        self._send(
            "POST",
            {
                **common,
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
            },
            content=b"not-json",
        )
        self._send(
            "POST",
            {
                **common,
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
            },
            content=b"{}",
        )
        self._send("GET", {**common, "Accept": "application/json"})
        self._send("GET", {**common, "Accept": "text/event-stream"})

    def test_missing_bearer_does_not_leave_a_session(self) -> None:
        before = _retained_session_ids()
        response = self._send(
            "POST",
            {
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
            },
            content=b"not-json",
        )
        time.sleep(_SETTLE_SECONDS)
        self.assertGreaterEqual(response.status_code, 400)
        self.assertEqual(_retained_session_ids(), before)

    def test_completed_requests_do_not_accumulate_sessions(self) -> None:
        before = _retained_session_ids()
        for _ in range(4):
            self._arbitrary_bearer_requests()
        time.sleep(_SETTLE_SECONDS)
        retained = _retained_session_ids()
        self.assertEqual(
            retained - before,
            set(),
            "short /mcp requests with an arbitrary bearer left sessions allocated "
            f"after the connections closed: {sorted(retained - before)}",
        )

    def test_delete_drops_the_session(self) -> None:
        before = _retained_session_ids()
        response = self._send(
            "POST",
            {
                "Authorization": _PLACEHOLDER_BEARER,
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
            },
            content=b"not-json",
        )
        session_id = response.headers.get("mcp-session-id")
        if session_id:
            self._send(
                "DELETE",
                {
                    "Authorization": _PLACEHOLDER_BEARER,
                    "mcp-session-id": session_id,
                },
            )
        time.sleep(_SETTLE_SECONDS)
        retained = _retained_session_ids()
        self.assertEqual(retained - before, set())
        if session_id:
            self.assertNotIn(session_id, retained)


if __name__ == "__main__":
    unittest.main()
