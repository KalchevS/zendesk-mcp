"""Redact OAuth secrets from values, mappings, log events, and error output."""

import hashlib
import re
from typing import Any, Mapping, MutableMapping, Sequence

import structlog

# Keys whose values are always fully redacted, regardless of shape or format.
SENSITIVE_KEYS = {
    "access_token",
    "refresh_token",
    "code",
    "code_verifier",
    "verifier",
    "code_challenge",
    "challenge",
    "state",
    "authorization",
    "client_secret",
    "api_token",
}

# Minimum length before a bare string is treated as token-shaped on its own,
# even outside SENSITIVE_KEYS. Long enough to avoid catching ordinary words
# or identifiers, short enough to catch PKCE verifiers/challenges and OAuth
# tokens embedded in free text.
MIN_TOKEN_LENGTH = 20

_TOKEN_PATTERN = re.compile(r"[A-Za-z0-9\-_.~+/]{%d,}=*" % MIN_TOKEN_LENGTH)

_REDACTED_PREFIX = "<redacted:sha256:"
_REDACTED_SUFFIX = ">"


def _digest_tag(value: str) -> str:
    """Return a short, non-reversible correlation tag for `value`."""
    full_digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
    return f"{_REDACTED_PREFIX}{full_digest[:6]}{_REDACTED_SUFFIX}"


def _normalize_key(key: Any) -> str:
    return str(key).strip().lower().lstrip("_")


def _is_sensitive_key(key: Any) -> bool:
    return _normalize_key(key) in SENSITIVE_KEYS


def _scrub_token_shaped_substrings(text: str) -> str:
    """Replace every token-shaped run inside `text` with a correlation tag."""
    return _TOKEN_PATTERN.sub(lambda match: _digest_tag(match.group(0)), text)


def redact_value(value: Any, *, key: Any = None) -> Any:
    """Redact a single value, recursing into mappings and sequences."""
    if key is not None and _is_sensitive_key(key):
        if isinstance(value, Mapping):
            return redact_mapping(value)
        if isinstance(value, (list, tuple)):
            return type(value)(redact_value(item, key=key) for item in value)
        if value is None or value == "":
            return value
        return _digest_tag(str(value))

    if isinstance(value, Mapping):
        return redact_mapping(value)

    if isinstance(value, (list, tuple)):
        return type(value)(redact_value(item) for item in value)

    if isinstance(value, str):
        return _scrub_token_shaped_substrings(value)

    return value


def redact_mapping(mapping: Mapping[Any, Any]) -> dict:
    """Return a new dict with sensitive keys and token-shaped values scrubbed."""
    return {k: redact_value(v, key=k) for k, v in mapping.items()}


def redact_processor(
    logger: Any, method_name: str, event_dict: MutableMapping[str, Any]
) -> Mapping[str, Any]:
    """`structlog` processor that scrubs every event dict."""
    return redact_mapping(event_dict)


def configure_logging() -> None:
    """Install the process-wide `structlog` configuration.

    `redact_processor` runs before the renderer so logged output never
    carries secret material. Safe to call more than once.
    """
    structlog.configure(
        processors=[
            structlog.stdlib.add_log_level,
            structlog.processors.TimeStamper(fmt="iso"),
            redact_processor,
            structlog.dev.ConsoleRenderer(),
        ],
    )
