"""OAuth token record and JSON credential store.

`CredentialStore` reads and writes a versioned record with atomic
replacement and owner-only permissions where the platform supports them.

Document format (version 1):

    {
      "version": 1,
      "access_token": "...",
      "refresh_token": "...",       # may be null
      "expires_at": "2025-01-01T12:00:00+00:00",
      "granted_scope": "read write",
      "obtained_at": "2025-01-01T11:00:00+00:00"
    }
"""

import json
import os
import secrets
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

import structlog

logger = structlog.get_logger()

SCHEMA_VERSION = 1

_REQUIRED_STRING_FIELDS = ("access_token", "granted_scope")
_REQUIRED_DATETIME_FIELDS = ("expires_at", "obtained_at")


class CredentialStoreUnavailable(Exception):
    """A complete token record could not be read from the store."""


class CredentialStoreWriteFailed(Exception):
    """A token record could not be written to the store."""


@dataclass(frozen=True)
class OAuthTokenSet:
    """A complete OAuth token set."""

    access_token: str
    refresh_token: str | None
    expires_at: datetime
    granted_scope: str
    obtained_at: datetime

    def is_fresh(self, now: datetime) -> bool:
        """Whether this token set is still usable at `now`."""
        return self.expires_at > now


def to_json_dict(token_set: OAuthTokenSet) -> dict[str, Any]:
    """Serialize `token_set` into the versioned document."""
    return {
        "version": SCHEMA_VERSION,
        "access_token": token_set.access_token,
        "refresh_token": token_set.refresh_token,
        "expires_at": token_set.expires_at.isoformat(),
        "granted_scope": token_set.granted_scope,
        "obtained_at": token_set.obtained_at.isoformat(),
    }


def from_json_dict(data: Mapping[str, Any]) -> OAuthTokenSet:
    """Deserialize a document into an `OAuthTokenSet`."""
    if not isinstance(data, Mapping):
        raise CredentialStoreUnavailable("credential store document is not an object")

    version = data.get("version")
    if version != SCHEMA_VERSION:
        raise CredentialStoreUnavailable(
            f"unrecognized credential store document version: {version!r}"
        )

    for field in _REQUIRED_STRING_FIELDS:
        value = data.get(field)
        if not isinstance(value, str) or value == "":
            raise CredentialStoreUnavailable(
                f"credential store document missing required field: {field}"
            )

    for field in _REQUIRED_DATETIME_FIELDS:
        value = data.get(field)
        if not isinstance(value, str) or value == "":
            raise CredentialStoreUnavailable(
                f"credential store document missing required field: {field}"
            )

    refresh_token = data.get("refresh_token")
    if refresh_token is not None and not isinstance(refresh_token, str):
        raise CredentialStoreUnavailable(
            "credential store document has an invalid refresh_token"
        )
    if refresh_token == "":
        refresh_token = None

    try:
        expires_at = _parse_datetime(data["expires_at"])
        obtained_at = _parse_datetime(data["obtained_at"])
    except ValueError as exc:
        raise CredentialStoreUnavailable(
            f"credential store document has an unparsable timestamp: {exc}"
        ) from exc

    return OAuthTokenSet(
        access_token=data["access_token"],
        refresh_token=refresh_token,
        expires_at=expires_at,
        granted_scope=data["granted_scope"],
        obtained_at=obtained_at,
    )


def _parse_datetime(value: str) -> datetime:
    """Parse a timezone-aware ISO-8601 timestamp, normalized to UTC."""
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError(f"timestamp is not timezone-aware: {value!r}")
    return parsed.astimezone(timezone.utc)


def serialize(token_set: OAuthTokenSet) -> str:
    """Serialize `token_set` to a JSON string."""
    return json.dumps(to_json_dict(token_set))


def deserialize(text: str) -> OAuthTokenSet:
    """Parse a JSON document string into an `OAuthTokenSet`."""
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, TypeError, ValueError) as exc:
        raise CredentialStoreUnavailable(
            f"credential store document is not valid JSON: {exc}"
        ) from exc
    return from_json_dict(data)


class CredentialStore:
    """Atomic, owner-only-permission read/write of a token record."""

    def __init__(self, path: Path) -> None:
        self._path = path

    def load(self) -> OAuthTokenSet:
        """Read and parse the stored token set."""
        if not self._path.exists():
            raise CredentialStoreUnavailable(
                f"credential store file does not exist: {self._path}"
            )

        try:
            text = self._path.read_text(encoding="utf-8")
        except OSError as exc:
            raise CredentialStoreUnavailable(
                f"credential store file could not be read: {exc}"
            ) from exc

        return deserialize(text)

    def save(self, token_set: OAuthTokenSet) -> None:
        """Atomically write `token_set` as the store's sole record.

        Writes a temp file, fsyncs it, and renames it onto `path`. A
        failure before the rename leaves `path` untouched.
        """
        directory = self._path.parent
        tmp_path: Path | None = None
        fd: int | None = None

        try:
            directory.mkdir(parents=True, exist_ok=True)
            os.chmod(directory, 0o700)

            suffix = secrets.token_hex(8)
            tmp_path = directory / f"{self._path.name}.tmp-{suffix}"

            fd = os.open(
                str(tmp_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600
            )
            try:
                os.write(fd, serialize(token_set).encode("utf-8"))
                os.fsync(fd)
            finally:
                os.close(fd)
                fd = None

            os.replace(str(tmp_path), str(self._path))
            tmp_path = None
        except Exception as exc:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if tmp_path is not None:
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            raise CredentialStoreWriteFailed(
                f"failed to write credential store file: {exc}"
            ) from exc

        # The file is already replaced at this point; a directory fsync
        # failure here only affects crash durability, not correctness.
        # Not supported on Windows, where opening a directory as a file
        # descriptor is disallowed.
        if os.name != "nt":
            try:
                dir_fd = os.open(str(directory), os.O_RDONLY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            except OSError as exc:
                logger.warning(
                    "credential_store_dir_fsync_failed",
                    path=str(self._path),
                    error=str(exc),
                )

    def exists(self) -> bool:
        """Whether the store file is present, without validating it."""
        return self._path.exists()
