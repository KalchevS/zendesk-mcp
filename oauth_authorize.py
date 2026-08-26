"""Interactive CLI for completing OAuth-PKCE authorization without exposing credentials through MCP transports."""

import asyncio
import http.server
import sys
from pathlib import Path
from urllib.parse import urlparse

import httpx

from config import settings
from oauth_credentials import CredentialStore, CredentialStoreWriteFailed
from oauth_flow import (
    PublicClientConfig,
    TokenExchangeFailed,
    build_authorization_request,
    exchange_code,
    validate_callback,
    validate_oauth_config,
)
from oauth_transactions import TransactionStore
from redaction import redact_value

# How long the loopback listener waits for a callback before falling back
# to the paste prompt.
LOOPBACK_TIMEOUT_SECONDS = 300.0

_CALLBACK_HTML = """<!DOCTYPE html>
<html>
  <head><title>Zendesk MCP authorization</title></head>
  <body>
    <p>Authorization callback received. You may close this window and
    return to the terminal.</p>
  </body>
</html>
"""


def _print_error(error_type: str, message: str, hint: str = "") -> None:
    """Print a redacted error and optional hint to stderr."""
    print(f"Error: {error_type}", file=sys.stderr)
    print(f"  {redact_value(message)}", file=sys.stderr)
    if hint:
        print(f"  Hint: {redact_value(hint)}", file=sys.stderr)


class _CallbackRequestHandler(http.server.BaseHTTPRequestHandler):
    """Handles exactly one authorization-callback request."""

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        self.server.received_query = parsed.query

        body = _CALLBACK_HTML.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        """Suppress the default per-request access log line."""


def _serve_loopback_callback(
    redirect_uri: str, timeout: float = LOOPBACK_TIMEOUT_SECONDS
) -> str | None:
    """Serve one callback request on a loopback listener and return its
    raw query string, or `None` if a listener could not be used."""
    parsed = urlparse(redirect_uri)
    if parsed.scheme != "http" or parsed.hostname not in ("localhost", "127.0.0.1"):
        return None

    host = parsed.hostname
    port = parsed.port or 80

    try:
        server = http.server.HTTPServer((host, port), _CallbackRequestHandler)
    except OSError:
        return None

    server.received_query = None
    server.timeout = timeout
    try:
        server.handle_request()
    finally:
        server.server_close()

    return server.received_query


def _prompt_for_callback() -> str:
    """Prompt the operator to paste the callback URL after browser approval."""
    print(
        "Paste the full callback URL (or just its query string) after "
        "approving in the browser:",
        file=sys.stderr,
    )
    pasted = input("> ").strip()
    if "?" in pasted:
        return urlparse(pasted).query
    return pasted


async def _complete_authorization(
    raw_query: str, store: TransactionStore, cfg: PublicClientConfig
) -> None:
    """Classify the callback, exchange an accepted code, and store the result."""
    decision = await validate_callback(raw_query, store)

    if decision.outcome == "invalid_callback":
        _print_error(
            "invalid_authorization_callback",
            f"the authorization callback was rejected: {decision.problem}",
            "Restart authorization with `python oauth_authorize.py` and "
            "approve promptly in the browser",
        )
        sys.exit(1)

    if decision.outcome == "authorization_error":
        message = f"Zendesk reported authorization error: {decision.error_code}"
        if decision.error_description:
            message += f" ({decision.error_description})"
        _print_error(
            "authorization_denied",
            message,
            "Restart authorization with `python oauth_authorize.py` if this "
            "was unintended",
        )
        sys.exit(1)

    async with httpx.AsyncClient(timeout=15.0) as http_client:
        try:
            token_set = await exchange_code(
                http_client, cfg, code=decision.code, verifier=decision.verifier
            )
        except TokenExchangeFailed as exc:
            _print_error(
                "token_exchange_failed",
                str(exc),
                "Restart authorization with `python oauth_authorize.py`",
            )
            sys.exit(1)

    store_path = Path(settings.zd_oauth_token_store).expanduser()
    try:
        CredentialStore(store_path).save(token_set)
    except CredentialStoreWriteFailed as exc:
        _print_error(
            "credential_store_write_failed",
            f"OAuth credentials could not be stored: {exc}",
            f"Check that {store_path.parent} is writable",
        )
        sys.exit(1)

    print("Authorization successful.")
    print(f"  Access token obtained, expires at {token_set.expires_at.isoformat()}.")
    print(f"  Granted scope: {token_set.granted_scope}")


def main() -> None:
    """Operator CLI entry point."""
    cfg = PublicClientConfig(
        client_id=settings.zd_oauth_client_id,
        redirect_uri=settings.zd_oauth_redirect_uri,
        scope=settings.zd_oauth_scope,
        subdomain=settings.zd_subdomain,
    )

    problems = validate_oauth_config(cfg)
    if problems:
        summary = ", ".join(f"{p.field} ({p.condition})" for p in problems)
        _print_error(
            "invalid_configuration",
            f"invalid OAuth configuration: {summary}",
            "Set ZD_OAUTH_CLIENT_ID, ZD_OAUTH_REDIRECT_URI, and "
            "ZD_OAUTH_SCOPE in your .env file",
        )
        sys.exit(1)

    store = TransactionStore()
    transaction, literal_state, challenge = store.create(
        scope=cfg.scope, redirect_uri=cfg.redirect_uri
    )
    del transaction

    auth_request = build_authorization_request(cfg, state=literal_state, challenge=challenge)

    print("Open this URL in a browser and approve the authorization request:")
    print(f"\n  {auth_request.url}\n")

    raw_query = _serve_loopback_callback(cfg.redirect_uri)
    if raw_query is None:
        print(
            "Could not receive the callback on a local listener for "
            f"{cfg.redirect_uri!r}; falling back to manual entry.",
            file=sys.stderr,
        )
        raw_query = _prompt_for_callback()

    asyncio.run(_complete_authorization(raw_query, store, cfg))


if __name__ == "__main__":
    main()
