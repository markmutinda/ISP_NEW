"""
Perpetual (never-expiring) subscriptions.

Some workspaces - currently the public demo (demo.netily.co.ke) - must stay up
and fully browsable forever: no trial expiry, no past_due lockout, no billing
cycles, no renewal reminders.  The set of such tenants is driven by the
``PERPETUAL_SUBSCRIPTION_TENANTS`` setting, which defaults to
``DEMO_MODE_TENANTS`` (the same identification DemoModeReadOnlyMiddleware uses),
matched case-insensitively against ``Tenant.schema_name`` / ``Tenant.subdomain``.

Every enforcement path (is_active, trial/grace lifecycle tasks, reminders,
invoice generation, the access middleware, the hotspot lock, the API payload)
calls into this module so the rule lives in one place.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone as dt_timezone

from django.conf import settings
from django.db.models import Q

logger = logging.getLogger(__name__)

# Far-future period end used for perpetual subscriptions.
PERPETUAL_PERIOD_END = datetime(2099, 12, 31, 23, 59, 59, tzinfo=dt_timezone.utc)


def perpetual_identifiers() -> set:
    """Lower-cased schema names / subdomains that never expire."""
    raw = getattr(settings, "PERPETUAL_SUBSCRIPTION_TENANTS", None)
    if raw is None:
        raw = getattr(settings, "DEMO_MODE_TENANTS", None)
    if raw is None:
        raw = ("demo",)
    if isinstance(raw, str):
        raw = [raw]
    return {str(v).strip().lower() for v in raw if str(v).strip()}


def perpetual_q(prefix: str = "") -> Q:
    """
    Q matching perpetual tenants, for use with ``.exclude(...)``.

    ``prefix`` is the lookup path to the Tenant, e.g. ``"tenant__"`` for
    BillingCycle or ``"company__tenant__"`` for CompanySubscription; use ``""``
    on the Tenant model itself.
    """
    ids = perpetual_identifiers()
    return Q(**{f"{prefix}schema_name__in": ids}) | Q(**{f"{prefix}subdomain__in": ids})


def _tenant_matches(tenant) -> bool:
    ids = perpetual_identifiers()
    for attr in ("schema_name", "subdomain"):
        value = str(getattr(tenant, attr, "") or "").strip().lower()
        if value and value in ids:
            return True
    return False


def is_perpetual_tenant(obj) -> bool:
    """
    True when ``obj`` belongs to a perpetual tenant.

    Accepts a Tenant, a Company (resolved through its reverse ``tenant``), a
    CompanySubscription / BillingCycle (resolved through ``.company`` /
    ``.tenant``), or a plain schema-name / subdomain string.  Never raises.
    """
    if obj is None:
        return False
    try:
        if isinstance(obj, str):
            return obj.strip().lower() in perpetual_identifiers()
        if _tenant_matches(obj):
            return True
        # Tenant -> its own fields were checked above; otherwise hop one level.
        tenant = getattr(obj, "tenant", None)
        if tenant is not None and tenant is not obj and _tenant_matches(tenant):
            return True
        company = getattr(obj, "company", None)
        if company is not None and company is not obj:
            tenant = getattr(company, "tenant", None)
            if tenant is not None and _tenant_matches(tenant):
                return True
    except Exception:  # fail closed on enforcement: treat unknowns as normal tenants
        logger.debug("is_perpetual_tenant lookup failed", exc_info=True)
    return False


def ensure_perpetual_subscriptions(dry_run: bool = False) -> list:
    """
    Idempotently force every perpetual tenant's CompanySubscription into a
    permanently active state.  Returns a list of human-readable change lines
    (empty when nothing needed changing).  Payment history is never deleted;
    unpaid 'invoiced' billing cycles are marked 'paid' so nothing can lock the
    workspace.
    """
    from django_tenants.utils import get_public_schema_name, schema_context

    from apps.core.models import Tenant
    from apps.subscriptions.models import BillingCycle, CompanySubscription

    changes: list = []
    with schema_context(get_public_schema_name()):
        tenants = Tenant.objects.filter(perpetual_q()).select_related("company")
        for tenant in tenants:
            company = getattr(tenant, "company", None)
            if company is None:
                continue
            sub = CompanySubscription.objects.filter(company=company).first()
            if sub is None:
                changes.append(f"[{tenant.schema_name}] has no CompanySubscription; nothing to do")
                continue

            updates = {}
            if sub.status != "active":
                updates["status"] = "active"
            if sub.is_trial:
                updates["is_trial"] = False
                if not sub.converted_from_trial_at:
                    from django.utils import timezone

                    updates["converted_from_trial_at"] = timezone.now()
            if not sub.current_period_end or sub.current_period_end < PERPETUAL_PERIOD_END:
                updates["current_period_end"] = PERPETUAL_PERIOD_END
            if sub.cancel_at_period_end:
                updates["cancel_at_period_end"] = False
            if sub.cancelled_at:
                updates["cancelled_at"] = None
            if updates:
                changes.append(
                    f"[{tenant.schema_name}] subscription: "
                    + ", ".join(f"{k}={getattr(sub, k)!r}->{v!r}" for k, v in updates.items())
                )
                if not dry_run:
                    for key, value in updates.items():
                        setattr(sub, key, value)
                    sub.save(update_fields=list(updates) + ["updated_at"])

            stuck = BillingCycle.objects.filter(tenant=tenant, status="invoiced")
            count = stuck.count()
            if count:
                changes.append(f"[{tenant.schema_name}] marking {count} invoiced billing cycle(s) as paid")
                if not dry_run:
                    stuck.update(status="paid", grace_ends_at=None)

        if changes and not dry_run:
            try:
                from apps.core.hotspot_lock import invalidate_hotspot_lock

                for tenant in Tenant.objects.filter(perpetual_q()):
                    invalidate_hotspot_lock(tenant.schema_name)
            except Exception:
                logger.debug("hotspot lock invalidation failed", exc_info=True)
    return changes
