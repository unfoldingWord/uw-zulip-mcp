"""Resolve per-request Zulip credentials from the OAuth identity.

This replaces the old ``X-Zulip-*`` header source. In OAuth2-only hosted mode
the client presents only its OAuth token; the server derives the user's email
from the validated OAuth claims, then looks up that user's Zulip API key from
the in-memory cache (fast path) or the vault (first contact). If no key is
stored yet, ``EnrollmentRequired`` is raised so the caller can hand back an
enrollment link.
"""

from __future__ import annotations

from typing import Any

from ..utils.env import env_bool
from ..utils.logging import get_logger
from . import hosted_config, hosted_runtime
from .request_credentials import RequestCredentials
from .secret_store import SecretStoreError

logger = get_logger(__name__)


class EnrollmentRequired(Exception):
    """Raised when an authenticated user has no stored Zulip API key yet."""

    def __init__(self, email: str) -> None:
        super().__init__(f"No Zulip API key on file for {email}")
        self.email = email


class IdentityNotAllowed(Exception):
    """Raised when an authenticated identity is not on the server allowlist."""

    def __init__(self, email: str) -> None:
        super().__init__(f"Identity not allowed to use this server: {email}")
        self.email = email


class CredentialResolutionUnavailable(Exception):
    """Raised when the vault cannot be reached to resolve a key."""


def _email_is_verified(claims: dict[str, Any]) -> bool:
    """Check the ``email_verified`` claim before trusting ``email``.

    True only for bool ``True`` or the string ``"true"`` (any case; Google's
    tokeninfo sends a string). A missing (or null) claim is rejected unless
    ZULIPCHAT_AUTH_TRUST_UNVERIFIED_EMAIL=true, for identity providers that
    never send it.
    """
    verified = claims.get("email_verified")
    if verified is None:
        if env_bool("ZULIPCHAT_AUTH_TRUST_UNVERIFIED_EMAIL"):
            return True
        logger.warning(
            "OAuth token has no 'email_verified' claim; rejecting the identity. "
            "If your identity provider never sends this claim and only issues "
            "verified emails, set ZULIPCHAT_AUTH_TRUST_UNVERIFIED_EMAIL=true."
        )
        return False
    if verified is True:
        return True
    if isinstance(verified, str) and verified.strip().lower() == "true":
        return True
    logger.warning(
        "OAuth token email is not verified (email_verified=%r); rejecting the "
        "identity.",
        verified,
    )
    return False


def oauth_email() -> str | None:
    """Verified email claim from the validated OAuth access token, if present.

    Returns None when there is no token, no ``email`` claim, or the email is
    not verified (see ``_email_is_verified``).
    """
    from fastmcp.server.dependencies import get_access_token

    try:
        token = get_access_token()
    except Exception:
        return None
    if token is None:
        return None
    claims = token.claims or {}
    email = claims.get("email")
    if not email:
        logger.warning(
            "OAuth token has no 'email' claim (claims present: %s). Request the "
            "email scope (e.g. ZULIPCHAT_AUTH_SCOPES='openid email profile' for "
            "google/oidc) or ensure your IdP puts email in the token.",
            sorted(claims.keys()),
        )
        return None
    if not _email_is_verified(claims):
        return None
    return str(email).strip().lower()


async def resolve_request_credentials() -> RequestCredentials | None:
    """Resolve the current request's Zulip credentials from OAuth + vault.

    Returns None when there is no authenticated OAuth identity (e.g. stdio or
    an unauthenticated request). Raises IdentityNotAllowed when the identity is
    not on the server allowlist, EnrollmentRequired when the user is
    authenticated and allowed but has no stored key, and
    CredentialResolutionUnavailable when the vault is unreachable.
    """
    email = oauth_email()
    if not email:
        return None

    # Gate on the identity allowlist before any vault work, so a non-allowed
    # identity cannot drive vault reads or enrollment-link minting.
    if not hosted_config.is_identity_allowed(email):
        raise IdentityNotAllowed(email)

    cache = hosted_runtime.get_key_cache()
    cached = cache.get(email)
    if cached is not None:
        return RequestCredentials(email=email, api_key=cached)

    store = hosted_runtime.get_secret_store()
    try:
        api_key = await store.get_api_key(email)
    except SecretStoreError as e:
        logger.error("Vault lookup failed for %s: %s", email, e)
        raise CredentialResolutionUnavailable(str(e)) from e

    if api_key is None:
        raise EnrollmentRequired(email)

    cache.set(email, api_key)
    return RequestCredentials(email=email, api_key=api_key)
