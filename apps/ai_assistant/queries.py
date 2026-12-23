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

from django.db.models import Count, DecimalField, Max, OuterRef, Q, Subquery, Sum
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


# --------------------------------------------------------------------------- performance & advice
# These feed the "which subscriber performs best", "how is my hotspot doing"
# and "how can I run this better" questions. Rows identify people only by
# customer code (PPPoE) or a masked phone (hotspot), never names or numbers.

HOTSPOT_SOLD = ("paid", "active", "expired")


def _mask(phone) -> str:
    from apps.ai_assistant.redaction import mask_phone

    return mask_phone(phone)


def top_subscribers(days: int = 90, service: str = "all", limit: int = MAX_ROWS) -> dict:
    """Highest-paying subscribers in the window: PPPoE by customer, hotspot by buyer phone."""
    m = _models()
    days = max(7, min(int(days), 365))
    limit = max(1, min(int(limit), MAX_ROWS))
    since = timezone.now() - timedelta(days=days)
    out: dict = {"period_days": days, "pppoe": [], "hotspot": []}

    if service in ("all", "pppoe"):
        paid = m["Payment"].objects.filter(status="COMPLETED", payment_date__gte=since, customer__isnull=False).exclude(service_type="HOTSPOT")
        total = paid.aggregate(a=Sum("amount"))["a"]
        rows = list(
            paid.values("customer_id", "customer__customer_code")
            .annotate(total=Sum("amount"), payments=Count("pk"), last=Max("payment_date"))
            .order_by("-total")[:limit]
        )
        plans: dict = {}
        ids = [r["customer_id"] for r in rows]
        for cid, plan in (
            m["ServiceConnection"].objects.filter(customer_id__in=ids, status="ACTIVE", plan__isnull=False)
            .order_by("customer_id", "-created_at").values_list("customer_id", "plan__name") if ids else ()
        ):
            plans.setdefault(cid, plan)  # newest active connection wins
        top_sum = sum(_money(r["total"]) for r in rows)
        out["pppoe"] = [
            {
                "rank": i + 1,
                "customer_code": r["customer__customer_code"],
                "total_paid": _money(r["total"]),
                "payments": r["payments"],
                "last_payment": r["last"].date().isoformat() if r["last"] else None,
                "current_plan": plans.get(r["customer_id"]),
            }
            for i, r in enumerate(rows)
        ]
        out["pppoe_revenue_total"] = _money(total)
        out["pppoe_top_share_pct"] = round(100 * top_sum / _money(total), 1) if total else None

    if service in ("all", "hotspot"):
        sold = m["HotspotSession"].objects.filter(status__in=HOTSPOT_SOLD, created_at__gte=since).exclude(phone_number="")
        total = sold.aggregate(a=Sum("amount"))["a"]
        rows = list(
            sold.values("phone_number")
            .annotate(total=Sum("amount"), purchases=Count("pk"), last=Max("created_at"))
            .order_by("-total")[:limit]
        )
        top_sum = sum(_money(r["total"]) for r in rows)
        out["hotspot"] = [
            {
                "rank": i + 1,
                "buyer": _mask(r["phone_number"]),
                "total_spent": _money(r["total"]),
                "purchases": r["purchases"],
                "last_purchase": r["last"].date().isoformat() if r["last"] else None,
            }
            for i, r in enumerate(rows)
        ]
        out["hotspot_revenue_total"] = _money(total)
        out["hotspot_top_share_pct"] = round(100 * top_sum / _money(total), 1) if total else None
    return out


def hotspot_performance(days: int = 30) -> dict:
    """Hotspot sales by plan, by hour of day and weekday, and how many buyers come back."""
    from django.db.models.functions import ExtractHour, ExtractIsoWeekDay

    m = _models()
    days = max(1, min(int(days), 90))
    sold = m["HotspotSession"].objects.filter(status__in=HOTSPOT_SOLD, created_at__gte=timezone.now() - timedelta(days=days))
    totals = sold.aggregate(sales=Count("pk"), revenue=Sum("amount"), buyers=Count("phone_number", distinct=True))
    by_plan = list(
        sold.values("plan__name", "plan__price")
        .annotate(sales=Count("pk"), revenue=Sum("amount"), buyers=Count("phone_number", distinct=True))
        .order_by("-revenue")[:15]
    )
    tz = timezone.get_current_timezone()
    by_hour = {r["h"]: r["n"] for r in sold.annotate(h=ExtractHour("created_at", tzinfo=tz)).values("h").annotate(n=Count("pk"))}
    by_wd = {r["d"]: r["n"] for r in sold.annotate(d=ExtractIsoWeekDay("created_at", tzinfo=tz)).values("d").annotate(n=Count("pk"))}
    repeat = (
        sold.exclude(phone_number="").values("phone_number").annotate(n=Count("pk")).filter(n__gt=1).count()
    )
    buyers = totals["buyers"] or 0
    peak = sorted(by_hour.items(), key=lambda kv: -kv[1])[:3]
    days_names = {1: "Mon", 2: "Tue", 3: "Wed", 4: "Thu", 5: "Fri", 6: "Sat", 7: "Sun"}
    return {
        "period_days": days,
        "sales": totals["sales"] or 0,
        "revenue": _money(totals["revenue"]),
        "unique_buyers": buyers,
        "repeat_buyers": repeat,
        "repeat_buyer_pct": round(100 * repeat / buyers, 1) if buyers else None,
        "avg_sale": round(_money(totals["revenue"]) / totals["sales"], 2) if totals["sales"] else None,
        "by_plan": [
            {"plan": r["plan__name"], "price": _money(r["plan__price"]), "sales": r["sales"], "revenue": _money(r["revenue"]),
             "buyers": r["buyers"]} for r in by_plan
        ],
        "peak_hours": [{"hour": f"{h:02d}:00", "sales": n} for h, n in peak],
        "by_weekday": [{"day": days_names[d], "sales": by_wd.get(d, 0)} for d in range(1, 8)],
        "idle_plans": idle_hotspot_plans(min(days, 30)),
    }


def retention_summary(days: int = 30) -> dict:
    """PPPoE renewals vs lapses. A renewal moves the expiry date forward, so a
    subscriber still expired is one who has not renewed."""
    m = _models()
    days = max(7, min(int(days), 90))
    now = timezone.now()
    since = now - timedelta(days=days)
    creds = _pppoe_creds(m)
    lapsed = expired_recently(days)
    dormant = creds.filter(expiration_date__lte=since).count()
    renewed = (
        m["Payment"].objects.filter(status="COMPLETED", payment_date__gte=since, customer__isnull=False, service_type="PPPOE")
        .values("customer_id").distinct().count()
    )
    from apps.customers.models import Customer

    new_customers = Customer.objects.filter(created_at__gte=since).count()
    base = renewed + lapsed["count"]
    return {
        "period_days": days,
        "renewed_customers": renewed,
        "lapsed_not_renewed": lapsed["count"],
        "lapsed_revenue_potential": lapsed["revenue_potential"],
        "renewal_rate_pct": round(100 * renewed / base, 1) if base else None,
        "dormant_over_period": dormant,
        "new_customers": new_customers,
        "expiring_next_7d": expiring_subscribers(7, with_rows=False)["count"],
        "note": "renewal_rate_pct is approximate: customers who paid for PPPoE in the period vs those whose service lapsed and is still expired.",
    }


def payment_health(days: int = 7) -> dict:
    """Failure rate vs the week before and the most common gateway failure causes."""
    m = _models()
    days = max(1, min(int(days), 30))
    start = timezone.now() - timedelta(days=days)
    rate = failure_rate(start, baseline_days=days)
    causes = list(
        m["Payment"].objects.filter(status="FAILED", payment_date__gte=start)
        .values("tuma_result_code").annotate(n=Count("pk")).order_by("-n")[:6]
    )
    pending_stuck = m["Payment"].objects.filter(status="PENDING", payment_date__lt=timezone.now() - timedelta(minutes=30),
                                                payment_date__gte=start).count()
    return {
        "period_days": days,
        "failure_causes": failure_breakdown(start),
        "failed": rate["today_failed"],
        "attempts": rate["today_attempts"],
        "failure_rate_pct": rate["today_rate_pct"],
        "previous_failure_rate_pct": rate["baseline_rate_pct"],
        "stuck_pending_over_30min": pending_stuck,
        "top_failure_codes": [{"code": r["tuma_result_code"], "count": r["n"]} for r in causes],
    }


# --------------------------------------------------------------------------- failure causes
# M-Pesa STK result codes grouped the way an ISP thinks about them. Codes win;
# the gateway's description is the fallback when a code is missing.
FAILURE_GROUPS = (
    ("cancelled", "Cancelled by customer"),
    ("timeout", "No response / timed out"),
    ("wrong_pin", "Wrong PIN"),
    ("other", "Other"),
)
_CODE_GROUP = {1032: "cancelled", 1037: "timeout", 1019: "timeout", 2001: "wrong_pin"}
_OTHER_REASON = {
    1: "Insufficient funds", 1001: "Another M-Pesa transaction in progress", 1025: "Prompt could not be sent",
    17: "Rejected by M-Pesa (limit or rule)", 26: "M-Pesa system busy", 9999: "Prompt could not be sent",
}


def classify_failure(code, text: str = "") -> tuple[str, str]:
    """(group, reason) for one failed payment."""
    try:
        code = int(code) if code not in (None, "") else None
    except (TypeError, ValueError):
        code = None
    if code in _CODE_GROUP:
        return _CODE_GROUP[code], ""
    t = (text or "").lower()
    if "cancel" in t:
        return "cancelled", ""
    if any(w in t for w in ("timeout", "timed out", "time out", "no response", "did not respond", "expired", "ds timeout")):
        return "timeout", ""
    if any(w in t for w in ("wrong pin", "invalid pin", "incorrect pin", "initiator information is invalid")):
        return "wrong_pin", ""
    if code in _OTHER_REASON:
        return "other", _OTHER_REASON[code]
    if "insufficient" in t or "balance" in t:
        return "other", "Insufficient funds"
    return "other", "Unknown or not reported"


def failure_breakdown(since, until=None) -> dict:
    """Failed payments since ``since`` grouped into cancelled / timed out / wrong PIN / other."""
    m = _models()
    qs = m["Payment"].objects.filter(status="FAILED", payment_date__gte=since)
    if until is not None:
        qs = qs.filter(payment_date__lt=until)
    counts = {key: 0 for key, _ in FAILURE_GROUPS}
    other: dict = {}
    for code, desc, reason in qs.values_list("tuma_result_code", "tuma_result_desc", "failure_reason")[:5000]:
        group, why = classify_failure(code, f"{desc or ''} {reason or ''}")
        counts[group] += 1
        if group == "other":
            other[why] = other.get(why, 0) + 1
    total = sum(counts.values())
    return {
        "total": total,
        "groups": [
            {"key": key, "label": label, "count": counts[key],
             "pct": round(100 * counts[key] / total, 1) if total else 0.0}
            for key, label in FAILURE_GROUPS
        ],
        "other_reasons": [{"reason": r, "count": n} for r, n in sorted(other.items(), key=lambda kv: -kv[1])[:4]],
    }
