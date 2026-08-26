"""
Async Zendesk HTTP Client module.

Provides a secure, retry-capable async HTTP client for communicating with the
Zendesk REST API. Key features:
  - Path allowlisting: Only pre-approved API endpoints can be called.
  - Automatic retries: Transient errors and rate limits are retried with backoff.
  - Consistent error handling: All errors are wrapped in ZendeskError.
  - Async-first: Uses httpx.AsyncClient for non-blocking I/O.
  - Lifespan management: Client must be explicitly opened/closed.
"""

import re
from contextlib import asynccontextmanager
from typing import Any, Dict

import httpx
import structlog
from tenacity import (
    retry,
    stop_after_attempt,
    wait_exponential,
    retry_if_exception,
)

from auth_providers import AuthProvider, ReauthorizationRequired, build_auth_provider
from config import settings
from redaction import redact_value

logger = structlog.get_logger()

# Explicit allowlist of Zendesk API paths this client is permitted to call.
# Paths with {id} are matched via regex (any integer).
# This acts as a security boundary — even if a tool constructs a bad path,
# the client will refuse to send the request.
ALLOWED_PATHS = {
    "/api/v2/search.json",
    "/api/v2/search/count.json",
    "/api/v2/tickets.json",
    "/api/v2/tickets/{id}.json",
    "/api/v2/tickets/{id}/audits.json",
    "/api/v2/tickets/{id}/comments.json",
    "/api/v2/tickets/{id}/tags.json",
    "/api/v2/users/{id}.json",
    "/api/v2/users/search.json",
    "/api/v2/users/show_many.json",
    "/api/v2/organizations/{id}.json",
    "/api/v2/organizations/search.json",
    "/api/v2/views/{id}.json",
    "/api/v2/views/{id}/count.json",
    "/api/v2/views/{id}/tickets.json",
    "/api/v2/ticket_fields.json",
    "/api/v2/triggers.json",
    "/api/v2/triggers/active.json",
    "/api/v2/triggers/search.json",
    "/api/v2/triggers/{id}.json",
    "/api/v2/automations.json",
    "/api/v2/automations/{id}.json",
    "/api/v2/macros.json",
    "/api/v2/macros/active.json",
    "/api/v2/macros/{id}.json",
    "/api/v2/groups.json",
}


class ZendeskError(Exception):
    """
    Custom exception for Zendesk API errors.

    Attributes:
        status     - HTTP status code (e.g. 401, 403, 404, 429, 500)
        message    - Human-readable error description
        hint       - Actionable suggestion for resolving the error
        error_type - Stable machine-readable label surfaced as the tool
                     error envelope's `"type"` field. Defaults to
                     `"zendesk_error"`.
    """

    def __init__(self, status: int, message: str, hint: str = "", error_type: str = "zendesk_error"):
        self.status = status
        self.message = message
        self.hint = hint
        self.error_type = error_type
        super().__init__(message)


def _is_retryable(exc: BaseException) -> bool:
    """Determine if an exception should trigger a retry (429 rate limit or 5xx)."""
    if isinstance(exc, ZendeskError):
        return exc.status == 429 or exc.status >= 500
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code == 429 or exc.response.status_code >= 500
    return False


class ZendeskClient:
    """
    Async HTTP client for the Zendesk API.

    Authentication is delegated to an `AuthProvider` (see
    `auth_providers.py`), which owns the mode-specific credential shape:

      API Token mode:
        The provider's `httpx_auth()` returns HTTP Basic Auth credentials
        (`{email}/token` as username, API token as password), applied once
        at client construction. `headers()` returns `{}` — no bearer token
        is ever attached.

      OAuth PKCE mode:
        The provider's `httpx_auth()` returns `None` — no basic-auth
        credentials are ever attached. `headers()` is awaited per request
        and returns an `Authorization: Bearer` header, refreshing the
        stored token first if it has expired.

    This client no longer knows which mode is active or how refresh works;
    it just applies `httpx_auth()` once in `open()` and merges
    `await self._auth.headers()` into every request.
    """

    def __init__(self, auth: AuthProvider | None = None):
        self.base_url = settings.zendesk_base_url
        self._client: httpx.AsyncClient | None = None
        self._auth: AuthProvider = auth if auth is not None else build_auth_provider(settings)

    @property
    def auth(self) -> AuthProvider:
        """Public accessor for this client's `AuthProvider` instance.

        Lets startup code call `client.auth.prepare()` on the same
        provider instance this client applies to every request, instead
        of constructing a second, separate provider.
        """
        return self._auth

    async def open(self):
        """Initialize the async HTTP client using the provider's `httpx_auth()`.

        Assumes `self._auth.prepare()` has already been awaited before
        this is called.
        """
        auth_arg = self._auth.httpx_auth()
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            auth=auth_arg,
            timeout=30.0,
            headers={"Accept": "application/json"},
        )

    async def close(self):
        """Close the HTTP connection pool and release the auth provider's resources."""
        if self._client:
            await self._client.aclose()
            self._client = None
        await self._auth.close()

    async def __aenter__(self):
        await self.open()
        return self

    async def __aexit__(self, *args):
        await self.close()

    async def _request_headers(self, *, force_refresh: bool = False) -> Dict[str, str]:
        """Return the provider's per-request headers.

        Translates `ReauthorizationRequired` into a `ZendeskError` before
        any request is sent. `force_refresh=True` is used on 401 retries
        to force a genuinely new credential rather than the same one.
        """
        try:
            return await self._auth.headers(force_refresh=force_refresh)
        except ReauthorizationRequired as exc:
            raise ZendeskError(
                401,
                f"OAuth reauthorization required: {redact_value(str(exc))}",
                "Run oauth_authorize.py to reauthorize",
                error_type="reauthorization_required",
            ) from exc

    def _validate_path(self, path: str) -> None:
        """
        Check that the requested API path is in the allowlist.

        Strips query parameters before matching. Paths containing {id}
        in the allowlist are matched with end-anchored regex to prevent
        suffix injection or path traversal attacks.

        Raises:
            ZendeskError(403) if the path is not permitted.
        """
        normalized = path.split("?")[0]
        for allowed in ALLOWED_PATHS:
            if "{id}" in allowed:
                pattern = allowed.replace("{id}", r"\d+")
                if re.match(pattern.replace(".", r"\.") + "$", normalized):
                    return
            elif normalized == allowed:
                return
        raise ZendeskError(403, f"Path not allowed: {path}", "Only permitted endpoints are allowed")

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=2, max=10),
        retry=retry_if_exception(_is_retryable),
        reraise=True,
    )
    async def get(self, path: str, params: Dict[str, Any] | None = None) -> Dict[str, Any]:
        """Send a GET request to the Zendesk API.

        On a 401, retries once with a forced credential refresh. Retries
        up to 3 times with exponential backoff on 429 and 5xx.
        """
        self._validate_path(path)
        headers = await self._request_headers()
        try:
            response = await self._client.get(path, params=params, headers=headers)
            if response.status_code == 429:
                retry_after = response.headers.get("Retry-After", "60")
                raise ZendeskError(429, "Rate limit exceeded", f"Retry after {retry_after} seconds")
            if response.status_code == 401:
                headers = await self._request_headers(force_refresh=True)
                response = await self._client.get(path, params=params, headers=headers)
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as e:
            raise self._map_http_error(e)
        except httpx.RequestError as e:
            raise ZendeskError(500, f"Request failed: {redact_value(str(e))}", "Check network connectivity")

    async def post(self, path: str, body: Dict[str, Any]) -> Dict[str, Any]:
        """Send a POST request to the Zendesk API (used for creating resources).

        On a 401, retries once with a forced credential refresh. Not
        retried on 429/5xx to avoid creating duplicate resources.
        """
        self._validate_path(path)
        headers = await self._request_headers()
        headers["Content-Type"] = "application/json"
        try:
            response = await self._client.post(path, json=body, headers=headers)
            if response.status_code == 429:
                retry_after = response.headers.get("Retry-After", "60")
                raise ZendeskError(429, "Rate limit exceeded", f"Retry after {retry_after} seconds")
            if response.status_code == 401:
                headers = await self._request_headers(force_refresh=True)
                headers["Content-Type"] = "application/json"
                response = await self._client.post(path, json=body, headers=headers)
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as e:
            raise self._map_http_error(e)
        except httpx.RequestError as e:
            raise ZendeskError(500, f"Request failed: {redact_value(str(e))}", "Check network connectivity")

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=2, max=10),
        retry=retry_if_exception(_is_retryable),
        reraise=True,
    )
    async def put(self, path: str, body: Dict[str, Any]) -> Dict[str, Any]:
        """Send a PUT request to the Zendesk API (used for ticket updates).

        On a 401, retries once with a forced credential refresh. Retries
        on 429/5xx, which is safe since ticket updates are idempotent.
        """
        self._validate_path(path)
        headers = await self._request_headers()
        headers["Content-Type"] = "application/json"
        try:
            response = await self._client.put(path, json=body, headers=headers)
            if response.status_code == 429:
                retry_after = response.headers.get("Retry-After", "60")
                raise ZendeskError(429, "Rate limit exceeded", f"Retry after {retry_after} seconds")
            if response.status_code == 401:
                headers = await self._request_headers(force_refresh=True)
                headers["Content-Type"] = "application/json"
                response = await self._client.put(path, json=body, headers=headers)
            response.raise_for_status()
            data = response.json()
            return {"ticket": data.get("ticket", {})}
        except httpx.HTTPStatusError as e:
            raise self._map_http_error(e)
        except httpx.RequestError as e:
            raise ZendeskError(500, f"Request failed: {redact_value(str(e))}", "Check network connectivity")

    async def delete(self, path: str, body: Dict[str, Any] | None = None) -> Dict[str, Any]:
        """Send a DELETE request to the Zendesk API (e.g. removing ticket tags).

        On a 401, retries once with a forced credential refresh. Not
        retried on 429/5xx, matching `post`.
        """
        self._validate_path(path)
        headers = await self._request_headers()
        headers["Content-Type"] = "application/json"
        try:
            response = await self._client.request("DELETE", path, json=body, headers=headers)
            if response.status_code == 429:
                retry_after = response.headers.get("Retry-After", "60")
                raise ZendeskError(429, "Rate limit exceeded", f"Retry after {retry_after} seconds")
            if response.status_code == 401:
                headers = await self._request_headers(force_refresh=True)
                headers["Content-Type"] = "application/json"
                response = await self._client.request("DELETE", path, json=body, headers=headers)
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as e:
            raise self._map_http_error(e)
        except httpx.RequestError as e:
            raise ZendeskError(500, f"Request failed: {redact_value(str(e))}", "Check network connectivity")

    @staticmethod
    def _map_http_error(e: httpx.HTTPStatusError) -> ZendeskError:
        """Map httpx HTTP errors to ZendeskError with appropriate messages."""
        status = e.response.status_code
        if status == 401:
            return ZendeskError(401, "Authentication failed", "Check your API token")
        elif status == 403:
            return ZendeskError(403, "Access denied", "Token lacks required permissions")
        elif status == 404:
            return ZendeskError(404, "Resource not found", "Check ticket ID or query")
        else:
            return ZendeskError(status, redact_value(str(e)), "")


# Module-level singleton client instance, shared across all tool functions.
# Must be opened via lifespan before use.
client = ZendeskClient()
