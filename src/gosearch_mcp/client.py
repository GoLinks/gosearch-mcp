from http.cookiejar import CookieJar, DefaultCookiePolicy

import httpx
from fastmcp import Context

GOSEARCH_API_URL = "https://api.gosearch.ai"


class _RejectAllCookiesPolicy(DefaultCookiePolicy):
    def set_ok(self, cookie, request):
        return False

    def return_ok(self, cookie, request):
        return False

    def domain_return_ok(self, domain, request):
        return False

    def path_return_ok(self, path, request):
        return False


# One client serves every caller, so it must never keep upstream cookies:
# a Set-Cookie from one user's response would otherwise ride along on the next user's request.
http_client = httpx.AsyncClient(
    base_url=GOSEARCH_API_URL,
    timeout=120,
    cookies=CookieJar(policy=_RejectAllCookiesPolicy()),
)


def get_authorization_header(ctx: Context) -> str:
    """Return the incoming request Authorization header for forwarding to GoSearch APIs."""
    if ctx.request_context is None or ctx.request_context.request is None:
        raise PermissionError("Missing request context.")

    authorization = ctx.request_context.request.headers.get("authorization")
    if not authorization or not authorization.lower().startswith("bearer "):
        raise PermissionError("Missing bearer token.")

    return authorization
