import os
import stat
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import app.config as config_module
from app.database import get_db
from app.main import mount_spa
from app.routers import health as health_router
from app.routers import settings as settings_router
from app.services.llm_service import reset_llm_service

_LLM_ENV_KEYS = (
    "INVOICE_ENV_FILE",
    "LLM_PROVIDER",
    "LLM_SUPPORTS_VISION",
    "LLM_CONFIG_TOKEN",
    "OPENAI_API_KEY",
    "OPENAI_MODEL",
    "OPENAI_BASE_URL",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_MODEL",
    "ANTHROPIC_BASE_URL",
    "GOOGLE_API_KEY",
    "GOOGLE_MODEL",
    "GOOGLE_BASE_URL",
    "QWEN_API_KEY",
    "QWEN_MODEL",
    "QWEN_BASE_URL",
    "DEEPSEEK_API_KEY",
    "DEEPSEEK_MODEL",
    "DEEPSEEK_BASE_URL",
    "ZHIPU_API_KEY",
    "ZHIPU_MODEL",
    "ZHIPU_BASE_URL",
    "KIMI_API_KEY",
    "KIMI_MODEL",
    "KIMI_BASE_URL",
    "DOUBAO_API_KEY",
    "DOUBAO_MODEL",
    "DOUBAO_BASE_URL",
    "SILICONFLOW_API_KEY",
    "SILICONFLOW_MODEL",
    "SILICONFLOW_BASE_URL",
    "OPENROUTER_API_KEY",
    "OPENROUTER_MODEL",
    "OPENROUTER_BASE_URL",
    "OPENAI_COMPATIBLE_API_KEY",
    "OPENAI_COMPATIBLE_MODEL",
    "OPENAI_COMPATIBLE_BASE_URL",
)


@pytest.fixture(autouse=True)
def _isolate_llm_env():
    """Snapshot and restore LLM-related env vars and caches around every test."""
    saved = {key: os.environ[key] for key in _LLM_ENV_KEYS if key in os.environ}
    for key in _LLM_ENV_KEYS:
        os.environ.pop(key, None)
    config_module.clear_settings_cache()
    reset_llm_service()
    try:
        yield
    finally:
        for key in _LLM_ENV_KEYS:
            os.environ.pop(key, None)
        for key, value in saved.items():
            os.environ[key] = value
        config_module.clear_settings_cache()
        reset_llm_service()


def test_settings_ignores_llm_config_token_and_unknown_keys(tmp_path: Path, monkeypatch):
    """Issue #13 regression: .env with LLM_CONFIG_TOKEN= and unknown keys must not crash."""
    env_file = tmp_path / ".env"
    env_file.write_text(
        "LLM_CONFIG_TOKEN=\nUNKNOWN_KEY=1\nOPENAI_MODEL=custom-model\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("INVOICE_ENV_FILE", str(env_file))
    config_module.clear_settings_cache()
    try:
        loaded = config_module.get_settings()
        assert loaded.llm_config_token == ""
        assert loaded.openai_model == "custom-model"
    finally:
        config_module.clear_settings_cache()


def test_settings_allows_missing_env_file(tmp_path: Path, monkeypatch):
    """Missing .env file must load cleanly with defaults."""
    missing_env = tmp_path / "does-not-exist" / ".env"
    monkeypatch.setenv("INVOICE_ENV_FILE", str(missing_env))
    config_module.clear_settings_cache()
    try:
        loaded = config_module.get_settings()
        assert loaded.llm_config_token == ""
        assert loaded.is_llm_configured() is False
    finally:
        config_module.clear_settings_cache()


def test_update_env_file_creates_parent_and_persists(tmp_path: Path, monkeypatch):
    """_update_env_file writes atomically with 0o600 permissions and no leftover .tmp files."""
    target_env = tmp_path / "nested" / "data" / ".env"
    monkeypatch.setenv("INVOICE_ENV_FILE", str(target_env))

    settings_router._update_env_file({"LLM_PROVIDER": "deepseek", "DEEPSEEK_API_KEY": "sk-test-1"})
    assert target_env.is_file()
    assert stat.S_IMODE(target_env.stat().st_mode) == 0o600
    assert list(target_env.parent.glob("*.tmp")) == []
    content = target_env.read_text(encoding="utf-8")
    assert "LLM_PROVIDER=deepseek" in content
    assert "DEEPSEEK_API_KEY=sk-test-1" in content

    # Loosen mode first, then verify update tightens back to 0o600 and preserves untouched keys
    os.chmod(target_env, 0o644)
    settings_router._update_env_file({"DEEPSEEK_API_KEY": "sk-test-2", "DEEPSEEK_MODEL": "deepseek-chat"})
    assert stat.S_IMODE(target_env.stat().st_mode) == 0o600
    assert list(target_env.parent.glob("*.tmp")) == []
    updated = target_env.read_text(encoding="utf-8")
    assert "LLM_PROVIDER=deepseek" in updated
    assert "DEEPSEEK_API_KEY=sk-test-2" in updated
    assert "sk-test-1" not in updated
    assert "DEEPSEEK_MODEL=deepseek-chat" in updated


def test_update_env_file_cleans_temp_file_on_replace_failure(tmp_path: Path, monkeypatch):
    """Failed atomic replace must remove temp file and leave existing .env intact."""
    target_env = tmp_path / ".env"
    target_env.write_text("LLM_PROVIDER=openai\n", encoding="utf-8")
    monkeypatch.setenv("INVOICE_ENV_FILE", str(target_env))

    def _boom(_src, _dst):
        raise OSError("simulated replace failure")

    monkeypatch.setattr(os, "replace", _boom)

    with pytest.raises(OSError, match="simulated replace failure"):
        settings_router._update_env_file({"LLM_PROVIDER": "deepseek"})

    assert target_env.read_text(encoding="utf-8") == "LLM_PROVIDER=openai\n"
    assert list(tmp_path.glob("*.tmp")) == []


def test_configure_llm_enforces_token_from_env_file(tmp_path: Path, monkeypatch):
    """Admin token loaded from INVOICE_ENV_FILE must be enforced by configure_llm."""
    env_file = tmp_path / "data" / ".env"
    env_file.parent.mkdir(parents=True, exist_ok=True)
    env_file.write_text("LLM_CONFIG_TOKEN=secret-from-file\n", encoding="utf-8")
    monkeypatch.setenv("INVOICE_ENV_FILE", str(env_file))
    config_module.clear_settings_cache()
    reset_llm_service()

    test_app = FastAPI()
    test_app.include_router(settings_router.router, prefix="/api/settings")
    client = TestClient(test_app)

    payload = {
        "provider": "deepseek",
        "api_key": "sk-dummy-key",
        "model": "deepseek-chat",
    }

    # Missing token -> 401
    resp_missing = client.post("/api/settings/llm/configure", json=payload)
    assert resp_missing.status_code == 401

    # Wrong token -> 401
    resp_wrong = client.post(
        "/api/settings/llm/configure",
        json=payload,
        headers={"X-LLM-Config-Token": "wrong-token"},
    )
    assert resp_wrong.status_code == 401

    # Correct token -> 200 and persisted to INVOICE_ENV_FILE
    resp_ok = client.post(
        "/api/settings/llm/configure",
        json=payload,
        headers={"X-LLM-Config-Token": "secret-from-file"},
    )
    assert resp_ok.status_code == 200
    assert resp_ok.json()["success"] is True

    persisted = env_file.read_text(encoding="utf-8")
    assert "LLM_PROVIDER=deepseek" in persisted
    assert "DEEPSEEK_API_KEY=sk-dummy-key" in persisted


@pytest.mark.parametrize(
    "field,malicious_value",
    [
        ("api_key", "sk-valid\nLLM_CONFIG_TOKEN=evil"),
        ("api_key", "sk-valid\rLLM_CONFIG_TOKEN=evil"),
        ("model", "deepseek-chat\nLLM_CONFIG_TOKEN=evil"),
        ("base_url", "https://api.example.com/v1\r\nLLM_CONFIG_TOKEN=evil"),
        ("provider", "deepseek\nLLM_CONFIG_TOKEN=evil"),
    ],
)
def test_configure_llm_rejects_newline_injection(
    tmp_path: Path,
    monkeypatch,
    field: str,
    malicious_value: str,
):
    """Newlines in any config field must be rejected with 400 before mutating env or .env."""
    env_file = tmp_path / ".env"
    original_content = "LLM_CONFIG_TOKEN=real-secret\n"
    env_file.write_text(original_content, encoding="utf-8")
    monkeypatch.setenv("INVOICE_ENV_FILE", str(env_file))
    config_module.clear_settings_cache()
    reset_llm_service()

    test_app = FastAPI()
    test_app.include_router(settings_router.router, prefix="/api/settings")
    client = TestClient(test_app)

    payload = {
        "provider": "deepseek",
        "api_key": "sk-safe-key",
        "model": "deepseek-chat",
        "base_url": "https://api.deepseek.com",
    }
    payload[field] = malicious_value

    resp = client.post(
        "/api/settings/llm/configure",
        json=payload,
        headers={"X-LLM-Config-Token": "real-secret"},
    )
    assert resp.status_code == 400
    assert resp.json()["detail"] == "配置项不能包含换行符"
    assert env_file.read_text(encoding="utf-8") == original_content
    assert "DEEPSEEK_API_KEY" not in os.environ
    assert "LLM_PROVIDER" not in os.environ


def test_env_var_overrides_env_file_for_llm_config_token(tmp_path: Path, monkeypatch):
    """Process env LLM_CONFIG_TOKEN must take precedence over .env file."""
    env_file = tmp_path / ".env"
    env_file.write_text("LLM_CONFIG_TOKEN=from-file\n", encoding="utf-8")
    monkeypatch.setenv("INVOICE_ENV_FILE", str(env_file))
    monkeypatch.setenv("LLM_CONFIG_TOKEN", "from-env")
    config_module.clear_settings_cache()
    reset_llm_service()

    assert config_module.get_settings().llm_config_token == "from-env"

    test_app = FastAPI()
    test_app.include_router(settings_router.router, prefix="/api/settings")
    client = TestClient(test_app)

    payload = {
        "provider": "deepseek",
        "api_key": "sk-env-precedence",
        "model": "deepseek-chat",
    }

    resp_file_token = client.post(
        "/api/settings/llm/configure",
        json=payload,
        headers={"X-LLM-Config-Token": "from-file"},
    )
    assert resp_file_token.status_code == 401

    resp_env_token = client.post(
        "/api/settings/llm/configure",
        json=payload,
        headers={"X-LLM-Config-Token": "from-env"},
    )
    assert resp_env_token.status_code == 200
    assert resp_env_token.json()["success"] is True


@pytest.mark.parametrize(
    "path,expected_statuses,expected_snippet,forbidden_snippet",
    [
        ("/api", {404}, None, "SPA_INDEX"),
        ("/api/not-exist", {404}, None, "SPA_INDEX"),
        ("/docs", {200}, "swagger-ui", None),
        ("/assets/app.js", {200}, "spa-app", None),
        ("/favicon.ico", {200}, "ICONDATA", None),
        ("/invoices/123", {200}, "SPA_INDEX", None),
        ("/../static2/secret.txt", {200, 404}, None, "secret"),
        ("/%2e%2e/static2/secret.txt", {200, 404}, None, "secret"),
        ("/leak.txt", {200, 404}, None, "secret"),
        ("/%00", {404}, None, None),
    ],
)
def test_spa_static_routing_and_security(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    path: str,
    expected_statuses: set[int],
    expected_snippet: str | None,
    forbidden_snippet: str | None,
):
    """SPA mount must preserve /api 404 & /docs 200, block traversal/symlink leaks, and never 500 on null byte."""
    static_dir = tmp_path / "static"
    assets_dir = static_dir / "assets"
    assets_dir.mkdir(parents=True)
    (static_dir / "index.html").write_text("<html><body>SPA_INDEX</body></html>", encoding="utf-8")
    (assets_dir / "app.js").write_text("console.log('spa-app');", encoding="utf-8")
    (static_dir / "favicon.ico").write_bytes(b"ICONDATA")

    # Sibling directory with prefix collision (static2)
    sibling_dir = tmp_path / "static2"
    sibling_dir.mkdir()
    (sibling_dir / "secret.txt").write_text("top-secret-sibling", encoding="utf-8")

    # Symlink inside static/ pointing outside tmp_path
    outside_dir = tmp_path_factory.mktemp("outside_secret")
    outside_secret = outside_dir / "secret.txt"
    outside_secret.write_text("top-secret-symlink", encoding="utf-8")
    (static_dir / "leak.txt").symlink_to(outside_secret)

    test_app = FastAPI()
    mount_spa(test_app, static_dir)
    client = TestClient(test_app, raise_server_exceptions=False)

    resp = client.get(path)
    assert resp.status_code in expected_statuses
    assert resp.status_code != 500
    if expected_snippet is not None:
        assert expected_snippet in resp.text
    if forbidden_snippet is not None:
        assert forbidden_snippet.lower() not in resp.text.lower()


def test_health_returns_503_when_db_unavailable():
    """Health check must return 503 with preserved JSON structure when DB fails."""
    test_app = FastAPI()
    test_app.include_router(health_router.router, prefix="/api")

    class FailingSession:
        async def execute(self, _stmt):
            raise RuntimeError("postgresql://secret_user@internal-db:5432/invoice_db connection refused")

    class HealthySession:
        async def execute(self, _stmt):
            return 1

    async def override_failing_db():
        yield FailingSession()

    async def override_healthy_db():
        yield HealthySession()

    test_app.dependency_overrides[get_db] = override_failing_db
    client = TestClient(test_app)
    resp_fail = client.get("/api/health")
    assert resp_fail.status_code == 503
    body_fail = resp_fail.json()
    assert body_fail["status"] == "unhealthy"
    assert body_fail["database"] == "unhealthy: database unavailable"
    assert "secret_user" not in resp_fail.text
    assert "internal-db" not in resp_fail.text
    assert body_fail["database"].startswith("unhealthy:")
    assert body_fail["service"] == "发票管理系统"

    test_app.dependency_overrides[get_db] = override_healthy_db
    resp_ok = client.get("/api/health")
    assert resp_ok.status_code == 200
    body_ok = resp_ok.json()
    assert body_ok == {
        "status": "ok",
        "database": "healthy",
        "service": "发票管理系统",
    }
