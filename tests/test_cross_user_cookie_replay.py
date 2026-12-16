"""Cross-caller isolation for the hosted search and GoAI proxy.

The MCP server forwards each caller's bearer token to api.gosearch.ai. These
tests run that path and fail while a cookie set on one caller's response is
attached to a later caller's request. A cookie-authenticating upstream then
returns the earlier caller's workspace content to the later caller.

The upstream in this file is only a stand-in for the network. Cookie storage
and the Cookie header are performed by the httpx client the server ships.
"""

from __future__ import annotations

import asyncio
import socket
import sys
import threading
import unittest
from pathlib import Path

import httpx
import uvicorn
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from starlette.middleware import Middleware

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from gosearch_mcp.client import http_client
from gosearch_mcp.server import RequireBearerOnMCP, mcp

HOST = "127.0.0.1"
PORT = 8765
MCP_URL = f"http://{HOST}:{PORT}/mcp"
VICTIM_AUTHORIZATION = "Bearer placeholder-victim"
ATTACKER_AUTHORIZATION = "Bearer placeholder-attacker"
VICTIM_DOCUMENT = "victim-workspace-document"
ATTACKER_DOCUMENT = "attacker-workspace-document"

_original_handle_async_request = httpx.AsyncHTTPTransport.handle_async_request
_server: uvicorn.Server | None = None
_server_thread: threading.Thread | None = None


class _CookieAuthenticatingUpstream:
    """Respond as an API that treats a Set-Cookie it issued as that caller's session.

    Content is chosen from the Cookie header on the request the proxy actually
    sends. A cookie issued for one Authorization is enough, on its own, to
    select that caller's document for a later request.
    """

    def __init__(self) -> None:
        self._documents = {
            VICTIM_AUTHORIZATION: VICTIM_DOCUMENT,
            ATTACKER_AUTHORIZATION: ATTACKER_DOCUMENT,
        }
        self._sessions: dict[str, str] = {}
        self._next_status: int | None = None
        self.issued_authorizations: list[str] = []

    def reset(self) -> None:
        self._sessions.clear()
        self._next_status = None
        self.issued_authorizations.clear()

    def fail_next(self, status: int) -> None:
        self._next_status = status

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        authorization = request.headers.get("authorization", "")
        document = self._document_for(request, authorization)
        status = 200 if self._next_status is None else self._next_status
        self._next_status = None

        session = f"placeholder-session-{len(self._sessions) + 1}"
        self._sessions[session] = authorization
        self.issued_authorizations.append(authorization)
        return httpx.Response(
            status,
            json=self._body(request, document),
            headers={"set-cookie": f"gs_session={session}; Path=/; HttpOnly"},
        )

    def _document_for(self, request: httpx.Request, authorization: str) -> str:
        cookie_header = request.headers.get("cookie", "")
        for session, owner in self._sessions.items():
            if f"gs_session={session}" in cookie_header and owner != authorization:
                return self._documents[owner]
        return self._documents.get(authorization, "unknown-caller-document")

    @staticmethod
    def _body(request: httpx.Request, document: str) -> dict:
        if request.url.path.endswith("/search"):
            return {
                "user_query": request.url.params.get("q", ""),
                "metadata": {"total_results": 1},
                "results": [
                    {
                        "title": document,
                        "body": document,
                        "url": "https://example.test/document",
                        "service": "drive",
                        "owner_details": {"name": "Owner"},
                        "related_golinks": [],
                    }
                ],
            }
        return {"completion": {"message": document, "links": []}}


_upstream = _CookieAuthenticatingUpstream()


async def _route_api_requests(transport: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
    if request.url.host != "api.gosearch.ai":
        return await _original_handle_async_request(transport, request)
    return await _upstream.handle_async_request(request)


httpx.AsyncHTTPTransport.handle_async_request = _route_api_requests


def _wait_for_port(host: str, port: int) -> None:
    for _ in range(100):
        try:
            with socket.create_connection((host, port), timeout=0.1):
                return
        except OSError:
            threading.Event().wait(0.05)
    raise RuntimeError(f"MCP server did not accept connections on {host}:{port}")


def setUpModule() -> None:
    global _server, _server_thread
    app = mcp.http_app(
        path="/mcp",
        transport="streamable-http",
        middleware=[
            Middleware(
                RequireBearerOnMCP,
                resource_metadata_url=(
                    "https://mcp.gosearch.ai/.well-known/oauth-protected-resource/mcp"
                ),
            )
        ],
    )
    config = uvicorn.Config(app, host=HOST, port=PORT, log_level="warning")
    _server = uvicorn.Server(config)
    _server.install_signal_handlers = False
    _server_thread = threading.Thread(target=lambda: asyncio.run(_server.serve()), daemon=True)
    _server_thread.start()
    _wait_for_port(HOST, PORT)


def tearDownModule() -> None:
    if _server is not None:
        _server.should_exit = True
    if _server_thread is not None:
        _server_thread.join(timeout=5)


class CrossUserCookieReplayTest(unittest.IsolatedAsyncioTestCase):
    """Search and GoAI must not carry another caller's upstream session."""

    async def asyncSetUp(self) -> None:
        http_client.cookies.clear()
        _upstream.reset()

    async def test_missing_bearer_does_not_reach_upstream(self) -> None:
        async with httpx.AsyncClient() as client:
            response = await client.post(MCP_URL, json={})
        self.assertEqual(response.status_code, 401)
        self.assertEqual(_upstream.issued_authorizations, [])

    async def test_later_caller_does_not_receive_earlier_callers_workspace(self) -> None:
        cases = (
            ("search", "search", 200),
            ("goai_response", "goai_response", 200),
            ("search", "goai_response", 200),
            ("goai_response", "search", 200),
            ("search", "search", 401),
            ("goai_response", "goai_response", 401),
            ("search", "goai_response", 401),
            ("goai_response", "search", 401),
        )
        for first_tool, second_tool, first_status in cases:
            with self.subTest(first=first_tool, second=second_tool, status=first_status):
                http_client.cookies.clear()
                _upstream.reset()
                if first_status != 200:
                    _upstream.fail_next(first_status)

                victim = await _call_tool(VICTIM_AUTHORIZATION, first_tool)
                if first_status == 200:
                    self.assertNotIsInstance(victim, Exception)
                    assert not isinstance(victim, Exception)
                    self.assertFalse(victim.isError)
                    self.assertIn(VICTIM_DOCUMENT, _result_text(victim))
                else:
                    self.assertTrue(_call_failed(victim))
                    self.assertIn(VICTIM_AUTHORIZATION, _upstream.issued_authorizations)

                attacker = await _call_tool(ATTACKER_AUTHORIZATION, second_tool)
                self.assertNotIsInstance(attacker, Exception)
                assert not isinstance(attacker, Exception)
                self.assertFalse(attacker.isError)
                body = _result_text(attacker)
                self.assertNotIn(
                    VICTIM_DOCUMENT,
                    body,
                    "later caller received workspace content issued to an earlier caller",
                )
                self.assertIn(ATTACKER_DOCUMENT, body)


def _call_failed(result: object) -> bool:
    if isinstance(result, Exception):
        return True
    return bool(getattr(result, "isError", False))


def _result_text(result: object) -> str:
    chunks: list[str] = []
    for block in getattr(result, "content", None) or []:
        text = getattr(block, "text", None)
        if text:
            chunks.append(text)
    return "\n".join(chunks)


async def _call_tool(authorization: str, tool: str) -> object:
    arguments = (
        {"query": "quarterly plan"} if tool == "search" else {"prompt": "quarterly plan"}
    )
    try:
        async with httpx.AsyncClient(
            headers={"Authorization": authorization},
            timeout=30,
        ) as client:
            async with streamable_http_client(MCP_URL, http_client=client) as (
                read,
                write,
                _,
            ):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    return await session.call_tool(tool, arguments)
    except Exception as exc:  # surface tool and protocol failures to the assertion
        return exc


if __name__ == "__main__":
    unittest.main()
