"""Direct file-upload fallback: timeout and no credential leaks (finding F4)."""

from __future__ import annotations

import base64
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import requests

from src.zulipchat_mcp.core.client import UPLOAD_TIMEOUT_SECONDS, ZulipClientWrapper

EMAIL = "bot@example.invalid"
API_KEY = "test-api-key-0123456789"
AUTH = base64.b64encode(f"{EMAIL}:{API_KEY}".encode()).decode()


def _wrapper() -> SimpleNamespace:
    # A client without upload_file forces the direct requests.post fallback.
    return SimpleNamespace(
        client=SimpleNamespace(email=EMAIL, api_key=API_KEY),
        base_url="https://zulip.example.invalid",
    )


def _upload() -> dict:
    return ZulipClientWrapper.upload_file(_wrapper(), b"data", "f.txt")


def test_post_uses_timeout() -> None:
    resp = MagicMock(status_code=200)
    resp.json.return_value = {"uri": "/user_uploads/1/f.txt"}
    with patch("requests.post", return_value=resp) as post:
        out = _upload()
    assert out == {"result": "success", "uri": "/user_uploads/1/f.txt"}
    assert post.call_args.kwargs["timeout"] == UPLOAD_TIMEOUT_SECONDS == (10, 120)


def test_timeout_returns_error_result() -> None:
    with patch("requests.post", side_effect=requests.Timeout("read timed out")):
        out = _upload()
    assert out["result"] == "error"
    assert "did not respond in time" in out["msg"]
    assert API_KEY not in out["msg"] and AUTH not in out["msg"]


def test_error_body_has_credentials_redacted() -> None:
    resp = MagicMock(status_code=502)
    resp.text = f"proxy echo: Authorization: Basic {AUTH} key={API_KEY}"
    with patch("requests.post", return_value=resp):
        out = _upload()
    assert out["result"] == "error"
    assert out["msg"].startswith("Upload failed: proxy echo")
    assert API_KEY not in out["msg"]
    assert AUTH not in out["msg"]
    assert out["msg"].count("[REDACTED]") == 2


def test_plain_error_body_unchanged() -> None:
    resp = MagicMock(status_code=400)
    resp.text = '{"result":"error","msg":"File too large"}'
    with patch("requests.post", return_value=resp):
        out = _upload()
    assert out == {
        "result": "error",
        "msg": 'Upload failed: {"result":"error","msg":"File too large"}',
    }
