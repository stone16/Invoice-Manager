import os
from functools import lru_cache
from typing import Any, Optional

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.services.provider_presets import (
    PRESET_BY_ID,
    PROVIDER_PRESETS,
    resolve_provider_id,
)


def get_env_file_path() -> str:
    """Return the configured .env file path (defaults to '.env')."""
    return os.getenv("INVOICE_ENV_FILE") or ".env"


ENV_FILE = get_env_file_path()


class Settings(BaseSettings):
    # Database
    database_url: str = "postgresql+asyncpg://postgres:postgres@db:5432/invoice_db"

    public_base_url: str = ""

    # OIDC client secret is read directly from the process environment.
    oidc_enabled: bool = False
    oidc_issuer: str = ""
    oidc_client_id: str = ""
    oidc_scopes: str = "openid profile email"
    oidc_groups_claim: str = "groups"
    oidc_admin_groups: str = ""
    oidc_bookkeeper_groups: str = ""
    oidc_viewer_groups: str = ""
    oidc_id_token_algs: str = "RS256"
    oidc_discovery_url: str = ""

    # LLM Provider Configuration
    # Supported canonical providers:
    # openai, anthropic, google, qwen, deepseek, zhipu, kimi, doubao, siliconflow, openrouter, openai_compatible
    # Legacy aliases (gemini, claude, custom, etc.) are resolved automatically.
    llm_provider: str = ""  # Active provider (empty = not configured)

    # Explicit vision override; None = infer from preset/model defaults
    llm_supports_vision: Optional[bool] = None

    # Optional admin token for /api/settings/llm/configure
    llm_config_token: str = ""

    # OpenAI
    openai_api_key: str = ""
    openai_model: str = "gpt-4o-mini"
    openai_base_url: str = ""  # Custom base URL (empty = official https://api.openai.com/v1)

    # Anthropic (Claude)
    anthropic_api_key: str = ""
    anthropic_model: str = "claude-sonnet-4-20250514"
    anthropic_base_url: str = "https://api.anthropic.com/v1"

    # Google (Gemini via official OpenAI-compatible endpoint)
    google_api_key: str = ""
    google_model: str = "gemini-2.5-flash"
    google_base_url: str = "https://generativelanguage.googleapis.com/v1beta/openai/"

    # Qwen (Alibaba DashScope)
    qwen_api_key: str = ""
    qwen_model: str = "qwen-vl-plus"
    qwen_base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"

    # DeepSeek
    deepseek_api_key: str = ""
    deepseek_model: str = "deepseek-chat"
    deepseek_base_url: str = "https://api.deepseek.com/v1"

    # Zhipu (GLM)
    zhipu_api_key: str = ""
    zhipu_model: str = "glm-4v-plus"
    zhipu_base_url: str = "https://open.bigmodel.cn/api/paas/v4"

    # Kimi / Moonshot
    kimi_api_key: str = ""
    kimi_model: str = "moonshot-v1-8k-vision-preview"
    kimi_base_url: str = "https://api.moonshot.cn/v1"

    # Doubao (Volcengine Ark)
    doubao_api_key: str = ""
    doubao_model: str = "doubao-1-5-vision-pro-32k-250115"
    doubao_base_url: str = "https://ark.cn-beijing.volces.com/api/v3"

    # SiliconFlow
    siliconflow_api_key: str = ""
    siliconflow_model: str = "Qwen/Qwen2.5-VL-72B-Instruct"
    siliconflow_base_url: str = "https://api.siliconflow.cn/v1"

    # OpenRouter
    openrouter_api_key: str = ""
    openrouter_model: str = "openai/gpt-4o-mini"
    openrouter_base_url: str = "https://openrouter.ai/api/v1"

    # Custom OpenAI-compatible / Aggregator endpoint
    openai_compatible_api_key: str = ""
    openai_compatible_model: str = ""
    openai_compatible_base_url: str = ""

    # File upload
    max_file_size: int = 10 * 1024 * 1024  # 10MB
    allowed_extensions: list[str] = ["pdf", "jpg", "jpeg", "png", "ofd", "xml", "zip"]

    # Administrator history imports. The volume probe must point at the DB filesystem.
    history_enabled: bool = False
    history_root: str = ""
    history_db_volume: str = ""
    history_daily_bytes: int = 256 * 1024 * 1024
    history_staging_bytes: int = 128 * 1024 * 1024
    history_destination: str = Field("", pattern=r"^[a-zA-Z0-9_.-]{0,64}$")

    # Reimbursement bundle export safety limits
    reimbursement_export_max_items: int = 200
    reimbursement_export_max_bytes: int = 200 * 1024 * 1024  # 200MB

    # Parallel processing settings
    # Separate pools for OCR and LLM to maximize throughput
    # OCR is CPU-bound (image processing), limit based on available cores
    # LLM is I/O-bound (API calls), can handle more concurrent requests
    ocr_max_workers: int = 8   # CPU-bound: ~2x typical core count
    llm_max_workers: int = 15  # I/O-bound: limited by API rate limits

    # App
    debug: bool = True

    model_config = SettingsConfigDict(env_file=ENV_FILE, extra="ignore")

    @field_validator("llm_supports_vision", mode="before")
    @classmethod
    def _parse_optional_bool(cls, value: Any) -> Optional[bool]:
        if value is None:
            return None
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            cleaned = value.strip().lower()
            if cleaned == "":
                return None
            if cleaned in ("true", "1", "yes", "on"):
                return True
            if cleaned in ("false", "0", "no", "off"):
                return False
        return value

    def get_provider_credentials(self, provider_id: str) -> tuple[str, str, str]:
        """Return ``(api_key, model, base_url)`` for a canonical provider ID or alias."""
        canonical = resolve_provider_id(provider_id)
        preset = PRESET_BY_ID.get(canonical)
        attr_map: dict[str, tuple[str, str, str]] = {
            "openai": (self.openai_api_key, self.openai_model, self.openai_base_url),
            "anthropic": (self.anthropic_api_key, self.anthropic_model, self.anthropic_base_url),
            "google": (self.google_api_key, self.google_model, self.google_base_url),
            "qwen": (self.qwen_api_key, self.qwen_model, self.qwen_base_url),
            "deepseek": (self.deepseek_api_key, self.deepseek_model, self.deepseek_base_url),
            "zhipu": (self.zhipu_api_key, self.zhipu_model, self.zhipu_base_url),
            "kimi": (self.kimi_api_key, self.kimi_model, self.kimi_base_url),
            "doubao": (self.doubao_api_key, self.doubao_model, self.doubao_base_url),
            "siliconflow": (
                self.siliconflow_api_key,
                self.siliconflow_model,
                self.siliconflow_base_url,
            ),
            "openrouter": (
                self.openrouter_api_key,
                self.openrouter_model,
                self.openrouter_base_url,
            ),
            "openai_compatible": (
                self.openai_compatible_api_key,
                self.openai_compatible_model,
                self.openai_compatible_base_url,
            ),
        }
        api_key, model, base_url = attr_map.get(canonical, ("", "", ""))
        if preset is not None:
            if not model:
                model = preset.default_model
            if not base_url:
                base_url = preset.base_url
        return api_key, model, base_url

    def is_provider_configured(self, provider_id: str) -> bool:
        """Return True if the specified provider has required credentials configured."""
        canonical = resolve_provider_id(provider_id)
        api_key, _model, base_url = self.get_provider_credentials(canonical)
        if not api_key.strip():
            return False
        if canonical == "openai_compatible":
            return bool(base_url.strip())
        return True

    def get_active_llm_provider(self) -> Optional[str]:
        """Get the canonical active LLM provider based on configuration."""
        if self.llm_provider:
            resolved = resolve_provider_id(self.llm_provider)
            if resolved in ("ocr_only", "none", "off", "disabled"):
                return None
            return resolved

        # Auto-detect based on available API keys (preserve historical priority order first)
        priority_order = (
            "openai",
            "anthropic",
            "google",
            "qwen",
            "deepseek",
            "zhipu",
            *(p.id for p in PROVIDER_PRESETS if p.id not in {
                "openai", "anthropic", "google", "qwen", "deepseek", "zhipu"
            }),
        )
        for provider_id in priority_order:
            if self.is_provider_configured(provider_id):
                return provider_id

        return None

    def is_llm_configured(self) -> bool:
        """Check if any LLM provider is configured."""
        active = self.get_active_llm_provider()
        if not active:
            return False
        return self.is_provider_configured(active)


@lru_cache
def get_settings() -> Settings:
    return Settings(_env_file=get_env_file_path())


def clear_settings_cache():
    """Clear the settings cache to reload from environment."""
    get_settings.cache_clear()
