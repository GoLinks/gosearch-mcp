import fastmcp
from fastmcp.tools.function_tool import FunctionTool
from mcp.types import ToolAnnotations
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from gosearch_mcp.tools.goai import goai_response
from gosearch_mcp.tools.search import search

mcp = fastmcp.FastMCP("GoSearch")

mcp.add_tool(
    FunctionTool.from_function(
        search,
        title="Search GoSearch",
        annotations=ToolAnnotations(
            title="Search GoSearch",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
)
mcp.add_tool(
    FunctionTool.from_function(
        goai_response,
        title="Ask GoAI",
        annotations=ToolAnnotations(
            title="Ask GoAI",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=False,
            openWorldHint=False,
        ),
    )
)


MAX_REQUEST_BODY_BYTES = 4 * 1024 * 1024


class _RequestBodyTooLarge(Exception):
    pass


class LimitRequestBody:
    """Reject HTTP requests whose body exceeds ``max_body_bytes`` with 413.

    The Streamable HTTP transport buffers the whole POST body before parsing
    it, so the cap must be enforced on the raw ASGI stream, for both
    Content-Length and chunked framing, before any of it is retained.
    """

    def __init__(self, app: ASGIApp, max_body_bytes: int = MAX_REQUEST_BODY_BYTES) -> None:
        self.app = app
        self.max_body_bytes = max_body_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        content_length = Headers(scope=scope).get("content-length")
        if content_length is not None:
            try:
                declared = int(content_length)
            except ValueError:
                declared = -1
            if declared < 0 or declared > self.max_body_bytes:
                await self._reject(scope, receive, send)
                return

        received = 0
        rejected = False
        response_started = False

        async def limited_receive() -> Message:
            nonlocal received, rejected
            if rejected:
                raise _RequestBodyTooLarge
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_body_bytes:
                    rejected = True
                    raise _RequestBodyTooLarge
            return message

        async def guarded_send(message: Message) -> None:
            nonlocal response_started
            if rejected:
                return
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, guarded_send)
        except _RequestBodyTooLarge:
            if not rejected:
                raise
        if rejected and not response_started:
            await self._reject(scope, receive, send)

    @staticmethod
    async def _reject(scope: Scope, receive: Receive, send: Send) -> None:
        response = JSONResponse(
            {"error": "request body too large"},
            status_code=413,
            headers={"Connection": "close"},
        )
        await response(scope, receive, send)


class RequireBearerOnMCP(BaseHTTPMiddleware):
    """Return 401 + WWW-Authenticate on /mcp when no Bearer token is present.

    Without this, MCP clients (e.g. Claude) skip OAuth discovery and treat the
    connector as unauthenticated.
    """

    def __init__(self, app: ASGIApp, resource_metadata_url: str) -> None:
        super().__init__(app)
        self._resource_metadata_url = resource_metadata_url

    async def dispatch(self, request: Request, call_next) -> Response:
        if request.url.path == "/mcp":
            auth = request.headers.get("authorization", "")
            if not auth.lower().startswith("bearer "):
                return JSONResponse(
                    {"error": "unauthorized"},
                    status_code=401,
                    headers={
                        "WWW-Authenticate": (
                            f'Bearer realm="GoSearch MCP", '
                            f'resource_metadata="{self._resource_metadata_url}"'
                        )
                    },
                )
        return await call_next(request)


@mcp.custom_route("/health", methods=["GET"])
async def health(request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok"})


OPENAI_APPS_CHALLENGE_TOKEN = "8gUiqxR0tTn1b3AoXif1xa1l0Egd8XPaSkaiB1Su0KE"


@mcp.custom_route("/.well-known/openai-apps-challenge", methods=["GET"])
async def openai_apps_challenge(request: Request) -> PlainTextResponse:
    return PlainTextResponse(OPENAI_APPS_CHALLENGE_TOKEN)


MUSE_CHALLENGE_TOKEN = "c7dbcebfb08f14f64df289daca0726e0a245d8ae66ebd4edd646c629adb36a1f"


@mcp.custom_route(f"/.well-known/muse-challenge/{MUSE_CHALLENGE_TOKEN}", methods=["GET"])
async def muse_challenge(request: Request) -> PlainTextResponse:
    return PlainTextResponse(f"muse-challenge={MUSE_CHALLENGE_TOKEN}")


@mcp.custom_route("/.well-known/oauth-protected-resource", methods=["GET"])
async def oauth_protected_resource_metadata(request: Request) -> JSONResponse:
    return JSONResponse(
        {
            "resource": "https://mcp.gosearch.ai",
            "authorization_servers": ["https://mcp.gosearch.ai"],
            "scopes_supported": ["search:read", "goai:write"],
            "bearer_methods_supported": ["header"],
        }
    )


@mcp.custom_route("/.well-known/oauth-protected-resource/mcp", methods=["GET"])
async def oauth_protected_resource_metadata_mcp(request: Request) -> JSONResponse:
    return JSONResponse(
        {
            "resource": "https://mcp.gosearch.ai/mcp",
            "authorization_servers": ["https://mcp.gosearch.ai"],
            "scopes_supported": ["search:read", "goai:write"],
            "bearer_methods_supported": ["header"],
        }
    )


@mcp.custom_route("/.well-known/oauth-authorization-server", methods=["GET"])
async def oauth_authorization_server_metadata(request: Request) -> JSONResponse:
    return JSONResponse(
        {
            "issuer": "https://mcp.gosearch.ai",
            "authorization_endpoint": "https://www.gosearch.ai/oauth/authorize",
            "token_endpoint": "https://www.gosearch.ai/d/api/oauth/token",
            "revocation_endpoint": "https://www.gosearch.ai/d/api/oauth/revoke",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none"],
            "scopes_supported": [
                "search:read",
                "goai:write",
            ],
        }
    )
