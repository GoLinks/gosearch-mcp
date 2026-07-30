#!/usr/bin/env python3
"""Mint a GoSearch OAuth access token for local testing.

Runs the same OAuth 2.1 + PKCE authorization-code flow that MCP clients use
against the hosted server, but with a loopback redirect so the token lands in
your terminal instead of in Claude or ChatGPT.

Usage:
    GOSEARCH_CLIENT_ID=<client_id> uv run python scripts/get_token.py

The client_id must be an OAuth client whose redirect_uris include the loopback
URL below (default http://localhost:8765/callback) and whose allowed_scopes
cover the scopes requested here. Loopback http:// redirects are permitted per
RFC 8252; the redirect URI is matched exactly, so the port must match too.
"""

import argparse
import base64
import hashlib
import http.server
import json
import os
import secrets
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request

AUTHORIZE_URL = "https://www.gosearch.ai/oauth/authorize"
TOKEN_URL = "https://www.gosearch.ai/d/api/oauth/token"
DEFAULT_SCOPES = "search:read goai:write"
DEFAULT_PORT = 8765


def pkce_pair() -> tuple[str, str]:
    """Return (verifier, S256 challenge). The challenge is 43 chars, as the API requires."""
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode().rstrip("=")
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode().rstrip("=")
    return verifier, challenge


class CallbackHandler(http.server.BaseHTTPRequestHandler):
    result: dict[str, str] = {}

    def do_GET(self):  # noqa: N802
        params = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        CallbackHandler.result = {k: v[0] for k, v in params.items()}

        ok = "code" in CallbackHandler.result
        body = (
            b"<h2>Authorized.</h2><p>You can close this tab and return to the terminal.</p>"
            if ok
            else b"<h2>Authorization failed.</h2><p>Check the terminal for details.</p>"
        )
        self.send_response(200 if ok else 400)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass  # keep the callback server quiet


def post_form(url: str, fields: dict[str, str]) -> dict:
    data = urllib.parse.urlencode(fields).encode()
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    try:
        with urllib.request.urlopen(req) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        raise SystemExit(f"Token exchange failed ({e.code}):\n{body}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--client-id",
        default=os.environ.get("GOSEARCH_CLIENT_ID"),
        help="OAuth client_id (or set GOSEARCH_CLIENT_ID)",
    )
    parser.add_argument("--scopes", default=DEFAULT_SCOPES, help=f"space-separated (default: {DEFAULT_SCOPES!r})")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"loopback port (default: {DEFAULT_PORT})")
    parser.add_argument("--export", action="store_true", help="print an `export GOSEARCH_TOKEN=...` line only")
    args = parser.parse_args()

    if not args.client_id:
        parser.error("no client_id: pass --client-id or set GOSEARCH_CLIENT_ID")

    redirect_uri = f"http://localhost:{args.port}/callback"
    verifier, challenge = pkce_pair()
    state = secrets.token_urlsafe(16)

    try:
        server = http.server.HTTPServer(("localhost", args.port), CallbackHandler)
    except OSError as e:
        raise SystemExit(f"Cannot listen on {redirect_uri}: {e}")

    done = threading.Event()

    def serve_once():
        server.handle_request()
        done.set()

    threading.Thread(target=serve_once, daemon=True).start()

    query = urllib.parse.urlencode(
        {
            "response_type": "code",
            "client_id": args.client_id,
            "redirect_uri": redirect_uri,
            "scope": args.scopes,
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
    )
    auth_url = f"{AUTHORIZE_URL}?{query}"

    print(f"Open this URL and approve access (listening on {redirect_uri}):\n\n{auth_url}\n", file=sys.stderr)
    try:
        import webbrowser

        webbrowser.open(auth_url)
    except Exception:
        pass

    print("Waiting for the callback...", file=sys.stderr)
    if not done.wait(timeout=300):
        raise SystemExit("Timed out after 5 minutes waiting for the callback.")

    result = CallbackHandler.result
    if "error" in result:
        raise SystemExit(f"Authorization denied: {result.get('error')} {result.get('error_description', '')}")
    if result.get("state") != state:
        raise SystemExit("State mismatch: aborting.")

    tokens = post_form(
        TOKEN_URL,
        {
            "grant_type": "authorization_code",
            "client_id": args.client_id,
            "code": result["code"],
            "redirect_uri": redirect_uri,
            "code_verifier": verifier,
        },
    )

    access = tokens["access_token"]
    if args.export:
        print(f"export GOSEARCH_TOKEN={access}")
        return 0

    print(f"\naccess_token:  {access}")
    print(f"token_type:    {tokens.get('token_type')}")
    print(f"expires_in:    {tokens.get('expires_in')}s")
    print(f"scope:         {tokens.get('scope', args.scopes)}")
    print(f"refresh_token: {tokens.get('refresh_token', '')[:12]}... (truncated)")
    print(f"\nTest it:\n  GOSEARCH_TOKEN={access} .venv/bin/python /tmp/test_mcp.py 'how do I request PTO?'")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
