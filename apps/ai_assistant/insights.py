"""
Phase 2 insights: deterministic facts computed by code (no Gemini).

* Facts come from ``queries`` (same read paths as the chat tools).
* Insight ids are stable per condition (they embed the date/week/state signature),
  so a dismissal hides the same condition and a changed condition re-appears.
* The computed list is cached per tenant for 10 minutes; per-user filtering
  (RBAC + dismissals) happens after the cache.
* Titles/bodies are templated from the facts only; no number appears in text
  that is not in ``facts``.
"""
from __future__ import annotations

import hashlib
import logging
from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.db import connection
from django.utils import timezone

from apps.ai_assistant import queries, rbac

logger = logging.getLogger(__name__)

CACHE_TTL = 600
DISMISS_HOURS = 24
OFFLINE_THRESHOLD_MIN = 15

# kind -> dashboard path whose RBAC governs visibility
KIND_RBAC = {
    "expiring_soon": "/admin/users",
    "expired_recently": "/admin/users",
    "routers_offline": "/admin/routers",
    "payment_failures": "/admin/payments",
    "sms_wallet_low": "/admin/sms",
    "revenue_trend": "/admin/analytics",
    "idle_hotspot_plans": "/admin/plans",
}


def _fmt(n) -> str:
    n = float(n or 0)
    return f"{int(n):,}" if n == int(n) else f"{n:,.2f}"


def _insight(id_, kind, severity, title, body, facts, label, href, now) -> dict:
    return {
        "id": id_, "kind": kind, "severity": severity, "title": title, "body": body, "facts": facts,
        "action": {"label": label, "href": href}, "created_at": now.isoformat(),
    }


def _expiring(now, cur, today):
    d = queries.expiring_subscribers(7, with_rows=False)
    if d["count"] <= 0:
        return []
    facts = {"count_7d": d["count"], "count_3d": d["count_3d"], "revenue_at_risk": d["revenue_at_risk"], "currency": cur}
    sev = "warning" if d["count_3d"] >= 10 else "info"
    return [_insight(
        f"expiring_7d:{today}", "expiring_soon", sev,
        f"{d['count']} subscribers expire in the next 7 days",
        f"{cur} {_fmt(d['revenue_at_risk'])} is up for renewal. {d['count_3d']} expire in the next 3 days.",
        facts, "View expiring", "/admin/users?status=expiring", now)]


def _expired(now, cur, today):
    d = queries.expired_recently(7)
    if d["count"] <= 0:
        return []
    facts = {"count_7d": d["count"], "revenue_potential": d["revenue_potential"], "currency": cur}
    return [_insight(
        f"expired_recently:{today}", "expired_recently", "info",
        f"{d['count']} subscribers expired in the last 7 days",
        f"Winning them back could return about {cur} {_fmt(d['revenue_potential'])} per billing period.",
        facts, "View expired", "/admin/users?status=expired", now)]


def _routers(now, cur, today):
    d = queries.router_status(offline_minutes=OFFLINE_THRESHOLD_MIN)
    rows = d["rows"]
    if not rows:
        return []
    sig = hashlib.md5(",".join(sorted(r["pk"] for r in rows)).encode()).hexdigest()[:10]
    crit = len(rows) >= 3 or (d["total"] and len(rows) * 2 >= d["total"])
    names = ", ".join(r["name"] for r in rows[:3])
    facts = {"offline_count": len(rows), "total_routers": d["total"], "threshold_minutes": OFFLINE_THRESHOLD_MIN,
             "names": [r["name"] for r in rows[:5]]}
    return [_insight(
        f"routers_offline:{sig}", "routers_offline", "critical" if crit else "warning",
        f"{len(rows)} router{'s' if len(rows) != 1 else ''} offline for over {OFFLINE_THRESHOLD_MIN} minutes",
        f"Offline: {names}{' and more' if len(rows) > 3 else ''}.",
        facts, "View routers", "/admin/routers", now)]


# What to do about the biggest failure cause. Plain advice an ISP can act on.
_FAILURE_TIPS = {
    "cancelled": "Most customers cancelled the M-Pesa prompt. Check that the plan name and price on the prompt match what they expected.",
    "timeout": "Most prompts got no answer in time. Customers may be away from their phone or have it locked; asking them to keep it unlocked when paying helps.",
    "wrong_pin": "Most failures were a wrong M-Pesa PIN. Nothing to fix on your side; customers can simply try again.",
    "other": "Most failures had other causes, such as insufficient funds or the prompt not reaching the phone. Open failed payments for each reason.",
}


def _payment_failures(now, cur, today):
    start = timezone.localtime(now).replace(hour=0, minute=0, second=0, microsecond=0)
    d = queries.failure_rate(start)
    if d["today_attempts"] < 5:
        return []
    rate, base = d["today_rate_pct"], d["baseline_rate_pct"]
    if rate < 30 or rate < base + 15:
        return []
    causes = queries.failure_breakdown(start)
    groups = [g for g in causes["groups"] if g["count"]]
    top = max(groups, key=lambda g: g["count"]) if groups else None
    summary = ", ".join(f"{g['count']} {g['label'][0].lower()}{g['label'][1:]}" for g in sorted(groups, key=lambda g: -g["count"]))
    facts = {k: d[k] for k in ("today_failed", "today_attempts", "today_rate_pct", "baseline_rate_pct", "baseline_attempts")}
    facts["causes"] = {g["key"]: g["count"] for g in causes["groups"]}
    item = _insight(
        f"payment_failures:{today}", "payment_failures", "critical" if rate >= 60 else "warning",
        f"{rate:g}% of payments failed today",
        f"{d['today_failed']} of {d['today_attempts']} payments failed today, versus {base:g}% over the previous 7 days."
        + (f" Causes: {summary}." if summary else ""),
        facts, "View failed payments", "/admin/payments?status=failed", now)
    item["breakdown"] = [{"key": g["key"], "label": g["label"], "count": g["count"]} for g in causes["groups"]]
    if causes["other_reasons"]:
        item["breakdown_note"] = "Other: " + ", ".join(f"{r['reason'].lower()} {r['count']}" for r in causes["other_reasons"])
    if top:
        item["tip"] = _FAILURE_TIPS[top["key"]]
    return [item]


def _sms_low(now, cur, today):
    d = queries.sms_summary(30)
    if not d["wallet_configured"] or d["wallet_units"] is None:
        return []
    threshold = float(getattr(settings, "AI_SMS_LOW_UNITS", 50))
    units = d["wallet_units"]
    if units >= threshold:
        return []
    level = "critical" if units < threshold / 5 else "warning"
    facts = {"wallet_units": units, "threshold_units": threshold}
    return [_insight(
        f"sms_wallet_low:{level}", "sms_wallet_low", level,
        "SMS wallet is running low",
        f"{_fmt(units)} SMS units left (alert threshold {_fmt(threshold)}). Reminders and notifications stop when it reaches zero.",
        facts, "Top up SMS", "/admin/sms", now)]


def _revenue(now, cur, today):
    d = queries.revenue_trend(7)
    prev, curr, change = d["previous"]["amount"], d["current"]["amount"], d["change_pct"]
    if not prev or change is None or abs(change) < 15:
        return []
    week = timezone.localtime(now).strftime("%G-W%V")
    up = change > 0
    facts = {"current_7d": curr, "previous_7d": prev, "change_pct": change, "currency": cur}
    return [_insight(
        f"revenue_trend:{week}:{'up' if up else 'down'}", "revenue_trend", "info" if up else "warning",
        f"Revenue is {'up' if up else 'down'} {abs(change):g}% on last week",
        f"{cur} {_fmt(curr)} in the last 7 days versus {cur} {_fmt(prev)} in the 7 days before.",
        facts, "View revenue", "/admin/analytics/revenue", now)]


def _idle_plans(now, cur, today):
    d = queries.idle_hotspot_plans(14)
    if d["count"] <= 0:
        return []
    week = timezone.localtime(now).strftime("%G-W%V")
    facts = {"count": d["count"], "window_days": 14, "plan_names": d["names"]}
    return [_insight(
        f"idle_hotspot_plans:{week}", "idle_hotspot_plans", "info",
        f"{d['count']} active hotspot plan{'s' if d['count'] != 1 else ''} with no sales in 14 days",
        f"Consider repricing or retiring: {', '.join(d['names'][:5])}.",
        facts, "Review plans", "/admin/plans", now)]


_BUILDERS = (_expiring, _expired, _routers, _payment_failures, _sms_low, _revenue, _idle_plans)
_SEV_ORDER = {"critical": 0, "warning": 1, "info": 2}


def compute_insights(currency: str = "KES") -> list[dict]:
    """All insights for the current tenant schema (cached 10 minutes)."""
    key = f"ai:insights:v2:{connection.schema_name}"
    cached = cache.get(key)
    if cached is not None:
        return cached
    now = timezone.now()
    today = timezone.localdate().isoformat()
    out: list[dict] = []
    for builder in _BUILDERS:
        try:
            out.extend(builder(now, currency, today))
        except Exception:
            logger.exception("ai insight failed builder=%s", builder.__name__)
    out.sort(key=lambda i: _SEV_ORDER.get(i["severity"], 3))
    cache.set(key, out, CACHE_TTL)
    return out


def insights_for_user(user, currency: str = "KES") -> list[dict]:
    from apps.ai_assistant.models import AIInsightDismissal

    dismissed = set(
        AIInsightDismissal.objects.filter(user=user, until__gt=timezone.now()).values_list("insight_id", flat=True)
    )
    return [
        i for i in compute_insights(currency)
        if i["id"] not in dismissed and rbac.has_rbac(user, KIND_RBAC[i["kind"]], "view")
    ]


def dismiss(user, insight_id: str) -> None:
    from apps.ai_assistant.models import AIInsightDismissal

    until = timezone.now() + timedelta(hours=DISMISS_HOURS)
    AIInsightDismissal.objects.update_or_create(user=user, insight_id=insight_id[:160], defaults={"until": until})
