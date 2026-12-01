"""
Redaction layer for the tenant AI assistant.

Defence in depth, in this order:

1. Tools build their output from an explicit allow-list (see ``tools.base``);
   anything not listed is never copied out of the database.
2. ``scrub_value`` is the last-pass scrubber run over every tool result, every
   stored message and the final answer. It drops "Never" field names wherever
   they appear and replaces secret-shaped / identity-shaped substrings.
3. Untrusted free text (ticket subjects, names) is wrapped by ``wrap_untrusted``
   so the model is told it is data, not instructions.

``Redactor`` counts hits so a hit in a tool result can be logged as a redaction
event (a hit means the tool schema is leaking and should be fixed).
"""
from __future__ import annotations

import re
from typing import Any, Iterable

# Field names (normalised: lower case, no separators) that must never leave the
# backend. Matches the roadmap "Never" class.
_NEVER_FIELD_NAMES_RAW = (
    "api_password", "shared_secret", "openvpn_password", "password", "passwd", "pwd",
    "secret", "radius_secret", "primary_secret", "secondary_secret", "client_secret",
    "client_secret_encrypted", "ssh_password", "acs_password", "cpe_password",
    "passkey", "consumer_key", "consumer_secret", "tuma_business_api_key",
    "api_key", "api_secret", "apikey", "access_token", "refresh_token", "token",
    "auth_key", "private_key", "otp", "pin", "payment_method_pin", "webauthn",
    "credential", "credentials", "authorization", "id_number", "date_of_birth",
    "mpesa_receipt", "receipt_number", "merchant_request_id", "checkout_request_id",
    "tuma_merchant_request_id", "tuma_checkout_request_id", "gemini_api_key",
    "next_of_kin", "document", "password_hash",
)


def _norm_key(key: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(key).lower())


NEVER_FIELD_NAMES = frozenset(_norm_key(k) for k in _NEVER_FIELD_NAMES_RAW)

# Keys whose string values are trusted identifiers and must not be scrubbed
# (e.g. a customer_code can look like a receipt number).
TRUSTED_VALUE_KEYS = frozenset({"customercode", "label", "tool", "href", "id"})

_PHONE_RE = re.compile(
    r"(?<![\w])(?:\+?254|0)[\s-]?[17]\d{2}[\s-]?\d{3}[\s-]?\d{3}(?!\d)"
)
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_BEARER_RE = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-~+/=]{8,}")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_\-]{5,}\.[A-Za-z0-9_\-]{5,}\.[A-Za-z0-9_\-]*")
_GOOGLE_KEY_RE = re.compile(r"\bAIza[0-9A-Za-z_\-]{20,}")
_GENERIC_KEY_RE = re.compile(r"\b(?:sk|pk|rk)[-_][A-Za-z0-9_\-]{16,}")
# key=value / "key": "value" for known secret field names
_SECRET_ASSIGN_RE = re.compile(
    r"(?i)\b(password|passwd|pwd|secret|api[_-]?key|api[_-]?secret|token|passkey|"
    r"consumer[_-]?(?:key|secret)|shared[_-]?secret)\b(\s*[=:]\s*)(\"[^\"]*\"|'[^']*'|[^\s,;}\]]+)"
)
# M-Pesa receipt shape: 10 uppercase alphanumerics containing a digit and a letter.
_RECEIPT_RE = re.compile(r"\b(?=[A-Z0-9]*\d)(?=[A-Z0-9]*[A-Z])[A-Z0-9]{10}\b")
_LONG_DIGITS_RE = re.compile(r"(?<![\d.,])\d{9,}(?![\d])")

PLACEHOLDER = "[redacted]"


class Redactor:
    """Scrubs text/structures and counts how many replacements were made."""

    def __init__(self, extra_secrets: Iterable[str] = ()):
        self.hits = 0
        self._extra = [s for s in extra_secrets if s and len(s) >= 6]

    def scrub_text(self, text: str) -> str:
        if not text:
            return text
        out = str(text)
        for secret in self._extra:  # canary / configured keys, literal match
            if secret in out:
                self.hits += out.count(secret)
                out = out.replace(secret, PLACEHOLDER)

        def sub(pattern, repl, s):
            new, n = pattern.subn(repl, s)
            self.hits += n
            return new

        out = sub(_JWT_RE, PLACEHOLDER, out)
        out = sub(_BEARER_RE, "Bearer " + PLACEHOLDER, out)
        out = sub(_GOOGLE_KEY_RE, PLACEHOLDER, out)
        out = sub(_GENERIC_KEY_RE, PLACEHOLDER, out)
        out = sub(_SECRET_ASSIGN_RE, lambda m: f"{m.group(1)}{m.group(2)}{PLACEHOLDER}", out)
        out = sub(_EMAIL_RE, "[email]", out)
        out = sub(_PHONE_RE, "[phone]", out)
        out = sub(_RECEIPT_RE, "[receipt]", out)
        out = sub(_LONG_DIGITS_RE, "[number]", out)
        return out

    def scrub_value(self, value: Any, _key: str = "") -> Any:
        """Recursively scrub dict/list/str values and drop Never-class keys."""
        if isinstance(value, dict):
            cleaned = {}
            for k, v in value.items():
                nk = _norm_key(k)
                if nk in NEVER_FIELD_NAMES:
                    self.hits += 1
                    continue
                cleaned[k] = self.scrub_value(v, nk)
            return cleaned
        if isinstance(value, (list, tuple)):
            return [self.scrub_value(v, _key) for v in value]
        if isinstance(value, str):
            if _key in TRUSTED_VALUE_KEYS:
                return value
            return self.scrub_text(value)
        return value


def configured_secrets() -> list[str]:
    """Literal secrets that must never appear anywhere (the Gemini key)."""
    from django.conf import settings

    key = getattr(settings, "GEMINI_API_KEY", "") or ""
    return [key] if key else []


def scrub_text(text: str, redactor: Redactor | None = None) -> str:
    return (redactor or Redactor(configured_secrets())).scrub_text(text)


def scrub_value(value: Any, redactor: Redactor | None = None) -> Any:
    return (redactor or Redactor(configured_secrets())).scrub_value(value)


def mask_phone(phone: Any) -> str:
    """At most the last 3 digits, e.g. ``***123``. Empty when unknown."""
    digits = re.sub(r"\D", "", str(phone or ""))
    if not digits:
        return ""
    return "***" + digits[-3:]


def wrap_untrusted(text: str, label: str = "ticket_subject") -> str:
    """Mark tenant free text as data. Angle brackets are neutralised so the
    text cannot close the wrapper tag."""
    safe = (text or "").replace("<", "(").replace(">", ")")
    return f"<untrusted_data kind=\"{label}\">{safe}</untrusted_data>"
