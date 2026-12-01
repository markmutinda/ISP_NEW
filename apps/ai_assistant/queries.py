"""
Read-only tenant-data queries shared by the chat tools and the insights engine.

Every function runs in the *current* tenant schema (set by the request's tenant
middleware); none accepts a tenant or schema argument. They return plain dicts
of aggregates / masked rows built from explicit field lists, never serialized
models. Queries use aggregates, indexed filters and hard row caps.
"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from django.db.models import Count, DecimalField, OuterRef, Q, Subquery, Sum
from django.db.models.functions import TruncDate
from django.utils import timezone

MAX_ROWS = 10


def _money(value) -> float:
    return float(value or Decimal("0"))


def _models():
    """Import lazily so this module imports cleanly without app registry quirks."""
    from apps.billing.models.hotspot_models import HotspotPlan, HotspotSession
    from apps.billing.models.billing_models import Plan
    from apps.billing.models.payment_models import Payment
    from apps.customers.models import ServiceConnection
    from apps.messaging.models import SMSMessage, TenantSMSWallet
    from apps.network.models.router_models import Router
    from apps.radius.models import CustomerRadiusCredentials
    from apps.support.models import SupportTicket

    return {
        "HotspotPlan": HotspotPlan, "HotspotSession": HotspotSession, "Plan": Plan,
        "Payment": Payment, "ServiceConnection": ServiceConnection, "SMSMessage": SMSMessage,
        "TenantSMSWallet": TenantSMSWallet, "Router": Router,
        "Creds": CustomerRadiusCredentials, "SupportTicket": SupportTicket,
    }


def _pppoe_creds(m):
    return m["Creds"].objects.filter(connection_type__in=["PPPOE", "BOTH"])


def _plan_price_subquery(m):
    return Subquery(
        m["ServiceConnection"].objects.filter(
            customer_id=OuterRef("customer_id"), status="ACTIVE", plan__isnull=False
        ).order_by("-created_at").values("plan__base_price")[:1],
        output_field=DecimalField(max_digits=10, decimal_places=2),
    )


# --------------------------------------------------------------------------- subscribers
def subscriber_counts() -> dict:
    m = _models()
    now = timezone.now()
    agg = _pppoe_creds(m).aggregate(
        active=Count("pk", filter=Q(is_enabled=True) & (Q(expiration_date__isnull=True) | Q(expiration_date__gt=now))),
        expired=Count("pk", filter=Q(expiration_date__lte=now)),
        suspended=Count("pk", filter=Q(is_enabled=False) & (Q(expiration_date__isnull=True) | Q(expiration_date__gt=now))),
    )
    by_plan = list(
        m["ServiceConnection"].objects.filter(status="ACTIVE", plan__isnull=False)
        .values("plan__name").annotate(subscribers=Count("customer", distinct=True))
        .order_by("-subscribers")[:15]
    )
    hotspot_active = m["HotspotSession"].objects.filter(status="active", expires_at__gt=now).count()
    hotspot_by_plan = list(
        m["HotspotSession"].objects.filter(status="active", expires_at__gt=now)
        .values("plan__name").annotate(sessions=Count("pk")).order_by("-sessions")[:10]
    )
    return {
        "pppoe": {"active": agg["active"], "expired": agg["expired"], "suspended": agg["suspended"]},
        "pppoe_by_plan": [{"plan": r["plan__name"], "subscribers": r["subscribers"]} for r in by_plan],
        "hotspot": {"active_sessions": hotspot_active},
        "hotspot_by_plan": [{"plan": r["plan__name"], "sessions": r["sessions"]} for r in hotspot_by_plan],
    }


def expiring_subscribers(days: int = 7, with_rows: bool = True) -> dict:
    m = _models()
    now = timezone.now()
    days = max(1, min(int(days), 30))
    base = _pppoe_creds(m).filter(is_enabled=True, expiration_date__gt=now, expiration_date__lte=now + timedelta(days=days))
    priced = base.annotate(price=_plan_price_subquery(m))
    agg = priced.aggregate(
        count=Count("pk"),
        revenue=Sum("price"),
        count_3d=Count("pk", filter=Q(expiration_date__lte=now + timedelta(days=3))),
        revenue_3d=Sum("price", filter=Q(expiration_date__lte=now + timedelta(days=3))),
    )
    out = {
        "window_days": days,
        "count": agg["count"] or 0,
        "revenue_at_risk": _money(agg["revenue"]),
        "count_3d": agg["count_3d"] or 0,
        "revenue_at_risk_3d": _money(agg["revenue_3d"]),
        "rows": [],
    }
    if with_rows:
        rows = priced.order_by("expiration_date").values("customer__customer_code", "username", "expiration_date", "price")[:MAX_ROWS]
        out["rows"] = [
            {
                "customer_code": r["customer__customer_code"],
                "username": r["username"],
                "expires_at": r["expiration_date"].isoformat() if r["expiration_date"] else None,
                "plan_price": _money(r["price"]),
            }
            for r in rows
        ]
    return out


def expired_recently(days: int = 7) -> dict:
    m = _models()
    now = timezone.now()
    qs = _pppoe_creds(m).filter(expiration_date__lte=now, expiration_date__gt=now - timedelta(days=days)).annotate(
        price=_plan_price_subquery(m)
    )
    agg = qs.aggregate(count=Count("pk"), revenue=Sum("price"))
    return {"window_days": days, "count": agg["count"] or 0, "revenue_potential": _money(agg["revenue"])}


# --------------------------------------------------------------------------- plans
def list_plans(limit: int = 30) -> dict:
    m = _models()
    pppoe = list(
        m["Plan"].objects.filter(is_active=True, plan_type__in=["PPPOE", "INTERNET", "STATIC"])
        .order_by("base_price")
        .values("name", "plan_type", "base_price", "validity_type", "duration_days", "download_speed", "upload_speed", "speed_unit", "data_limit")[:limit]
    )
    hotspot = list(
        m["HotspotPlan"].objects.filter(is_active=True)
        .order_by("price")
        .values("name", "price", "validity_type", "validity_value", "duration_minutes", "download_speed", "upload_speed",
                "valid_time_windows", "is_free_trial")[:limit]
    )
    return {
        "pppoe_plans": [
            {
                "name": p["name"], "type": p["plan_type"], "price": _money(p["base_price"]),
                "validity": f'{p["duration_days"]} days' if p["validity_type"] != "UNLIMITED" else "unlimited",
                "speed": f'{p["download_speed"]}/{p["upload_speed"]} {p["speed_unit"]}' if p["download_speed"] else None,
                "data_limit_gb": p["data_limit"],
            } for p in pppoe
        ],
        "hotspot_plans": [
            {
                "name": p["name"], "price": _money(p["price"]),
                "validity": f'{p["duration_minutes"]} minutes',
                "speed": f'{p["download_speed"]}/{p["upload_speed"]}' if p["download_speed"] else None,
                "valid_time_windows": p["valid_time_windows"] or {},
                "free_trial": bool(p["is_free_trial"]),
            } for p in hotspot
        ],
    }


def idle_hotspot_plans(days: int = 14) -> dict:
    m = _models()
    since = timezone.now() - timedelta(days=days)
    sold = set(
        m["HotspotSession"].objects.filter(created_at__gte=since, status__in=["paid", "active", "expired"])
        .values_list("plan_id", flat=True).distinct()
    )
    idle = m["HotspotPlan"].objects.filter(is_active=True, is_free_trial=False, created_at__lt=since).exclude(pk__in=sold)
    names = list(idle.order_by("name").values_list("name", flat=True)[:MAX_ROWS])
    return {"window_days": days, "count": idle.count(), "names": names}


# --------------------------------------------------------------------------- payments
def payment_summary(days: int = 30) -> dict:
    m = _models()
    days = max(1, min(int(days), 90))
    since = timezone.now() - timedelta(days=days)
    qs = m["Payment"].objects.filter(payment_date__gte=since)
    by_status = list(qs.values("status").annotate(count=Count("pk"), amount=Sum("amount")).order_by("-count"))
    done = qs.filter(status="COMPLETED")
    total = done.aggregate(count=Count("pk"), amount=Sum("amount"))
    by_method = list(done.values("payment_method__name").annotate(count=Count("pk"), amount=Sum("amount")).order_by("-amount")[:10])
    by_day = list(
        done.filter(payment_date__gte=timezone.now() - timedelta(days=min(days, 31)))
        .annotate(day=TruncDate("payment_date")).values("day").annotate(count=Count("pk"), amount=Sum("amount")).order_by("day")
    )
    return {
        "period_days": days,
        "completed_total": {"count": total["count"] or 0, "amount": _money(total["amount"])},
        "by_status": [{"status": r["status"], "count": r["count"], "amount": _money(r["amount"])} for r in by_status],
        "by_method": [{"method": r["payment_method__name"] or "Unknown", "count": r["count"], "amount": _money(r["amount"])} for r in by_method],
        "by_day": [{"date": r["day"].isoformat(), "count": r["count"], "amount": _money(r["amount"])} for r in by_day],
    }


def failure_rate(day_start, baseline_days: int = 7) -> dict:
    """Failure rate since ``day_start`` vs the trailing baseline before it."""
    m = _models()
    P = m["Payment"].objects

    def rate(qs):
        a = qs.aggregate(failed=Count("pk", filter=Q(status="FAILED")), done=Count("pk", filter=Q(status="COMPLETED")))
        total = (a["failed"] or 0) + (a["done"] or 0)
        return (a["failed"] or 0), total

    f_t, n_t = rate(P.filter(payment_date__gte=day_start))
    f_b, n_b = rate(P.filter(payment_date__gte=day_start - timedelta(days=baseline_days), payment_date__lt=day_start))
    return {
        "today_failed": f_t, "today_attempts": n_t,
        "today_rate_pct": round(100 * f_t / n_t, 1) if n_t else 0.0,
        "baseline_failed": f_b, "baseline_attempts": n_b,
        "baseline_rate_pct": round(100 * f_b / n_b, 1) if n_b else 0.0,
    }


def revenue_trend(days: int = 7) -> dict:
    m = _models()
    now = timezone.now()
    days = max(1, min(int(days), 90))
    done = m["Payment"].objects.filter(status="COMPLETED")
    cur = done.filter(payment_date__gte=now - timedelta(days=days)).aggregate(a=Sum("amount"), c=Count("pk"))
    prev = done.filter(payment_date__gte=now - timedelta(days=2 * days), payment_date__lt=now - timedelta(days=days)).aggregate(a=Sum("amount"), c=Count("pk"))
    cur_a, prev_a = _money(cur["a"]), _money(prev["a"])
    change = round((cur_a - prev_a) / prev_a * 100, 1) if prev_a else None
    return {
        "period_days": days,
        "current": {"amount": cur_a, "payments": cur["c"] or 0},
        "previous": {"amount": prev_a, "payments": prev["c"] or 0},
        "change_pct": change,
    }


# --------------------------------------------------------------------------- routers
def router_status(offline_minutes: int | None = None) -> dict:
    m = _models()
    now = timezone.now()
    routers = list(m["Router"].objects.filter(is_active=True).order_by("name").values("pk", "name", "status", "last_seen")[:100])
    rows = []
    for r in routers:
        offline_for = None
        if r["status"] == "offline":
            offline_for = int((now - r["last_seen"]).total_seconds() // 60) if r["last_seen"] else None
        rows.append({
            "pk": str(r["pk"]), "name": r["name"], "status": r["status"],
            "last_seen": r["last_seen"].isoformat() if r["last_seen"] else None,
            "offline_minutes": offline_for,
        })
    if offline_minutes is not None:
        rows = [
            r for r in rows
            if r["status"] == "offline" and (r["offline_minutes"] is None or r["offline_minutes"] > offline_minutes)
        ]
    return {"total": len(routers), "rows": rows}


# --------------------------------------------------------------------------- tickets
def ticket_summary() -> dict:
    m = _models()
    T = m["SupportTicket"].objects
    open_qs = T.exclude(status__in=["resolved", "closed"])

    def grouped(field):
        return {r[field]: r["n"] for r in T.values(field).annotate(n=Count("pk"))}

    recent = list(open_qs.order_by("-created_at").values("subject", "status", "priority", "category")[:MAX_ROWS])
    return {
        "by_status": grouped("status"), "by_priority": grouped("priority"), "by_category": grouped("category"),
        "open_total": open_qs.count(), "recent_open": recent,
    }


# --------------------------------------------------------------------------- sms
def sms_summary(days: int = 30) -> dict:
    m = _models()
    days = max(1, min(int(days), 90))
    wallet = m["TenantSMSWallet"].objects.filter(is_active=True).first()
    since = timezone.now() - timedelta(days=days)
    counts = m["SMSMessage"].objects.filter(created_at__gte=since).aggregate(
        sent=Count("pk", filter=Q(status__in=["sent", "delivered"])),
        delivered=Count("pk", filter=Q(status="delivered")),
        failed=Count("pk", filter=Q(status="failed")),
        pending=Count("pk", filter=Q(status="pending")),
    )
    return {
        "period_days": days,
        "wallet_units": float(wallet.sms_units) if wallet else None,
        "wallet_configured": wallet is not None,
        **{k: v or 0 for k, v in counts.items()},
    }
