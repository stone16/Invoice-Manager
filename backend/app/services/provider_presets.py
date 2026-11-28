"""Static LLM provider presets and backward-compatible alias mapping.

Single source of truth for provider endpoints, recommended models, protocol types,
default vision capability, and the optional ``recommended`` slot (currently all False).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, Optional

ProviderCategory = Literal["recommended", "domestic", "global", "custom"]
ProviderProtocol = Literal["openai_compatible", "anthropic"]


@dataclass(frozen=True)
class ProviderPreset:
    """Static definition of an LLM provider preset."""

    id: str
    name: str
    category: ProviderCategory
    protocol: ProviderProtocol
    base_url: str
    docs_url: str
    default_model: str
    models: tuple[dict[str, Any], ...]
    supports_vision: bool
    recommended: bool = False
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "category": self.category,
            "protocol": self.protocol,
            "base_url": self.base_url,
            "docs_url": self.docs_url,
            "default_model": self.default_model,
            "models": [dict(m) for m in self.models],
            "supports_vision": self.supports_vision,
            "recommended": self.recommended,
            "description": self.description,
        }


# Single static preset registry.
# NOTE: ``recommended`` MUST remain False for all entries until a recommended gateway is launched.
PROVIDER_PRESETS: tuple[ProviderPreset, ...] = (
    # --- Domestic (国内常用) ---
    ProviderPreset(
        id="qwen",
        name="通义千问 DashScope",
        category="domestic",
        protocol="openai_compatible",
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        docs_url="https://dashscope.console.aliyun.com/",
        default_model="qwen-vl-plus",
        models=(
            {"id": "qwen-vl-plus", "name": "Qwen VL Plus (视觉推荐)", "vision": True},
            {"id": "qwen-vl-max", "name": "Qwen VL Max (视觉旗舰)", "vision": True},
            {"id": "qwen2.5-vl-72b-instruct", "name": "Qwen 2.5 VL 72B", "vision": True},
            {"id": "qwen-plus", "name": "Qwen Plus (文本)", "vision": False},
            {"id": "qwen-turbo", "name": "Qwen Turbo (文本)", "vision": False},
        ),
        supports_vision=True,
        recommended=False,
        description="阿里云百炼 OpenAI 兼容接口，中文发票视觉识别稳定",
    ),
    ProviderPreset(
        id="deepseek",
        name="DeepSeek",
        category="domestic",
        protocol="openai_compatible",
        base_url="https://api.deepseek.com/v1",
        docs_url="https://platform.deepseek.com/",
        default_model="deepseek-chat",
        models=(
            {"id": "deepseek-chat", "name": "DeepSeek Chat (文本)", "vision": False},
            {"id": "deepseek-reasoner", "name": "DeepSeek Reasoner (文本)", "vision": False},
        ),
        supports_vision=False,
        recommended=False,
        description="官方 API 默认为纯文本模型（视觉开关默认关闭）",
    ),
    ProviderPreset(
        id="zhipu",
        name="智谱 GLM",
        category="domestic",
        protocol="openai_compatible",
        base_url="https://open.bigmodel.cn/api/paas/v4",
        docs_url="https://open.bigmodel.cn/",
        default_model="glm-4v-plus",
        models=(
            {"id": "glm-4v-plus", "name": "GLM-4V Plus (视觉推荐)", "vision": True},
            {"id": "glm-4v-flash", "name": "GLM-4V Flash (视觉免费/快速)", "vision": True},
            {"id": "glm-4.5v", "name": "GLM-4.5V (视觉)", "vision": True},
            {"id": "glm-4-flash", "name": "GLM-4 Flash (文本)", "vision": False},
            {"id": "glm-4-plus", "name": "GLM-4 Plus (文本)", "vision": False},
        ),
        supports_vision=True,
        recommended=False,
        description="智谱开放平台 OpenAI 兼容端点，支持 GLM-4V 视觉系列",
    ),
    ProviderPreset(
        id="kimi",
        name="Kimi / Moonshot",
        category="domestic",
        protocol="openai_compatible",
        base_url="https://api.moonshot.cn/v1",
        docs_url="https://platform.moonshot.cn/",
        default_model="moonshot-v1-8k-vision-preview",
        models=(
            {"id": "moonshot-v1-8k-vision-preview", "name": "Moonshot v1 8K Vision", "vision": True},
            {"id": "moonshot-v1-32k-vision-preview", "name": "Moonshot v1 32K Vision", "vision": True},
            {"id": "kimi-latest", "name": "Kimi Latest (视觉)", "vision": True},
            {"id": "moonshot-v1-8k", "name": "Moonshot v1 8K (文本)", "vision": False},
        ),
        supports_vision=True,
        recommended=False,
        description="月之暗面开放平台 OpenAI 兼容端点",
    ),
    ProviderPreset(
        id="doubao",
        name="火山方舟豆包",
        category="domestic",
        protocol="openai_compatible",
        base_url="https://ark.cn-beijing.volces.com/api/v3",
        docs_url="https://console.volcengine.com/ark",
        default_model="doubao-1-5-vision-pro-32k-250115",
        models=(
            {"id": "doubao-1-5-vision-pro-32k-250115", "name": "豆包 1.5 Vision Pro", "vision": True},
            {"id": "doubao-1-5-pro-32k-250115", "name": "豆包 1.5 Pro (文本)", "vision": False},
        ),
        supports_vision=True,
        recommended=False,
        description="火山方舟 OpenAI 兼容端点（也可填写推理接入点 ID）",
    ),
    ProviderPreset(
        id="siliconflow",
        name="硅基流动 SiliconFlow",
        category="domestic",
        protocol="openai_compatible",
        base_url="https://api.siliconflow.cn/v1",
        docs_url="https://cloud.siliconflow.cn/",
        default_model="Qwen/Qwen2.5-VL-72B-Instruct",
        models=(
            {"id": "Qwen/Qwen2.5-VL-72B-Instruct", "name": "Qwen 2.5 VL 72B (视觉)", "vision": True},
            {"id": "Qwen/Qwen2.5-VL-32B-Instruct", "name": "Qwen 2.5 VL 32B (视觉)", "vision": True},
            {"id": "deepseek-ai/DeepSeek-V3", "name": "DeepSeek-V3 (文本)", "vision": False},
        ),
        supports_vision=True,
        recommended=False,
        description="国内多模型托管平台，支持主流开源视觉模型",
    ),
    # --- Global (海外) ---
    ProviderPreset(
        id="openai",
        name="OpenAI (GPT)",
        category="global",
        protocol="openai_compatible",
        base_url="https://api.openai.com/v1",
        docs_url="https://platform.openai.com/api-keys",
        default_model="gpt-4o-mini",
        models=(
            {"id": "gpt-4o-mini", "name": "GPT-4o Mini (视觉推荐)", "vision": True},
            {"id": "gpt-4o", "name": "GPT-4o (视觉)", "vision": True},
            {"id": "gpt-4.1-mini", "name": "GPT-4.1 Mini (视觉)", "vision": True},
            {"id": "gpt-4.1", "name": "GPT-4.1 (视觉)", "vision": True},
        ),
        supports_vision=True,
        recommended=False,
        description="OpenAI 官方接口",
    ),
    ProviderPreset(
        id="openrouter",
        name="OpenRouter",
        category="global",
        protocol="openai_compatible",
        base_url="https://openrouter.ai/api/v1",
        docs_url="https://openrouter.ai/keys",
        default_model="openai/gpt-4o-mini",
        models=(
            {"id": "openai/gpt-4o-mini", "name": "OpenAI GPT-4o Mini", "vision": True},
            {"id": "openai/gpt-4o", "name": "OpenAI GPT-4o", "vision": True},
            {"id": "anthropic/claude-sonnet-4", "name": "Anthropic Claude Sonnet 4", "vision": True},
            {"id": "google/gemini-2.5-flash", "name": "Google Gemini 2.5 Flash", "vision": True},
        ),
        supports_vision=True,
        recommended=False,
        description="海外多模型聚合网关，使用 vendor/model 格式",
    ),
    ProviderPreset(
        id="google",
        name="Google Gemini",
        category="global",
        protocol="openai_compatible",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
        docs_url="https://aistudio.google.com/apikey",
        default_model="gemini-2.5-flash",
        models=(
            {"id": "gemini-2.5-flash", "name": "Gemini 2.5 Flash (视觉推荐)", "vision": True},
            {"id": "gemini-2.0-flash", "name": "Gemini 2.0 Flash (视觉)", "vision": True},
            {"id": "gemini-1.5-pro", "name": "Gemini 1.5 Pro (视觉)", "vision": True},
            {"id": "gemini-1.5-flash", "name": "Gemini 1.5 Flash (视觉)", "vision": True},
        ),
        supports_vision=True,
        recommended=False,
        description="通过 Google 官方 OpenAI 兼容端点访问，无需额外 SDK",
    ),
    ProviderPreset(
        id="anthropic",
        name="Anthropic Claude",
        category="global",
        protocol="anthropic",
        base_url="https://api.anthropic.com/v1",
        docs_url="https://console.anthropic.com/",
        default_model="claude-sonnet-4-20250514",
        models=(
            {"id": "claude-sonnet-4-20250514", "name": "Claude Sonnet 4 (视觉)", "vision": True},
            {"id": "claude-3-5-sonnet-20241022", "name": "Claude 3.5 Sonnet (视觉)", "vision": True},
            {"id": "claude-3-5-haiku-20241022", "name": "Claude 3.5 Haiku (视觉)", "vision": True},
        ),
        supports_vision=True,
        recommended=False,
        description="通过原生 Anthropic REST API 直接调用，无需额外 SDK",
    ),
    # --- Custom (自定义) ---
    ProviderPreset(
        id="openai_compatible",
        name="自定义 OpenAI 兼容 / 聚合服务",
        category="custom",
        protocol="openai_compatible",
        base_url="",
        docs_url="",
        default_model="",
        models=(),
        supports_vision=True,
        recommended=False,
        description="适用于任意兼容 OpenAI Chat Completions 的自建或第三方聚合服务",
    ),
)

PRESET_BY_ID: dict[str, ProviderPreset] = {preset.id: preset for preset in PROVIDER_PRESETS}

# Backward-compatible provider ID aliases
PROVIDER_ALIASES: dict[str, str] = {
    "gemini": "google",
    "claude": "anthropic",
    "dashscope": "qwen",
    "moonshot": "kimi",
    "ark": "doubao",
    "volcengine": "doubao",
    "custom": "openai_compatible",
}

# Mapping from canonical provider ID to (API_KEY_ENV, MODEL_ENV, BASE_URL_ENV)
PROVIDER_ENV_VARS: dict[str, tuple[str, str, str]] = {
    "openai": ("OPENAI_API_KEY", "OPENAI_MODEL", "OPENAI_BASE_URL"),
    "anthropic": ("ANTHROPIC_API_KEY", "ANTHROPIC_MODEL", "ANTHROPIC_BASE_URL"),
    "google": ("GOOGLE_API_KEY", "GOOGLE_MODEL", "GOOGLE_BASE_URL"),
    "qwen": ("QWEN_API_KEY", "QWEN_MODEL", "QWEN_BASE_URL"),
    "deepseek": ("DEEPSEEK_API_KEY", "DEEPSEEK_MODEL", "DEEPSEEK_BASE_URL"),
    "zhipu": ("ZHIPU_API_KEY", "ZHIPU_MODEL", "ZHIPU_BASE_URL"),
    "kimi": ("KIMI_API_KEY", "KIMI_MODEL", "KIMI_BASE_URL"),
    "doubao": ("DOUBAO_API_KEY", "DOUBAO_MODEL", "DOUBAO_BASE_URL"),
    "siliconflow": ("SILICONFLOW_API_KEY", "SILICONFLOW_MODEL", "SILICONFLOW_BASE_URL"),
    "openrouter": ("OPENROUTER_API_KEY", "OPENROUTER_MODEL", "OPENROUTER_BASE_URL"),
    "openai_compatible": (
        "OPENAI_COMPATIBLE_API_KEY",
        "OPENAI_COMPATIBLE_MODEL",
        "OPENAI_COMPATIBLE_BASE_URL",
    ),
}


def resolve_provider_id(provider: str) -> str:
    """Resolve legacy or alias provider IDs to canonical preset IDs."""
    key = provider.strip().lower()
    return PROVIDER_ALIASES.get(key, key)


def get_preset(provider: str) -> Optional[ProviderPreset]:
    """Return the static preset for a provider ID or alias, or None if unknown."""
    return PRESET_BY_ID.get(resolve_provider_id(provider))


def list_presets() -> list[dict[str, Any]]:
    """Return all static presets serialized as dictionaries."""
    return [preset.to_dict() for preset in PROVIDER_PRESETS]
