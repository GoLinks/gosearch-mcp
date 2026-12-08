import fastmcp
from fastmcp.tools.function_tool import FunctionTool
from mcp.types import ToolAnnotations
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.types import ASGIApp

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
            "issuer": "https://www.gosearch.ai",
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
