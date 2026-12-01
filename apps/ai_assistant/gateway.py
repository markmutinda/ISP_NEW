"""
Gateway checks run before any chat/insight work:
auth (DRF) -> role -> kill switch / tenant flag -> key configured -> rate limits -> token budget.

The tenant is always ``request.tenant`` (resolved by the tenant middleware from
the host); nothing from the request body is ever used to pick a tenant/schema.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.db import connection
from django.db.models import Sum
from django.utils import timezone

from apps.ai_assistant import gemini, rbac


class AIError(Exception):
    def __init__(self, code: str, detail: str, status: int, retry_after: int | None = None):
        super().__init__(detail)
        self.code, self.detail, self.status, self.retry_after = code, detail, status, retry_after

    def payload(self) -> dict:
        body = {"code": self.code, "detail": self.detail}
        if self.retry_after is not None:
            body["retry_after"] = self.retry_after
        return body


@dataclass
class Availability:
    enabled: bool
    reason: str | None = None  # disabled_for_tenant | not_configured | role_not_allowed | kill_switch


def schema_name(request=None) -> str:
    tenant = getattr(request, "tenant", None)
    return getattr(tenant, "schema_name", None) or connection.schema_name


def tenant_flag_enabled() -> bool:
    """Per-tenant flag stored in the tenant-schema GlobalSystemSettings (cached 60s)."""
    key = f"ai:flag:{connection.schema_name}"
    cached = cache.get(key)
    if cached is not None:
        return bool(cached)
    try:
        from apps.core.models import GlobalSystemSettings

        value = bool(GlobalSystemSettings.get_solo().ai_assistant_enabled)
    except Exception:
        value = False  # fail closed
    cache.set(key, value, 60)
    return value


def check_availability(user) -> Availability:
    if not rbac.role_allowed(user):
        return Availability(False, "role_not_allowed")
    if not getattr(settings, "AI_ASSISTANT_ENABLED", True):
        return Availability(False, "kill_switch")
    if not tenant_flag_enabled():
        return Availability(False, "disabled_for_tenant")
    if not gemini.is_configured():
        return Availability(False, "not_configured")
    return Availability(True)


_REASON_ERRORS = {
    "role_not_allowed": ("ai_forbidden", "Your role cannot use the AI assistant.", 403),
    "kill_switch": ("ai_disabled", "The AI assistant is temporarily disabled.", 403),
    "disabled_for_tenant": ("ai_disabled", "The AI assistant is turned off for this workspace.", 403),
    "not_configured": ("ai_not_configured", "The AI assistant is not configured on this server.", 503),
}


def require_role(user) -> None:
    """Role gate only (history stays viewable/deletable while the feature is off)."""
    if not rbac.role_allowed(user):
        code, detail, status = _REASON_ERRORS["role_not_allowed"]
        raise AIError(code, detail, status)


def require_available(user) -> None:
    avail = check_availability(user)
    if not avail.enabled:
        code, detail, status = _REASON_ERRORS[avail.reason]
        raise AIError(code, detail, status)


def _window_hit(key_prefix: str, limit: int, window: int) -> tuple[bool, int]:
    """Fixed-window counter. Returns (allowed, retry_after_seconds)."""
    now = int(time.time())
    bucket = now // window
    key = f"{key_prefix}:{bucket}"
    if cache.add(key, 1, window + 5):
        count = 1
    else:
        try:
            count = cache.incr(key)
        except ValueError:
            cache.set(key, 1, window + 5)
            count = 1
    return count <= limit, window - (now % window)


def enforce_rate_limits(user) -> None:
    schema = connection.schema_name
    ok, retry = _window_hit(f"ai:rl:user:{schema}:{user.pk}", int(getattr(settings, "AI_USER_RATE_PER_MINUTE", 20)), 60)
    if not ok:
        raise AIError("rate_limited", "You are sending messages too quickly. Please wait a moment.", 429, retry)
    ok, retry = _window_hit(f"ai:rl:tenant:{schema}", int(getattr(settings, "AI_TENANT_RATE_PER_HOUR", 120)), 3600)
    if not ok:
        raise AIError("rate_limited", "Your workspace reached its hourly AI limit. Try again later.", 429, retry)


def enforce_token_budget() -> None:
    from apps.ai_assistant.models import AIMessage

    budget = int(getattr(settings, "AI_TENANT_DAILY_TOKEN_BUDGET", 400000))
    start = timezone.localtime().replace(hour=0, minute=0, second=0, microsecond=0)
    used = AIMessage.objects.filter(role="assistant", created_at__gte=start).aggregate(
        t=Sum("input_tokens"), o=Sum("output_tokens")
    )
    total = (used["t"] or 0) + (used["o"] or 0)
    if total >= budget:
        retry = int((start + timedelta(days=1) - timezone.localtime()).total_seconds())
        raise AIError("rate_limited", "Your workspace reached today's AI usage budget. It resets at midnight.", 429, max(retry, 60))
