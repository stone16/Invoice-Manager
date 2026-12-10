"""Validate the single OIDC provider before any login routes are enabled."""

import argparse
import asyncio
import os
import re
from urllib.parse import SplitResult, urlsplit

import httpx

from app.config import Settings, get_settings

LOOPBACK = {"localhost", "127.0.0.1", "::1"}
SIGNING_ALGS = {
    "RS256", "RS384", "RS512", "PS256", "PS384", "PS512",
    "ES256", "ES384", "ES512", "EdDSA",
}
ENDPOINTS = ("authorization_endpoint", "token_endpoint", "jwks_uri")
DISCOVERY_PATH = "/.well-known/openid-configuration"


class OidcConfigError(ValueError):
    def __init__(self, field: str, reason: str):
        self.reason = reason
        detail = "OIDC 尚未完成上线步骤" if reason == "production_gate" else reason
        super().__init__(f"{field}: {detail}")


def _url(value: object, field: str, *, allow_query: bool = False) -> SplitResult:
    try:
        if not isinstance(value, str) or any(
            char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value
        ):
            raise ValueError
        url = urlsplit(value)
        if (
            url.scheme not in {"http", "https"}
            or not re.fullmatch(r"(?:[a-z0-9.-]+|\[[a-f0-9:.]+\])(?::[0-9]+)?", url.netloc, re.I)
            or url.username is not None
            or url.port == 0
            or "#" in value or "\\" in value
            or ("?" in value and not allow_query)
        ):
            raise ValueError
    except ValueError:
        raise OidcConfigError(field, "invalid_url") from None
    return url


def _callback_origin(value: str) -> SplitResult:
    public_url = _url(value, "PUBLIC_BASE_URL")
    if public_url.path not in ("", "/") or (
        public_url.scheme == "http" and (public_url.hostname not in LOOPBACK or not public_url.port)
    ):
        raise OidcConfigError("PUBLIC_BASE_URL", "invalid_origin")
    return public_url


def validate_oidc_settings(settings: Settings) -> str | None:
    """Return the discovery URL for an enabled, statically valid configuration."""
    if not settings.oidc_enabled:
        return None

    public_url = _callback_origin(settings.public_base_url)
    issuer = _url(settings.oidc_issuer, "OIDC_ISSUER")
    if issuer.scheme == "http":
        if public_url.scheme != "http":
            raise OidcConfigError("OIDC_ISSUER", "issuer_not_https")
        if issuer.hostname not in LOOPBACK:
            raise OidcConfigError("OIDC_ISSUER", "issuer_not_loopback")

    discovery_url = settings.oidc_issuer.removesuffix("/") + DISCOVERY_PATH
    if settings.oidc_discovery_url:
        if public_url.scheme != "http":
            raise OidcConfigError("OIDC_DISCOVERY_URL", "development_only")
        override = _url(settings.oidc_discovery_url, "OIDC_DISCOVERY_URL")
        if settings.oidc_discovery_url != discovery_url and (
            issuer.scheme != "http"
            or (override.scheme, override.hostname, override.port) != ("http", "keycloak", 8080)
            or override.path != urlsplit(discovery_url).path
        ):
            raise OidcConfigError("OIDC_DISCOVERY_URL", "invalid_development_target")
        discovery_url = settings.oidc_discovery_url

    if not {item.strip() for item in settings.oidc_id_token_algs.split(",")} <= SIGNING_ALGS:
        raise OidcConfigError("OIDC_ID_TOKEN_ALGS", "alg_not_allowed")
    if not any(
        item.strip()
        for group in (settings.oidc_admin_groups, settings.oidc_bookkeeper_groups, settings.oidc_viewer_groups)
        for item in group.split(",")
    ):
        raise OidcConfigError("OIDC_ADMIN_GROUPS/OIDC_BOOKKEEPER_GROUPS/OIDC_VIEWER_GROUPS", "no_group_mapping")
    if public_url.hostname not in LOOPBACK:
        raise OidcConfigError("PUBLIC_BASE_URL", "production_gate")
    if not settings.oidc_client_id.strip():
        raise OidcConfigError("OIDC_CLIENT_ID", "required")
    if not os.getenv("OIDC_CLIENT_SECRET", "").strip():
        raise OidcConfigError("OIDC_CLIENT_SECRET", "required")
    if "openid" not in settings.oidc_scopes.split():
        raise OidcConfigError("OIDC_SCOPES", "openid_required")
    if not settings.oidc_groups_claim.strip():
        raise OidcConfigError("OIDC_GROUPS_CLAIM", "required")
    return discovery_url


def check_discovery(
    metadata: object, *, expected_issuer: str, public_base_url: str,
    discovery_url: str | None = None,
) -> dict[str, str]:
    public = _callback_origin(public_base_url)
    if not isinstance(metadata, dict):
        raise OidcConfigError("OIDC discovery", "invalid_metadata")
    if metadata.get("issuer") != expected_issuer:
        raise OidcConfigError("OIDC discovery issuer", "issuer_mismatch")

    issuer = _url(expected_issuer, "OIDC_ISSUER")
    discovery = urlsplit(discovery_url) if discovery_url else issuer
    endpoints = {}
    for field in ENDPOINTS:
        value = metadata.get(field)
        endpoint = _url(value, f"OIDC discovery {field}", allow_query=True)
        if endpoint.scheme != issuer.scheme or (public.scheme == "https" and endpoint.scheme != "https"):
            raise OidcConfigError(f"OIDC discovery {field}", "invalid_endpoint_scheme")
        if endpoint.scheme == "http" and (
            public.hostname not in LOOPBACK
            or (
                endpoint.hostname not in LOOPBACK
                and not (
                    field != "authorization_endpoint"
                    and (endpoint.hostname, endpoint.port) == ("keycloak", 8080)
                    and (discovery.scheme, discovery.hostname, discovery.port) == ("http", "keycloak", 8080)
                )
            )
        ):
            raise OidcConfigError(f"OIDC discovery {field}", "invalid_development_target")
        endpoints[field] = value

    methods = metadata.get("code_challenge_methods_supported")
    if not isinstance(methods, list) or not all(isinstance(item, str) for item in methods) or "S256" not in methods:
        raise OidcConfigError("OIDC discovery code_challenge_methods_supported", "s256_required")
    return {"issuer": expected_issuer, **endpoints}


async def fetch_discovery(settings: Settings, discovery_url: str) -> dict[str, str]:
    # Discovery is public. The HTTP client keeps TLS verification enabled and never follows redirects.
    _callback_origin(settings.public_base_url)
    try:
        async with httpx.AsyncClient(trust_env=False) as client:
            response = await client.get(discovery_url)
            response.raise_for_status()
            metadata = response.json()
    except (httpx.HTTPError, httpx.InvalidURL, ValueError):
        raise OidcConfigError("OIDC discovery", "request_or_json_failed") from None
    return check_discovery(
        metadata,
        expected_issuer=settings.oidc_issuer,
        public_base_url=settings.public_base_url,
        discovery_url=discovery_url,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Validate OIDC configuration without starting the app.")
    parser.add_argument("--check", action="store_true", required=True)
    parser.parse_args()
    settings = get_settings()
    try:
        discovery_url = validate_oidc_settings(settings)
        if discovery_url is None:
            print("OIDC disabled")
            return
        metadata = asyncio.run(fetch_discovery(settings, discovery_url))
    except OidcConfigError as exc:
        parser.exit(1, f"{exc}\n")
    for field, value in metadata.items():
        print(f"{field}={value.partition('?')[0]}")


if __name__ == "__main__":
    main()
