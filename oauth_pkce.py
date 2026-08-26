"""
PKCE primitives for the Secure OAuth PKCE feature.

Provides pure functions for generating a PKCE_Verifier, deriving its
PKCE_Challenge, generating a State_Value, and safely digesting/comparing
State_Values. No function here retains any secret material; callers are
responsible for storing only the values (or digests) they need.

RFC 7636 defines the PKCE verifier as 43-128 characters drawn from the
unreserved character set, and the S256 challenge as the unpadded
Base64URL encoding of the SHA-256 digest of the verifier.
"""

import base64
import hashlib
import hmac
import secrets
import string

# RFC 7636 unreserved character set: ALPHA / DIGIT / "-" / "." / "_" / "~"
UNRESERVED = string.ascii_letters + string.digits + "-._~"

VERIFIER_LENGTH = 64          # inside the RFC 7636 43..128 range
STATE_ENTROPY_BYTES = 32      # 256 bits


def generate_verifier(length: int = VERIFIER_LENGTH) -> str:
    """
    Generate a PKCE_Verifier of the given length.

    Each character is drawn independently from the unreserved character
    set with `secrets.choice`, so the result satisfies the RFC 7636
    charset constraint by construction rather than by post-validation.
    """
    return "".join(secrets.choice(UNRESERVED) for _ in range(length))


def derive_challenge(verifier: str) -> str:
    """
    Derive the S256 PKCE_Challenge for a PKCE_Verifier.

    Returns the Base64URL encoding of the SHA-256 digest of the verifier
    with '=' padding stripped.
    """
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def generate_state() -> str:
    """
    Generate a State_Value with at least 256 bits of unpredictable entropy.

    Uses `secrets.token_urlsafe(STATE_ENTROPY_BYTES)`, which yields a
    URL-safe string encoding STATE_ENTROPY_BYTES bytes of entropy.
    """
    return secrets.token_urlsafe(STATE_ENTROPY_BYTES)


def digest_state(state: str) -> str:
    """
    Compute the hex SHA-256 digest of a State_Value.

    This digest is the only form of a State_Value that should be
    retained; the literal value must not be stored.
    """
    return hashlib.sha256(state.encode("ascii")).hexdigest()


def state_matches(candidate: str, stored_digest: str) -> bool:
    """
    Compare a candidate State_Value against a stored digest in constant time.

    Digests the candidate and compares it to `stored_digest` using
    `hmac.compare_digest` to avoid timing side channels.
    """
    return hmac.compare_digest(digest_state(candidate), stored_digest)
