"""OAuth authorization requests, callback validation, and token exchanges."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Literal, Mapping
from urllib.parse import parse_qs, urlencode

import httpx
import structlog

from oauth_credentials import OAuthTokenSet
from oauth_transactions import AuthorizationTransaction, LookupOutcome, TransactionStore
from redaction import redact_value

logger = structlog.get_logger()

AUTHORIZE_PATH = "/oauth/authorizations/new"
TOKEN_PATH = "/oauth/tokens"

# Checked in this fixed order so error messages are deterministic.
_REQUIRED_FIELDS = ("client_id", "redirect_uri", "scope")


@dataclass(frozen=True)
class PublicClientConfig:
    """Public OAuth client settings used to build an authorization request."""

    client_id: str
    redirect_uri: str  # used byte-for-byte, never normalized
    scope: str
    subdomain: str


@dataclass(frozen=True)
class ConfigProblem:
    """A single empty required configuration value."""

    field: str
    condition: str


class OAuthConfigurationError(Exception):
    """Raised when one or more required OAuth config values are empty."""

    def __init__(self, problems: list[ConfigProblem]) -> None:
        self.problems = problems
        summary = ", ".join(f"{p.field} ({p.condition})" for p in problems)
        super().__init__(f"invalid OAuth configuration: {summary}")


@dataclass(frozen=True)
class AuthorizationRequest:
    """A fully-built OAuth authorization request."""

    url: str
    params: dict[str, str]


def validate_oauth_config(cfg: PublicClientConfig) -> list[ConfigProblem]:
    """Return one `ConfigProblem` per empty required value in `cfg`."""
    problems: list[ConfigProblem] = []
    for field in _REQUIRED_FIELDS:
        if getattr(cfg, field) == "":
            problems.append(ConfigProblem(field=field, condition="empty"))
    return problems


def build_authorization_request(
    cfg: PublicClientConfig, *, state: str, challenge: str
) -> AuthorizationRequest:
    """Build the authorization-endpoint request for `cfg`.

    Raises `OAuthConfigurationError` and builds nothing if `cfg` is
    incomplete.
    """
    problems = validate_oauth_config(cfg)
    if problems:
        raise OAuthConfigurationError(problems)

    params = {
        "response_type": "code",
        "client_id": cfg.client_id,
        "redirect_uri": cfg.redirect_uri,
        "scope": cfg.scope,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }

    url = f"https://{cfg.subdomain}.zendesk.com{AUTHORIZE_PATH}?{urlencode(params)}"

    return AuthorizationRequest(url=url, params=params)


@dataclass(frozen=True)
class CallbackDecision:
    """The classification of one authorization callback.

    `outcome` is one of:
      - `"accepted"`: a valid code and matching active state. `code` and
        `verifier` are set; the matched transaction is already consumed.
      - `"invalid_callback"`: the state or code was missing, empty,
        duplicated, or otherwise invalid. `problem` names the condition.
        The matched transaction (if any) is left unchanged.
      - `"authorization_error"`: an `error` parameter was present for a
        matching active state. `error_code` is set; the matched
        transaction is already rejected.
    """

    outcome: Literal["accepted", "invalid_callback", "authorization_error"]
    transaction: AuthorizationTransaction | None
    code: str | None
    verifier: str | None
    error_code: str | None
    error_description: str | None
    problem: str | None


class InvalidAuthorizationCallback(Exception):
    """Carries the reason a callback was classified as invalid."""

    def __init__(self, problem: str) -> None:
        self.problem = problem
        super().__init__(f"invalid authorization callback: {problem}")


class AuthorizationDenied(Exception):
    """Carries the OAuth error code/description from a denied callback."""

    def __init__(self, error_code: str, error_description: str | None) -> None:
        self.error_code = error_code
        self.error_description = error_description
        message = f"authorization denied: {error_code}"
        if error_description:
            message += f" ({error_description})"
        super().__init__(message)


_STATE_PROBLEMS: dict[LookupOutcome, str] = {
    LookupOutcome.MISSING: "state_missing",
    LookupOutcome.EMPTY: "state_empty",
    LookupOutcome.MISMATCHED: "state_mismatched",
    LookupOutcome.EXPIRED: "state_expired",
    LookupOutcome.REJECTED: "state_rejected",
    LookupOutcome.CONSUMED: "state_consumed",
}


def _invalid(problem: str, transaction: AuthorizationTransaction | None = None) -> CallbackDecision:
    return CallbackDecision(
        outcome="invalid_callback",
        transaction=transaction,
        code=None,
        verifier=None,
        error_code=None,
        error_description=None,
        problem=problem,
    )


async def validate_callback(raw_query: str, store: TransactionStore) -> CallbackDecision:
    """Classify a raw authorization-callback query string.

    Async because accepting a callback consumes the matching transaction,
    which is itself a coroutine.
    """
    parsed = parse_qs(raw_query, keep_blank_values=True)

    state_values = parsed.get("state", [])

    if len(state_values) > 1:
        return _invalid("state_duplicated")
    if len(state_values) == 0:
        return _invalid("state_missing")

    lookup = store.resolve(state_values[0])

    if lookup.outcome is not LookupOutcome.ACTIVE:
        return _invalid(_STATE_PROBLEMS[lookup.outcome], lookup.transaction)

    transaction = lookup.transaction

    error_values = parsed.get("error", [])
    if len(error_values) >= 1:
        error_description_values = parsed.get("error_description", [])
        error_description = error_description_values[0] if error_description_values else None
        store.reject(transaction)
        return CallbackDecision(
            outcome="authorization_error",
            transaction=transaction,
            code=None,
            verifier=None,
            error_code=error_values[0],
            error_description=error_description,
            problem=None,
        )

    code_values = parsed.get("code", [])

    if len(code_values) == 0:
        return _invalid("code_missing", transaction)
    if len(code_values) > 1:
        return _invalid("code_duplicated", transaction)
    if code_values[0] == "":
        return _invalid("code_empty", transaction)

    verifier = await store.consume(transaction)
    return CallbackDecision(
        outcome="accepted",
        transaction=transaction,
        code=code_values[0],
        verifier=verifier,
        error_code=None,
        error_description=None,
        problem=None,
    )


class TokenResponseIncomplete(Exception):
    """A token-endpoint response did not yield a usable token set."""


class TokenExchangeFailed(Exception):
    """A token-endpoint exchange or refresh failed."""


def parse_token_response(
    payload: Mapping[str, Any],
    *,
    now: datetime,
    previous: OAuthTokenSet | None = None,
) -> OAuthTokenSet:
    """Build an `OAuthTokenSet` from a decoded token-endpoint response body.

    Raises `TokenResponseIncomplete` when `payload` carries an `error`
    key, an absent/empty `access_token`, or a missing/invalid
    `expires_in`. `refresh_token` and `granted_scope` fall back to
    `previous`'s values when omitted from the response.
    """
    if not isinstance(payload, Mapping) or "error" in payload:
        raise TokenResponseIncomplete(
            f"token endpoint returned an error response: {redact_value(dict(payload)) if isinstance(payload, Mapping) else redact_value(payload)}"
        )

    access_token = payload.get("access_token")
    if not isinstance(access_token, str) or access_token == "":
        raise TokenResponseIncomplete(
            "token response is missing a non-empty access_token"
        )

    expires_in = payload.get("expires_in")
    if isinstance(expires_in, bool) or not isinstance(expires_in, (int, float)) or expires_in < 0:
        raise TokenResponseIncomplete(
            "token response is missing valid expiry information (expires_in)"
        )

    expires_at = now + timedelta(seconds=expires_in)

    refresh_token = payload.get("refresh_token")
    if not refresh_token:
        refresh_token = previous.refresh_token if previous else None

    granted_scope = payload.get("scope") or (previous.granted_scope if previous else "")

    return OAuthTokenSet(
        access_token=access_token,
        refresh_token=refresh_token,
        expires_at=expires_at,
        granted_scope=granted_scope,
        obtained_at=now,
    )


async def exchange_code(
    http: httpx.AsyncClient,
    cfg: PublicClientConfig,
    *,
    code: str,
    verifier: str,
    now: datetime | None = None,
) -> OAuthTokenSet:
    """Exchange an authorization code for a token set.

    Not retried: an authorization code is single-use, so retrying a
    failed exchange cannot succeed.
    """
    body = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": cfg.redirect_uri,
        "client_id": cfg.client_id,
        "code_verifier": verifier,
    }

    effective_now = now if now is not None else datetime.now(timezone.utc)

    try:
        response = await http.post(
            f"https://{cfg.subdomain}.zendesk.com{TOKEN_PATH}",
            json=body,
            headers={"Content-Type": "application/json"},
        )
        response.raise_for_status()
        payload = response.json()
        return parse_token_response(payload, now=effective_now, previous=None)
    except Exception as exc:
        logger.warning("oauth_token_exchange_failed", error=redact_value(str(exc)))
        raise TokenExchangeFailed(
            f"authorization code exchange failed: {redact_value(str(exc))}"
        ) from exc


async def refresh_tokens(
    http: httpx.AsyncClient,
    cfg: PublicClientConfig,
    *,
    refresh_token: str,
    previous: OAuthTokenSet | None = None,
    now: datetime | None = None,
) -> OAuthTokenSet:
    """Refresh an expired token set using `refresh_token`."""
    body = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": cfg.client_id,
    }

    effective_now = now if now is not None else datetime.now(timezone.utc)

    try:
        response = await http.post(
            f"https://{cfg.subdomain}.zendesk.com{TOKEN_PATH}",
            json=body,
            headers={"Content-Type": "application/json"},
        )
        response.raise_for_status()
        payload = response.json()
        return parse_token_response(payload, now=effective_now, previous=previous)
    except Exception as exc:
        logger.warning("oauth_token_refresh_failed", error=redact_value(str(exc)))
        raise TokenExchangeFailed(
            f"token refresh failed: {redact_value(str(exc))}"
        ) from exc
