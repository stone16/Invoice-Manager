import os
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi.testclient import TestClient

from app import main
from app.config import Settings
from app.services.oidc_config import OidcConfigError, check_discovery, fetch_discovery, validate_oidc_settings

PRODUCTION = {
    "public_base_url": "https://invoice.example.test",
    "oidc_enabled": True,
    "oidc_issuer": "https://idp.example.test/realms/demo",
    "oidc_client_id": "invoice-manager",
    "oidc_admin_groups": "/admins",
}
DEVELOPMENT = {
    **PRODUCTION,
    "public_base_url": "http://localhost:15173",
    "oidc_issuer": "http://localhost:8180/realms/demo",
}
SPLIT_DISCOVERY = "http://keycloak:8080/realms/demo/.well-known/openid-configuration"
METADATA = {
    "issuer": PRODUCTION["oidc_issuer"],
    "authorization_endpoint": "https://idp.example.test/auth",
    "token_endpoint": "https://idp.example.test/token",
    "jwks_uri": "https://idp.example.test/certs",
    "code_challenge_methods_supported": ["plain", "S256"],
}


@pytest.fixture(autouse=True)
def synthetic_secret(monkeypatch):
    # The tests also run inside a configured development Compose service.
    for variable in list(os.environ):
        if variable.upper().startswith("OIDC_"):
            monkeypatch.delenv(variable)
    monkeypatch.setenv("OIDC_CLIENT_SECRET", "synthetic-only")


@pytest.mark.parametrize("override,field,reason", [
    ({"oidc_issuer": "http://idp.example.test/realms/demo"}, "OIDC_ISSUER", "issuer_not_https"),
    ({"oidc_id_token_algs": "RS256,none"}, "OIDC_ID_TOKEN_ALGS", "alg_not_allowed"),
    ({"oidc_id_token_algs": "HS256"}, "OIDC_ID_TOKEN_ALGS", "alg_not_allowed"),
    ({"oidc_admin_groups": " , "}, "OIDC_ADMIN_GROUPS", "no_group_mapping"),
    ({"oidc_discovery_url": SPLIT_DISCOVERY}, "OIDC_DISCOVERY_URL", "development_only"),

])
def test_unsafe_settings_fail_closed(override, field, reason):
    settings = Settings(_env_file=None, **{**PRODUCTION, **override})
    with pytest.raises(OidcConfigError, match=field) as exc:
        validate_oidc_settings(settings)
    assert exc.value.reason == reason


@pytest.mark.parametrize("override,field", [
    ({"public_base_url": "http://localhost"}, "PUBLIC_BASE_URL"),
    ({"public_base_url": "http://localhost@invoice.example.test:8080"}, "PUBLIC_BASE_URL"),
    ({"oidc_issuer": "http://idp.example.test/realms/demo"}, "OIDC_ISSUER"),
    ({"oidc_issuer": "http://localhost:8180/realms/demo?secret=value"}, "OIDC_ISSUER"),
    ({"oidc_discovery_url": SPLIT_DISCOVERY.replace(":8080", ":8081")}, "OIDC_DISCOVERY_URL"),
    ({"oidc_discovery_url": SPLIT_DISCOVERY.replace("/demo/", "/other/")}, "OIDC_DISCOVERY_URL"),
    ({"oidc_discovery_url": SPLIT_DISCOVERY.replace("keycloak", "elsewhere")}, "OIDC_DISCOVERY_URL"),
    ({"oidc_client_id": ""}, "OIDC_CLIENT_ID"),
    ({"oidc_scopes": "profile email"}, "OIDC_SCOPES"),
    ({"oidc_groups_claim": ""}, "OIDC_GROUPS_CLAIM"),
])
def test_development_requires_explicit_safe_settings(override, field):
    with pytest.raises(OidcConfigError, match=field):
        validate_oidc_settings(Settings(_env_file=None, **{**DEVELOPMENT, **override}))


@pytest.mark.parametrize("origin", [
    "http://invoice.example.test:15173", "http://192.0.2.10:15173", "http://localhost",
])
def test_settings_and_metadata_reject_unsafe_callback_origin(origin):
    settings = Settings(_env_file=None, **{**PRODUCTION, "public_base_url": origin})
    with pytest.raises(OidcConfigError, match="PUBLIC_BASE_URL") as config_error:
        validate_oidc_settings(settings)
    with pytest.raises(OidcConfigError, match="PUBLIC_BASE_URL") as discovery_error:
        check_discovery(METADATA, expected_issuer=settings.oidc_issuer, public_base_url=origin)
    assert config_error.value.reason == discovery_error.value.reason == "invalid_origin"


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "[::1]"])
def test_explicit_loopback_callback_port_allows_development(host):
    origin = f"http://{host}:15173"
    settings = Settings(_env_file=None, **{**DEVELOPMENT, "public_base_url": origin})
    assert validate_oidc_settings(settings) == settings.oidc_issuer + "/.well-known/openid-configuration"
    metadata = {
        **METADATA,
        "issuer": settings.oidc_issuer,
        "authorization_endpoint": "http://localhost:8180/auth",
        "token_endpoint": "http://localhost:8180/token",
        "jwks_uri": "http://localhost:8180/certs",
    }
    assert check_discovery(metadata, expected_issuer=settings.oidc_issuer,
                           public_base_url=origin)["issuer"] == settings.oidc_issuer


@pytest.mark.asyncio
async def test_direct_fetch_rejects_unsafe_callback_before_opening_client(monkeypatch):
    def unexpected_client(*args, **kwargs):
        pytest.fail("Unsafe callback origin must be rejected before discovery")

    monkeypatch.setattr("app.services.oidc_config.httpx.AsyncClient", unexpected_client)
    settings = Settings(_env_file=None, **{**PRODUCTION, "public_base_url": "http://invoice.example.test:15173"})
    with pytest.raises(OidcConfigError, match="PUBLIC_BASE_URL: invalid_origin"):
        await fetch_discovery(settings, settings.oidc_issuer + "/.well-known/openid-configuration")


def test_client_secret_is_process_only(monkeypatch, tmp_path):
    env = tmp_path / ".env"
    env.write_text("OIDC_CLIENT_SECRET=synthetic-dotenv-secret\n")
    monkeypatch.delenv("OIDC_CLIENT_SECRET")
    settings = Settings(_env_file=env, **DEVELOPMENT)
    with pytest.raises(OidcConfigError, match="OIDC_CLIENT_SECRET") as exc:
        validate_oidc_settings(settings)
    assert "synthetic-dotenv-secret" not in str(exc.value)
    assert "synthetic-dotenv-secret" not in str(settings.model_dump())


@pytest.mark.parametrize("field,value,reason", [
    ("issuer", METADATA["issuer"] + "/", "issuer_mismatch"),
    ("jwks_uri", None, "invalid_url"),
    ("token_endpoint", "http://idp.example.test/token", "invalid_endpoint_scheme"),
    ("authorization_endpoint", "https://user@idp.example.test/auth", "invalid_url"),
    ("code_challenge_methods_supported", ["plain"], "s256_required"),
    ("code_challenge_methods_supported", "S256", "s256_required"),
    ("code_challenge_methods_supported", None, "s256_required"),
])
def test_invalid_discovery_metadata_is_rejected(field, value, reason):
    metadata = {**METADATA, field: value}
    if value is None:
        del metadata[field]
    with pytest.raises(OidcConfigError) as exc:
        check_discovery(metadata, expected_issuer=METADATA["issuer"],
                        public_base_url=PRODUCTION["public_base_url"])
    assert exc.value.reason == reason


@pytest.fixture
def run_app(monkeypatch):
    monkeypatch.setattr(main, "init_db", AsyncMock())
    monkeypatch.setattr(main, "async_session_maker", MagicMock())
    monkeypatch.setattr(main, "auth_enabled", AsyncMock(return_value=False))
    db = main.async_session_maker.return_value.__aenter__.return_value
    db.begin = MagicMock()
    db.scalar.return_value = None

    async def override_db():
        async with main.async_session_maker() as db:
            yield db

    monkeypatch.setitem(main.app.dependency_overrides, main.auth.get_db, override_db)

    def configure(settings, handler):
        monkeypatch.setattr(main, "get_settings", lambda: settings)
        monkeypatch.setattr("app.services.auth_service.get_settings", lambda: settings)

        def transport(*args, **kwargs):
            assert kwargs.get("verify", True) is True
            return client_class(*args, transport=httpx.MockTransport(handler), **kwargs)

        client_class = httpx.AsyncClient
        monkeypatch.setattr("app.services.oidc_config.httpx.AsyncClient", transport)
        return TestClient(main.app)

    return configure


def test_default_startup_never_requests_discovery(run_app):
    def unexpected_request(request):
        pytest.fail("Discovery must not be fetched with OIDC disabled")

    with run_app(Settings(_env_file=None), unexpected_request) as client:
        assert client.get("/openapi.json").status_code == 200
        assert client.get("/api/auth/state").json()["oidc"] is False
        assert client.get("/api/auth/oidc/login").status_code == 404
        assert client.get("/api/auth/oidc/callback").status_code == 404


def test_public_https_is_supported(run_app):
    settings = Settings(_env_file=None, **PRODUCTION)
    with run_app(settings, lambda _: httpx.Response(200, json=METADATA)) as client:
        assert main.app.state.oidc_provider.redirect_uri == PRODUCTION["public_base_url"] + "/api/auth/oidc/callback"
        assert client.get("/api/auth/state").json()["oidc"] is False
        assert client.get("/api/auth/oidc/login").status_code == 404


def test_public_http_blocks_startup_before_db_or_discovery(run_app):
    def unexpected_request(request):
        pytest.fail("Callback origin must be checked before discovery")

    settings = Settings(_env_file=None, **{**PRODUCTION, "public_base_url": "http://invoice.example.test:15173"})
    with pytest.raises(OidcConfigError, match="invalid_origin"):
        with run_app(settings, unexpected_request):
            pytest.fail("The app must reject a non-loopback HTTP origin")
    main.init_db.assert_not_awaited()


@pytest.mark.parametrize("failure", [None, "redirect", "issuer", "browser_endpoint", "backchannel", "json"])
def test_startup_fetches_and_validates_public_discovery_only(run_app, caplog, failure):
    metadata = {
        **METADATA,
        "issuer": DEVELOPMENT["oidc_issuer"],
        "authorization_endpoint": "http://localhost:8180/auth",
        "token_endpoint": "http://keycloak:8080/token",
        "jwks_uri": "http://keycloak:8080/certs",
    }
    if failure == "issuer":
        metadata["issuer"] += "/"
    if failure == "browser_endpoint":
        metadata["authorization_endpoint"] = "http://keycloak:8080/auth"
    if failure == "backchannel":
        metadata["jwks_uri"] = "http://keycloak:8081/certs"

    requests = []

    def handler(request):
        requests.append(str(request.url))
        assert "authorization" not in request.headers
        assert not request.content
        if failure == "redirect":
            return httpx.Response(302, headers={"Location": "http://localhost:8180/redirected"})
        if failure == "json":
            return httpx.Response(200, text="synthetic-only")
        return httpx.Response(200, json=metadata)

    settings = Settings(_env_file=None, **DEVELOPMENT, oidc_discovery_url=SPLIT_DISCOVERY)
    with run_app(settings, handler) as client:
        assert client.get("/openapi.json").status_code == 200
        assert client.get("/api/auth/state").json()["oidc"] is False
        assert client.get("/api/auth/oidc/login").status_code == 404
        assert client.get("/api/auth/oidc/callback").status_code == 404
        assert (main.app.state.oidc_provider is not None) == (failure is None)
    assert requests == [SPLIT_DISCOVERY]
    assert ("OIDC unavailable" in caplog.text) == (failure is not None)
    assert "synthetic-only" not in caplog.text
    assert "keycloak:8080" not in caplog.text
