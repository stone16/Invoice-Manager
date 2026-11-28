import importlib
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

import app.config as config_module
from app.database import get_db
from app.routers import health as health_router
from app.routers import settings as settings_router
from app.services.llm_service import reset_llm_service


def _clear_llm_env(monkeypatch):
    for key in (
        "LLM_PROVIDER",
        "LLM_CONFIG_TOKEN",
        "OPENAI_API_KEY",
        "OPENAI_MODEL",
        "OPENAI_BASE_URL",
        "DEEPSEEK_API_KEY",
        "DEEPSEEK_MODEL",
        "DEEPSEEK_BASE_URL",
    ):
        monkeypatch.delenv(key, raising=False)


def test_settings_ignores_llm_config_token_and_unknown_keys(tmp_path: Path, monkeypatch):
    """Issue #13 regression: .env with LLM_CONFIG_TOKEN= and unknown keys must not crash."""
    _clear_llm_env(monkeypatch)
    env_file = tmp_path / ".env"
    env_file.write_text(
        "LLM_CONFIG_TOKEN=\nUNKNOWN_KEY=1\nOPENAI_MODEL=custom-model\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("INVOICE_ENV_FILE", str(env_file))

    reloaded = importlib.reload(config_module)
    reloaded.clear_settings_cache()
    try:
        loaded = reloaded.get_settings()
        assert loaded.llm_config_token == ""
        assert loaded.openai_model == "custom-model"
    finally:
        reloaded.clear_settings_cache()


def test_settings_allows_missing_env_file(tmp_path: Path, monkeypatch):
    """Missing .env file must load cleanly with defaults."""
    _clear_llm_env(monkeypatch)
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
    """_update_env_file writes to INVOICE_ENV_FILE and auto-creates missing parent directories."""
    _clear_llm_env(monkeypatch)
    target_env = tmp_path / "nested" / "data" / ".env"
    monkeypatch.setenv("INVOICE_ENV_FILE", str(target_env))

    settings_router._update_env_file({"LLM_PROVIDER": "deepseek", "DEEPSEEK_API_KEY": "sk-test-1"})
    assert target_env.is_file()
    content = target_env.read_text(encoding="utf-8")
    assert "LLM_PROVIDER=deepseek" in content
    assert "DEEPSEEK_API_KEY=sk-test-1" in content

    # Update existing key and append another while preserving untouched keys
    settings_router._update_env_file({"DEEPSEEK_API_KEY": "sk-test-2", "DEEPSEEK_MODEL": "deepseek-chat"})
    updated = target_env.read_text(encoding="utf-8")
    assert "LLM_PROVIDER=deepseek" in updated
    assert "DEEPSEEK_API_KEY=sk-test-2" in updated
    assert "sk-test-1" not in updated
    assert "DEEPSEEK_MODEL=deepseek-chat" in updated


def test_configure_llm_enforces_token_from_env_file(tmp_path: Path, monkeypatch):
    """Admin token loaded from INVOICE_ENV_FILE must be enforced by configure_llm."""
    _clear_llm_env(monkeypatch)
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

    try:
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
    finally:
        # Clean up os.environ mutations made by configure_llm
        _clear_llm_env(monkeypatch)
        config_module.clear_settings_cache()
        reset_llm_service()


def test_health_returns_503_when_db_unavailable():
    """Health check must return 503 with preserved JSON structure when DB fails."""
    test_app = FastAPI()
    test_app.include_router(health_router.router, prefix="/api")

    class FailingSession:
        async def execute(self, _stmt):
            raise RuntimeError("connection refused")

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
