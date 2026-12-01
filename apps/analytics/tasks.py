import logging

from celery import shared_task
from django.utils import timezone
from django_tenants.utils import get_public_schema_name, schema_context

logger = logging.getLogger(__name__)

STAGGER_SECONDS = 20


def target_year(today):
    """Year to compute on `today`, or None outside Dec / 1 Jan (1 Jan = final freeze of last year)."""
    if today.month == 12:
        return today.year
    if today.month == 1 and today.day == 1:
        return today.year - 1
    return None


@shared_task(ignore_result=True)
def compute_wrapped_tenant(tenant_id, year):
    from apps.analytics.wrapped import counted_tenants, get_or_compute

    with schema_context(get_public_schema_name()):
        tenant = counted_tenants().filter(pk=tenant_id).first()
    if tenant:
        get_or_compute(year, tenant, refresh=True)


@shared_task(ignore_result=True)
def compute_wrapped_all():
    """Nightly: queue one staggered refresh per tenant (RADIUS aggregations are heavy)."""
    from apps.analytics.wrapped import counted_tenants

    year = target_year(timezone.localdate())
    if year is None:
        return
    with schema_context(get_public_schema_name()):
        ids = list(counted_tenants().values_list('pk', flat=True))
    for i, tenant_id in enumerate(ids):
        compute_wrapped_tenant.apply_async(args=(str(tenant_id), year), countdown=i * STAGGER_SECONDS)
    logger.info("[wrapped] queued %s tenants for %s", len(ids), year)
