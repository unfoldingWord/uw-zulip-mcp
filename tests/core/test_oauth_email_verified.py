"""oauth_email() must only trust verified emails (finding F3)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from zulipchat_mcp.core import credential_resolver

FLAG = "ZULIPCHAT_AUTH_TRUST_UNVERIFIED_EMAIL"
_MISSING = object()


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv(FLAG, raising=False)


def _with_claims(monkeypatch, claims: dict[str, Any] | None) -> None:
    token = None if claims is None else SimpleNamespace(claims=claims)
    monkeypatch.setattr("fastmcp.server.dependencies.get_access_token", lambda: token)


def _claims(verified: Any) -> dict[str, Any]:
    claims: dict[str, Any] = {"email": " User@Example.ORG "}
    if verified is not _MISSING:
        claims["email_verified"] = verified
    return claims


@pytest.mark.parametrize("verified", [True, "true", "TRUE", " true "])
def test_verified_email_accepted(monkeypatch, verified) -> None:
    _with_claims(monkeypatch, _claims(verified))
    assert credential_resolver.oauth_email() == "user@example.org"


@pytest.mark.parametrize("verified", [False, "false", "False", "", "yes", 1, 0])
def test_unverified_email_rejected(monkeypatch, verified) -> None:
    _with_claims(monkeypatch, _claims(verified))
    assert credential_resolver.oauth_email() is None


@pytest.mark.parametrize("verified", [False, "false"])
def test_flag_does_not_override_explicit_false(monkeypatch, verified) -> None:
    monkeypatch.setenv(FLAG, "true")
    _with_claims(monkeypatch, _claims(verified))
    assert credential_resolver.oauth_email() is None


@pytest.mark.parametrize("verified", [_MISSING, None])
def test_missing_claim_rejected_by_default(monkeypatch, verified) -> None:
    _with_claims(monkeypatch, _claims(verified))
    assert credential_resolver.oauth_email() is None


@pytest.mark.parametrize("verified", [_MISSING, None])
def test_missing_claim_accepted_with_flag(monkeypatch, verified) -> None:
    monkeypatch.setenv(FLAG, "true")
    _with_claims(monkeypatch, _claims(verified))
    assert credential_resolver.oauth_email() == "user@example.org"


def test_missing_claim_flag_false_still_rejects(monkeypatch) -> None:
    monkeypatch.setenv(FLAG, "false")
    _with_claims(monkeypatch, _claims(_MISSING))
    assert credential_resolver.oauth_email() is None


def test_no_email_still_none(monkeypatch) -> None:
    _with_claims(monkeypatch, {"email_verified": True})
    assert credential_resolver.oauth_email() is None


def test_no_token_still_none(monkeypatch) -> None:
    _with_claims(monkeypatch, None)
    assert credential_resolver.oauth_email() is None
