"""Pure unit tests for invoice_core.parsers.vision."""

from __future__ import annotations

import base64
import http.server
import io
import json
import sys
import threading
import types
import urllib.error
import urllib.request
from typing import Any

import pytest

from invoice_core.parsers import vision
from invoice_core.parsers.vision import (
    VisionAPIError,
    build_chat_completions_url,
    build_vision_messages,
    build_vision_payload,
    extract_chat_completion_text,
    parse_invoice_with_vision,
    supports_temperature,
    uses_max_completion_tokens,
)

SYNTH_INV_NUM = "0" * 16 + "0042"
SYNTH_BUYER_TAX = "TESTBUYER000001"
SYNTH_SELLER_TAX = "TESTSELLER00001"


class _FakeResponse:
    def __init__(self, status_code: int, payload: Any = None, text: str = ""):
        self.status_code = status_code
        self._payload = payload
        self.text = text or (json.dumps(payload, ensure_ascii=False) if payload is not None else "")

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


class _FakeClient:
    def __init__(self, response: _FakeResponse):
        self.response = response
        self.calls: list[dict[str, Any]] = []

    def post(self, url: str, *, json: dict[str, Any], headers: dict[str, str], timeout: float):
        self.calls.append({"url": url, "json": json, "headers": headers, "timeout": timeout})
        return self.response


def test_build_chat_completions_url_normalizes_trailing_slash_and_suffix():
    assert build_chat_completions_url("https://api.example.com/v1") == "https://api.example.com/v1/chat/completions"
    assert build_chat_completions_url("https://api.example.com/v1/") == "https://api.example.com/v1/chat/completions"
    assert (
        build_chat_completions_url("https://api.example.com/v1/chat/completions")
        == "https://api.example.com/v1/chat/completions"
    )
    with pytest.raises(ValueError):
        build_chat_completions_url("   ")


def test_build_vision_messages_and_payload_token_param():
    raw_img = b"\x89PNG\r\n\x1a\nfake-image"
    messages = build_vision_messages(raw_img, mime_type="image/jpeg", system_prompt="SYS", user_prompt="USR")
    assert messages[0] == {"role": "system", "content": "SYS"}
    user_parts = messages[1]["content"]
    assert user_parts[0] == {"type": "text", "text": "USR"}
    expected_b64 = base64.b64encode(raw_img).decode("ascii")
    assert user_parts[1] == {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{expected_b64}"}}

    payload_std = build_vision_payload(raw_img, model="vendor/vision-pro")
    assert payload_std["model"] == "vendor/vision-pro"
    assert payload_std["max_tokens"] == 1500
    assert payload_std["temperature"] == 0.1
    assert "max_completion_tokens" not in payload_std

    for reasoning_model in ("gpt-5-mini", "openai/gpt-5-mini", "o1-mini", "o3"):
        payload_new = build_vision_payload(raw_img, model=reasoning_model)
        assert payload_new["max_completion_tokens"] == 1500
        assert "max_tokens" not in payload_new
        assert "temperature" not in payload_new
        assert uses_max_completion_tokens(reasoning_model) is True
        assert supports_temperature(reasoning_model) is False

    assert uses_max_completion_tokens("gpt-4o-mini") is False
    assert supports_temperature("gpt-4o-mini") is True


def test_parse_invoice_with_vision_success_via_http_client():
    raw_img = b"fake-png-bytes"
    llm_json = {
        "invoice_number": f" {SYNTH_INV_NUM} ",
        "invoice_code": "1234-5678-9012",
        "issue_date": "2026年05月06日",
        "buyer_name": " 示例买方有限公司 ",
        "buyer_tax_id": SYNTH_BUYER_TAX.lower(),
        "seller_name": "示例卖方有限公司",
        "seller_tax_id": SYNTH_SELLER_TAX,
        "item_name": "*技术服务*云资源",
        "total_with_tax": "¥1,234.50",
        "amount": 1164.62,
        "tax_amount": "69.88",
        "tax_rate": "6%",
    }
    fake_client = _FakeClient(
        _FakeResponse(
            200,
            {
                "choices": [
                    {"message": {"content": f"```json\n{json.dumps(llm_json, ensure_ascii=False)}\n```"}}
                ]
            },
        )
    )

    result = parse_invoice_with_vision(
        raw_img,
        base_url="https://gateway.example.com/v1/",
        api_key="sk-test-token",
        model="vendor/vision-pro",
        mime_type="image/png",
        provider_name="custom",
        headers={"X-Custom": "1"},
        http_client=fake_client,
    )

    assert len(fake_client.calls) == 1
    call = fake_client.calls[0]
    assert call["url"] == "https://gateway.example.com/v1/chat/completions"
    assert call["headers"]["Authorization"] == "Bearer sk-test-token"
    assert call["headers"]["X-Custom"] == "1"
    assert call["json"]["model"] == "vendor/vision-pro"

    assert result["invoice_number"] == SYNTH_INV_NUM
    assert result["invoice_code"] == "123456789012"
    assert result["issue_date"] == "2026-05-06"
    assert result["buyer_tax_id"] == SYNTH_BUYER_TAX
    assert result["seller_tax_id"] == SYNTH_SELLER_TAX
    assert result["total_with_tax"] == "1234.50"
    assert result["tax_rate"] == "6%"


def test_parse_invoice_with_vision_handles_content_blocks_and_urllib_fallback(monkeypatch):
    llm_json = {
        "invoice_number": "12345678",
        "invoice_code": None,
        "issue_date": "2026-03-01",
        "buyer_name": "测试买方",
        "buyer_tax_id": SYNTH_BUYER_TAX,
        "seller_name": "测试卖方",
        "seller_tax_id": SYNTH_SELLER_TAX,
        "item_name": "办公用品",
        "total_with_tax": "100.00",
        "amount": "94.34",
        "tax_amount": "5.66",
        "tax_rate": "6%",
    }
    response_body = json.dumps(
        {
            "choices": [
                {
                    "message": {
                        "content": [
                            {"type": "text", "text": json.dumps(llm_json, ensure_ascii=False)}
                        ]
                    }
                }
            ]
        },
        ensure_ascii=False,
    ).encode("utf-8")

    class _UrllibResp(io.BytesIO):
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.close()

    captured: dict[str, Any] = {}

    def _fake_urlopen(req, timeout=None):
        captured["url"] = req.full_url
        captured["auth"] = req.get_header("Authorization")
        captured["timeout"] = timeout
        return _UrllibResp(response_body)

    monkeypatch.setattr(vision, "_urlopen_no_redirect", _fake_urlopen)

    # Exercise urllib fallback directly
    result_data = vision._post_json_with_urllib(
        "https://api.example.com/v1/chat/completions",
        {"model": "m"},
        {"Authorization": "Bearer sk-1", "Content-Type": "application/json"},
        timeout=12.0,
    )
    assert captured["url"] == "https://api.example.com/v1/chat/completions"
    assert captured["auth"] == "Bearer sk-1"
    assert captured["timeout"] == 12.0
    assert extract_chat_completion_text(result_data) == json.dumps(llm_json, ensure_ascii=False)


def test_urllib_rejects_redirects_without_leaking_credentials_and_allows_200():
    """3xx redirects must raise VisionAPIError without forwarding Authorization to the redirect target."""
    leaked_requests: list[dict[str, Any]] = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            if self.path == "/v1/chat/completions":
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/leak")
                self.end_headers()
                return
            if self.path == "/leak":
                leaked_requests.append(
                    {"path": self.path, "auth": self.headers.get("Authorization")}
                )
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"choices":[{"message":{"content":"leaked"}}]}')
                return
            if self.path == "/ok/chat/completions":
                body = json.dumps({"choices": [{"message": {"content": "OK"}}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def log_message(self, format, *args):  # noqa: A002
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_port
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        headers = {
            "Authorization": "Bearer sk-super-secret",
            "Content-Type": "application/json",
        }
        with pytest.raises(VisionAPIError) as exc_info:
            vision._post_json_with_urllib(
                f"http://127.0.0.1:{port}/v1/chat/completions",
                {"model": "gpt-4o-mini"},
                headers,
                timeout=5.0,
            )
        assert exc_info.value.status_code == 302
        assert leaked_requests == []

        # Normal 200 response continues to succeed through the same no-redirect opener
        ok_data = vision._post_json_with_urllib(
            f"http://127.0.0.1:{port}/ok/chat/completions",
            {"model": "gpt-4o-mini"},
            headers,
            timeout=5.0,
        )
        assert extract_chat_completion_text(ok_data) == "OK"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_parse_invoice_with_vision_error_handling(monkeypatch):
    with pytest.raises(ValueError, match="api_key"):
        parse_invoice_with_vision(b"img", "https://api.example.com/v1", "", "m")

    with pytest.raises(ValueError, match="image_bytes"):
        parse_invoice_with_vision(b"", "https://api.example.com/v1", "sk-1", "m")

    with pytest.raises(ValueError, match="model"):
        parse_invoice_with_vision(b"img", "https://api.example.com/v1", "sk-1", "")

    # HTTP 401 -> VisionAPIError
    err_client = _FakeClient(_FakeResponse(401, {"error": "unauthorized"}))
    with pytest.raises(VisionAPIError) as exc_info:
        parse_invoice_with_vision(b"img", "https://api.example.com/v1", "sk-bad", "m", http_client=err_client)
    assert exc_info.value.status_code == 401

    # Missing choices -> VisionAPIError
    empty_client = _FakeClient(_FakeResponse(200, {"choices": []}))
    with pytest.raises(VisionAPIError, match="choices"):
        parse_invoice_with_vision(b"img", "https://api.example.com/v1", "sk-1", "m", http_client=empty_client)

    # Non-JSON LLM content -> JSONDecodeError propagated from parse_json_response
    bad_json_client = _FakeClient(_FakeResponse(200, {"choices": [{"message": {"content": "not json"}}]}))
    with pytest.raises(json.JSONDecodeError):
        parse_invoice_with_vision(b"img", "https://api.example.com/v1", "sk-1", "m", http_client=bad_json_client)

    # urllib HTTPError -> VisionAPIError
    def _raise_http_error(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 502, "Bad Gateway", {}, io.BytesIO(b"upstream error"))

    monkeypatch.setattr(vision, "_urlopen_no_redirect", _raise_http_error)
    with pytest.raises(VisionAPIError) as url_exc:
        vision._post_json_with_urllib("https://api.example.com/v1/chat/completions", {}, {}, timeout=5.0)
    assert url_exc.value.status_code == 502


@pytest.mark.parametrize(
    "exc_factory",
    [
        lambda: urllib.error.URLError("dns resolution failed"),
        lambda: TimeoutError("read timed out"),
        lambda: OSError("network unreachable"),
    ],
)
def test_urllib_transport_and_timeout_errors_raise_vision_api_error(monkeypatch, exc_factory):
    """All urllib network/timeout failures must be normalized into VisionAPIError."""

    def _raise_err(req, timeout=None):
        raise exc_factory()

    monkeypatch.setattr(vision, "_urlopen_no_redirect", _raise_err)
    with pytest.raises(VisionAPIError) as exc_info:
        vision._post_json_with_urllib("https://api.example.com/v1/chat/completions", {}, {}, timeout=5.0)
    assert exc_info.value.__cause__ is not None


def test_httpx_request_and_timeout_errors_raise_vision_api_error(monkeypatch):
    """httpx.RequestError subclasses and injected-client transport errors must raise VisionAPIError."""

    class _FakeRequestError(Exception):
        pass

    class _FakeReadTimeout(_FakeRequestError):
        pass

    class _FakeHttpxClient:
        def __init__(self, timeout=None):
            self.timeout = timeout

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url, *, json=None, headers=None, timeout=None):
            raise _FakeReadTimeout("simulated httpx timeout")

    fake_httpx = types.SimpleNamespace(
        RequestError=_FakeRequestError,
        Client=_FakeHttpxClient,
    )
    monkeypatch.setitem(sys.modules, "httpx", fake_httpx)

    # Default httpx client path (http_client=None) wraps httpx.RequestError -> VisionAPIError
    with pytest.raises(VisionAPIError, match="simulated httpx timeout") as exc_info:
        parse_invoice_with_vision(b"img", "https://api.example.com/v1", "sk-1", "m")
    assert isinstance(exc_info.value.__cause__, _FakeReadTimeout)

    # Injected http_client path also normalizes httpx.RequestError, TimeoutError, and OSError
    for err in (_FakeRequestError("conn reset"), TimeoutError("timed out"), OSError("broken pipe")):
        class _FailingClient:
            def post(self, url, *, json, headers, timeout):
                raise err

        with pytest.raises(VisionAPIError) as injected_exc:
            parse_invoice_with_vision(
                b"img",
                "https://api.example.com/v1",
                "sk-1",
                "m",
                http_client=_FailingClient(),
            )
        assert injected_exc.value.__cause__ is err
