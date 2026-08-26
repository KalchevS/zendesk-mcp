"""In-memory OAuth PKCE authorization transaction store.

Only a SHA-256 digest of the state is retained. The literal state is
returned once for the authorization URL and is never stored.
"""

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Callable

from oauth_pkce import derive_challenge, digest_state, generate_state, generate_verifier

TRANSACTION_LIFETIME = timedelta(minutes=10)


def utcnow() -> datetime:
    """Current timezone-aware UTC time."""
    return datetime.now(timezone.utc)


class TransactionStatus(str, Enum):
    """Lifecycle status of a stored transaction."""

    PENDING = "pending"
    CONSUMED = "consumed"
    EXPIRED = "expired"
    REJECTED = "rejected"


class LookupOutcome(str, Enum):
    """Classification of a `TransactionStore.resolve` call."""

    ACTIVE = "active"
    MISSING = "missing"
    EMPTY = "empty"
    MISMATCHED = "mismatched"
    EXPIRED = "expired"
    REJECTED = "rejected"
    CONSUMED = "consumed"


@dataclass
class AuthorizationTransaction:
    """A single-use, short-lived authorization transaction.

    `verifier` is scrubbed to `None` once the transaction reaches a
    terminal state.
    """

    state_digest: str
    verifier: str | None
    scope: str
    redirect_uri: str
    created_at: datetime
    status: TransactionStatus

    def is_active(self, now: datetime) -> bool:
        """Whether this transaction is still pending and within its lifetime."""
        return (
            self.status is TransactionStatus.PENDING
            and now < self.created_at + TRANSACTION_LIFETIME
        )


class TransactionAlreadyResolved(Exception):
    """Raised when a transaction is no longer pending at consume/reject time."""


@dataclass(frozen=True)
class TransactionLookup:
    """Result of `TransactionStore.resolve`."""

    outcome: LookupOutcome
    transaction: AuthorizationTransaction | None = None


class TransactionStore:
    """In-memory store of authorization transactions keyed by state digest."""

    def __init__(self, clock: Callable[[], datetime] = utcnow) -> None:
        self._clock = clock
        self._transactions: dict[str, AuthorizationTransaction] = {}
        # Guards consume so two concurrent callers can't both succeed.
        self._consume_lock = asyncio.Lock()

    def create(
        self, *, scope: str, redirect_uri: str
    ) -> tuple[AuthorizationTransaction, str, str]:
        """Create a new transaction and return `(transaction, state, challenge)`."""
        literal_verifier = generate_verifier()
        literal_state = generate_state()
        challenge = derive_challenge(literal_verifier)

        transaction = AuthorizationTransaction(
            state_digest=digest_state(literal_state),
            verifier=literal_verifier,
            scope=scope,
            redirect_uri=redirect_uri,
            created_at=self._clock(),
            status=TransactionStatus.PENDING,
        )
        self._transactions[transaction.state_digest] = transaction

        return transaction, literal_state, challenge

    def resolve(self, state: str | None) -> TransactionLookup:
        """Classify an incoming callback `state` parameter."""
        self._sweep_expired()

        if state is None:
            return TransactionLookup(LookupOutcome.MISSING)
        if state == "":
            return TransactionLookup(LookupOutcome.EMPTY)

        candidate_digest = digest_state(state)
        transaction = self._transactions.get(candidate_digest)
        if transaction is None:
            return TransactionLookup(LookupOutcome.MISMATCHED)

        if transaction.status is TransactionStatus.PENDING:
            return TransactionLookup(LookupOutcome.ACTIVE, transaction)
        if transaction.status is TransactionStatus.EXPIRED:
            return TransactionLookup(LookupOutcome.EXPIRED, transaction)
        if transaction.status is TransactionStatus.REJECTED:
            return TransactionLookup(LookupOutcome.REJECTED, transaction)
        return TransactionLookup(LookupOutcome.CONSUMED, transaction)

    async def consume(self, tx: AuthorizationTransaction) -> str:
        """Mark `tx` consumed and return the verifier that was scrubbed."""
        async with self._consume_lock:
            if tx.status is not TransactionStatus.PENDING:
                raise TransactionAlreadyResolved(
                    f"transaction is already {tx.status.value}, cannot consume"
                )

            verifier = tx.verifier
            tx.status = TransactionStatus.CONSUMED
            tx.verifier = None

        return verifier

    def reject(self, tx: AuthorizationTransaction) -> None:
        """Mark `tx` rejected. A no-op if already rejected."""
        if tx.status is TransactionStatus.REJECTED:
            return
        if tx.status is not TransactionStatus.PENDING:
            raise TransactionAlreadyResolved(
                f"transaction is already {tx.status.value}, cannot reject"
            )

        tx.status = TransactionStatus.REJECTED
        tx.verifier = None

    def _sweep_expired(self) -> None:
        """Mark any pending transaction past its lifetime as expired."""
        now = self._clock()
        for transaction in self._transactions.values():
            if transaction.status is TransactionStatus.PENDING and not transaction.is_active(now):
                transaction.status = TransactionStatus.EXPIRED
                transaction.verifier = None
