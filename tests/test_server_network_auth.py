"""Startup auth rules for network transports (finding F2).

A network server (http/sse) on a non-loopback host must not start without an
auth provider, unless the explicit escape flag is set. Hosted mode with a vault
must never start without an auth provider.
"""

import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.zulipchat_mcp import server

_ENV = (
    "ZULIPCHAT_ALLOW_UNAUTHENTICATED",
    "ZULIPCHAT_TRANSPORT",
    "ZULIPCHAT_HOST",
    "ZULIPCHAT_HOSTED",
    "ZULIPCHAT_AUTH_MODE",
    "ZULIPCHAT_EXTENDED_TOOLS",
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in _ENV:
        monkeypatch.delenv(name, raising=False)


def _run_main(argv, *, auth_provider=None, vault_enabled=False):
    """Run server.main() with heavy parts mocked. Returns (mcp, logger)."""
    cfg = MagicMock()
    cfg.validate_config.return_value = True
    cfg.validate_hosted_config.return_value = True
    cfg.config.port = 3000
    logger = MagicMock()
    mcp = MagicMock()
    mcp.list_tools = AsyncMock(return_value=[])

    with (
        patch("src.zulipchat_mcp.server.setup_structured_logging"),
        patch("src.zulipchat_mcp.server.get_logger", return_value=logger),
        patch("src.zulipchat_mcp.server.init_config_manager", return_value=cfg),
        patch("src.zulipchat_mcp.server.init_database"),
        patch("src.zulipchat_mcp.server.FastMCP", return_value=mcp),
        patch("src.zulipchat_mcp.server.register_core_tools"),
        patch("src.zulipchat_mcp.server.set_hosted_mode"),
        patch(
            "src.zulipchat_mcp.server.build_auth_provider",
            return_value=auth_provider,
        ),
        patch.object(server.hosted_config, "vault_enabled", return_value=vault_enabled),
        patch.object(
            server.hosted_config, "identity_allowlist_configured", return_value=True
        ),
        patch.object(sys, "argv", ["zulipchat-mcp", *argv]),
    ):
        server.main()
    return mcp, logger


def _logged(mock_method) -> str:
    return " ".join(str(c.args[0]) for c in mock_method.call_args_list if c.args)


@pytest.mark.parametrize("transport", ["http", "sse", "streamable-http"])
def test_network_without_auth_refuses_to_start(transport) -> None:
    mcp, logger = _run_main(["--transport", transport, "--host", "0.0.0.0"])
    mcp.run.assert_not_called()
    assert "Refusing to start" in _logged(logger.error)


def test_host_from_env_is_checked(monkeypatch) -> None:
    monkeypatch.setenv("ZULIPCHAT_HOST", "0.0.0.0")
    mcp, logger = _run_main(["--transport", "http"])
    mcp.run.assert_not_called()
    assert "Refusing to start" in _logged(logger.error)


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1"])
def test_loopback_without_auth_starts(host) -> None:
    mcp, _ = _run_main(["--transport", "http", "--host", host])
    mcp.run.assert_called_once()
    assert mcp.run.call_args.kwargs["host"] == host


def test_default_host_is_loopback_and_starts() -> None:
    mcp, _ = _run_main(["--transport", "http"])
    mcp.run.assert_called_once()
    assert mcp.run.call_args.kwargs["host"] == "127.0.0.1"


def test_network_with_auth_starts(monkeypatch) -> None:
    monkeypatch.setenv("ZULIPCHAT_AUTH_MODE", "jwt")
    mcp, logger = _run_main(
        ["--transport", "http", "--host", "0.0.0.0"], auth_provider=MagicMock()
    )
    mcp.run.assert_called_once()
    assert "Refusing to start" not in _logged(logger.error)


def test_escape_flag_starts_with_warning() -> None:
    mcp, logger = _run_main(
        [
            "--transport",
            "http",
            "--host",
            "0.0.0.0",
            "--allow-unauthenticated-network",
        ]
    )
    mcp.run.assert_called_once()
    assert "WITHOUT AUTHENTICATION" in _logged(logger.warning)


def test_escape_env_starts_with_warning(monkeypatch) -> None:
    monkeypatch.setenv("ZULIPCHAT_ALLOW_UNAUTHENTICATED", "true")
    mcp, logger = _run_main(["--transport", "http", "--host", "0.0.0.0"])
    mcp.run.assert_called_once()
    assert "WITHOUT AUTHENTICATION" in _logged(logger.warning)


def test_stdio_without_auth_starts() -> None:
    mcp, _ = _run_main([])
    mcp.run.assert_called_once_with()


@pytest.mark.parametrize(
    "argv",
    [
        ["--hosted", "--transport", "http", "--host", "127.0.0.1"],
        # The escape flag does not cover hosted mode with a vault.
        [
            "--hosted",
            "--transport",
            "http",
            "--host",
            "0.0.0.0",
            "--allow-unauthenticated-network",
        ],
    ],
)
def test_hosted_vault_without_auth_refuses_to_start(argv) -> None:
    mcp, logger = _run_main(argv, vault_enabled=True)
    mcp.run.assert_not_called()
    assert "hosted mode needs an auth provider" in _logged(logger.error)


def test_hosted_vault_with_auth_starts(monkeypatch) -> None:
    monkeypatch.setenv("ZULIPCHAT_AUTH_MODE", "jwt")
    store = MagicMock()
    store.selfcheck = AsyncMock(return_value=True)
    store.aclose = AsyncMock()
    with (
        patch("src.zulipchat_mcp.core.secret_store.SecretStore", return_value=store),
        patch("src.zulipchat_mcp.core.enrollment_routes.register_enrollment_routes"),
    ):
        mcp, logger = _run_main(
            ["--hosted", "--transport", "http", "--host", "0.0.0.0"],
            auth_provider=MagicMock(),
            vault_enabled=True,
        )
    mcp.run.assert_called_once()
    assert "Refusing to start" not in _logged(logger.error)


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("127.0.0.1", True),
        ("127.1.2.3", True),
        ("localhost", True),
        ("LOCALHOST", True),
        ("::1", True),
        ("[::1]", True),
        ("0.0.0.0", False),
        ("::", False),
        ("192.168.1.10", False),
        ("example.invalid", False),
        ("", False),
    ],
)
def test_is_loopback_host(host, expected) -> None:
    assert server._is_loopback_host(host) is expected
