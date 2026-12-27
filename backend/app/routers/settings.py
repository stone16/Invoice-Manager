"""Settings and configuration API endpoints."""

from __future__ import annotations

import asyncio
import hmac
import logging
import os
import tempfile
import time
from pathlib import Path
from typing import Any, List, Optional
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app import config as app_config
from app.services.audit_service import get_client_info, log_audit
from app.services.auth_service import requires
from app.services.llm_service import (
    ANTHROPIC_API_VERSION,
    PROVIDERS,
    _get_max_tokens_param,
    _get_temperature_param,
    build_anthropic_messages_url,
    extract_anthropic_text,
    get_llm_service,
    reset_llm_service,
    validate_llm_base_url,
)
from app.services.model_registry import (
    get_all_models_with_fallback_async,
    get_models_with_fallback_async,
)
from app.services.provider_presets import (
    PRESET_BY_ID,
    PROVIDER_ENV_VARS,
    PROVIDER_PRESETS,
    list_presets,
    resolve_provider_id,
)
from invoice_core.parsers.vision import (
    DEFAULT_USER_AGENT,
    build_chat_completions_url,
    extract_chat_completion_text,
)

logger = logging.getLogger(__name__)


def _update_env_file(updates: dict[str, str]) -> None:
    """Update .env file with new key-value pairs.

    Preserves existing entries and comments, updates existing keys,
    and appends new keys at the end. Writes atomically with 0o600 permissions.
    """
    for key, value in updates.items():
        if "\r" in key or "\n" in key or "\r" in value or "\n" in value:
            raise ValueError("Environment entries must not contain newline characters")

    env_path = Path(app_config.get_env_file_path()).expanduser()
    env_path.parent.mkdir(parents=True, exist_ok=True)

    # Read existing content
    existing_lines = []
    if env_path.exists():
        with open(env_path, "r", encoding="utf-8") as f:
            for line in f:
                existing_lines.append(line)

    # Update existing lines or mark keys as handled
    updated_keys = set()
    new_lines = []
    for line in existing_lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key = stripped.split("=", 1)[0].strip()
            if key in updates:
                new_lines.append(f"{key}={updates[key]}\n")
                updated_keys.add(key)
            else:
                new_lines.append(line)
        else:
            new_lines.append(line)

    # Append new keys that weren't in the file
    for key, value in updates.items():
        if key not in updated_keys:
            if new_lines and not new_lines[-1].endswith("\n"):
                new_lines[-1] = new_lines[-1] + "\n"
            new_lines.append(f"{key}={value}\n")

    # Atomically write back with 0o600 permissions
    tmp_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=env_path.parent,
            prefix=".env.",
            suffix=".tmp",
            delete=False,
        ) as tmp_file:
            tmp_path = Path(tmp_file.name)
            tmp_file.writelines(new_lines)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, env_path)
    except Exception:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise

    logger.info("Updated .env file (%s) with keys: %s", env_path, list(updates.keys()))


def _require_llm_config_token(
    required_token: str,
    header_token: Optional[str],
    authorization: Optional[str],
) -> None:
    """Verify LLM config token when configured via env."""
    if not required_token:
        return

    candidate = header_token
    if not candidate and authorization:
        auth_value = authorization.strip()
        if auth_value.lower().startswith("bearer "):
            candidate = auth_value[7:].strip()
        else:
            candidate = auth_value

    if not candidate or not hmac.compare_digest(candidate.encode(), required_token.encode()):
        raise HTTPException(status_code=401, detail="未授权")


def _validate_no_newlines(*values: Optional[str]) -> None:
    for value in values:
        if value is not None and ("\r" in value or "\n" in value):
            raise HTTPException(status_code=400, detail="配置项不能包含换行符")


async def _validated_base_url(base_url: str) -> str:
    try:
        return await asyncio.to_thread(validate_llm_base_url, base_url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="API 地址无效或不允许访问该目标地址") from exc


def _normalize_base_url(url: Optional[str]) -> str:
    return (url or "").strip().rstrip("/")


def _resolve_api_key_for_request(
    provider: str,
    requested_api_key: Optional[str],
    effective_base_url: str,
) -> str:
    """Resolve API key, refusing to reuse a stored key when the request targets a different base_url."""
    api_key = (requested_api_key or "").strip()
    if api_key:
        return api_key

    existing_key, _saved_model, saved_base_url = app_config.get_settings().get_provider_credentials(
        provider
    )
    existing_key = (existing_key or "").strip()
    if not existing_key:
        raise HTTPException(status_code=400, detail="API密钥不能为空")

    preset = PRESET_BY_ID[provider]
    saved_effective_url = _normalize_base_url(saved_base_url or preset.base_url)
    target_effective_url = _normalize_base_url(effective_base_url or preset.base_url)
    if not saved_effective_url or target_effective_url != saved_effective_url:
        raise HTTPException(
            status_code=400,
            detail="修改 API 地址时必须重新填写 API 密钥",
        )
    return existing_key


router = APIRouter()


class PresetModelInfo(BaseModel):
    """Static model item inside a provider preset."""

    id: str
    name: str
    vision: bool


class ProviderPresetInfo(BaseModel):
    """Preset metadata returned to frontend settings and onboarding."""

    id: str
    name: str
    category: str
    protocol: str
    base_url: str
    docs_url: str
    default_model: str
    models: List[PresetModelInfo] = []
    supports_vision: bool
    recommended: bool = False
    description: str = ""


class LLMProviderInfo(BaseModel):
    """Backward-compatible provider status entry."""

    name: str
    display_name: str
    is_configured: bool
    model: Optional[str] = None
    base_url: Optional[str] = None
    category: Optional[str] = None
    supports_vision: Optional[bool] = None
    docs_url: Optional[str] = None


class LLMStatusResponse(BaseModel):
    """Response for LLM status check."""

    is_configured: bool
    active_provider: Optional[str] = None
    active_provider_display: Optional[str] = None
    active_model: Optional[str] = None
    active_base_url: Optional[str] = None
    supports_vision: bool = False
    configured_providers: List[str] = []
    available_providers: List[LLMProviderInfo] = []
    presets: List[ProviderPresetInfo] = []


class LLMConfigRequest(BaseModel):
    """Request to configure an LLM provider."""

    provider: str
    api_key: str = ""
    model: Optional[str] = None
    base_url: Optional[str] = None
    supports_vision: Optional[bool] = None


class LLMConfigResponse(BaseModel):
    """Response after configuring LLM."""

    success: bool
    message: str
    provider: Optional[str] = None


# Display names derived from single static preset table
PROVIDER_DISPLAY_NAMES: dict[str, str] = {preset.id: preset.name for preset in PROVIDER_PRESETS}
DEFAULT_MODELS: dict[str, str] = {preset.id: preset.default_model for preset in PROVIDER_PRESETS}


@router.get("/llm/status", response_model=LLMStatusResponse)
@requires("viewer")
async def get_llm_status(request: Request):
    """Get LLM configuration status and full static provider presets."""
    settings = app_config.get_settings()
    llm_service = get_llm_service()

    active_provider = settings.get_active_llm_provider()
    is_configured = settings.is_llm_configured()
    configured_providers = llm_service.get_configured_providers()

    active_model: Optional[str] = None
    active_base_url: Optional[str] = None
    if active_provider and is_configured:
        _key, model, base_url = settings.get_provider_credentials(active_provider)
        active_model = model or None
        active_base_url = base_url or None

    available_providers: List[LLMProviderInfo] = []
    for preset in PROVIDER_PRESETS:
        is_prov_configured = preset.id in configured_providers
        _key, prov_model, prov_base_url = settings.get_provider_credentials(preset.id)
        available_providers.append(
            LLMProviderInfo(
                name=preset.id,
                display_name=preset.name,
                is_configured=is_prov_configured,
                model=prov_model if is_prov_configured else (preset.default_model or None),
                base_url=prov_base_url if is_prov_configured else (preset.base_url or None),
                category=preset.category,
                supports_vision=preset.supports_vision,
                docs_url=preset.docs_url or None,
            )
        )

    status = LLMStatusResponse(
        is_configured=is_configured,
        active_provider=active_provider if is_configured else None,
        active_provider_display=(
            PROVIDER_DISPLAY_NAMES.get(active_provider, active_provider)
            if (active_provider and is_configured)
            else None
        ),
        active_model=active_model,
        active_base_url=active_base_url,
        supports_vision=llm_service.supports_vision() if is_configured else False,
        configured_providers=configured_providers,
        available_providers=available_providers,
        presets=[ProviderPresetInfo(**item) for item in list_presets()],
    )
    actor = getattr(request.state, "actor", None)
    if actor is not None and actor.role != "admin":
        return JSONResponse(status.model_dump(exclude={
            "active_base_url": True,
            "available_providers": {"__all__": {"base_url"}},
            "presets": {"__all__": {"base_url"}},
        }))
    return status


async def _audit_llm_action(request: Request, action: str, values: dict | None = None) -> None:
    db = getattr(request.state, "policy_db", None)
    if db is not None:
        await log_audit(db, "llm_config", 0, action, new_value=values, **get_client_info(request))


@router.post("/llm/configure", response_model=LLMConfigResponse)
@requires("admin")
async def configure_llm(
    http_request: Request,
    request: LLMConfigRequest,
    x_llm_config_token: Optional[str] = Header(default=None, alias="X-LLM-Config-Token"),
    authorization: Optional[str] = Header(default=None),
):
    """Configure an LLM provider and persist atomically to the env file."""
    _require_llm_config_token(
        app_config.get_settings().llm_config_token,
        x_llm_config_token,
        authorization,
    )

    _validate_no_newlines(request.provider, request.api_key, request.model, request.base_url)

    provider = resolve_provider_id(request.provider)
    if provider not in PROVIDERS or provider not in PROVIDER_ENV_VARS:
        raise HTTPException(
            status_code=400,
            detail=f"不支持的LLM提供商: {request.provider}。支持的提供商: {', '.join(PROVIDERS.keys())}",
        )

    preset = PRESET_BY_ID[provider]
    base_url = request.base_url.strip() if request.base_url is not None else ""
    effective_base_url = base_url or preset.base_url
    if provider == "openai_compatible" and not effective_base_url:
        raise HTTPException(status_code=400, detail="自定义服务必须填写 API 地址 (Base URL)")

    effective_base_url = await _validated_base_url(effective_base_url)
    api_key = _resolve_api_key_for_request(provider, request.api_key, effective_base_url)

    model = (request.model or "").strip() or preset.default_model
    if not model:
        raise HTTPException(status_code=400, detail="请填写模型名称")

    try:
        key_name, model_name, base_url_name = PROVIDER_ENV_VARS[provider]
        env_updates: dict[str, str] = {
            "LLM_PROVIDER": provider,
            key_name: api_key,
        }
        if model:
            env_updates[model_name] = model
        if effective_base_url:
            env_updates[base_url_name] = effective_base_url
        if request.supports_vision is not None:
            env_updates["LLM_SUPPORTS_VISION"] = "true" if request.supports_vision else "false"
        else:
            # Clear stale explicit override when switching providers without an explicit toggle
            env_updates["LLM_SUPPORTS_VISION"] = ""

        for key, value in env_updates.items():
            os.environ[key] = value

        _update_env_file(env_updates)

        app_config.clear_settings_cache()
        reset_llm_service()

        new_settings = app_config.get_settings()
        if not new_settings.is_llm_configured():
            raise HTTPException(status_code=500, detail="配置失败，请检查API密钥是否正确")

        try:
            address_host = urlsplit(effective_base_url).hostname
        except ValueError:
            address_host = None
        await _audit_llm_action(http_request, "configure", {
            "provider": provider, "model": model, "base_url_host": address_host,
        })
        return LLMConfigResponse(
            success=True,
            message=f"已成功配置 {PROVIDER_DISPLAY_NAMES.get(provider, provider)}",
            provider=provider,
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error("LLM configuration failed: %s", e)
        raise HTTPException(status_code=500, detail="配置失败，请检查配置参数是否正确") from e


@router.post("/llm/disable", response_model=LLMConfigResponse)
@requires("admin")
async def disable_llm(
    request: Request,
    x_llm_config_token: Optional[str] = Header(default=None, alias="X-LLM-Config-Token"),
    authorization: Optional[str] = Header(default=None),
):
    """Switch active recognition engine to pure local OCR offline mode and persist."""
    _require_llm_config_token(
        app_config.get_settings().llm_config_token,
        x_llm_config_token,
        authorization,
    )
    env_updates = {"LLM_PROVIDER": "ocr_only"}
    for key, value in env_updates.items():
        os.environ[key] = value
    _update_env_file(env_updates)
    app_config.clear_settings_cache()
    reset_llm_service()
    await _audit_llm_action(request, "disable")
    return LLMConfigResponse(
        success=True,
        message="已切换为纯本地 OCR 离线模式",
        provider="ocr_only",
    )


@router.post("/llm/test")
@requires("admin")
async def test_llm_connection(
    request: Request,
    x_llm_config_token: Optional[str] = Header(default=None, alias="X-LLM-Config-Token"),
    authorization: Optional[str] = Header(default=None),
):
    """Test the current saved LLM configuration with a simple request."""
    _require_llm_config_token(
        app_config.get_settings().llm_config_token,
        x_llm_config_token,
        authorization,
    )
    llm_service = get_llm_service()

    if not llm_service.is_available:
        raise HTTPException(status_code=400, detail="未配置LLM提供商")

    try:
        provider = llm_service.active_provider
        if not provider:
            raise HTTPException(status_code=500, detail="无法获取LLM提供商实例")

        await _audit_llm_action(request, "test", {"provider": provider.get_provider_name()})
        response = await asyncio.to_thread(
            provider.chat_completion,
            "You are a helpful assistant.",
            "Reply with exactly: OK",
        )

        return {
            "success": True,
            "provider": provider.get_provider_name(),
            "provider_display": PROVIDER_DISPLAY_NAMES.get(
                provider.get_provider_name(), provider.get_provider_name()
            ),
            "message": "LLM连接测试成功",
            "response": response[:100],
        }

    except Exception as e:
        logger.error("LLM connection test failed: %s", e)
        raise HTTPException(
            status_code=500,
            detail="LLM连接测试失败，请检查API密钥和网络连接",
        ) from e


class ConfigTestRequest(BaseModel):
    """Request to test LLM config before saving."""

    provider: str
    api_key: str = ""
    model: Optional[str] = None
    base_url: Optional[str] = None
    supports_vision: Optional[bool] = None


class ConfigTestResponse(BaseModel):
    """Response for config test."""

    success: bool
    message: str
    response_time_ms: Optional[int] = None


def _format_test_error(exc: Exception) -> str:
    error_msg = str(exc)
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        body = exc.response.text or ""
        body_lower = body.lower()
        if status == 401:
            return "API密钥无效或未授权"
        if status == 403:
            return "API密钥权限不足或访问被拒绝"
        if "model" in body_lower and ("not found" in body_lower or "does not exist" in body_lower):
            return "模型不存在，请检查模型名称是否正确"
        if "<!DOCTYPE" in body or "<html" in body_lower:
            return "API地址返回了网页而非API响应，请检查URL是否正确"
        if status == 404:
            return "API地址无效，请检查URL是否正确（对于OpenAI兼容接口，base_url通常需要包含 /v1 路径）"
        snippet = body.split("\n")[0][:150]
        return f"测试失败 (HTTP {status}): {snippet}" if snippet else f"测试失败 (HTTP {status})"

    if isinstance(exc, (httpx.ConnectError, httpx.TimeoutException)):
        return "无法连接到该地址，请检查URL和网络连接"

    error_lower = error_msg.lower()
    if "401" in error_msg or "Unauthorized" in error_msg or "authentication" in error_lower:
        return "API密钥无效或未授权"
    if "403" in error_msg or "Forbidden" in error_msg:
        return "API密钥权限不足或访问被拒绝"
    if "model" in error_lower and ("not found" in error_lower or "does not exist" in error_lower):
        return "模型不存在，请检查模型名称是否正确"
    if "<!DOCTYPE" in error_msg or "<html" in error_lower:
        return "API地址返回了网页而非API响应，请检查URL是否正确"
    if "404" in error_msg or "Not Found" in error_msg:
        return "API地址无效，请检查URL是否正确（对于OpenAI兼容接口，base_url通常需要包含 /v1 路径）"
    if "connect" in error_lower or "timeout" in error_lower:
        return "无法连接到该地址，请检查URL和网络连接"

    clean_msg = error_msg.split("\n")[0][:150]
    return f"测试失败: {clean_msg}"


async def _test_openai_compatible_async(
    base_url: str,
    api_key: str,
    model: str,
) -> str:
    url = build_chat_completions_url(base_url)
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "User-Agent": DEFAULT_USER_AGENT,
    }
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": "You are a helpful assistant."},
            {"role": "user", "content": "Reply with exactly: OK"},
        ],
        **_get_temperature_param(model, 0.1),
        **_get_max_tokens_param(model, 16),
    }

    async with httpx.AsyncClient(timeout=15.0, follow_redirects=False) as client:
        response = await client.post(url, json=payload, headers=headers)
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict):
            raise RuntimeError("API返回了非JSON对象响应")
        return extract_chat_completion_text(data)


async def _test_anthropic_async(
    base_url: str,
    api_key: str,
    model: str,
) -> str:
    url = build_anthropic_messages_url(base_url)
    headers = {
        "x-api-key": api_key,
        "anthropic-version": ANTHROPIC_API_VERSION,
        "content-type": "application/json",
    }
    payload = {
        "model": model,
        "max_tokens": 16,
        "system": "You are a helpful assistant.",
        "messages": [{"role": "user", "content": "Reply with exactly: OK"}],
    }
    async with httpx.AsyncClient(timeout=15.0, follow_redirects=False) as client:
        response = await client.post(url, json=payload, headers=headers)
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict):
            raise RuntimeError("API返回了非JSON对象响应")
        return extract_anthropic_text(data)


@router.post("/llm/test-config", response_model=ConfigTestResponse)
@requires("admin")
async def test_llm_config(
    http_request: Request,
    request: ConfigTestRequest,
    x_llm_config_token: Optional[str] = Header(default=None, alias="X-LLM-Config-Token"),
    authorization: Optional[str] = Header(default=None),
):
    """Test LLM configuration before saving using async httpx requests."""
    _require_llm_config_token(
        app_config.get_settings().llm_config_token,
        x_llm_config_token,
        authorization,
    )
    _validate_no_newlines(request.provider, request.api_key, request.model, request.base_url)

    provider = resolve_provider_id(request.provider)
    if provider not in PRESET_BY_ID:
        raise HTTPException(
            status_code=400,
            detail=f"不支持的LLM提供商: {request.provider}。支持的提供商: {', '.join(PROVIDERS.keys())}",
        )

    preset = PRESET_BY_ID[provider]
    model = (request.model or "").strip() or preset.default_model
    base_url = (request.base_url or "").strip() or preset.base_url

    if provider == "openai_compatible" and not base_url:
        raise HTTPException(status_code=400, detail="自定义服务必须填写 API 地址 (Base URL)")

    base_url = await _validated_base_url(base_url)
    api_key = _resolve_api_key_for_request(provider, request.api_key, base_url)

    if not model:
        raise HTTPException(status_code=400, detail="请填写要测试的模型名称")

    await _audit_llm_action(http_request, "test_config", {"provider": provider, "model": model})
    start = time.monotonic()
    try:
        if preset.protocol == "anthropic":
            result_text = await _test_anthropic_async(base_url, api_key, model)
        else:
            result_text = await _test_openai_compatible_async(base_url, api_key, model)

        elapsed_ms = int((time.monotonic() - start) * 1000)
        return ConfigTestResponse(
            success=True,
            message=f"连接成功，响应: {result_text[:50]}",
            response_time_ms=elapsed_ms,
        )
    except Exception as e:
        elapsed_ms = int((time.monotonic() - start) * 1000)
        msg = _format_test_error(e)
        logger.error("Config test failed for %s: %s", provider, e)
        return ConfigTestResponse(success=False, message=msg, response_time_ms=elapsed_ms)


class ModelInfo(BaseModel):
    """Information about a model."""

    id: str
    name: str
    vision: bool
    context_length: Optional[int] = None
    pricing: Optional[dict[str, Any]] = None


class ModelsResponse(BaseModel):
    """Response for available models."""

    models: List[ModelInfo]
    source: str  # "openrouter" or "fallback"


@router.get("/models", response_model=ModelsResponse)
@requires("viewer")
async def get_available_models(
    provider: Optional[str] = None,
    vision_only: bool = False,
):
    """Get available models asynchronously with TTL cache and static preset fallback."""
    if provider:
        canonical = resolve_provider_id(provider)
        if canonical not in PROVIDERS:
            raise HTTPException(
                status_code=400,
                detail=f"不支持的LLM提供商: {provider}。支持的提供商: {', '.join(PROVIDERS.keys())}",
            )
        models, source = await get_models_with_fallback_async(canonical, vision_only=vision_only)
    else:
        models, source = await get_all_models_with_fallback_async(vision_only=vision_only)

    return ModelsResponse(
        models=[ModelInfo(**m) for m in models],
        source=source,
    )
