"""
Minimal Gemini REST client (generateContent with function calling).

* The API key is sent ONLY in the ``x-goog-api-key`` header (never in the URL),
  and is never logged or included in exceptions.
* Models come from ``settings.GEMINI_MODEL`` (comma separated) followed by the
  same fallbacks the Next.js docs-chat route uses.
* This module is the only egress from the assistant to Gemini.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

import requests
from django.conf import settings

logger = logging.getLogger(__name__)

PREFERRED_MODEL = "gemini-3-flash-preview"
DEFAULT_MODELS = [PREFERRED_MODEL, "gemini-2.0-flash", "gemini-1.5-flash", "gemini-1.5-flash-latest"]
ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
CONNECT_TIMEOUT = 5
READ_TIMEOUT = 45


class GeminiError(Exception):
    """Raised when Gemini cannot produce a response after all fallbacks."""

    def __init__(self, message: str, *, attempts=()):
        super().__init__(message)
        self.attempts = list(attempts)


class GeminiNotConfigured(GeminiError):
    pass


@dataclass
class GeminiResponse:
    parts: list[dict] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    model: str = ""
    attempts: list[dict] = field(default_factory=list)

    @property
    def function_calls(self) -> list[dict]:
        return [p["functionCall"] for p in self.parts if "functionCall" in p]

    @property
    def text(self) -> str:
        return "".join(p.get("text", "") for p in self.parts if "text" in p).strip()


def get_api_key() -> str:
    return (getattr(settings, "GEMINI_API_KEY", "") or "").strip()


def get_models() -> list[str]:
    configured = [m.strip() for m in str(getattr(settings, "GEMINI_MODEL", "") or "").split(",") if m.strip()]
    return list(dict.fromkeys(configured + DEFAULT_MODELS))


def is_configured() -> bool:
    return bool(get_api_key())


class GeminiClient:
    def __init__(self, session: requests.Session | None = None):
        self._session = session or requests.Session()

    def generate(
        self,
        *,
        system: str,
        contents: list[dict],
        tool_declarations: list[dict] | None = None,
        max_output_tokens: int = 2048,
        temperature: float = 0.2,
    ) -> GeminiResponse:
        key = get_api_key()
        if not key:
            raise GeminiNotConfigured("Gemini API key is not configured")

        body: dict[str, Any] = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": contents,
            "generationConfig": {"temperature": temperature, "maxOutputTokens": max_output_tokens},
        }
        if tool_declarations:
            body["tools"] = [{"functionDeclarations": tool_declarations}]

        last_status = None
        attempts = []
        for model in get_models():
            try:
                resp = self._session.post(
                    ENDPOINT.format(model=model),
                    json=body,
                    headers={"x-goog-api-key": key, "Content-Type": "application/json"},
                    timeout=(CONNECT_TIMEOUT, READ_TIMEOUT),
                )
            except requests.RequestException as exc:
                # exc text could in theory echo request details; log only the type.
                logger.warning("Gemini request failed model=%s error=%s", model, type(exc).__name__)
                last_status = "network"
                attempts.append({"model": model, "code": last_status})
                continue

            if resp.status_code == 200:
                try:
                    result = self._parse(resp.json(), model)
                    result.attempts = [*attempts, {"model": model, "code": 200}]
                    return result
                except (ValueError, KeyError, IndexError):
                    logger.warning("Gemini returned an unparseable response model=%s", model)
                    last_status = "parse"
                    attempts.append({"model": model, "code": last_status})
                    continue

            last_status = resp.status_code
            attempts.append({"model": model, "code": last_status})
            logger.warning("Gemini HTTP %s model=%s", resp.status_code, model)
            # Auth/quota-for-key problems will not be fixed by another model.
            if resp.status_code in (401, 403):
                break
            # 400/404 (unknown model or unsupported feature), 429, 5xx: try next model.
            continue

        raise GeminiError(f"Gemini unavailable (last status: {last_status})", attempts=attempts)

    @staticmethod
    def _parse(data: dict, model: str) -> GeminiResponse:
        candidates = data.get("candidates") or []
        if not candidates:
            raise KeyError("no candidates")
        content = candidates[0].get("content") or {}
        parts = content.get("parts") or []
        usage = data.get("usageMetadata") or {}
        return GeminiResponse(
            parts=parts,
            input_tokens=int(usage.get("promptTokenCount") or 0),
            output_tokens=int(usage.get("candidatesTokenCount") or 0),
            model=model,
        )
