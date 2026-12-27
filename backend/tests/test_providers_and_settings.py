"""Unit tests for M2-A provider presets, explicit vision switch, protocol routing, and async model registry."""

from __future__ import annotations

import asyncio
import json
import os
import stat
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import app.config as config_module
from app.routers import settings as settings_router
from app.services import model_registry
from app.services.llm_service import get_llm_service, reset_llm_service
from app.services.provider_presets import (
    PRESET_BY_ID,
    PROVIDER_ENV_VARS,
    PROVIDER_PRESETS,
    resolve_provider_id,
)

_ALL_ENV_KEYS = (
    "INVOICE_ENV_FILE",
    "LLM_PROVIDER",
    "LLM_SUPPORTS_VISION",
    "LLM_CONFIG_TOKEN",
    *(key for triple in PROVIDER_ENV_VARS.values() for key in triple),
)


@pytest.fixture(autouse=True)
def _isolate_env_and_caches():
    saved = {k: os.environ[k] for k in _ALL_ENV_KEYS if k in os.environ}
    for k in _ALL_ENV_KEYS:
        os.environ.pop(k, None)
    config_module.clear_settings_cache()
    reset_llm_service()
    model_registry.clear_models_cache()
    try:
        yield
    finally:
        for k in _ALL_ENV_KEYS:
            os.environ.pop(k, None)
        for k, v in saved.items():
            os.environ[k] = v
        config_module.clear_settings_cache()
        reset_llm_service()
        model_registry.clear_models_cache()


def _make_client() -> TestClient:
    app = FastAPI()
    app.include_router(settings_router.router, prefix="/api/settings")
    return TestClient(app)


# --- (a) Presets completeness & empty recommended slot ---


def test_presets_complete_and_zero_recommended_entries():
    """All required domestic/global/custom presets must exist and zero entries may be recommended=True."""
    expected_domestic = {"qwen", "deepseek", "zhipu", "kimi", "doubao", "siliconflow"}
    expected_global = {"openai", "openrouter", "google", "anthropic"}
    expected_custom = {"openai_compatible"}

    domestic_ids = {p.id for p in PROVIDER_PRESETS if p.category == "domestic"}
    global_ids = {p.id for p in PROVIDER_PRESETS if p.category == "global"}
    custom_ids = {p.id for p in PROVIDER_PRESETS if p.category == "custom"}

    assert expected_domestic.issubset(domestic_ids)
    assert expected_global.issubset(global_ids)
    assert expected_custom.issubset(custom_ids)

    # Recommended slot MUST stay empty (recommended=False everywhere)
    recommended = [p for p in PROVIDER_PRESETS if p.recommended]
    assert recommended == []
    assert all(p.category != "recommended" for p in PROVIDER_PRESETS)

    # Protocol contracts & required URLs
    assert PRESET_BY_ID["qwen"].base_url == "https://dashscope.aliyuncs.com/compatible-mode/v1"
    assert PRESET_BY_ID["deepseek"].base_url == "https://api.deepseek.com/v1"
    assert PRESET_BY_ID["deepseek"].supports_vision is False
    assert PRESET_BY_ID["zhipu"].base_url == "https://open.bigmodel.cn/api/paas/v4"
    assert PRESET_BY_ID["kimi"].base_url == "https://api.moonshot.cn/v1"
    assert PRESET_BY_ID["doubao"].base_url == "https://ark.cn-beijing.volces.com/api/v3"
    assert PRESET_BY_ID["siliconflow"].base_url == "https://api.siliconflow.cn/v1"
    assert PRESET_BY_ID["openai"].base_url == "https://api.openai.com/v1"
    assert PRESET_BY_ID["openrouter"].base_url == "https://openrouter.ai/api/v1"
    assert PRESET_BY_ID["google"].base_url == "https://generativelanguage.googleapis.com/v1beta/openai/"
    assert PRESET_BY_ID["google"].protocol == "openai_compatible"
    assert PRESET_BY_ID["anthropic"].base_url == "https://api.anthropic.com/v1"
    assert PRESET_BY_ID["anthropic"].protocol == "anthropic"
    assert PRESET_BY_ID["openai_compatible"].base_url == ""
    assert PRESET_BY_ID["openai_compatible"].protocol == "openai_compatible"

    # Legacy alias compatibility
    assert resolve_provider_id("gemini") == "google"
    assert resolve_provider_id("claude") == "anthropic"
    assert resolve_provider_id("custom") == "openai_compatible"


# --- (b) Explicit supports_vision replaces whitelist ---


def test_custom_openai_compatible_vendor_model_with_explicit_vision_does_not_degrade(
    tmp_path: Path,
    monkeypatch,
):
    """openai_compatible + vendor/model + supports_vision=True must enable vision and call endpoint."""
    env_file = tmp_path / ".env"
    monkeypatch.setenv("INVOICE_ENV_FILE", str(env_file))
    client = _make_client()

    resp = client.post(
        "/api/settings/llm/configure",
        json={
            "provider": "openai_compatible",
            "api_key": "sk-custom-key",
            "base_url": "https://gateway.example.com/v1",
            "model": "vendor/opaque-model-id",
            "supports_vision": True,
        },
    )
    assert resp.status_code == 200
    assert resp.json()["success"] is True

    # Status exposes persisted custom config + explicit vision
    status = client.get("/api/settings/llm/status").json()
    assert status["is_configured"] is True
    assert status["active_provider"] == "openai_compatible"
    assert status["active_model"] == "vendor/opaque-model-id"
    assert status["active_base_url"] == "https://gateway.example.com/v1"
    assert status["supports_vision"] is True
    assert all(p["recommended"] is False for p in status["presets"])

    # Mock httpx.Client.post to verify vision_completion actually fires (no silent OCR-only fallback)
    captured: list[dict[str, Any]] = []
    fake_invoice_json = json.dumps(
        {
            "invoice_number": "12345678",
            "invoice_code": None,
            "issue_date": "2026-04-01",
            "buyer_name": "示例买方",
            "buyer_tax_id": "TESTBUYER000001",
            "seller_name": "示例卖方",
            "seller_tax_id": "TESTSELLER00001",
            "item_name": "技术服务费",
            "total_with_tax": "500.00",
            "amount": "471.70",
            "tax_amount": "28.30",
            "tax_rate": "6%",
        },
        ensure_ascii=False,
    )

    def _fake_post(self, url, *, json=None, headers=None, **kwargs):
        captured.append({"url": url, "json": json, "headers": headers})
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": fake_invoice_json}}]},
            request=httpx.Request("POST", url),
        )

    with monkeypatch.context() as m:
        m.setattr(httpx.Client, "post", _fake_post)

        llm_service = get_llm_service()
        assert llm_service.supports_vision() is True
        parsed = llm_service.parse_invoice_from_image(b"fake-png-data", "image/png")
        assert parsed["invoice_number"] == "12345678"
        assert parsed["total_with_tax"] == "500.00"
        assert len(captured) == 1
        assert captured[0]["url"] == "https://gateway.example.com/v1/chat/completions"
        assert captured[0]["json"]["model"] == "vendor/opaque-model-id"

    # Explicit supports_vision=False must disable vision even for gpt-4o and never POST image bytes
    resp_off = client.post(
        "/api/settings/llm/configure",
        json={
            "provider": "openai",
            "api_key": "sk-openai-key",
            "model": "gpt-4o",
            "supports_vision": False,
        },
    )
    assert resp_off.status_code == 200
    assert get_llm_service().supports_vision() is False

    off_calls: list[dict[str, Any]] = []

    def _forbid_post(self, url, *, json=None, headers=None, **kwargs):
        off_calls.append({"url": url, "json": json, "headers": headers})
        raise AssertionError("httpx.Client.post must not be called when supports_vision=False")

    with monkeypatch.context() as m:
        m.setattr(httpx.Client, "post", _forbid_post)
        result_off = get_llm_service().parse_invoice_from_image(b"fake-png-data", "image/png")

    assert result_off == {}
    assert len(off_calls) == 0


# --- (c) DeepSeek / Zhipu / Gemini / Anthropic protocol routing without missing SDKs ---


@pytest.mark.parametrize(
    "provider_input,expected_url,expected_protocol,expected_model",
    [
        ("deepseek", "https://api.deepseek.com/v1/chat/completions", "openai_compatible", "deepseek-chat"),
        ("zhipu", "https://open.bigmodel.cn/api/paas/v4/chat/completions", "openai_compatible", "glm-4v-plus"),
        ("gemini", "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions", "openai_compatible", "gemini-2.5-flash"),
        ("claude", "https://api.anthropic.com/v1/messages", "anthropic", "claude-sonnet-4-20250514"),
    ],
)
def test_provider_test_config_routes_without_missing_sdk_errors(
    monkeypatch,
    provider_input: str,
    expected_url: str,
    expected_protocol: str,
    expected_model: str,
):
    """DeepSeek, Zhipu, Gemini, and Anthropic must succeed via httpx REST with zero missing SDK crashes."""
    captured: list[dict[str, Any]] = []

    async def _fake_async_post(self, url, *, json=None, headers=None, **kwargs):
        captured.append({"url": url, "json": json, "headers": headers})
        if expected_protocol == "anthropic":
            body = {"content": [{"type": "text", "text": "OK"}]}
        else:
            body = {"choices": [{"message": {"content": "OK"}}]}
        return httpx.Response(200, json=body, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", _fake_async_post)

    client = _make_client()
    resp = client.post(
        "/api/settings/llm/test-config",
        json={"provider": provider_input, "api_key": "sk-test-123"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["success"] is True
    assert "OK" in data["message"]

    assert len(captured) == 1
    assert captured[0]["url"] == expected_url
    assert captured[0]["json"]["model"] == expected_model
    if expected_protocol == "anthropic":
        assert captured[0]["headers"]["x-api-key"] == "sk-test-123"
        assert "anthropic-version" in captured[0]["headers"]
    else:
        assert captured[0]["headers"]["Authorization"] == "Bearer sk-test-123"


def test_anthropic_vision_uses_native_rest_over_httpx(tmp_path: Path, monkeypatch):
    """Anthropic vision parsing sends native base64 image block over httpx without anthropic SDK."""
    env_file = tmp_path / ".env"
    monkeypatch.setenv("INVOICE_ENV_FILE", str(env_file))
    client = _make_client()
    assert (
        client.post(
            "/api/settings/llm/configure",
            json={
                "provider": "claude",
                "api_key": "sk-ant-test",
                "model": "claude-sonnet-4-20250514",
                "supports_vision": True,
            },
        ).status_code
        == 200
    )

    captured: list[dict[str, Any]] = []

    def _fake_post(self, url, *, json=None, headers=None, **kwargs):
        captured.append({"url": url, "json": json, "headers": headers})
        payload = {
            "content": [
                {
                    "type": "text",
                    "text": '{"invoice_number":"87654321","invoice_code":null,"issue_date":"2026-05-01","buyer_name":"A","buyer_tax_id":"TESTBUYER000001","seller_name":"B","seller_tax_id":"TESTSELLER00001","item_name":"X","total_with_tax":"88.00","amount":"83.02","tax_amount":"4.98","tax_rate":"6%"}',
                }
            ]
        }
        return httpx.Response(200, json=payload, request=httpx.Request("POST", url))

    with monkeypatch.context() as m:
        m.setattr(httpx.Client, "post", _fake_post)
        fields = get_llm_service().parse_invoice_from_image(b"png-bytes", "image/png")

    assert fields["invoice_number"] == "87654321"
    assert captured[0]["url"] == "https://api.anthropic.com/v1/messages"
    assert captured[0]["headers"]["x-api-key"] == "sk-ant-test"
    msg_content = captured[0]["json"]["messages"][0]["content"]
    assert msg_content[0]["type"] == "image"
    assert msg_content[0]["source"]["media_type"] == "image/png"


# --- (d) Persistence of supports_vision & base_url + newline injection defense ---


def test_configure_persists_supports_vision_and_base_url_with_0600_and_blocks_newlines(
    tmp_path: Path,
    monkeypatch,
):
    """configure persists base_url + supports_vision with 0o600 and rejects CRLF on both endpoints."""
    env_file = tmp_path / "data" / ".env"
    monkeypatch.setenv("INVOICE_ENV_FILE", str(env_file))
    client = _make_client()

    # test-config rejects newline injection
    bad_test = client.post(
        "/api/settings/llm/test-config",
        json={
            "provider": "openai_compatible",
            "api_key": "sk-1",
            "base_url": "https://api.example.com/v1\nEVIL=1",
            "model": "vendor/m",
        },
    )
    assert bad_test.status_code == 400

    # configure rejects newline injection
    bad_cfg = client.post(
        "/api/settings/llm/configure",
        json={
            "provider": "openai_compatible",
            "api_key": "sk-1",
            "base_url": "https://api.example.com/v1\rEVIL=1",
            "model": "vendor/m",
            "supports_vision": True,
        },
    )
    assert bad_cfg.status_code == 400
    assert not env_file.exists()

    # Valid configure writes 0o600 file and survives cache clear (simulating container restart)
    ok_cfg = client.post(
        "/api/settings/llm/configure",
        json={
            "provider": "openai_compatible",
            "api_key": "sk-persisted",
            "base_url": "https://api.example.com/v1",
            "model": "vendor/vision-pro",
            "supports_vision": True,
        },
    )
    assert ok_cfg.status_code == 200
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600

    content = env_file.read_text(encoding="utf-8")
    assert "LLM_PROVIDER=openai_compatible" in content
    assert "OPENAI_COMPATIBLE_BASE_URL=https://api.example.com/v1" in content
    assert "OPENAI_COMPATIBLE_MODEL=vendor/vision-pro" in content
    assert "LLM_SUPPORTS_VISION=true" in content

    # Simulate process restart: drop env vars, keep only INVOICE_ENV_FILE, clear caches
    for k in _ALL_ENV_KEYS:
        if k != "INVOICE_ENV_FILE":
            os.environ.pop(k, None)
    config_module.clear_settings_cache()
    reset_llm_service()

    status_after = client.get("/api/settings/llm/status").json()
    assert status_after["is_configured"] is True
    assert status_after["active_provider"] == "openai_compatible"
    assert status_after["active_model"] == "vendor/vision-pro"
    assert status_after["active_base_url"] == "https://api.example.com/v1"
    assert status_after["supports_vision"] is True


# --- (e) Async /api/settings/models caching and timeout fallback ---


def test_models_endpoint_async_ttl_cache_and_timeout_fallback(monkeypatch):
    """/api/settings/models caches OpenRouter responses and falls back smoothly on timeout."""
    client = _make_client()
    call_count = 0

    async def _fake_get_success(self, url, **kwargs):
        nonlocal call_count
        call_count += 1
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "openai/gpt-4o-mini",
                        "name": "GPT-4o Mini Live",
                        "architecture": {"input_modalities": ["text", "image"]},
                        "context_length": 128000,
                        "pricing": {"prompt": "0.00015", "completion": "0.0006"},
                    },
                    {
                        "id": "anthropic/claude-sonnet-4",
                        "name": "Claude Sonnet 4 Live",
                        "architecture": {"input_modalities": ["text", "image"]},
                    },
                ]
            },
            request=httpx.Request("GET", url),
        )

    monkeypatch.setattr(httpx.AsyncClient, "get", _fake_get_success)

    # First call fetches OpenRouter
    r1 = client.get("/api/settings/models?provider=openrouter")
    assert r1.status_code == 200
    body1 = r1.json()
    assert body1["source"] == "openrouter"
    assert any(m["id"] == "openai/gpt-4o-mini" for m in body1["models"])
    assert call_count == 1

    # Second call within TTL hits in-memory cache (no additional HTTP GET)
    r2 = client.get("/api/settings/models?provider=openai")
    assert r2.status_code == 200
    body2 = r2.json()
    assert body2["source"] == "openrouter"
    # Native openai strips "openai/" prefix so model ID is directly usable with api.openai.com
    assert body2["models"][0]["id"] == "gpt-4o-mini"
    assert call_count == 1

    # Clear cache and simulate timeout -> smooth fallback to static preset models
    model_registry.clear_models_cache()

    async def _fake_get_timeout(self, url, **kwargs):
        raise httpx.TimeoutException("simulated timeout")

    monkeypatch.setattr(httpx.AsyncClient, "get", _fake_get_timeout)

    r3 = client.get("/api/settings/models?provider=openrouter")
    assert r3.status_code == 200
    body3 = r3.json()
    assert body3["source"] == "fallback"
    assert len(body3["models"]) == len(PRESET_BY_ID["openrouter"].models)

    # Domestic providers return static presets immediately without calling OpenRouter
    r4 = client.get("/api/settings/models?provider=deepseek")
    assert r4.status_code == 200
    body4 = r4.json()
    assert body4["source"] == "fallback"
    assert any(m["id"] == "deepseek-chat" for m in body4["models"])


def test_models_negative_cache_suppresses_repeated_timeouts_within_ttl(monkeypatch):
    """After an OpenRouter failure, subsequent calls within NEGATIVE_CACHE_TTL_SECONDS must not refetch."""
    clock = {"now": 1000.0}
    monkeypatch.setattr(model_registry.time, "monotonic", lambda: clock["now"])

    fetch_count = 0
    should_fail = {"value": True}

    async def _fake_get(self, url, **kwargs):
        nonlocal fetch_count
        fetch_count += 1
        if should_fail["value"]:
            raise httpx.TimeoutException("simulated timeout")
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "openai/gpt-4o-mini",
                        "name": "GPT-4o Mini Recovered",
                        "architecture": {"input_modalities": ["text", "image"]},
                    }
                ]
            },
            request=httpx.Request("GET", url),
        )

    monkeypatch.setattr(httpx.AsyncClient, "get", _fake_get)
    client = _make_client()

    # 1st failure records negative cache
    r1 = client.get("/api/settings/models?provider=openrouter")
    assert r1.status_code == 200
    assert r1.json()["source"] == "fallback"
    assert fetch_count == 1

    # Repeated requests across global providers (and full catalog) within 60s must NOT hit OpenRouter again
    clock["now"] += 30.0
    r2 = client.get("/api/settings/models?provider=openai")
    r3 = client.get("/api/settings/models?provider=anthropic")
    r4 = client.get("/api/settings/models")
    assert r2.status_code == 200 and r2.json()["source"] == "fallback"
    assert r3.status_code == 200 and r3.json()["source"] == "fallback"
    assert r4.status_code == 200 and r4.json()["source"] == "fallback"
    assert fetch_count == 1

    # Once negative TTL expires, upstream is retried and recovers cleanly
    should_fail["value"] = False
    clock["now"] += model_registry.NEGATIVE_CACHE_TTL_SECONDS
    r5 = client.get("/api/settings/models?provider=openai")
    assert r5.status_code == 200
    body5 = r5.json()
    assert body5["source"] == "openrouter"
    assert body5["models"][0]["id"] == "gpt-4o-mini"
    assert fetch_count == 2


def test_models_single_flight_coalesces_concurrent_fetches(monkeypatch):
    """Concurrent requests on cache miss must share a single OpenRouter fetch (both success & failure)."""

    async def _run_single_flight(fail: bool) -> tuple[int, list[str]]:
        model_registry.clear_models_cache()
        fetch_count = 0

        async def _slow_get(self, url, **kwargs):
            nonlocal fetch_count
            fetch_count += 1
            await asyncio.sleep(0.05)
            if fail:
                raise httpx.TimeoutException("concurrent timeout")
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "openai/gpt-4o-mini",
                            "name": "GPT-4o Mini",
                            "architecture": {"input_modalities": ["text", "image"]},
                        },
                        {
                            "id": "anthropic/claude-sonnet-4",
                            "name": "Claude Sonnet 4",
                            "architecture": {"input_modalities": ["text", "image"]},
                        },
                        {
                            "id": "google/gemini-2.5-flash",
                            "name": "Gemini 2.5 Flash",
                            "architecture": {"input_modalities": ["text", "image"]},
                        },
                    ]
                },
                request=httpx.Request("GET", url),
            )

        monkeypatch.setattr(httpx.AsyncClient, "get", _slow_get)
        results = await asyncio.gather(
            model_registry.get_models_with_fallback_async("openrouter"),
            model_registry.get_models_with_fallback_async("openai"),
            model_registry.get_models_with_fallback_async("google"),
            model_registry.get_models_with_fallback_async("openrouter"),
        )
        return fetch_count, [source for _models, source in results]

    ok_fetches, ok_sources = asyncio.run(_run_single_flight(fail=False))
    assert ok_fetches == 1
    assert ok_sources == ["openrouter"] * 4

    fail_fetches, fail_sources = asyncio.run(_run_single_flight(fail=True))
    assert fail_fetches == 1
    assert fail_sources == ["fallback"] * 4


def test_anthropic_models_stay_on_verified_native_ids_while_openrouter_keeps_slugs(monkeypatch):
    """Native anthropic endpoint must NOT receive OpenRouter slugs like claude-haiku-4.5."""
    fetch_count = 0

    async def _fake_get(self, url, **kwargs):
        nonlocal fetch_count
        fetch_count += 1
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "anthropic/claude-haiku-4.5",
                        "name": "Claude Haiku 4.5 (OpenRouter)",
                        "architecture": {"input_modalities": ["text", "image"]},
                    },
                    {
                        "id": "openai/gpt-4o-mini",
                        "name": "GPT-4o Mini",
                        "architecture": {"input_modalities": ["text", "image"]},
                    },
                ]
            },
            request=httpx.Request("GET", url),
        )

    monkeypatch.setattr(httpx.AsyncClient, "get", _fake_get)
    client = _make_client()

    # Native anthropic uses verified static preset IDs without calling OpenRouter
    r_anth = client.get("/api/settings/models?provider=anthropic")
    assert r_anth.status_code == 200
    body_anth = r_anth.json()
    assert body_anth["source"] == "fallback"
    assert fetch_count == 0
    anth_ids = [m["id"] for m in body_anth["models"]]
    assert "claude-sonnet-4-20250514" in anth_ids
    assert "claude-haiku-4.5" not in anth_ids

    # OpenRouter still exposes the full anthropic/claude-haiku-4.5 OpenRouter ID
    r_or = client.get("/api/settings/models?provider=openrouter")
    assert r_or.status_code == 200
    body_or = r_or.json()
    assert body_or["source"] == "openrouter"
    assert any(m["id"] == "anthropic/claude-haiku-4.5" for m in body_or["models"])


def test_models_catalog_filters_invalid_entries_and_falls_back(monkeypatch):
    """Malformed catalog entries must be filtered before caching; empty validated list falls back."""
    async def _fake_get_bad(self, url, **kwargs):
        return httpx.Response(
            200,
            json={"data": ["bad-entry", {"name": "missing-id"}, {"id": "   "}]},
            request=httpx.Request("GET", url),
        )

    monkeypatch.setattr(httpx.AsyncClient, "get", _fake_get_bad)
    client = _make_client()

    resp = client.get("/api/settings/models?provider=openrouter")
    assert resp.status_code == 200
    body = resp.json()
    assert body["source"] == "fallback"
    assert len(body["models"]) == len(PRESET_BY_ID["openrouter"].models)


def test_configure_rejects_blank_model_for_openai_compatible(tmp_path: Path, monkeypatch):
    """Saving openai_compatible without a non-empty model must fail with HTTP 400."""
    env_file = tmp_path / ".env"
    monkeypatch.setenv("INVOICE_ENV_FILE", str(env_file))
    client = _make_client()

    resp = client.post(
        "/api/settings/llm/configure",
        json={
            "provider": "openai_compatible",
            "api_key": "sk-custom-key",
            "base_url": "https://gateway.example.com/v1",
            "model": "   ",
        },
    )
    assert resp.status_code == 400
    assert not env_file.exists()


def test_test_config_enforces_llm_config_token(tmp_path: Path, monkeypatch):
    """When LLM_CONFIG_TOKEN is set, /llm/test-config must require matching token just like /configure."""
    monkeypatch.setenv("LLM_CONFIG_TOKEN", "admin-secret-token")
    config_module.clear_settings_cache()

    called = 0

    async def _fake_async_post(self, url, *, json=None, headers=None, **kwargs):
        nonlocal called
        called += 1
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "OK"}}]},
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(httpx.AsyncClient, "post", _fake_async_post)
    client = _make_client()
    payload = {"provider": "openai", "api_key": "sk-test", "model": "gpt-4o-mini"}

    # Missing token -> 401 and no outbound request made
    r_missing = client.post("/api/settings/llm/test-config", json=payload)
    assert r_missing.status_code == 401
    assert called == 0

    # Wrong token -> 401 and no outbound request made
    r_wrong = client.post(
        "/api/settings/llm/test-config",
        json=payload,
        headers={"X-LLM-Config-Token": "wrong"},
    )
    assert r_wrong.status_code == 401
    assert called == 0

    # Correct token -> 200 and outbound probe executes
    r_ok = client.post(
        "/api/settings/llm/test-config",
        json=payload,
        headers={"X-LLM-Config-Token": "admin-secret-token"},
    )
    assert r_ok.status_code == 200
    assert r_ok.json()["success"] is True
    assert called == 1


def test_test_config_no_responses_fallback_and_omits_temperature_for_gpt5(monkeypatch):
    """test-config must stay on /chat/completions, omit temperature for gpt-5, and reject empty content."""
    captured: list[dict[str, Any]] = []

    async def _fake_post_gpt5_ok(self, url, *, json=None, headers=None, **kwargs):
        captured.append({"url": url, "json": json})
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "OK"}}]},
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(httpx.AsyncClient, "post", _fake_post_gpt5_ok)
    client = _make_client()

    r_ok = client.post(
        "/api/settings/llm/test-config",
        json={"provider": "openai", "api_key": "sk-test", "model": "gpt-5-mini"},
    )
    assert r_ok.status_code == 200
    assert r_ok.json()["success"] is True
    assert len(captured) == 1
    assert captured[0]["url"].endswith("/chat/completions")
    assert "temperature" not in captured[0]["json"]
    assert captured[0]["json"]["max_completion_tokens"] == 16

    # HTTP 400 mentioning "responses" must fail directly without falling back to /responses
    urls_called: list[str] = []

    async def _fake_post_responses_only(self, url, *, json=None, headers=None, **kwargs):
        urls_called.append(url)
        return httpx.Response(
            400,
            text='{"error":{"message":"use /responses endpoint instead"}}',
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(httpx.AsyncClient, "post", _fake_post_responses_only)
    r_fail = client.post(
        "/api/settings/llm/test-config",
        json={"provider": "openai", "api_key": "sk-test", "model": "gpt-5-mini"},
    )
    assert r_fail.status_code == 200
    assert r_fail.json()["success"] is False
    assert urls_called == ["https://api.openai.com/v1/chat/completions"]

    # Empty completion content must NOT synthesize "OK"
    async def _fake_post_empty_content(self, url, *, json=None, headers=None, **kwargs):
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": ""}}]},
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(httpx.AsyncClient, "post", _fake_post_empty_content)
    r_empty = client.post(
        "/api/settings/llm/test-config",
        json={"provider": "openai", "api_key": "sk-test", "model": "gpt-4o-mini"},
    )
    assert r_empty.status_code == 200
    assert r_empty.json()["success"] is False


def test_gpt5_chat_completion_omits_temperature_and_whitespace_key_is_unconfigured(
    tmp_path: Path,
    monkeypatch,
):
    """OpenAICompatibleProvider.chat_completion omits temperature for gpt-5; whitespace key is unconfigured."""
    monkeypatch.setenv("OPENAI_API_KEY", "   ")
    config_module.clear_settings_cache()
    assert config_module.get_settings().is_provider_configured("openai") is False

    # 404 with model-not-found body reports model error rather than generic URL error
    req = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
    resp_404_model = httpx.Response(
        404,
        text='{"error":{"message":"The model `bad-model` does not exist"}}',
        request=req,
    )
    err_msg = settings_router._format_test_error(
        httpx.HTTPStatusError("404", request=req, response=resp_404_model)
    )
    assert "模型不存在" in err_msg

    # Verify runtime chat_completion payload for gpt-5-mini omits temperature
    monkeypatch.setenv("OPENAI_API_KEY", "sk-real-key")
    monkeypatch.setenv("OPENAI_MODEL", "gpt-5-mini")
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    config_module.clear_settings_cache()
    reset_llm_service()

    sent_payloads: list[dict[str, Any]] = []

    def _fake_sync_post(self, url, *, json=None, headers=None, **kwargs):
        sent_payloads.append(json)
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "OK"}}]},
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(httpx.Client, "post", _fake_sync_post)
    reply = get_llm_service().active_provider.chat_completion("sys", "usr")
    assert reply == "OK"
    assert len(sent_payloads) == 1
    assert "temperature" not in sent_payloads[0]
    assert sent_payloads[0]["max_completion_tokens"] == 1000


def test_llm_test_endpoint_enforces_llm_config_token(monkeypatch):
    from unittest.mock import Mock

    provider = Mock()
    provider.get_provider_name.return_value = "openai"

    def complete(system, user):
        with pytest.raises(RuntimeError):
            asyncio.get_running_loop()
        return "OK"

    provider.chat_completion.side_effect = complete
    service = Mock(return_value=Mock(is_available=True, active_provider=provider))
    monkeypatch.setattr(settings_router, "get_llm_service", service)
    monkeypatch.setenv("LLM_CONFIG_TOKEN", "configured")
    config_module.clear_settings_cache()
    client = _make_client()
    url = "/api/settings/llm/test"
    assert client.post(url).status_code == 401
    assert client.post(url, headers={"X-LLM-Config-Token": "wrong"}).status_code == 401
    service.assert_not_called()
    for headers in ({"X-LLM-Config-Token": "configured"}, {"Authorization": "Bearer configured"}):
        response = client.post(url, headers=headers)
        assert response.status_code == 200
        assert response.json()["response"] == "OK"

    monkeypatch.delenv("LLM_CONFIG_TOKEN")
    config_module.clear_settings_cache()
    assert client.post(url).status_code == 200
    assert provider.chat_completion.call_count == 3


@pytest.mark.parametrize("url", [
    "file:///v1", "https:///v1", "https://user:pass@example.org",
    "http://metadata.google.internal.", "http://metadata.goog", "http://metadata.azure.internal",
    "http://169.254.169.254", "http://100.100.100.200", "http://[fd00:ec2::254]",
    "http://[::ffff:169.254.169.254]", "http://[fe80::1]", "http://0.0.0.0",
    "http://[ff02::1]", "https://mixed.example/v1",
])
def test_provider_address_policy(url, tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    env_file = tmp_path / ".env"
    monkeypatch.setenv("INVOICE_ENV_FILE", str(env_file))
    addresses = [(2, 1, 6, "", (ip, 0)) for ip in ("10.1.2.3", "169.254.1.2")]
    monkeypatch.setattr("socket.getaddrinfo", lambda *a, **kw: addresses if a[0] == "mixed.example" else [])
    post = AsyncMock()
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    client = _make_client()
    payload = {"provider": "openai_compatible", "api_key": "test", "model": "m", "base_url": url}
    for action in ("test-config", "configure"):
        response = client.post(f"/api/settings/llm/{action}", json=payload)
        assert response.status_code == 400
        assert response.json()["detail"] == "API 地址无效或不允许访问该目标地址"
    post.assert_not_called()
    assert not env_file.exists()


@pytest.mark.parametrize("host", [
    "localhost", "127.0.0.1", "[::1]", "host.docker.internal", "10.1.2.3",
    "172.16.1.1", "192.168.1.1", "api.example.org",
])
def test_supported_provider_addresses(host, monkeypatch):
    import socket

    def offline(*args, **kwargs):
        raise socket.gaierror()

    monkeypatch.setattr(socket, "getaddrinfo", offline)
    url = f"https://{host}/v1" if host == "api.example.org" else f"http://{host}:8080/v1"

    async def post(self, target, **kwargs):
        assert not self.follow_redirects
        assert target == url + "/chat/completions"
        return httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}]},
                              request=httpx.Request("POST", target))

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    payload = {"provider": "openai_compatible", "api_key": "test", "model": "m", "base_url": url}
    response = _make_client().post("/api/settings/llm/test-config", json=payload)
    assert response.status_code == 200
    assert response.json()["success"] is True


@pytest.mark.parametrize("provider_id", ["openai", "anthropic"])
def test_saved_provider_address_policy(provider_id, monkeypatch):
    provider = settings_router.PROVIDERS[provider_id]()
    monkeypatch.setattr(provider, "_credentials", lambda: ("test", "m", "http://169.254.1.2"))
    monkeypatch.setattr(httpx.Client, "post", lambda *a, **kw: pytest.fail("unexpected request"))
    with pytest.raises(ValueError):
        provider.chat_completion("system", "user")
    with pytest.raises(ValueError):
        provider.vision_completion("system", "user", b"image")
