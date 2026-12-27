"""LLM-based invoice parsing service with unified multi-provider support.

All OpenAI-compatible providers (including DashScope, DeepSeek, Zhipu GLM, Kimi,
Doubao, SiliconFlow, OpenAI, OpenRouter, Google Gemini OpenAI endpoint, and custom
gateways) share one unified ``httpx``/``invoice_core.parsers.vision`` pipeline.
Anthropic Claude uses native REST over ``httpx`` directly with zero extra SDK deps.
"""

from __future__ import annotations

import base64
import ipaddress
import json
import logging
import socket
import threading
from abc import ABC, abstractmethod
from typing import Any, Dict, Optional
from urllib.parse import urlsplit

import httpx

from app.config import get_settings
from app.services.prompts import (
    INVOICE_VISION_PROMPT,
    INVOICE_VISION_SYSTEM_PROMPT,
)
from app.services.provider_presets import (
    PRESET_BY_ID,
    PROVIDER_PRESETS,
    resolve_provider_id,
)
from invoice_core.llm_json import normalize_field_value, parse_json_response
from invoice_core.parsers.vision import (
    DEFAULT_USER_AGENT,
    VisionAPIError,
    build_chat_completions_url,
    build_vision_payload,
    extract_chat_completion_text,
    supports_temperature,
    uses_max_completion_tokens,
)

logger = logging.getLogger(__name__)
_llm_lock = threading.Lock()
settings = get_settings()

ANTHROPIC_API_VERSION = "2023-06-01"

# Legacy fallback vision patterns (used only when LLM_SUPPORTS_VISION is unset
# and the model is not explicitly listed in preset.models).
LEGACY_VISION_PATTERNS: list[str] = [
    "gpt-4o",
    "gpt-4.1",
    "gpt-4-turbo",
    "gpt-4-vision-preview",
    "gpt-5",
    "o1",
    "o3",
    "claude-3",
    "claude-3.5",
    "claude-3-5",
    "claude-sonnet-4",
    "claude-opus-4",
    "claude-4",
    "gemini-1.5",
    "gemini-2",
    "gemini-2.0",
    "gemini-2.5",
    "gemini-3",
    "gemini-pro-vision",
    "qwen-vl",
    "qwen2-vl",
    "qwen2.5-vl",
    "glm-4v",
    "glm-4.5v",
    "kimi-latest",
]


def _model_matches_vision_pattern(model_name: str, vision_patterns: list[str]) -> bool:
    """Check if a model name matches any vision pattern."""
    cleaned = model_name.strip().lower()
    if not cleaned:
        return False
    candidates = [cleaned]
    if "/" in cleaned:
        candidates.append(cleaned.split("/")[-1])

    for candidate in candidates:
        if "vision" in candidate or "-vl" in candidate:
            return True
        for pattern in vision_patterns:
            pat = pattern.lower()
            if candidate == pat:
                return True
            if candidate.startswith(pat + "-") or candidate.startswith(pat + "."):
                return True
    return False


def _model_uses_new_token_param(model_name: str) -> bool:
    """Check if a model uses max_completion_tokens instead of max_tokens."""
    return uses_max_completion_tokens(model_name)


def _get_max_tokens_param(model_name: str, value: int) -> dict[str, int]:
    """Get the correct max tokens parameter for a model."""
    if _model_uses_new_token_param(model_name):
        return {"max_completion_tokens": value}
    return {"max_tokens": value}


def _get_temperature_param(model_name: str, value: float = 0.1) -> dict[str, float]:
    """Return ``temperature`` only for models that accept custom sampling temperature."""
    if supports_temperature(model_name):
        return {"temperature": value}
    return {}


def resolve_supports_vision(
    provider_id: str,
    model: str,
    explicit_override: Optional[bool] = None,
) -> bool:
    """Determine whether vision parsing should be enabled.

    Precedence:
    1. Explicit ``LLM_SUPPORTS_VISION`` setting (True or False) always wins.
    2. Matching entry in the preset's static model list.
    3. Legacy model-name vision pattern heuristic.
    4. Preset default ``supports_vision`` value.
    """
    if explicit_override is not None:
        return bool(explicit_override)

    canonical = resolve_provider_id(provider_id)
    preset = PRESET_BY_ID.get(canonical)
    model_lower = (model or "").strip().lower()

    if preset is not None and model_lower:
        for entry in preset.models:
            if entry["id"].lower() == model_lower:
                return bool(entry.get("vision", preset.supports_vision))

    if model_lower and _model_matches_vision_pattern(model_lower, LEGACY_VISION_PATTERNS):
        return True

    if preset is not None:
        return bool(preset.supports_vision)

    return False


_METADATA_HOSTS = {
    "metadata.google.internal", "metadata.goog", "metadata.azure.internal",
    "169.254.169.254", "100.100.100.200", "fd00:ec2::254",
}


def validate_llm_base_url(base_url: str) -> str:
    """Allow local providers while excluding special network destinations."""
    base_url = base_url.strip()
    parsed = urlsplit(base_url)
    if (parsed.scheme not in ("http", "https") or not parsed.hostname
            or parsed.username is not None or parsed.password is not None):
        raise ValueError("Invalid provider URL")
    try:
        host = httpx.URL(base_url).raw_host.decode("ascii").lower().rstrip(".")
    except httpx.InvalidURL as exc:
        raise ValueError("Invalid provider URL") from exc
    if not host or host in _METADATA_HOSTS:
        raise ValueError("Unsupported provider host")

    def check_address(ip):
        ip = getattr(ip, "ipv4_mapped", None) or ip
        if (ip.is_link_local or ip.is_unspecified or ip.is_multicast
                or str(ip).split("%", 1)[0] in _METADATA_HOSTS):
            raise ValueError("Unsupported provider address")

    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        try:
            records = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
        except socket.gaierror:
            return base_url
        for record in records:
            check_address(ipaddress.ip_address(record[4][0]))
    else:
        check_address(literal)
    return base_url


def build_anthropic_messages_url(base_url: str) -> str:
    """Normalize an Anthropic base URL into the ``/v1/messages`` endpoint."""
    cleaned = (base_url or "https://api.anthropic.com/v1").strip().rstrip("/")
    if cleaned.endswith("/messages"):
        return cleaned
    if cleaned.endswith("/v1"):
        return f"{cleaned}/messages"
    return f"{cleaned}/v1/messages"


def extract_anthropic_text(response_data: dict[str, Any]) -> str:
    """Extract assistant text from an Anthropic Messages API JSON payload."""
    content = response_data.get("content")
    if not isinstance(content, list) or not content:
        raise VisionAPIError("Anthropic API response missing non-empty 'content'")
    parts = [
        block.get("text", "")
        for block in content
        if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
    ]
    text = "".join(parts).strip()
    if not text:
        raise VisionAPIError("Anthropic API response contained no text blocks")
    return text


class BaseLLMProvider(ABC):
    """Base class for LLM providers."""

    @abstractmethod
    def is_configured(self) -> bool:
        """Check if provider is configured."""

    @abstractmethod
    def get_provider_name(self) -> str:
        """Get canonical provider name."""

    @abstractmethod
    def chat_completion(self, system_prompt: str, user_prompt: str) -> str:
        """Send chat completion request and return response content."""

    def supports_vision(self) -> bool:
        """Check if provider supports vision/image input."""
        return False

    def vision_completion(
        self,
        system_prompt: str,
        user_prompt: str,
        image_data: bytes,
        mime_type: str = "image/png",
    ) -> str:
        """Send vision completion request with image and return response content."""
        raise NotImplementedError("Vision not supported by this provider")


class OpenAICompatibleProvider(BaseLLMProvider):
    """Unified OpenAI-compatible HTTP provider backed by httpx + invoice_core.parsers.vision."""

    provider_id: str = "openai_compatible"

    def __init__(self, provider_id: Optional[str] = None, timeout: float = 60.0):
        if provider_id:
            self.provider_id = resolve_provider_id(provider_id)
        self.timeout = timeout

    def _credentials(self) -> tuple[str, str, str]:
        return get_settings().get_provider_credentials(self.provider_id)

    def is_configured(self) -> bool:
        return get_settings().is_provider_configured(self.provider_id)

    def get_provider_name(self) -> str:
        return self.provider_id

    def supports_vision(self) -> bool:
        current = get_settings()
        _api_key, model, _base_url = current.get_provider_credentials(self.provider_id)
        return resolve_supports_vision(self.provider_id, model, current.llm_supports_vision)

    def _headers(self, api_key: str) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {api_key.strip()}",
            "Content-Type": "application/json",
            "User-Agent": DEFAULT_USER_AGENT,
        }

    def chat_completion(self, system_prompt: str, user_prompt: str) -> str:
        api_key, model, base_url = self._credentials()
        if not api_key:
            raise ValueError(f"Provider '{self.provider_id}' is missing api_key")
        url = build_chat_completions_url(validate_llm_base_url(base_url))
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            **_get_temperature_param(model, 0.1),
            **_get_max_tokens_param(model, 1000),
        }
        with httpx.Client(timeout=self.timeout, follow_redirects=False) as client:
            response = client.post(url, json=payload, headers=self._headers(api_key))
        response.raise_for_status()
        return extract_chat_completion_text(response.json())

    def vision_completion(
        self,
        system_prompt: str,
        user_prompt: str,
        image_data: bytes,
        mime_type: str = "image/png",
    ) -> str:
        api_key, model, base_url = self._credentials()
        if not api_key:
            raise ValueError(f"Provider '{self.provider_id}' is missing api_key")
        url = build_chat_completions_url(validate_llm_base_url(base_url))
        payload = build_vision_payload(
            image_bytes=image_data,
            model=model,
            mime_type=mime_type,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            temperature=0.1,
            max_tokens=1500,
        )
        with httpx.Client(timeout=self.timeout, follow_redirects=False) as client:
            response = client.post(url, json=payload, headers=self._headers(api_key))
        response.raise_for_status()
        return extract_chat_completion_text(response.json())


class AnthropicProvider(BaseLLMProvider):
    """Anthropic Claude provider via native REST over httpx (zero SDK dependency)."""

    provider_id: str = "anthropic"

    def __init__(self, timeout: float = 60.0):
        self.timeout = timeout

    def _credentials(self) -> tuple[str, str, str]:
        return get_settings().get_provider_credentials("anthropic")

    def is_configured(self) -> bool:
        return get_settings().is_provider_configured("anthropic")

    def get_provider_name(self) -> str:
        return "anthropic"

    def supports_vision(self) -> bool:
        current = get_settings()
        _api_key, model, _base_url = current.get_provider_credentials("anthropic")
        return resolve_supports_vision("anthropic", model, current.llm_supports_vision)

    def _headers(self, api_key: str) -> dict[str, str]:
        return {
            "x-api-key": api_key.strip(),
            "anthropic-version": ANTHROPIC_API_VERSION,
            "content-type": "application/json",
        }

    def chat_completion(self, system_prompt: str, user_prompt: str) -> str:
        api_key, model, base_url = self._credentials()
        if not api_key:
            raise ValueError("Provider 'anthropic' is missing api_key")
        url = build_anthropic_messages_url(validate_llm_base_url(base_url))
        payload = {
            "model": model,
            "max_tokens": 1000,
            "system": system_prompt,
            "messages": [{"role": "user", "content": user_prompt}],
        }
        with httpx.Client(timeout=self.timeout, follow_redirects=False) as client:
            response = client.post(url, json=payload, headers=self._headers(api_key))
        response.raise_for_status()
        return extract_anthropic_text(response.json())

    def vision_completion(
        self,
        system_prompt: str,
        user_prompt: str,
        image_data: bytes,
        mime_type: str = "image/png",
    ) -> str:
        api_key, model, base_url = self._credentials()
        if not api_key:
            raise ValueError("Provider 'anthropic' is missing api_key")
        url = build_anthropic_messages_url(validate_llm_base_url(base_url))
        base64_image = base64.b64encode(image_data).decode("ascii")
        payload = {
            "model": model,
            "max_tokens": 1500,
            "system": system_prompt,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "image",
                            "source": {
                                "type": "base64",
                                "media_type": mime_type,
                                "data": base64_image,
                            },
                        },
                        {"type": "text", "text": user_prompt},
                    ],
                }
            ],
        }
        with httpx.Client(timeout=self.timeout, follow_redirects=False) as client:
            response = client.post(url, json=payload, headers=self._headers(api_key))
        response.raise_for_status()
        return extract_anthropic_text(response.json())


# Thin named subclasses preserve backward compatibility with existing imports
class OpenAIProvider(OpenAICompatibleProvider):
    provider_id = "openai"


class GoogleProvider(OpenAICompatibleProvider):
    provider_id = "google"


class QwenProvider(OpenAICompatibleProvider):
    provider_id = "qwen"


class DeepSeekProvider(OpenAICompatibleProvider):
    provider_id = "deepseek"


class ZhipuProvider(OpenAICompatibleProvider):
    provider_id = "zhipu"


class KimiProvider(OpenAICompatibleProvider):
    provider_id = "kimi"


class DoubaoProvider(OpenAICompatibleProvider):
    provider_id = "doubao"


class SiliconFlowProvider(OpenAICompatibleProvider):
    provider_id = "siliconflow"


class OpenRouterProvider(OpenAICompatibleProvider):
    provider_id = "openrouter"


class CustomOpenAICompatibleProvider(OpenAICompatibleProvider):
    provider_id = "openai_compatible"


# Provider registry keyed by canonical preset ID
PROVIDERS: Dict[str, type[BaseLLMProvider]] = {
    "openai": OpenAIProvider,
    "anthropic": AnthropicProvider,
    "google": GoogleProvider,
    "qwen": QwenProvider,
    "deepseek": DeepSeekProvider,
    "zhipu": ZhipuProvider,
    "kimi": KimiProvider,
    "doubao": DoubaoProvider,
    "siliconflow": SiliconFlowProvider,
    "openrouter": OpenRouterProvider,
    "openai_compatible": CustomOpenAICompatibleProvider,
}


class LLMService:
    """Handles LLM-based invoice parsing with multi-provider support."""

    def __init__(self):
        self._providers: Dict[str, BaseLLMProvider] = {}
        self._active_provider: Optional[BaseLLMProvider] = None

    def _get_provider(self, provider_name: str) -> Optional[BaseLLMProvider]:
        """Get or create a provider instance (resolving aliases automatically)."""
        canonical = resolve_provider_id(provider_name)
        if canonical not in self._providers and canonical in PROVIDERS:
            self._providers[canonical] = PROVIDERS[canonical]()
        return self._providers.get(canonical)

    @property
    def active_provider(self) -> Optional[BaseLLMProvider]:
        """Get the active LLM provider based on current settings."""
        provider_name = get_settings().get_active_llm_provider()
        if not provider_name:
            self._active_provider = None
            return None
        if self._active_provider is None or self._active_provider.get_provider_name() != provider_name:
            self._active_provider = self._get_provider(provider_name)
        return self._active_provider

    @property
    def is_available(self) -> bool:
        """Check if any LLM provider is available."""
        return get_settings().is_llm_configured()

    def get_configured_providers(self) -> list[str]:
        """Get list of configured canonical provider IDs."""
        configured = []
        for preset in PROVIDER_PRESETS:
            provider = self._get_provider(preset.id)
            if provider and provider.is_configured():
                configured.append(preset.id)
        return configured

    def get_active_provider_name(self) -> Optional[str]:
        """Get the canonical name of the active provider."""
        return get_settings().get_active_llm_provider()

    def supports_vision(self) -> bool:
        """Check if the active provider supports vision/image input."""
        provider = self.active_provider
        return provider.supports_vision() if provider else False

    def parse_invoice_from_image(
        self,
        image_data: bytes,
        mime_type: str = "image/png",
    ) -> Dict[str, Any]:
        """Parse invoice directly from image using vision capabilities."""
        if not self.is_available:
            logger.warning("No LLM provider configured, skipping vision parsing")
            return {}

        provider = self.active_provider
        if not provider:
            logger.warning("Failed to get active LLM provider")
            return {}

        if not provider.supports_vision():
            logger.warning(f"Provider {provider.get_provider_name()} does not support vision")
            return {}

        try:
            content = provider.vision_completion(
                INVOICE_VISION_SYSTEM_PROMPT,
                INVOICE_VISION_PROMPT,
                image_data,
                mime_type,
            )
            return self._parse_json_response(content, provider.get_provider_name())
        except json.JSONDecodeError as e:
            logger.error(f"Failed to parse LLM vision response as JSON: {e}")
            return {}
        except Exception as e:
            logger.error(f"LLM vision parsing failed ({provider.get_provider_name()}): {e}")
            return {}

    def _normalize_field_value(self, field_name: str, value: Any) -> Optional[str]:
        """Normalize and validate a single field value."""
        return normalize_field_value(field_name, value)

    def _parse_json_response(self, content: str, provider_name: str) -> Dict[str, Any]:
        """Parse JSON from LLM response with schema validation and data cleaning."""
        return parse_json_response(content, provider_name)


# Singleton instance
_llm_service: Optional[LLMService] = None


def get_llm_service() -> LLMService:
    """Get thread-safe LLMService singleton."""
    global _llm_service
    if _llm_service is None:
        with _llm_lock:
            if _llm_service is None:
                _llm_service = LLMService()
    return _llm_service


def reset_llm_service():
    """Reset the LLM service singleton and refresh module-level settings."""
    global _llm_service, settings
    with _llm_lock:
        _llm_service = None
        settings = get_settings()
