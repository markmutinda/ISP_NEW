"""
Find and correct tenant subscriptions that run further ahead than their
payments justify.

Background
----------
Before commit 6b97a4d a lapsed renewal (or a trial conversion, or a super admin
reactivation) started the new period "now" but kept the OLD billing day. A
tenant with a 28th billing day who paid on the 2nd got until the 28th of the
*next* month: ~57 days for one payment.

Every subscription whose next renewal is more than one period away falls into
one of three groups, and only the first is a billing error:

``inflated``
    The current period is longer than one period AND carries the bug's exact
    fingerprint: the end is the calendar month (or year) after the start, at
    the same time of day, landing on the old billing day. Code made it, not a
    person. Safe to trim.

``unverified``
    The current period is longer than one period but does NOT carry the
    fingerprint. Almost always a super admin "set expiry" / "extend days"
    (those are stored at midnight) or a goodwill extension. Never trimmed
    automatically: review it with whoever granted it.

``paid_ahead``
    The current period is a normal length but starts in the future: the
    tenant renewed early, so the new month is stacked on the one they are in.
    They paid for it. Never trimmed.

The trim itself is in ``trim_subscription`` and is used by the
``trim_subscription_excess`` management command.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta

from django.utils import timezone

INFLATED = "inflated"
UNVERIFIED = "unverified"
PAID_AHEAD = "paid_ahead"

CATEGORY_ADVICE = {
    INFLATED: "Trim: billing-day bug gave more than one period for one payment.",
    UNVERIFIED: "Review: longer than one period but not made by the bug (likely a manual extension). Not trimmed automatically.",
    PAID_AHEAD: "Keep: tenant renewed early; the extra time is paid for.",
}

# How far either side of the period start a payment may be and still count as
# the payment that opened it (callbacks can land a little after the STK push).
EVIDENCE_WINDOW = timedelta(days=2)


def period_limit(billing_period: str) -> timedelta:
    return timedelta(days=366 if billing_period == "yearly" else 31)


def _months(billing_period: str) -> int:
    return 12 if billing_period == "yearly" else 1


def has_bug_fingerprint(start: datetime, end: datetime, billing_period: str) -> bool:
    """
    True when ``end`` is exactly what the old code produced from ``start``:
    one calendar step later, on some billing day, at the same time of day.
    """
    from .models import CompanySubscription

    if not start or not end or end <= start:
        return False
    try:
        expected = CompanySubscription._add_months(start, _months(billing_period), end.day)
    except ValueError:
        return False
    return expected == end


def correct_period_end(start: datetime, billing_period: str) -> tuple[datetime, int]:
    """One period from ``start``, with ``start``'s day as the billing day."""
    from .models import CompanySubscription

    probe = CompanySubscription(billing_period=billing_period)
    end = probe.begin_new_period(start)
    return end, probe.billing_anchor_day


@dataclass
class Finding:
    subscription_id: str
    company: str
    schema: str
    plan: str
    billing_period: str
    status: str
    period_start: datetime
    period_end: datetime
    anchor_day: int | None
    span_days: int
    days_left: int
    category: str
    evidence: str
    correct_end: datetime | None = None
    trim_to: datetime | None = None
    new_anchor_day: int | None = None
    excess_days: int = 0
    days_removed: int = 0
    notes: list[str] = field(default_factory=list)

    @property
    def advice(self) -> str:
        return CATEGORY_ADVICE[self.category]

    @property
    def trimmable(self) -> bool:
        return self.trim_to is not None and self.trim_to < self.period_end

    def as_row(self) -> dict:
        row = asdict(self)
        for key, value in list(row.items()):
            if isinstance(value, datetime):
                row[key] = timezone.localtime(value).strftime("%Y-%m-%d %H:%M")
        row["notes"] = "; ".join(self.notes)
        row["advice"] = self.advice
        return row


def _payment_evidence(sub, start: datetime) -> str:
    """Describe the payment (or trial conversion) that opened this period."""
    payments = [p for p in getattr(sub, "_completed_payments", []) if p.completed_at]
    near = [
        p for p in payments
        if abs((p.activation_applied_at or p.completed_at) - start) <= EVIDENCE_WINDOW
    ]
    if near:
        p = near[0]
        ref = p.mpesa_receipt or p.bank_reference or str(p.id)[:8]
        return f"paid KES {p.amount:,.0f} on {timezone.localtime(p.completed_at):%Y-%m-%d} ({ref})"
    if sub.converted_from_trial_at and abs(sub.converted_from_trial_at - start) <= EVIDENCE_WINDOW:
        return f"trial converted {timezone.localtime(sub.converted_from_trial_at):%Y-%m-%d}"
    if sub.trial_ends_at and abs(sub.trial_ends_at - start) <= EVIDENCE_WINDOW:
        return "paid during trial, billing deferred to trial end"
    if payments:
        p = payments[0]
        return f"no payment at period start; last paid {timezone.localtime(p.completed_at):%Y-%m-%d}"
    return "no completed payment on record"


def _early_payment_evidence(sub, start: datetime) -> str:
    """For a stacked period: the payment made before it began."""
    payments = [p for p in getattr(sub, "_completed_payments", []) if p.completed_at]
    lookback = start - period_limit(sub.billing_period) - EVIDENCE_WINDOW
    early = [p for p in payments if lookback <= p.completed_at <= start + EVIDENCE_WINDOW]
    if early:
        p = early[0]
        ref = p.mpesa_receipt or p.bank_reference or str(p.id)[:8]
        return f"renewed early: KES {p.amount:,.0f} on {timezone.localtime(p.completed_at):%Y-%m-%d} ({ref})"
    return "no early payment found; check for a manual extension"


def classify(sub, *, now: datetime | None = None, min_notice_days: int = 7) -> Finding | None:
    """
    Return a Finding when the subscription runs more than one period ahead
    or its current period is longer than one period; otherwise None.
    """
    now = now or timezone.now()
    start, end = sub.current_period_start, sub.current_period_end
    if not start or not end:
        return None

    limit = period_limit(sub.billing_period)
    span = end - start
    left = end - now
    if span <= limit and left <= limit:
        return None

    tenant = getattr(sub.company, "tenant", None)
    finding = Finding(
        subscription_id=str(sub.pk),
        company=sub.company.name,
        schema=getattr(tenant, "schema_name", "") or "",
        plan=getattr(sub.plan, "name", "") or "",
        billing_period=sub.billing_period,
        status=sub.status,
        period_start=start,
        period_end=end,
        anchor_day=sub.billing_anchor_day,
        span_days=span.days,
        days_left=max(0, left.days),
        category=PAID_AHEAD,
        evidence="",
    )

    if span <= limit:
        finding.category = PAID_AHEAD
        finding.evidence = _early_payment_evidence(sub, start)
        return finding

    finding.category = INFLATED if has_bug_fingerprint(start, end, sub.billing_period) else UNVERIFIED
    finding.evidence = _payment_evidence(sub, start)

    correct_end, anchor = correct_period_end(start, sub.billing_period)
    finding.correct_end = correct_end
    finding.excess_days = max(0, (end - correct_end).days)

    # Never pull a renewal date into the past or the next few days: the tenant
    # would be locked out with no warning. Keep at least ``min_notice_days``.
    floor = now + timedelta(days=max(0, int(min_notice_days)))
    trim_to, new_anchor = correct_end, anchor
    if trim_to < floor:
        trim_to = floor
        new_anchor = max(1, min(31, floor.day))
        finding.notes.append(f"kept {min_notice_days} days' notice; correct end {timezone.localtime(correct_end):%Y-%m-%d} has passed or is too close")
    if trim_to < end:
        finding.trim_to = trim_to
        finding.new_anchor_day = new_anchor
        finding.days_removed = (end - trim_to).days
    else:
        finding.notes.append("nothing left to trim after the notice period")
    if sub.status != "active":
        finding.notes.append(f"status is {sub.status}")
    return finding


def subscriptions_queryset(tenant_filters=None):
    """Non-trial, non-perpetual subscriptions with completed payments prefetched."""
    from django.db.models import Prefetch

    from .models import CompanySubscription, SubscriptionPayment
    from .perpetual import PERPETUAL_PERIOD_END, perpetual_q

    qs = (
        CompanySubscription.objects.select_related("company", "company__tenant", "plan")
        .filter(is_trial=False, current_period_start__isnull=False, current_period_end__isnull=False)
        .exclude(status__in=["cancelled", "trialing"])
        .exclude(current_period_end__gte=PERPETUAL_PERIOD_END - timedelta(days=1))
        .exclude(perpetual_q("company__tenant__"))
        .prefetch_related(
            Prefetch(
                "payments",
                queryset=SubscriptionPayment.objects.filter(status="completed").order_by("-completed_at"),
                to_attr="_completed_payments",
            )
        )
        .order_by("company__name")
    )
    filters = [str(v).strip().lower() for v in tenant_filters or [] if str(v).strip()]
    if not filters:
        return list(qs)
    selected = []
    for sub in qs:
        tenant = getattr(sub.company, "tenant", None)
        labels = {
            sub.company.name.lower(),
            str(getattr(tenant, "schema_name", "") or "").lower(),
            str(getattr(tenant, "subdomain", "") or "").lower(),
        }
        if any(f == label or f in label for f in filters for label in labels if label):
            selected.append(sub)
    return selected


def find_extended(tenant_filters=None, *, now=None, min_notice_days: int = 7) -> list[Finding]:
    now = now or timezone.now()
    findings = []
    for sub in subscriptions_queryset(tenant_filters):
        finding = classify(sub, now=now, min_notice_days=min_notice_days)
        if finding:
            findings.append(finding)
    order = {INFLATED: 0, UNVERIFIED: 1, PAID_AHEAD: 2}
    findings.sort(key=lambda f: (order[f.category], -f.excess_days, -f.days_left, f.company.lower()))
    return findings


# ── Trim and rollback ────────────────────────────────────────────────────────

def _iso(value):
    return value.isoformat() if value else None


def trim_subscription(finding: Finding, *, reason: str = "", actor: str = "") -> dict | None:
    """
    Move one subscription's period end back to ``finding.trim_to``.

    Locks the row and re-checks that start/end still match what was audited,
    so a payment that lands meanwhile is never overwritten. Returns the backup
    record (everything needed to undo it) or None when skipped.
    """
    from django.db import transaction

    from .models import BillingCycle, CompanySubscription, SubscriptionPayment

    if not finding.trimmable:
        return None

    with transaction.atomic():
        sub = (
            CompanySubscription.objects.select_for_update(of=("self",))
            .select_related("company", "company__tenant")
            .get(pk=finding.subscription_id)
        )
        if sub.current_period_start != finding.period_start or sub.current_period_end != finding.period_end:
            return None
        tenant = getattr(sub.company, "tenant", None)
        old_end, old_anchor = sub.current_period_end, sub.billing_anchor_day
        new_end = finding.trim_to

        record = {
            "subscription_id": str(sub.pk),
            "company": sub.company.name,
            "schema": getattr(tenant, "schema_name", "") or "",
            "category": finding.category,
            "period_start": _iso(sub.current_period_start),
            "old_period_end": _iso(old_end),
            "new_period_end": _iso(new_end),
            "old_anchor_day": old_anchor,
            "new_anchor_day": finding.new_anchor_day,
            "days_removed": finding.days_removed,
            "billing_cycles": [],
            "payments": [],
            "tenant_expiry": None,
            "reason": reason,
            "actor": actor,
            "trimmed_at": _iso(timezone.now()),
        }

        sub.current_period_end = new_end
        sub.billing_anchor_day = finding.new_anchor_day
        sub.save(update_fields=["current_period_end", "billing_anchor_day", "updated_at"])

        if tenant:
            # The open billing cycle mirrors the period; keep it in step.
            for cycle in BillingCycle.objects.select_for_update().filter(
                tenant=tenant, subscription=sub, status="active", end_date=old_end,
            ):
                record["billing_cycles"].append({"id": str(cycle.pk), "old_end_date": _iso(cycle.end_date)})
                cycle.end_date = new_end
                cycle.save(update_fields=["end_date"])

            # Legacy mirror used by some super admin screens.
            if tenant.subscription_expiry and tenant.subscription_expiry == timezone.localtime(old_end).date():
                record["tenant_expiry"] = tenant.subscription_expiry.isoformat()
                tenant.subscription_expiry = timezone.localtime(new_end).date()
                tenant.save(update_fields=["subscription_expiry"])

        # A payment whose recorded window runs past the new end would make
        # repair_completed_subscription_payments think it was never applied
        # and extend the tenant again. Align it with the corrected period.
        for payment in SubscriptionPayment.objects.select_for_update().filter(
            subscription=sub, status="completed", period_end__gt=new_end, period_end__lte=old_end,
        ):
            record["payments"].append({"id": str(payment.pk), "old_period_end": _iso(payment.period_end)})
            payment.period_end = new_end
            payment.save(update_fields=["period_end"])

        _write_audit_log(tenant, sub, record, action_note="trim")

        if tenant:
            from apps.core.hotspot_lock import invalidate_hotspot_lock
            transaction.on_commit(lambda s=tenant.schema_name: invalidate_hotspot_lock(s))
    return record


def rollback_trim(record: dict) -> str:
    """Undo one ``trim_subscription`` record. Returns 'restored' or a skip reason."""
    from django.db import transaction
    from django.utils.dateparse import parse_date, parse_datetime

    from .models import BillingCycle, CompanySubscription, SubscriptionPayment

    new_end = parse_datetime(record["new_period_end"])
    old_end = parse_datetime(record["old_period_end"])
    start = parse_datetime(record["period_start"])

    with transaction.atomic():
        sub = (
            CompanySubscription.objects.select_for_update(of=("self",))
            .select_related("company", "company__tenant")
            .filter(pk=record["subscription_id"]).first()
        )
        if not sub:
            return "subscription no longer exists"
        if sub.current_period_start != start or sub.current_period_end != new_end:
            return "changed since the trim (a renewal or manual edit); left as is"
        tenant = getattr(sub.company, "tenant", None)

        sub.current_period_end = old_end
        sub.billing_anchor_day = record.get("old_anchor_day")
        sub.save(update_fields=["current_period_end", "billing_anchor_day", "updated_at"])

        for item in record.get("billing_cycles", []):
            BillingCycle.objects.filter(pk=item["id"], end_date=new_end).update(
                end_date=parse_datetime(item["old_end_date"])
            )
        for item in record.get("payments", []):
            SubscriptionPayment.objects.filter(pk=item["id"], period_end=new_end).update(
                period_end=parse_datetime(item["old_period_end"])
            )
        if tenant and record.get("tenant_expiry"):
            tenant.subscription_expiry = parse_date(record["tenant_expiry"])
            tenant.save(update_fields=["subscription_expiry"])

        _write_audit_log(tenant, sub, record, action_note="rollback")
        if tenant:
            from apps.core.hotspot_lock import invalidate_hotspot_lock
            transaction.on_commit(lambda s=tenant.schema_name: invalidate_hotspot_lock(s))
    return "restored"


def _write_audit_log(tenant, sub, record: dict, *, action_note: str):
    """Best effort: the JSON backup file is the primary record."""
    import logging

    try:
        from apps.core.models import AuditLog

        AuditLog.objects.create(
            action="update",
            model_name="CompanySubscription",
            object_id=str(sub.pk),
            object_repr=f"{sub.company.name}: period {action_note}"[:255],
            changes={"operation": f"subscription_period_{action_note}", **record},
            tenant=tenant,
        )
    except Exception:
        logging.getLogger(__name__).warning(
            "Could not write audit log for subscription %s %s", sub.pk, action_note, exc_info=True
        )


# ── Tenant notice ────────────────────────────────────────────────────────────

NOTICE_TEMPLATE = (
    "Hi {name}, we corrected a billing date error on your Netily subscription. "
    "Your last payment covers one month, so your next renewal is {new_date} "
    "(it was showing {old_date}). Nothing else changes. Questions? Reply to this message."
)


def notify_tenant(record: dict, template: str = NOTICE_TEMPLATE) -> tuple[int, int]:
    """SMS the tenant's billing recipients about the corrected date. Returns (sent, failed)."""
    import logging

    from django.utils.dateparse import parse_datetime
    from django_tenants.utils import get_public_schema_name, schema_context

    from apps.core.models import Tenant

    from .reminder_recipients import tenant_billing_recipients, with_extra_billing_contacts
    from .reminder_service import _fmt_phone, _master_backend

    log = logging.getLogger(__name__)
    with schema_context(get_public_schema_name()):
        tenant = Tenant.objects.filter(schema_name=record.get("schema")).first()
    if not tenant:
        return 0, 0
    recipients = with_extra_billing_contacts(tenant, tenant_billing_recipients(tenant))
    phones, seen = [], set()
    for r in recipients:
        phone = r.get("phone_number")
        if phone and _fmt_phone(phone) not in seen:
            seen.add(_fmt_phone(phone))
            phones.append((phone, r.get("first_name") or ""))
    if not phones:
        return 0, 0

    new_date = timezone.localtime(parse_datetime(record["new_period_end"])).strftime("%d %b %Y")
    old_date = timezone.localtime(parse_datetime(record["old_period_end"])).strftime("%d %b %Y")
    backend = _master_backend()
    sent = failed = 0
    for phone, name in phones:
        message = template.format(name=name or "there", new_date=new_date, old_date=old_date, company=record.get("company", ""))
        try:
            ok, _provider_id, _cost = backend.send(_fmt_phone(phone), message)
        except Exception:
            log.exception("Trim notice SMS failed for %s", record.get("schema"))
            ok = False
        sent += 1 if ok else 0
        failed += 0 if ok else 1
    return sent, failed
