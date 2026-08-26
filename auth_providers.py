"""Authentication providers for API-token and OAuth-PKCE deployments."""

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol

import httpx
import structlog

from config import AuthMode, Settings
from oauth_credentials import (
    CredentialStore,
    CredentialStoreUnavailable,
    CredentialStoreWriteFailed,
    OAuthTokenSet,
)
from oauth_flow import PublicClientConfig, TokenExchangeFailed, refresh_tokens
from redaction import redact_value

logger = structlog.get_logger()


class AuthProvider(Protocol):
    """Per-request authentication strategy shared by both auth modes."""

    mode: AuthMode

    async def prepare(self) -> None:
        """Load any credentials needed before serving requests."""
        ...

    async def headers(self, *, force_refresh: bool = False) -> dict[str, str]:
        """Return the headers this mode contributes to a request.

        `force_refresh` asks for a genuinely new credential, used after a
        401 response even if the current one still looks valid.
        """
        ...

    def httpx_auth(self) -> httpx.Auth | tuple | None:
        """Return the client-level basic-auth value, or `None`."""
        ...

    async def close(self) -> None:
        """Release any resources this provider holds open."""
        ...


class ApiTokenAuthProvider:
    """API-token authentication via HTTP Basic Auth."""

    def __init__(self, settings: Settings) -> None:
        self.mode = AuthMode.API_TOKEN
        self._email = settings.zd_email
        self._api_token = settings.zd_api_token

    async def prepare(self) -> None:
        """No credentials to load; email/token come from settings."""

    async def headers(self, *, force_refresh: bool = False) -> dict[str, str]:
        """No bearer header in this mode."""
        return {}

    def httpx_auth(self) -> tuple[str, str]:
        """Basic-auth credentials: `{email}/token` and the API token."""
        return (f"{self._email}/token", self._api_token)

    async def close(self) -> None:
        pass


class ReauthorizationRequired(Exception):
    """The stored OAuth token is expired and could not be refreshed."""


class OAuthPkceAuthProvider:
    """OAuth-PKCE authentication with bearer tokens refreshed on demand."""

    def __init__(self, settings: Settings) -> None:
        self.mode = AuthMode.OAUTH_PKCE
        self._cfg = PublicClientConfig(
            client_id=settings.zd_oauth_client_id,
            redirect_uri=settings.zd_oauth_redirect_uri,
            scope=settings.zd_oauth_scope,
            subdomain=settings.zd_subdomain,
        )
        self._store = CredentialStore(Path(settings.zd_oauth_token_store).expanduser())
        self._token_set: OAuthTokenSet | None = None
        # Serializes refresh so concurrent requests trigger at most one
        # token-endpoint call.
        self._refresh_lock = asyncio.Lock()
        self._http = httpx.AsyncClient(timeout=15.0)

    async def prepare(self) -> None:
        """Load the stored token set. Propagates read failures."""
        self._token_set = self._store.load()

    def httpx_auth(self) -> None:
        """No basic-auth credentials in this mode."""
        return None

    async def headers(self, *, force_refresh: bool = False) -> dict[str, str]:
        """Return a Bearer header, refreshing the token first if needed.

        A fresh token is returned immediately. An expired token triggers
        a single refresh shared by any concurrent callers; a caller may
        also force a refresh (e.g. after a 401) even if the token still
        looks fresh by the clock. Raises `ReauthorizationRequired` when no
        token is loaded, no refresh token is available, or the refresh
        itself fails; the stored credentials are left untouched in that
        case.
        """
        if self._token_set is None:
            raise ReauthorizationRequired(
                "no OAuth token set is loaded; call prepare() before headers()"
            )

        if not force_refresh:
            now = datetime.now(timezone.utc)
            if self._token_set.is_fresh(now):
                return {"Authorization": f"Bearer {self._token_set.access_token}"}

        stale_access_token = self._token_set.access_token

        async with self._refresh_lock:
            if self._token_set.access_token != stale_access_token:
                # Another caller already refreshed while we waited.
                return {"Authorization": f"Bearer {self._token_set.access_token}"}

            if not force_refresh:
                now = datetime.now(timezone.utc)
                if self._token_set.is_fresh(now):
                    return {"Authorization": f"Bearer {self._token_set.access_token}"}

            if not self._token_set.refresh_token:
                raise ReauthorizationRequired(
                    "stored OAuth token set is expired and has no refresh token"
                )

            try:
                refreshed = await refresh_tokens(
                    self._http,
                    self._cfg,
                    refresh_token=self._token_set.refresh_token,
                    previous=self._token_set,
                )
            except TokenExchangeFailed as exc:
                raise ReauthorizationRequired(
                    f"OAuth token refresh failed: {redact_value(str(exc))}"
                ) from exc

            try:
                self._store.save(refreshed)
            except CredentialStoreWriteFailed as exc:
                # The new token is still used in memory even if it could
                # not be persisted.
                logger.warning(
                    "oauth_refresh_store_write_failed",
                    error=redact_value(str(exc)),
                )

            self._token_set = refreshed
            return {"Authorization": f"Bearer {self._token_set.access_token}"}

    async def close(self) -> None:
        """Close the internal HTTP client used for refresh requests."""
        await self._http.aclose()


def build_auth_provider(settings: Settings) -> AuthProvider:
    """Construct the `AuthProvider` matching the resolved auth mode.

    Propagates `AuthModeConflict` / `AuthNotConfigured` from
    `settings.resolve_auth_mode()` uncaught, so no provider is built
    until exactly one mode is configured.
    """
    mode = settings.resolve_auth_mode()
    if mode is AuthMode.API_TOKEN:
        return ApiTokenAuthProvider(settings)
    return OAuthPkceAuthProvider(settings)
