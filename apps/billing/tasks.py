"""
Billing Celery Tasks — Cloud Controller Hotspot Tasks + Email Notifications

Periodic tasks for:
- Cleaning up expired hotspot sessions + RADIUS entries
- Expiring stale pending payments
- Sending billing reminder emails to customers
- Sending payment confirmation emails
- Sending hotspot expiry warnings
- Notifying expired hotspot sessions
- Auto-generating invoices for PPPoE subscribers
- Pruning stale hotspot clients

NOTE: billing models live in TENANT_APPS, so every query must
run inside the correct tenant schema.  We iterate over all tenants
using django_tenants' schema_context.
"""

import logging
from celery import shared_task
from datetime import timedelta

from django.db.models import F
from django.utils import timezone
from decimal import Decimal

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# HOTSPOT REVENUE RECORDING — ASYNC TASK (off the critical path)
# ─────────────────────────────────────────────────────────────────────────────

@shared_task(name='apps.billing.tasks.record_hotspot_revenue', queue='billing')
def record_hotspot_revenue(tenant_schema: str, amount_str: str):
    """
    Fire-and-forget task to record hotspot revenue against the tenant's
    active billing cycle. Called from HotspotSession.activate() via
    transaction.on_commit() so it doesn't block the activation path.
    
    Args:
        tenant_schema: The tenant's schema name
        amount_str: The amount as a string (to avoid Decimal serialization issues)
    """
    from django_tenants.utils import schema_context, get_public_schema_name
    from apps.subscriptions.models import BillingCycle
    from apps.core.models import Tenant

    try:
        amount = Decimal(amount_str)
    except (ValueError, TypeError):
        logger.warning("record_hotspot_revenue: invalid amount %s for %s", amount_str, tenant_schema)
        return

    with schema_context(get_public_schema_name()):
        try:
            tenant = Tenant.objects.get(schema_name=tenant_schema)
            active_cycle = BillingCycle.objects.filter(tenant=tenant, status='active').first()
            if active_cycle:
                BillingCycle.objects.filter(id=active_cycle.id).update(
                    hotspot_revenue_accumulated=F("hotspot_revenue_accumulated") + amount
                )
                logger.info(
                    "Recorded hotspot revenue %s for %s (cycle %s)",
                    amount, tenant_schema, active_cycle.id
                )
            else:
                logger.warning(
                    "No active billing cycle found for %s — revenue %s not recorded",
                    tenant_schema, amount
                )
        except Tenant.DoesNotExist:
            logger.warning("record_hotspot_revenue: tenant %s not found", tenant_schema)
        except Exception as e:
            logger.exception("record_hotspot_revenue failed for %s: %s", tenant_schema, e)


# ═══════════════════════════════════════════════════════════════════════════
# EXISTING TASKS
# ═══════════════════════════════════════════════════════════════════════════

def _for_each_tenant(callback):
    """
    Run *callback(tenant)* inside every active tenant's schema.
    Returns aggregated results dict.
    """
    from django_tenants.utils import schema_context
    from apps.core.models import Tenant

    totals = {}
    for tenant in Tenant.objects.exclude(schema_name='public'):
        try:
            with schema_context(tenant.schema_name):
                result = callback(tenant)
                for k, v in (result or {}).items():
                    totals[k] = totals.get(k, 0) + (v if isinstance(v, (int, float)) else 0)
        except Exception as e:
            logger.error(
                f"Billing task error in tenant '{tenant.schema_name}': {e}",
                exc_info=True,
            )
    return totals


@shared_task(name='apps.billing.tasks.cleanup_expired_hotspot_sessions')
def cleanup_expired_hotspot_sessions():
    """
    Periodic task: Clean up expired hotspot sessions.
    
    1. Finds active sessions past their expiry time
    2. Revokes RADIUS credentials (dual-write: tenant + public schema)
    3. Marks sessions as expired in the database
    
    Runs every 5 minutes via Celery Beat.
    """
    def _cleanup(tenant):
        from apps.billing.services.hotspot_radius_service import HotspotRadiusService
        from apps.billing.services.hotspot_activation import recover_stuck_hotspot_sessions
        service = HotspotRadiusService()
        count = service.cleanup_expired_sessions()
        recovered = recover_stuck_hotspot_sessions()
        if count or recovered:
            logger.info(f"[{tenant.schema_name}] cleaned={count} recovered_stuck={recovered}")
        return {'cleaned': count, 'recovered': recovered}

    try:
        return _for_each_tenant(_cleanup)
    except Exception as e:
        logger.error(f"Hotspot cleanup task failed: {e}", exc_info=True)
        return {'error': str(e)}


@shared_task(name='apps.billing.tasks.expire_stale_pending_payments')
def expire_stale_pending_payments():
    """
    Periodic task: Expire hotspot sessions stuck in 'pending' status.
    
    If a PayHero STK push was sent but never confirmed (user didn't enter PIN),
    the session stays pending forever. This task cleans them up after 10 minutes.
    
    Runs every 10 minutes via Celery Beat.
    """
    def _expire(tenant):
        from apps.billing.models.hotspot_models import HotspotSession

        cutoff = timezone.now() - timedelta(minutes=10)
        stale_sessions = HotspotSession.objects.filter(
            status='pending',
            created_at__lt=cutoff,
        ).exclude(payment__status='COMPLETED')
        count = stale_sessions.count()
        for session in stale_sessions:
            session.mark_failed('Payment timeout — STK push not confirmed')
        if count:
            logger.info(f"[{tenant.schema_name}] Expired {count} stale pending hotspot payments")
        return {'expired': count}

    try:
        return _for_each_tenant(_expire)
    except Exception as e:
        logger.error(f"Stale payment cleanup task failed: {e}", exc_info=True)
        return {'error': str(e)}


# ═══════════════════════════════════════════════════════════════════════════
# EMAIL NOTIFICATIONS — Billing reminders & payment confirmations
# ═══════════════════════════════════════════════════════════════════════════

def _send_customer_email(customer, template, subject, context):
    """
    Send an email to a customer. Tries Resend first, falls back to Gmail SMTP.
    """
    from django.conf import settings as django_settings
    from django.template.loader import render_to_string
    from django.utils.html import strip_tags
    from django.core.mail import EmailMultiAlternatives

    email = getattr(customer, 'email', None)
    if not email and hasattr(customer, 'user'):
        email = customer.user.email
    if not email:
        return

    html_body = render_to_string(template, context)
    text_body = strip_tags(html_body)
    from_email = getattr(django_settings, 'DEFAULT_FROM_EMAIL', 'billing@netily.co.ke')

    # Send via Gmail SMTP
    try:
        msg = EmailMultiAlternatives(subject, text_body, from_email, [email])
        msg.attach_alternative(html_body, 'text/html')
        msg.send(fail_silently=False)
        logger.info(f"Sent billing email to {email}: {subject}")
    except Exception as e:
        logger.error(f"Failed to send billing email to {email}: {e}")


@shared_task(name='apps.billing.tasks.send_invoice_notifications', bind=True, max_retries=2)
def send_invoice_notifications(self, invoice_id, schema_name, event='issued', channels=None,
                               stage=None, actor_id=None, force=False):
    """Deliver one invoice notification (SMS / email / portal) in the tenant's schema."""
    from django_tenants.utils import schema_context

    with schema_context(schema_name):
        from apps.billing.models.billing_models import Invoice
        from apps.billing.services.invoice_notifications import notify_invoice

        invoice = (Invoice.objects.select_related('customer__user', 'plan', 'service_connection')
                   .filter(pk=invoice_id).first())
        if not invoice:
            return {'skipped': 'invoice not found'}
        if event in ('issued', 'reminder'):
            if invoice.status in ('DRAFT', 'VOIDED', 'WRITTEN_OFF', 'PAID'):
                return {'skipped': f'status {invoice.status}'}
            if (invoice.total_amount or 0) <= 0:
                # Totals are written just after the row is created; give it a moment once.
                if self.request.retries < 1:
                    raise self.retry(countdown=20)
                return {'skipped': 'zero total'}

        actor = None
        if actor_id:
            from apps.core.models import User
            actor = User.objects.filter(pk=actor_id).first()
        results = notify_invoice(invoice, event, channels, actor=actor, stage=stage, force=force)
        return {'invoice': invoice_id, 'event': event, 'results': results}


@shared_task(name='apps.billing.tasks.send_billing_reminder_emails')
def send_billing_reminder_emails():
    """
    Daily invoice reminder schedule (dunning) for unpaid invoices, per tenant settings:
      N days before the due date, on the due date, then on the configured overdue days
      (default 3 and 7). Each stage is sent at most once per invoice. Portal + email by
      default; SMS only if the tenant switches reminder SMS on.
    Also flips past-due invoices to OVERDUE so lists and the portal are accurate.
    (Task name kept for the existing beat schedule.)
    """
    def _send_reminders(tenant):
        from apps.billing.models.billing_models import Invoice, InvoiceActivity, InvoiceSettings
        from apps.billing.services.invoice_notifications import (
            OPEN_STATUSES, notify_invoice, reminder_stage)

        today = timezone.localdate()

        # Keep overdue status honest even when nothing else saves the invoice
        for inv in Invoice.objects.filter(status__in=('ISSUED', 'SENT', 'PARTIAL'), due_date__lt=today, balance__gt=0):
            Invoice.objects.filter(pk=inv.pk).update(
                status='OVERDUE', is_overdue=True, overdue_days=(today - inv.due_date).days)

        settings = InvoiceSettings.get_settings(tenant.schema_name)
        if not settings.reminders_enabled:
            return {'reminders_sent': 0, 'disabled': True}

        sent = 0
        open_invoices = (Invoice.objects.filter(status__in=OPEN_STATUSES, balance__gt=0, due_date__isnull=False)
                         .select_related('customer__user', 'plan', 'service_connection'))
        for invoice in open_invoices:
            stage = reminder_stage(invoice, settings, today)
            if not stage:
                continue
            if InvoiceActivity.objects.filter(invoice=invoice, event='reminder', metadata__stage=stage,
                                              status='success').exists():
                continue
            try:
                results = notify_invoice(invoice, 'reminder', stage=stage)
                sent += int(any(r['ok'] for r in results.values()))
            except Exception as e:
                logger.error(f"Reminder failed for invoice {invoice.id}: {e}")

        if sent:
            logger.info(f"[{tenant.schema_name}] Sent {sent} invoice reminders")
        return {'reminders_sent': sent}

    try:
        return _for_each_tenant(_send_reminders)
    except Exception as e:
        logger.error(f"Billing reminder email task failed: {e}", exc_info=True)
        return {'error': str(e)}


@shared_task(name='apps.billing.tasks.send_payment_confirmation_email')
def send_payment_confirmation_email(customer_id, amount, reference='', payment_method='', tenant_schema=None):
    """
    One-off task: Send payment confirmation email to a specific customer.
    Called from the payment signal when a payment is completed.
    """
    from django_tenants.utils import schema_context

    if not tenant_schema:
        from django.db import connection
        tenant_schema = connection.schema_name

    with schema_context(tenant_schema):
        try:
            from apps.customers.models import Customer
            customer = Customer.objects.select_related('user').get(id=customer_id)

            company_name = ''
            try:
                from apps.core.models import Tenant
                t = Tenant.objects.filter(schema_name=tenant_schema).first()
                if t:
                    company_name = t.company.name
            except Exception:
                pass

            customer_name = ''
            try:
                customer_name = customer.full_name or customer.user.get_full_name()
            except Exception:
                customer_name = 'Customer'

            context = {
                'customer_name': customer_name,
                'company_name': company_name,
                'amount_paid': f"{amount:,.2f}",
                'reference': reference,
                'payment_method': payment_method,
                'payment_date': timezone.now(),
                'remaining_balance': float(customer.outstanding_balance or 0),
            }

            _send_customer_email(
                customer=customer,
                template='emails/billing/payment_confirmation.html',
                subject=f'Payment Received: KES {amount:,.2f}',
                context=context,
            )
        except Exception as e:
            logger.error(f"Payment confirmation email failed for customer {customer_id}: {e}")


# ═══════════════════════════════════════════════════════════════════════════
# PPPOE AUTO-INVOICE GENERATION (NEW)
# ═══════════════════════════════════════════════════════════════════════════

@shared_task(name='apps.billing.tasks.auto_generate_pppoe_invoices')
def auto_generate_pppoe_invoices():
    """
    Auto-generate invoices for PPPoE subscribers whose subscriptions
    are expiring soon or have expired. Respects per-tenant toggle.
    
    Runs daily via Celery Beat at 6:30 AM.
    """
    def _generate(tenant):
        from apps.billing.models.billing_models import InvoiceSettings, Invoice, InvoiceItem, Plan
        from apps.radius.models import CustomerRadiusCredentials
        from decimal import Decimal

        settings = InvoiceSettings.get_settings(tenant.schema_name)
        if not settings.auto_generate_enabled:
            return {'generated': 0, 'skipped_disabled': 1}

        now = timezone.now()
        threshold = now + timedelta(days=settings.days_before_expiry)
        generated = 0
        skipped_no_plan = 0
        skipped_no_price = 0
        skipped_existing = 0

        # Find credentials expiring within threshold or already expired (not yet invoiced)
        expiring_creds = CustomerRadiusCredentials.objects.filter(
            expiration_date__isnull=False,
            expiration_date__lte=threshold,
            is_enabled=True,
        ).select_related('customer__user', 'bandwidth_profile')

        for cred in expiring_creds:
            customer = cred.customer
            if not customer:
                continue

            # Check if an unpaid invoice already exists for this customer
            existing = Invoice.objects.filter(
                customer=customer,
                status__in=['DRAFT', 'ISSUED', 'SENT', 'PARTIAL', 'OVERDUE'],
            ).exists()

            if existing:
                skipped_existing += 1
                continue

            # Get active service and plan
            service = customer.services.filter(
                status='ACTIVE',
                plan__isnull=False,
            ).first()

            if not service or not service.plan:
                skipped_no_plan += 1
                continue

            plan = service.plan
            amount = plan.base_price or Decimal('0')
            if amount <= 0:
                skipped_no_price += 1
                continue

            due_date = (cred.expiration_date or now).date()

            try:
                # Atomic: the "new invoice" notification is queued on commit, so the
                # customer never gets a message for an invoice whose total is still 0.
                from django.db import transaction
                with transaction.atomic():
                    invoice = Invoice.objects.create(
                        customer=customer,
                        billing_date=now.date(),
                        due_date=due_date,
                        status='ISSUED',
                        service_connection=service,
                        plan=plan,
                        notes=f'Auto-generated for {plan.name} subscription renewal',
                        service_period_start=now.date(),
                        service_period_end=due_date,
                    )

                    InvoiceItem.objects.create(
                        invoice=invoice,
                        description=f'{plan.name} - Internet Subscription',
                        quantity=1,
                        unit_price=amount,
                        tax_rate=Decimal('0'),
                        tax_amount=Decimal('0'),
                        total=amount,
                        service_type='INTERNET',
                        service_period_start=now.date(),
                        service_period_end=due_date,
                    )

                    # Recalculate totals
                    invoice.subtotal = amount
                    invoice.tax_amount = Decimal('0')
                    invoice.total_amount = amount
                    invoice.balance = amount
                    invoice.save()

                generated += 1
                logger.info(f"[{tenant.schema_name}] Auto-generated invoice {invoice.invoice_number} for {customer.customer_code}")
            except Exception as e:
                logger.error(f"[{tenant.schema_name}] Failed to generate invoice for {customer.customer_code}: {e}")

        return {
            'generated': generated,
            'skipped_disabled': 0,
            'skipped_no_plan': skipped_no_plan,
            'skipped_no_price': skipped_no_price,
            'skipped_existing': skipped_existing,
        }

    try:
        return _for_each_tenant(_generate)
    except Exception as e:
        logger.error(f"Auto invoice generation task failed: {e}", exc_info=True)
        return {'error': str(e)}


# ═══════════════════════════════════════════════════════════════════════════
# HOTSPOT CLIENT PRUNING TASK — UPDATED WITH TRANSACTION ATOMICITY
# ═══════════════════════════════════════════════════════════════════════════

@shared_task(name='apps.billing.tasks.prune_stale_hotspot_clients')
def prune_stale_hotspot_clients():
    """
    Deletes hotspot clients (and their sessions, loyalty records, and
    free-trial claims) whose most recent session expired more than the
    tenant's configured prune window ago. Revokes RADIUS credentials too.

    NOTE: Payment records are intentionally preserved (Payment.hotspot_session
    is SET_NULL) since they're used for revenue analytics regardless of
    whether the originating client record still exists.

    FIXES:
    1. transaction.atomic() wraps each client's deletions - either all succeed
       or all roll back, preventing partial deletions.
    2. Specific try/except around trial deletion prevents one bad MAC from
       taking down the entire client deletion.
    """
    def _prune(tenant):
        from django.db import transaction
        from apps.billing.models.hotspot_models import (
            HotspotPruneSettings, HotspotClient, HotspotSession,
            HotspotClientDevice, HotspotFreeTrialUsage,
        )
        from apps.billing.services.hotspot_radius_service import HotspotRadiusService
        from apps.radius.services.radius_sync_service import RadiusSyncService
        from apps.loyalty.models import LoyaltyMember

        settings_obj = HotspotPruneSettings.get_settings(tenant.schema_name)
        if not settings_obj.is_enabled:
            return {'pruned': 0, 'skipped_disabled': 1}

        cutoff = timezone.now() - timedelta(days=settings_obj.prune_window_days)
        radius_service = HotspotRadiusService()
        sync_service = RadiusSyncService()
        pruned = 0
        sessions_deleted = 0
        loyalty_deleted = 0
        trial_records_deleted = 0
        errors = 0

        for client in HotspotClient.objects.filter(schema_name=tenant.schema_name).iterator():
            # Never touch a client with a currently active/paid session
            still_active = HotspotSession.objects.filter(
                hotspot_client=client,
                status__in=('active', 'paid'),
                expires_at__gt=timezone.now(),
            ).exists()
            if still_active:
                continue

            last_session = HotspotSession.objects.filter(
                hotspot_client=client
            ).order_by('-expires_at').first()

            reference_time = (
                last_session.expires_at
                if last_session and last_session.expires_at
                else client.last_seen_at
            )
            if not reference_time or reference_time >= cutoff:
                continue

            # ── Collect access codes + MACs BEFORE deleting anything ──
            access_codes = list(
                HotspotSession.objects.filter(hotspot_client=client)
                .exclude(access_code__isnull=True)
                .values_list('access_code', flat=True)
                .distinct()
            )
            mac_addresses = list(
                HotspotClientDevice.objects.filter(client=client)
                .values_list('mac_address', flat=True)
                .distinct()
            )

            # ── Revoke RADIUS credentials ──
            # This happens outside the transaction because it affects external
            # systems (RADIUS). If RADIUS cleanup fails, we still want to
            # delete the client from the DB.
            # ============================================================
            # BONUS FIX: Use revoke_and_disconnect for each access code
            # ============================================================
            for code in access_codes:
                try:
                    # Use revoke_and_disconnect which also sends CoA
                    radius_service.revoke_and_disconnect(code, router=None)
                    sync_service.delete_radius_user(code)
                except Exception as e:
                    logger.warning(f"[{tenant.schema_name}] RADIUS cleanup failed for {code}: {e}")

            # ── Wrap ALL DB deletions for this client in a transaction ──
            # 🟢 FIX: transaction.atomic() ensures either ALL deletes succeed
            # or NONE of them do. Prevents the half-deleted client scenario
            # where sessions/loyalty are gone but the client remains.
            try:
                with transaction.atomic():
                    # Delete sessions (Payment.hotspot_session is SET_NULL)
                    deleted_count, _ = HotspotSession.objects.filter(hotspot_client=client).delete()
                    sessions_deleted += deleted_count

                    # Delete loyalty member (cascades to PointsTransaction)
                    loyalty_count, _ = LoyaltyMember.objects.filter(hotspot_client=client).delete()
                    loyalty_deleted += loyalty_count

                    # 🟢 FIX: Delete trial usage with specific handling
                    # This is isolated because a corrupted trial record for
                    # one MAC shouldn't prevent the entire client from being
                    # cleaned up.
                    if mac_addresses:
                        try:
                            trial_count, _ = HotspotFreeTrialUsage.objects.filter(
                                mac_address__in=mac_addresses
                            ).delete()
                            trial_records_deleted += trial_count
                        except Exception as trial_err:
                            # Log but don't re-raise - we don't want a bad
                            # trial record to block the whole deletion.
                            logger.warning(
                                f"[{tenant.schema_name}] Trial cleanup failed for client {client.id}: {trial_err}"
                            )

                    # Delete the client (cascades to HotspotClientDevice)
                    client.delete()
                    pruned += 1

            except Exception as e:
                # 🟢 FIX: Any DB error rolls back the transaction and we continue
                # to the next client. The client remains intact with all its
                # associated records preserved.
                errors += 1
                logger.error(
                    f"[{tenant.schema_name}] Prune failed for client {client.id} "
                    f"(rolled back, client preserved): {e}",
                    exc_info=True
                )
                continue

        settings_obj.last_pruned_at = timezone.now()
        settings_obj.save(update_fields=['last_pruned_at'])

        if pruned or errors:
            logger.info(
                f"[{tenant.schema_name}] Pruned {pruned} stale hotspot clients "
                f"(sessions={sessions_deleted}, loyalty={loyalty_deleted}, "
                f"trial_claims={trial_records_deleted}, errors={errors}, "
                f"window={settings_obj.prune_window_days}d)"
            )
        return {
            'pruned': pruned,
            'sessions_deleted': sessions_deleted,
            'loyalty_deleted': loyalty_deleted,
            'trial_records_deleted': trial_records_deleted,
            'errors': errors,
        }

    try:
        return _for_each_tenant(_prune)
    except Exception as e:
        logger.error(f"Hotspot client pruning task failed: {e}", exc_info=True)
        return {'error': str(e)}


# ═══════════════════════════════════════════════════════════════════════════
# BONUS: ASYNC RADIUS PROVISIONING WITH RETRY
# ═══════════════════════════════════════════════════════════════════════════

@shared_task(bind=True, max_retries=3, default_retry_delay=2, name='apps.billing.tasks.provision_hotspot_radius')
def provision_hotspot_radius(self, tenant_schema, username, password, router_id, plan_id, expires_at_iso, mac_address):
    """
    Async RADIUS provisioning with retry.

    Queued by purchase / voucher / reconnect paths so a transient RADIUS or
    DB hiccup doesn't kill the whole user-facing request. The session row is
    committed first; the status-poll / auto-login path picks up credentials
    once this task lands.

    Retries up to 3 times with a 2s delay on failure.
    """
    from django_tenants.utils import schema_context
    from apps.network.models.router_models import Router
    from apps.billing.models.hotspot_models import HotspotPlan
    from apps.billing.services.hotspot_radius_service import HotspotRadiusService
    from django.utils.dateparse import parse_datetime

    with schema_context(tenant_schema):
        try:
            router = Router.objects.get(id=router_id)
            plan = HotspotPlan.objects.get(id=plan_id)
            expires_at = parse_datetime(expires_at_iso)
            ok = HotspotRadiusService().create_hotspot_credentials(
                username=username, password=password, router=router,
                plan=plan, expires_at=expires_at, mac_address=mac_address,
            )
            if not ok:
                raise RuntimeError("RADIUS provisioning returned False")
        except Exception as exc:
            raise self.retry(exc=exc)

# ═══════════════════════════════════════════════════════════════════════════
# MANUAL RENEWAL POST-ACTIONS — CoA + SMS (runs after transaction commits)
# ═══════════════════════════════════════════════════════════════════════════

@shared_task(name='apps.billing.tasks.post_renewal_actions')
def post_renewal_actions(tenant_schema, customer_id, plan_name='', expires_at_iso=None,
                         reference='', send_sms=True, kick_username=None, nas_ip=None):
    """CoA disconnect (only when the user was expired/disabled) + renewal SMS. Runs after commit."""
    from django_tenants.utils import schema_context
    from django.utils.dateparse import parse_datetime

    with schema_context(tenant_schema):
        from apps.customers.models import Customer
        customer = Customer.objects.select_related('user').filter(id=customer_id).first()
        if not customer:
            return

        if kick_username:
            try:
                from apps.radius.tasks import kick_pppoe_session
                kick_pppoe_session.delay(tenant_schema, kick_username)  # has its own retry/backoff
            except Exception as e:
                logger.warning(f"[RENEW] could not queue kick for {kick_username}: {e}")

        if send_sms:
            try:
                from apps.messaging.services.notification_sender import SMSNotifier
                SMSNotifier.pppoe_renewal(
                    customer=customer,
                    plan_name=plan_name,
                    expires_at=parse_datetime(expires_at_iso) if expires_at_iso else None,
                    reference=reference,
                    schema_name=tenant_schema,
                )
            except Exception as e:
                logger.warning(f"[RENEW] SMS failed for customer {customer_id}: {e}")


# ═══════════════════════════════════════════════════════════════════════════
# HOTSPOT PUSH-LOGIN — server-side login for Smart TVs (no captive portal)
# ═══════════════════════════════════════════════════════════════════════════

@shared_task(bind=True, max_retries=6, ignore_result=True)
def push_hotspot_login(self, session_id: str, schema_name: str):
    """Log a paid TV straight into the MikroTik hotspot (no portal visit needed)."""
    from django.utils import timezone
    from django_tenants.utils import schema_context
    from apps.billing.models.hotspot_models import HotspotSession
    from apps.network.integrations.mikrotik_api import MikrotikAPI
    from apps.billing.services.hotspot_credentials import device_password

    with schema_context(schema_name):
        s = (HotspotSession.objects
             .select_related('router')
             .filter(session_id=session_id, status='active', expires_at__gt=timezone.now())
             .first())
        if not s or not s.access_code or not s.mac_address or not s.router:
            return

        res = MikrotikAPI(s.router).hotspot_active_login(
            s.access_code, device_password(s.access_code), s.mac_address
        )
        if res.get('ok'):
            return

    # TV may not have generated traffic yet (no host entry); retry every 5s (~30s total)
    raise self.retry(countdown=5)


@shared_task(name='apps.billing.tasks.reconcile_pending_iotec_payments')
def reconcile_pending_iotec_payments():
    """Settle iotec payments nobody is polling for. Only visits Uganda tenants."""
    from django_tenants.utils import schema_context, get_public_schema_name
    from apps.core.models import Tenant
    from apps.billing.models.payment_models import Payment
    from apps.billing.services.iotec_service import poll_and_settle_payment

    with schema_context(get_public_schema_name()):
        schemas = list(
            Tenant.objects.filter(is_active=True, company__country='UG')
            .exclude(schema_name='public')
            .values_list('schema_name', flat=True)
        )

    now = timezone.now()
    settled = 0
    for schema in schemas:
        try:
            with schema_context(schema):
                ids = list(
                    Payment.objects.filter(
                        status='PROCESSING',
                        payment_method__method_type='IOTEC_MOMO',
                        created_at__gte=now - timedelta(hours=2),
                        created_at__lte=now - timedelta(seconds=20),
                    ).order_by('created_at').values_list('id', flat=True)[:200]
                )
                for pid in ids:
                    if poll_and_settle_payment(pid, min_interval=0):
                        settled += 1
        except Exception:
            logger.exception("iotec reconcile failed for schema %s", schema)
    return {'settled': settled}
