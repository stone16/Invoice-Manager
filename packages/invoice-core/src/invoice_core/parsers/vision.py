"""Stateless OpenAI-compatible vision invoice parsing helpers.

Pure Python with no global configuration or web/DB/OCR dependencies.
Uses ``httpx`` when installed (via the ``[vision]`` optional extra) and falls
back to ``urllib.request`` from the standard library otherwise.
"""

from __future__ import annotations

import base64
import json
import urllib.error
import urllib.request
from typing import Any, Mapping, Optional

from invoice_core.llm_json import parse_json_response
from invoice_core.prompts import INVOICE_VISION_PROMPT, INVOICE_VISION_SYSTEM_PROMPT

DEFAULT_USER_AGENT = "python-httpx/0.26.0"


class VisionAPIError(RuntimeError):
    """Raised when an OpenAI-compatible vision API request fails or returns an invalid payload."""

    def __init__(self, message: str, status_code: Optional[int] = None, response_body: str = ""):
        super().__init__(message)
        self.status_code = status_code
        self.response_body = response_body


def uses_max_completion_tokens(model: str) -> bool:
    """Return True if the model expects ``max_completion_tokens`` instead of ``max_tokens``."""
    lowered = model.strip().lower()
    # Handle both native IDs (e.g. "o1-mini") and gateway-prefixed IDs (e.g. "openai/gpt-5-mini")
    short_name = lowered.split("/")[-1]
    return any(short_name.startswith(prefix) for prefix in ("o1", "o3", "gpt-5"))


def supports_temperature(model: str) -> bool:
    """Return False for reasoning/GPT-5 models that reject custom ``temperature`` values."""
    return not uses_max_completion_tokens(model)


def build_chat_completions_url(base_url: str) -> str:
    """Normalize an OpenAI-compatible base URL into a chat completions endpoint URL."""
    cleaned = base_url.strip().rstrip("/")
    if not cleaned:
        raise ValueError("base_url must not be empty")
    if cleaned.endswith("/chat/completions"):
        return cleaned
    return f"{cleaned}/chat/completions"


def build_vision_messages(
    image_bytes: bytes,
    mime_type: str = "image/png",
    system_prompt: str = INVOICE_VISION_SYSTEM_PROMPT,
    user_prompt: str = INVOICE_VISION_PROMPT,
) -> list[dict[str, Any]]:
    """Build OpenAI-compatible chat messages containing a base64-encoded invoice image."""
    if not image_bytes:
        raise ValueError("image_bytes must not be empty")

    encoded = base64.b64encode(image_bytes).decode("ascii")
    return [
        {"role": "system", "content": system_prompt},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": user_prompt},
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{mime_type};base64,{encoded}"},
                },
            ],
        },
    ]


def build_vision_payload(
    image_bytes: bytes,
    model: str,
    *,
    mime_type: str = "image/png",
    system_prompt: str = INVOICE_VISION_SYSTEM_PROMPT,
    user_prompt: str = INVOICE_VISION_PROMPT,
    temperature: Optional[float] = 0.1,
    max_tokens: int = 1500,
) -> dict[str, Any]:
    """Build the full JSON request payload for an OpenAI-compatible vision chat completion."""
    if not model or not model.strip():
        raise ValueError("model must not be empty")

    token_key = "max_completion_tokens" if uses_max_completion_tokens(model) else "max_tokens"
    payload: dict[str, Any] = {
        "model": model.strip(),
        "messages": build_vision_messages(
            image_bytes=image_bytes,
            mime_type=mime_type,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
        ),
        token_key: max_tokens,
    }
    if temperature is not None and supports_temperature(model):
        payload["temperature"] = temperature
    return payload


def extract_chat_completion_text(response_data: Mapping[str, Any]) -> str:
    """Extract assistant text content from an OpenAI-compatible chat completion JSON response."""
    choices = response_data.get("choices")
    if not isinstance(choices, list) or not choices:
        raise VisionAPIError("Vision API response missing non-empty 'choices'")

    first_choice = choices[0]
    if not isinstance(first_choice, Mapping):
        raise VisionAPIError("Vision API response choice is not an object")

    message = first_choice.get("message")
    if not isinstance(message, Mapping):
        raise VisionAPIError("Vision API response choice missing 'message'")

    content = message.get("content")
    if isinstance(content, str):
        text = content.strip()
        if text:
            return text
        raise VisionAPIError("Vision API response message content is empty")

    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, Mapping) and item.get("type") == "text" and isinstance(item.get("text"), str):
                parts.append(item["text"])
            elif isinstance(item, str):
                parts.append(item)
        text = "".join(parts).strip()
        if text:
            return text
        raise VisionAPIError("Vision API response content blocks contained no text")

    raise VisionAPIError("Vision API response message content has unsupported type")


def _post_json_with_httpx(
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    timeout: float,
    http_client: Any = None,
) -> dict[str, Any]:
    httpx_errors: tuple[type[BaseException], ...] = ()
    try:
        import httpx
    except ImportError:
        httpx = None  # type: ignore[assignment]
    else:
        httpx_errors = (httpx.RequestError,)

    try:
        if http_client is not None:
            response = http_client.post(url, json=payload, headers=headers, timeout=timeout)
        else:
            if httpx is None:
                raise RuntimeError("httpx is required when http_client is not provided")
            with httpx.Client(timeout=timeout) as client:
                response = client.post(url, json=payload, headers=headers)
    except (*httpx_errors, TimeoutError, OSError) as exc:
        raise VisionAPIError(f"Vision API request failed: {exc}") from exc

    status_code = getattr(response, "status_code", None)
    body_text = getattr(response, "text", "")
    if status_code is None or status_code < 200 or status_code >= 300:
        raise VisionAPIError(
            f"Vision API request failed with HTTP {status_code}: {body_text[:200]}",
            status_code=status_code,
            response_body=body_text,
        )

    try:
        data = response.json()
    except Exception as exc:
        raise VisionAPIError(
            f"Vision API returned non-JSON body: {body_text[:200]}",
            status_code=status_code,
            response_body=body_text,
        ) from exc

    if not isinstance(data, dict):
        raise VisionAPIError(
            "Vision API JSON response must be an object",
            status_code=status_code,
            response_body=body_text,
        )
    return data


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Reject HTTP 3xx redirects so Authorization headers are never forwarded across hosts."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, msg, headers, fp)


def _urlopen_no_redirect(req: urllib.request.Request, *, timeout: float):
    opener = urllib.request.build_opener(_NoRedirectHandler())
    return opener.open(req, timeout=timeout)


def _post_json_with_urllib(
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    timeout: float,
) -> dict[str, Any]:
    encoded_body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=encoded_body, headers=headers, method="POST")
    try:
        with _urlopen_no_redirect(req, timeout=timeout) as resp:
            status_code = getattr(resp, "status", 200)
            body_text = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        raise VisionAPIError(
            f"Vision API request failed with HTTP {exc.code}: {err_body[:200]}",
            status_code=exc.code,
            response_body=err_body,
        ) from exc
    except urllib.error.URLError as exc:
        raise VisionAPIError(f"Vision API connection error: {exc.reason}") from exc
    except (TimeoutError, OSError) as exc:
        raise VisionAPIError(f"Vision API connection error: {exc}") from exc

    try:
        data = json.loads(body_text)
    except json.JSONDecodeError as exc:
        raise VisionAPIError(
            f"Vision API returned non-JSON body: {body_text[:200]}",
            status_code=status_code,
            response_body=body_text,
        ) from exc

    if not isinstance(data, dict):
        raise VisionAPIError(
            "Vision API JSON response must be an object",
            status_code=status_code,
            response_body=body_text,
        )
    return data


def _post_json(
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    timeout: float,
    http_client: Any = None,
) -> dict[str, Any]:
    if http_client is not None:
        return _post_json_with_httpx(url, payload, headers, timeout, http_client=http_client)

    try:
        import httpx  # noqa: F401
    except ImportError:
        return _post_json_with_urllib(url, payload, headers, timeout)

    return _post_json_with_httpx(url, payload, headers, timeout, http_client=None)


def parse_invoice_with_vision(
    image_bytes: bytes,
    base_url: str,
    api_key: str,
    model: str,
    *,
    mime_type: str = "image/png",
    system_prompt: str = INVOICE_VISION_SYSTEM_PROMPT,
    user_prompt: str = INVOICE_VISION_PROMPT,
    timeout: float = 60.0,
    provider_name: str = "vision",
    headers: Optional[Mapping[str, str]] = None,
    http_client: Any = None,
) -> dict[str, Optional[str]]:
    """Call an OpenAI-compatible vision endpoint and normalize the extracted invoice JSON."""
    if not api_key or not api_key.strip():
        raise ValueError("api_key must not be empty")

    url = build_chat_completions_url(base_url)
    payload = build_vision_payload(
        image_bytes=image_bytes,
        model=model,
        mime_type=mime_type,
        system_prompt=system_prompt,
        user_prompt=user_prompt,
    )
    req_headers: dict[str, str] = {
        "Authorization": f"Bearer {api_key.strip()}",
        "Content-Type": "application/json",
        "User-Agent": DEFAULT_USER_AGENT,
    }
    if headers:
        req_headers.update(headers)

    response_data = _post_json(url, payload, req_headers, timeout=timeout, http_client=http_client)
    content = extract_chat_completion_text(response_data)
    return parse_json_response(content, provider_name=provider_name)


# Short alias matching architecture spec (vision.parse)
parse = parse_invoice_with_vision
