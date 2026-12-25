# apps/subscriptions/tasks.py
import logging
import json
import re
from itertools import islice
from datetime import timedelta
from decimal import Decimal
from celery import shared_task
from django.utils import timezone
from django.db import IntegrityError, transaction
from django.db.models import Q, Sum
from django.contrib.auth import get_user_model
from django_tenants.utils import schema_context, get_public_schema_name

from apps.subscriptions.models import (
    BillingCycle,
    BillableClientRecord,
    CompanySubscription,
    SubscriptionPayment,
    SubscriptionInvoiceReminderDelivery,
)
from apps.billing.models import Invoice, InvoiceItem
from apps.customers.models import Customer
from apps.subscriptions.system_accounts import get_tenant_billing_customer
from apps.subscriptions.perpetual import (
    ensure_perpetual_subscriptions,
    is_perpetual_tenant,
    perpetual_q,
)

logger = logging.getLogger(__name__)
User = get_user_model()


@shared_task
def send_subscription_payment_receipt(payment_id, invoice_id, activated=True):
    from .models import SubscriptionPayment
    from .billing_lifecycle import get_tenant_for_subscription, _notify_completed_subscription

    with schema_context(get_public_schema_name()):
        payment = SubscriptionPayment.objects.select_related('subscription__company', 'subscription__plan').get(pk=payment_id)
        tenant = get_tenant_for_subscription(payment.subscription)
        if not tenant:
            return
        with schema_context(tenant.schema_name):
            invoice = Invoice.objects.filter(pk=invoice_id).first()
        if activated:
            _notify_completed_subscription(payment, invoice)
        elif invoice:
            from .billing_lifecycle import notify_subscription_partial_payment_received
            notify_subscription_partial_payment_received(tenant, payment, invoice)

def batched(iterable, n):
    it = iter(iterable)
    while batch := tuple(islice(it, n)):
        yield batch


def _decimal_money(value):
    return Decimal(str(value or '0')).quantize(Decimal('0.01'))


def _existing_net_bill_invoice_for_cycle(cycle):
    """Return an existing tenant NET-BILL invoice for this cycle period, if any."""
    with schema_context(cycle.tenant.schema_name):
        return (
            Invoice.objects.filter(
                invoice_number__startswith='NET-BILL',
                service_period_start=cycle.start_date.date(),
                service_period_end=cycle.end_date.date(),
            )
            .exclude(status__in=['VOIDED', 'CANCELLED', 'WRITTEN_OFF'])
            .order_by('-created_at', '-id')
            .first()
        )


def _subscription_invoice_reminder_settings():
    from apps.core.models import SystemSettings

    raw = SystemSettings.get_setting("subscription_invoice_reminders", default={
        "enabled": True,
        "days_before": [5, 3, 1],
        "channels": ["email", "sms", "in_app"],
        "send_expired_notice": True,
    })
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            raw = {}
    if not isinstance(raw, dict):
        raw = {}

    def clean_days(values):
        days = set()
        for value in values:
            try:
                day = int(value)
            except (TypeError, ValueError):
                continue
            if day > 0:
                days.add(day)
        return sorted(days, reverse=True)

    channels = [ch for ch in raw.get("channels", ["email", "sms", "in_app"]) if ch in {"email", "sms", "in_app"}]
    return {
        "enabled": bool(raw.get("enabled", True)),
        "days_before": clean_days(raw.get("days_before", [5, 3, 1])) or [5, 3, 1],
        "channels": channels or ["email", "sms", "in_app"],
        "send_expired_notice": bool(raw.get("send_expired_notice", True)),
    }


def _tenant_invoice_admins(tenant):
    """Account owner first, then every extra notification contact that wants renewal reminders."""
    from .reminder_recipients import tenant_billing_recipients, with_extra_billing_contacts
    return with_extra_billing_contacts(tenant, tenant_billing_recipients(tenant))


def _recipient_name(recipient):
    name = f"{recipient.get('first_name') or ''} {recipient.get('last_name') or ''}".strip()
    return name or recipient.get("email") or recipient.get("phone_number") or "Tenant admin"


def _tenant_renew_url(tenant):
    """Short link to the tenant's own dashboard; /renew opens the Renew now dialog (after login)."""
    from django.conf import settings

    subdomain = (getattr(tenant, "subdomain", "") or "").strip().lower()
    base = (getattr(settings, "TENANT_BASE_DOMAIN", "") or "").strip().lower()
    if not subdomain or not base or base == "localhost":
        return ""
    return f"https://{subdomain}.{base}/renew"


_SINGLE_SMS_CHARS = 160
_ADMIN_SUBSCRIPTION_SENTENCE = re.compile(r"\s*Please (?:open|review|renew)[^.]*Admin > Subscription[^.]*\.")


def _append_renew_link(text, url):
    text = (text or "").rstrip()
    if not url or url in text:
        return text
    suffix = f" Renew now: {url}"
    if len(text) + len(suffix) > _SINGLE_SMS_CHARS:
        # The link replaces the "open Admin > Subscription" instruction; drop it
        # so older or custom templates still fit in a single SMS.
        text = _ADMIN_SUBSCRIPTION_SENTENCE.sub("", text).rstrip()
    return f"{text}{suffix}"


def _reminder_email_html(message, url):
    import html

    escaped = html.escape(message or "")
    if url:
        escaped = escaped.replace(html.escape(url), f'<a href="{html.escape(url)}">{html.escape(url)}</a>')
    return escaped.replace("\n", "<br>")


def _manual_milestone():
    # Must fit SubscriptionInvoiceReminderDelivery.milestone (max_length=20).
    now = timezone.now()
    return f"manual-{now:%y%m%d%H%M%S}{now.microsecond // 100000}"


def _auto_reminder_already_handled(tenant, channel, milestone, target_date, today):
    """
    One automatic reminder per tenant, per channel, per day, and one overdue
    notice per due date. Keyed on the tenant rather than the billing cycle or
    invoice, so extra open cycles, invoices created after the first reminder,
    or a second sweep on the same day can never re-send the same reminder.
    """
    with schema_context(get_public_schema_name()):
        sent = SubscriptionInvoiceReminderDelivery.objects.filter(
            tenant=tenant, channel=channel,
        ).exclude(milestone__startswith="manual")
        if sent.filter(created_at__date=today).exists():
            return True
        if milestone == "expired" and target_date and sent.filter(
            milestone="expired", created_at__date__gte=target_date,
        ).exists():
            return True
    return False


def _invoice_reminder_target_date(invoice, cycle):
    """Return the latest authoritative service/due date; never expire active access early."""
    candidates = []
    for value in (
        getattr(invoice, "due_date", None),
        getattr(cycle, "end_date", None),
        getattr(getattr(cycle, "subscription", None), "current_period_end", None),
        getattr(getattr(cycle, "tenant", None), "subscription_expiry", None),
    ):
        if value:
            candidates.append(value.date() if hasattr(value, "date") else value)
    return max(candidates) if candidates else None


def _invoice_reminder_milestone(invoice, cycle, today, target_days, send_expired_notice):
    target_date = _invoice_reminder_target_date(invoice, cycle)
    if not target_date:
        return None

    days_before = (target_date - today).days
    if days_before in target_days:
        return str(days_before)

    grace_date = cycle.grace_ends_at.date() if cycle.grace_ends_at else None
    is_expired = grace_date < today if grace_date else target_date < today
    if send_expired_notice and is_expired:
        return "expired"
    return None


def _invoice_reminder_copy(*, tenant_name, invoice, cycle, amount_due, milestone):
    """Reminder subject, email/in-app body and SMS, each ending with the tenant's renew link."""
    subject, body, sms = _invoice_reminder_copy_text(
        tenant_name=tenant_name, invoice=invoice, cycle=cycle, amount_due=amount_due, milestone=milestone,
    )
    url = _tenant_renew_url(cycle.tenant)
    if url:
        body = f"{body}\n\nRenew now: {url}"
        sms = _append_renew_link(sms, url)
    return subject, body, sms


def _invoice_reminder_copy_text(*, tenant_name, invoice, cycle, amount_due, milestone):
    invoice_number = invoice.invoice_number if invoice else ""
    due_date = _invoice_reminder_target_date(invoice, cycle)
    period = f"{cycle.start_date.date()} to {cycle.end_date.date()}"
    invoice_label = f" invoice {invoice_number}" if invoice_number else ""

    if milestone == "expired":
        subject = f"Netily subscription reminder - {tenant_name}"
        sms = (
            f"Hi {tenant_name}, your Netily subscription is overdue. "
            "Please open Admin > Subscription and renew to restore full access."
        )
        body = (
            f"Your Netily subscription is overdue.\n\n"
            f"Tenant: {tenant_name}\n"
            f"Period: {period}\n"
            f"Due date: {due_date}\n\n"
            "Please open Admin > Subscription and settle the invoice to restore full access."
        )
        return subject, body, sms

    if str(milestone).startswith("manual"):
        days_until_due = (due_date - timezone.localdate()).days if due_date else 0
        due_label = "today" if days_until_due == 0 else (
            "overdue" if days_until_due < 0 else f"in {days_until_due} day{'s' if days_until_due != 1 else ''}"
        )
        subject = f"Payment reminder: Netily subscription for {tenant_name}"
        sms = (
            f"Hi {tenant_name}, reminder that your Netily subscription is due {due_label}. "
            "Please open Admin > Subscription and renew to keep your account active."
        )
        body = (
            f"This is a manual reminder for your Netily subscription.\n\n"
            f"Tenant: {tenant_name}\n"
            f"Period: {period}\n"
            f"Due date: {due_date}\n\n"
            "Please open Admin > Subscription and settle the invoice."
        )
        return subject, body, sms

    days = int(milestone)
    day_label = "tomorrow" if days == 1 else f"in {days} days"
    subject = f"Reminder: Netily subscription due {day_label}"
    if days == 5:
        sms = (
            f"Hi {tenant_name}, your Netily subscription is due in 5 days. "
            "Please renew early from Admin > Subscription to avoid interruption."
        )
    elif days == 3:
        sms = (
            f"Hi {tenant_name}, your Netily subscription ends in 3 days. "
            "Please renew from Admin > Subscription to keep your account active."
        )
    else:
        sms = (
            f"Hi {tenant_name}, your Netily subscription ends tomorrow. "
            "Renew today from Admin > Subscription to keep your account active."
        )

    body = (
        f"Your Netily subscription{invoice_label} is due {day_label}.\n\n"
        f"Tenant: {tenant_name}\n"
        f"Period: {period}\n"
        f"Due date: {due_date}\n\n"
        "Please open Admin > Subscription and settle it before access is affected."
    )
    return subject, body, sms


def _render_invoice_reminder_template(*, template, tenant_name, invoice, cycle, amount_due, milestone, recipient):
    """Render approved reminder variables for saved or one-off copy."""
    admin_name = (recipient.get("first_name") or "").strip() or "there"
    plan_name = cycle.subscription.plan.name if cycle.subscription and cycle.subscription.plan else ""
    target_date = _invoice_reminder_target_date(invoice, cycle)
    if str(milestone).startswith("manual"):
        days_left = str(max((target_date - timezone.localdate()).days, 0))
    else:
        days_left = "0" if milestone == "expired" else str(milestone)
    context = {
        "company_name": tenant_name,
        "plan_name": plan_name,
        "days_left": days_left,
        "expiry_date": target_date.strftime("%d %b %Y"),
        "amount_due": f"{amount_due:,.0f}" if amount_due else "",
        "admin_name": admin_name,
        "invoice_number": invoice.invoice_number if invoice else "",
        "renew_link": _tenant_renew_url(cycle.tenant),
    }
    message = template
    for key, value in context.items():
        message = message.replace("{" + key + "}", str(value))
    message = message.replace("Amount due: KES .", "Please review your invoice in Admin > Subscription.")
    message = message.replace("Amount due: KES.", "Please review your invoice in Admin > Subscription.")
    # Templates written before {renew_link} existed still get the link.
    return _append_renew_link(message, context["renew_link"])


def _invoice_reminder_template_sms(*, tenant_name, invoice, cycle, amount_due, milestone, recipient, template_override=None):
    from apps.subscriptions.models import SubscriptionReminderTemplate

    template = template_override
    if not template:
        with schema_context(get_public_schema_name()):
            template = SubscriptionReminderTemplate.get_active().content
    return _render_invoice_reminder_template(
        template=template,
        tenant_name=tenant_name,
        invoice=invoice,
        cycle=cycle,
        amount_due=amount_due,
        milestone=milestone,
        recipient=recipient,
    )


def _get_or_create_reminder_delivery(*, cycle, invoice, milestone, channel, recipient, destination):
    invoice_reference = str(invoice.id) if invoice else f"subscription:{cycle.subscription_id}:{cycle.end_date.date().isoformat()}"
    recipient_user_id = str(recipient.get("id") or "")
    recipient_email = (recipient.get("email") or "").strip().lower()
    recipient_phone = (recipient.get("phone_number") or "").strip()
    defaults = {
        "tenant": cycle.tenant,
        "subscription": cycle.subscription,
        "invoice_number": invoice.invoice_number if invoice else "",
        "recipient_user_id": recipient_user_id,
        "recipient_name": _recipient_name(recipient),
        "recipient_email": recipient_email,
        "recipient_phone": recipient_phone,
        "status": "pending",
        "metadata": {
            "due_date": invoice.due_date.isoformat() if invoice and invoice.due_date else cycle.end_date.date().isoformat(),
            "cycle_start": cycle.start_date.date().isoformat(),
            "cycle_end": cycle.end_date.date().isoformat(),
            "destination": destination,
        },
    }
    with schema_context(get_public_schema_name()):
        existing = (
            SubscriptionInvoiceReminderDelivery.objects.filter(
                billing_cycle=cycle,
                invoice_reference=invoice_reference,
                milestone=str(milestone),
                channel=channel,
                recipient_user_id=recipient_user_id,
                recipient_email=recipient_email,
                recipient_phone=recipient_phone,
            )
            .order_by("created_at")
            .first()
        )
        if existing:
            existing._created_for_send = False
            return existing
        try:
            delivery, created = SubscriptionInvoiceReminderDelivery.objects.get_or_create(
                billing_cycle=cycle,
                invoice_reference=invoice_reference,
                milestone=str(milestone),
                channel=channel,
                recipient_user_id=recipient_user_id,
                recipient_email=recipient_email,
                recipient_phone=recipient_phone,
                defaults=defaults,
            )
            delivery._created_for_send = created
            return delivery
        except IntegrityError:
            delivery = SubscriptionInvoiceReminderDelivery.objects.filter(
                billing_cycle=cycle,
                invoice_reference=invoice_reference,
                milestone=str(milestone),
                channel=channel,
                recipient_user_id=recipient_user_id,
                recipient_email=recipient_email,
                recipient_phone=recipient_phone,
            ).order_by("created_at").first()
            if delivery:
                delivery._created_for_send = False
                return delivery
            raise


def _cycle_is_settled_or_renewed(cycle, invoice=None):
    if str(getattr(cycle, "status", "")).lower() == "paid":
        return True

    if invoice:
        invoice_status = str(getattr(invoice, "status", "") or "").upper()
        if invoice_status in {"PAID", "VOIDED", "CANCELLED", "WRITTEN_OFF"}:
            return True
        amount_due = _decimal_money((invoice.balance or invoice.total_amount) if invoice else 0)
        if amount_due <= 0:
            return True

    subscription = getattr(cycle, "subscription", None)
    if (
        subscription
        and getattr(subscription, "current_period_end", None)
        and getattr(cycle, "end_date", None)
        and subscription.current_period_end > cycle.end_date
        and str(getattr(subscription, "status", "")).lower() == "active"
    ):
        return True

    return False


def _reminder_delivery_was_already_attempted(delivery):
    return not bool(getattr(delivery, "_created_for_send", False))


def _mark_reminder_delivery(delivery_id, *, status, provider_message_id="", error_message="", metadata=None):
    with schema_context(get_public_schema_name()):
        delivery = SubscriptionInvoiceReminderDelivery.objects.filter(pk=delivery_id).first()
        if not delivery:
            return
        delivery.status = status
        delivery.provider_message_id = provider_message_id or ""
        delivery.error_message = error_message or ""
        delivery.metadata = {**(delivery.metadata or {}), **(metadata or {})}
        if status == "sent":
            delivery.sent_at = timezone.now()
        delivery.save(update_fields=[
            "status",
            "provider_message_id",
            "error_message",
            "metadata",
            "sent_at",
            "updated_at",
        ])


def _get_reminder_cycle_for_tenant(tenant_id):
    try:
        subscription = CompanySubscription.objects.select_related("company", "plan").get(company__tenant__id=tenant_id)
    except CompanySubscription.DoesNotExist as exc:
        raise ValueError("No subscription was found for this tenant.") from exc
    if subscription.status == "cancelled":
        raise ValueError("This tenant subscription is cancelled and cannot receive a payment reminder.")
    tenant = subscription.company.tenant
    now = timezone.now()
    if is_perpetual_tenant(tenant):
        raise ValueError("This workspace has a perpetual subscription; no payment reminders apply.")
    cycle = (
        BillingCycle.objects.filter(
            tenant=tenant,
            subscription=subscription,
            status__in=["active", "invoiced"],
        )
        .order_by("-start_date", "-end_date", "-id")
        .first()
    )
    if cycle:
        return cycle
    return BillingCycle.objects.create(
        tenant=tenant,
        subscription=subscription,
        start_date=subscription.current_period_start or now,
        end_date=subscription.current_period_end or subscription.next_period_end(now),
        status="active",
    )


def send_subscription_invoice_reminder_for_cycle(
    cycle_id=None, *, tenant_id=None, channels=None, milestone=None, message_override=None
):
    """Send a manual subscription reminder for one tenant or billing cycle."""
    from apps.core.email_delivery import send_transactional_email
    from apps.messaging.services.platform_sms_sender import PlatformSMSSender

    requested_channels = list(dict.fromkeys(channels or ["sms"]))
    invalid_channels = [channel for channel in requested_channels if channel not in {"email", "sms", "in_app"}]
    if invalid_channels:
        raise ValueError(f"Unsupported reminder channel: {invalid_channels[0]}.")
    channels = set(requested_channels)
    if not channels:
        raise ValueError("Select at least one reminder channel.")

    if tenant_id:
        cycle = _get_reminder_cycle_for_tenant(tenant_id)
    else:
        cycle = BillingCycle.objects.select_related(
            "tenant",
            "tenant__company",
            "subscription",
            "subscription__plan",
        ).get(pk=cycle_id)

    invoice = None
    if cycle.invoice_reference:
        with schema_context(cycle.tenant.schema_name):
            invoice = Invoice.objects.filter(pk=cycle.invoice_reference).first()
    if not invoice:
        invoice = _existing_net_bill_invoice_for_cycle(cycle)
        if invoice:
            BillingCycle.objects.filter(pk=cycle.pk).update(invoice_reference=str(invoice.id))

    invoice_status = str(invoice.status or "").upper() if invoice else ""
    if invoice and invoice_status in {"PAID", "VOIDED", "CANCELLED", "WRITTEN_OFF"}:
        raise ValueError(f"Invoice {invoice.invoice_number} is {invoice_status.lower()} and cannot receive a payment reminder.")

    amount_due = _decimal_money((invoice.balance or invoice.total_amount) if invoice else 0)
    if invoice and amount_due <= 0:
        raise ValueError(f"Invoice {invoice.invoice_number} has no outstanding balance.")

    if _cycle_is_settled_or_renewed(cycle, invoice):
        raise ValueError("This tenant subscription is already paid for this billing cycle.")

    manual_milestone = str(milestone)[:20] if milestone else _manual_milestone()
    tenant_name = getattr(getattr(cycle.tenant, "company", None), "name", None) or cycle.tenant.subdomain
    subject, message, _sms_message = _invoice_reminder_copy(
        tenant_name=tenant_name,
        invoice=invoice,
        cycle=cycle,
        amount_due=amount_due,
        milestone=manual_milestone,
    )
    custom_message = str(message_override or "").strip()
    recipients = _tenant_invoice_admins(cycle.tenant)
    if not recipients:
        raise ValueError("No active tenant account admin was found. Update the tenant's account contact before sending.")
    recipient = recipients[0]
    channel_fields = {'sms': 'phone_number', 'email': 'email', 'in_app': 'id'}
    if not any(r.get(channel_fields[channel]) for r in recipients for channel in channels):
        raise ValueError("The tenant account admin has no valid contact for the selected channels. Update their contact details before sending.")

    sms_sender = PlatformSMSSender() if "sms" in channels else None
    counts = {"email": 0, "sms": 0, "in_app": 0, "failed": 0, "skipped": 0}
    deliveries = []

    with schema_context(cycle.tenant.schema_name):
        from apps.notifications.models import Notification
        from apps.notifications.services.notification_manager import NotificationManager

        manager = NotificationManager()
        for recipient in recipients:
            email = recipient.get("email")
            phone = recipient.get("phone_number")
            user_id = recipient.get("id")

            for channel, destination in (
                ("email", email),
                ("sms", phone),
                ("in_app", str(user_id) if user_id else ""),
            ):
                if channel in channels and not destination:
                    counts["skipped"] += 1
                    deliveries.append({
                        "channel": channel,
                        "status": "skipped",
                        "destination": "",
                        "error": f"The tenant account admin has no {channel.replace('_', '-')} contact.",
                    })

            if "email" in channels and email:
                delivery = _get_or_create_reminder_delivery(
                    cycle=cycle,
                    invoice=invoice,
                    milestone=manual_milestone,
                    channel="email",
                    recipient=recipient,
                    destination=email,
                )
                try:
                    email_message = _render_invoice_reminder_template(
                        template=custom_message,
                        tenant_name=tenant_name,
                        invoice=invoice,
                        cycle=cycle,
                        amount_due=amount_due,
                        milestone=manual_milestone,
                        recipient=recipient,
                    ) if custom_message else message
                    result = send_transactional_email(
                        subject=subject,
                        recipient=email,
                        plain_message=email_message,
                        html_message=_reminder_email_html(email_message, _tenant_renew_url(cycle.tenant)),
                    )
                except Exception as exc:
                    logger.exception("Manual subscription reminder email failed for tenant=%s", cycle.tenant_id)
                    result = {"sent": False, "error": str(exc)}
                if result.get("sent"):
                    _mark_reminder_delivery(
                        delivery.id,
                        status="sent",
                        provider_message_id=str(result.get("message_id") or ""),
                        metadata={"email": email, "source": "subscription_invoice_manual_reminder"},
                    )
                    counts["email"] += 1
                    deliveries.append({"channel": "email", "status": "sent", "destination": email, "error": ""})
                else:
                    _mark_reminder_delivery(
                        delivery.id,
                        status="failed",
                        error_message=str(result.get("error") or "Email send failed"),
                        metadata={"email": email, "source": "subscription_invoice_manual_reminder"},
                    )
                    counts["failed"] += 1
                    deliveries.append({
                        "channel": "email",
                        "status": "failed",
                        "destination": email,
                        "error": str(result.get("error") or "Email send failed"),
                    })

            if "in_app" in channels and user_id:
                delivery = _get_or_create_reminder_delivery(
                    cycle=cycle,
                    invoice=invoice,
                    milestone=manual_milestone,
                    channel="in_app",
                    recipient=recipient,
                    destination=str(user_id),
                )
                notification = None
                try:
                    in_app_message = _render_invoice_reminder_template(
                        template=custom_message,
                        tenant_name=tenant_name,
                        invoice=invoice,
                        cycle=cycle,
                        amount_due=amount_due,
                        milestone=manual_milestone,
                        recipient=recipient,
                    ) if custom_message else message
                    notification = Notification.objects.create(
                        user_id=user_id,
                        notification_type="in_app",
                        subject=subject,
                        message=in_app_message,
                        priority=4,
                        metadata={
                            "source": "subscription_invoice_manual_reminder",
                            "action_url": "/admin/settings/billing?renew=1",
                            "billing_cycle_id": str(cycle.id),
                            "invoice_id": invoice.id if invoice else None,
                            "milestone": manual_milestone,
                        },
                    )
                    ok = manager.send_notification(notification)
                    in_app_error = "" if ok else "In-app notification failed"
                except Exception as exc:
                    logger.exception("Manual in-app subscription reminder failed for tenant=%s", cycle.tenant_id)
                    ok = False
                    in_app_error = str(exc)
                _mark_reminder_delivery(
                    delivery.id,
                    status="sent" if ok else "failed",
                    provider_message_id=str(notification.id) if notification else "",
                    error_message=in_app_error,
                    metadata={
                        "notification_id": str(notification.id) if notification else "",
                        "source": "subscription_invoice_manual_reminder",
                    },
                )
                counts["in_app" if ok else "failed"] += 1
                deliveries.append({
                    "channel": "in_app",
                    "status": "sent" if ok else "failed",
                    "destination": _recipient_name(recipient),
                    "error": in_app_error,
                })

            if "sms" in channels and phone:
                delivery = _get_or_create_reminder_delivery(
                    cycle=cycle,
                    invoice=invoice,
                    milestone=manual_milestone,
                    channel="sms",
                    recipient=recipient,
                    destination=phone,
                )
                templated_sms = _invoice_reminder_template_sms(
                    tenant_name=tenant_name,
                    invoice=invoice,
                    cycle=cycle,
                    amount_due=amount_due,
                    milestone=manual_milestone,
                    recipient=recipient,
                    template_override=custom_message or None,
                )
                try:
                    result = sms_sender.send_sms(
                        to=phone,
                        message=templated_sms,
                        reference=f"subscription-reminder:{delivery.id}",
                        reminder_delivery_id=str(delivery.id),
                        metadata={
                            "tenant_id": str(cycle.tenant_id),
                            "tenant_schema": cycle.tenant.schema_name,
                            "billing_cycle_id": str(cycle.id),
                            "milestone": manual_milestone,
                            "source": "subscription_invoice_manual_reminder",
                        },
                    ) if sms_sender else {
                        "success": False,
                        "error": "SMS channel requested but platform SMS sender is unavailable.",
                    }
                except Exception as exc:
                    logger.exception("Manual subscription reminder SMS failed for tenant=%s", cycle.tenant_id)
                    result = {"success": False, "error": str(exc)}
                ok = bool(result.get("success"))
                _mark_reminder_delivery(
                    delivery.id,
                    status="sent" if ok else "failed",
                    provider_message_id=str(result.get("provider_message_id") or result.get("provider_id") or ""),
                    error_message="" if ok else str(result.get("error") or "SMS send failed"),
                    metadata={
                        "phone": phone,
                        "provider": result.get("provider", "bytewave_master"),
                        "platform_sms_units": result.get("platform_sms_units", ""),
                        "platform_sms_ledger_id": result.get("platform_sms_ledger_id", ""),
                        "platform_sms_wallet_balance": result.get("platform_sms_wallet_balance", ""),
                        "source": "subscription_invoice_manual_reminder",
                    },
                )
                counts["sms" if ok else "failed"] += 1
                deliveries.append({
                    "channel": "sms",
                    "status": "sent" if ok else "failed",
                    "destination": phone,
                    "error": "" if ok else str(result.get("error") or "SMS send failed"),
                })

    return {
        "detail": (
            f"Manual reminder processed for {tenant_name}: "
            f"email={counts['email']}, sms={counts['sms']}, in_app={counts['in_app']}, "
            f"failed={counts['failed']}, skipped={counts['skipped']}."
        ),
        "invoice_number": invoice.invoice_number if invoice else "",
        "tenant_name": tenant_name,
        "milestone": manual_milestone,
        "recipient_name": _recipient_name(recipient),
        "deliveries": deliveries,
        **counts,
    }


def _apply_cycle_pending_invoice_adjustments(cycle, invoice):
    if not invoice:
        return invoice

    adjustment_amount = _decimal_money(getattr(cycle, 'pending_manual_adjustment_amount', 0))
    adjustment_description = (
        getattr(cycle, 'pending_manual_adjustment_description', '')
        or 'Manual custom charge'
    ).strip()
    discount_amount = _decimal_money(getattr(cycle, 'pending_discount_amount', 0))

    with schema_context(cycle.tenant.schema_name):
        invoice = Invoice.objects.get(pk=invoice.pk)
        original_state = {
            'status': invoice.status,
            'is_overdue': invoice.is_overdue,
            'overdue_days': invoice.overdue_days,
            'paid_at': invoice.paid_at,
        }
        manual_items = invoice.items.filter(service_type='netily_manual_adjustment')
        existing_adjustment = manual_items.aggregate(total=Sum('total'))['total'] or Decimal('0.00')
        base_subtotal = _decimal_money((invoice.subtotal or invoice.total_amount) - existing_adjustment)
        intended_subtotal = _decimal_money(base_subtotal + adjustment_amount)
        if discount_amount > intended_subtotal:
            logger.warning(
                "Skipping pending discount for cycle %s because discount %s exceeds subtotal %s",
                cycle.id,
                discount_amount,
                intended_subtotal,
            )
            discount_amount = Decimal('0.00')

        if adjustment_amount > 0:
            item = manual_items.order_by('id').first()
            if item:
                item.description = adjustment_description
                item.quantity = Decimal('1.00')
                item.unit_price = adjustment_amount
                item.tax_rate = Decimal('0.00')
                item.tax_amount = Decimal('0.00')
                item.total = adjustment_amount
                item.save()
                manual_items.exclude(pk=item.pk).delete()
            else:
                InvoiceItem.objects.create(
                    invoice=invoice,
                    description=adjustment_description,
                    quantity=1,
                    unit_price=adjustment_amount,
                    tax_rate=0,
                    tax_amount=0,
                    total=adjustment_amount,
                    service_type='netily_manual_adjustment',
                )
        else:
            manual_items.delete()

        invoice.discount_amount = discount_amount
        invoice.calculate_totals()
        Invoice.objects.filter(pk=invoice.pk).update(**original_state)
        invoice.refresh_from_db()
        return invoice


def _recalculate_invoice_totals_preserving_state(invoice):
    if not invoice:
        return invoice

    original_state = {
        'status': invoice.status,
        'is_overdue': invoice.is_overdue,
        'overdue_days': invoice.overdue_days,
        'paid_at': invoice.paid_at,
    }
    invoice.calculate_totals()
    Invoice.objects.filter(pk=invoice.pk).update(**original_state)
    invoice.refresh_from_db()
    return invoice


def _sync_net_bill_invoice_usage_items(cycle, invoice, *, actual_hotspot_revenue=None):
    if not invoice or str(invoice.status).upper() == 'PAID':
        return invoice

    actual_hotspot_revenue = (
        _decimal_money(actual_hotspot_revenue)
        if actual_hotspot_revenue is not None
        else _decimal_money(cycle.refresh_actual_hotspot_revenue())
    )
    pppoe_count = cycle.calculate_total_pppoe()
    pppoe_charge = _decimal_money(cycle.calculate_pppoe_charge())
    hotspot_share = _decimal_money(cycle.calculate_hotspot_revenue_share(actual_hotspot_revenue))
    minimum_adjustment = _decimal_money(cycle.calculate_minimum_adjustment(actual_hotspot_revenue))

    with schema_context(cycle.tenant.schema_name):
        invoice = Invoice.objects.get(pk=invoice.pk)
        invoice.items.filter(
            Q(description__istartswith='PPPoE Client Footprint')
            | Q(description__istartswith='Hotspot Revenue Share')
            | Q(description__istartswith='Monthly Minimum Charge Adjustment')
        ).exclude(service_type='netily_manual_adjustment').delete()

        if pppoe_charge > 0:
            InvoiceItem.objects.create(
                invoice=invoice,
                description=f'PPPoE Client Footprint ({pppoe_count} users @ KES {cycle.snapshot_pppoe_price} each)',
                quantity=pppoe_count,
                unit_price=cycle.snapshot_pppoe_price,
                tax_rate=0,
                tax_amount=0,
                total=pppoe_charge,
            )
        if hotspot_share > 0:
            InvoiceItem.objects.create(
                invoice=invoice,
                description=f'Hotspot Revenue Share ({cycle.snapshot_hotspot_share_pct}% of KES {actual_hotspot_revenue:,.2f})',
                quantity=1,
                unit_price=hotspot_share,
                tax_rate=0,
                tax_amount=0,
                total=hotspot_share,
            )
        if minimum_adjustment > 0:
            InvoiceItem.objects.create(
                invoice=invoice,
                description=f'Monthly Minimum Charge Adjustment (minimum KES {cycle.snapshot_base_fee or Decimal("500.00"):,.2f})',
                quantity=1,
                unit_price=minimum_adjustment,
                tax_rate=0,
                tax_amount=0,
                total=minimum_adjustment,
            )

        invoice = _recalculate_invoice_totals_preserving_state(invoice)
        invoice = _apply_cycle_pending_invoice_adjustments(cycle, invoice)
        invoice.refresh_from_db()
        return invoice


def _safe_ensure_perpetual_subscriptions():
    """Cheap, idempotent self-heal for never-expiring tenants; never raises."""
    try:
        for line in ensure_perpetual_subscriptions():
            logger.info("perpetual-subscription: %s", line)
    except Exception:
        logger.exception("ensure_perpetual_subscriptions failed")


def _trial_duration_days(subscription) -> int:
    started_at = getattr(subscription, 'trial_started_at', None)
    ends_at = getattr(subscription, 'trial_ends_at', None)
    if started_at and ends_at:
        seconds = max(0, (ends_at - started_at).total_seconds())
        return max(1, int((seconds + 86399) // 86400))
    return int(getattr(subscription, 'TRIAL_DURATION_DAYS', 0) or 0)

@shared_task
def generate_metered_invoices():
    now = timezone.now()
    _safe_ensure_perpetual_subscriptions()

    # 1. Find active cycles that are due soon enough to notify before lockout.
    ended_cycles = BillingCycle.objects.filter(
        status='active',
        end_date__lte=now + timedelta(days=5)
    ).exclude(
        subscription__status='trialing'
    ).exclude(
        perpetual_q('tenant__')  # perpetual tenants (demo) are never invoiced
    ).select_related('tenant', 'subscription', 'subscription__plan')
    
    if not ended_cycles.exists():
        return "No cycles to process"

    for cycle in ended_cycles:
        tenant = cycle.tenant
        plan = cycle.subscription.plan
        new_invoice = None
        
        try:
            with transaction.atomic():
                
                # ─── PHASE 2: SWEEP TRUE USAGE FROM ROUTER LOGS ───
                # FIX: Added framedprotocol='PPP' discriminator to guarantee we only bill for PPPoE sessions
                # This prevents Hotspot logins from being incorrectly counted as PPPoE users.
                # Standard MikroTik PPPoE sessions log Framed-Protocol = PPP.
                with schema_context(tenant.schema_name):
                    # Find unique PPPoE usernames with positive byte usage in this cycle.
                    active_usernames = cycle.get_billable_pppoe_usernames()
                    
                    logger.info(f"[{tenant.name}] Found {len(active_usernames)} unique PPPoE users with positive usage during cycle")

                    # ─── ACTUAL HOTSPOT REVENUE FROM DATABASE ───
                    # Query the reconciled hotspot revenue instead of trusting the accumulator.
                    # Completed hotspot payments are the primary source of truth.
                    hotspot_details = cycle.get_actual_hotspot_revenue_details()
                    actual_hotspot_revenue = hotspot_details["revenue"]
                    hotspot_session_count = hotspot_details["count"]

                    logger.info(
                        f"[{tenant.name}] Actual hotspot revenue from {hotspot_session_count} "
                        f"{hotspot_details['source']}: KES {actual_hotspot_revenue:,.2f} "
                        f"(accumulator was: KES {cycle.hotspot_revenue_accumulated:,.2f})"
                    )

                # Switch to public schema to insert the ghost records for billing
                with schema_context(get_public_schema_name()):
                    records_to_create = [
                        BillableClientRecord(cycle=cycle, username=uname)
                        for uname in active_usernames if uname
                    ]
                    if records_to_create:
                        BillableClientRecord.objects.bulk_create(records_to_create, ignore_conflicts=True)
                        logger.info(f"[{tenant.name}] Created {len(records_to_create)} billable client records")
                
                    # ─── PHASE 3: THE EXACT USAGE MATH ───
                    minimum_charge = cycle.snapshot_base_fee or Decimal('500.00')
                    if not cycle.snapshot_hotspot_share_pct:
                        fallback_pct = Decimal(str(plan.hotspot_revenue_share_pct or 0)) or Decimal('3.00')
                        cycle.snapshot_hotspot_share_pct = fallback_pct
                        BillingCycle.objects.filter(pk=cycle.pk).update(
                            snapshot_hotspot_share_pct=fallback_pct
                        )
                    pppoe_count = cycle.calculate_total_pppoe()
                    pppoe_fee = cycle.calculate_pppoe_charge()
                    
                    # Use ACTUAL hotspot revenue queried from DB, not the accumulator
                    hotspot_share = (actual_hotspot_revenue * (cycle.snapshot_hotspot_share_pct / Decimal('100.0'))).quantize(Decimal('0.01'))
                    usage_subtotal = (pppoe_fee + hotspot_share).quantize(Decimal('0.01'))
                    minimum_adjustment = max(minimum_charge - usage_subtotal, Decimal('0.00')).quantize(Decimal('0.01'))
                    total_due = max(usage_subtotal, minimum_charge).quantize(Decimal('0.01'))
                    
                    logger.info(
                        f"[{tenant.name}] Calculated charges: PPPoE({pppoe_count})={pppoe_fee}, "
                        f"HotspotShare={hotspot_share}, UsageSubtotal={usage_subtotal}, "
                        f"MinimumAdjustment={minimum_adjustment}, Total={total_due}"
                    )
                    
                    # ─── GRACE PERIOD: DO NOT LOCK IMMEDIATELY ───
                    # Set grace_ends_at to 4 days from now. The separate
                    # enforce_billing_grace_period task will lock the account
                    # only after the grace period expires.
                    grace_deadline = max(cycle.end_date, now + timedelta(days=1))
                    
                # ─── CREATE INVOICE IN TENANT SCHEMA ───
                with schema_context(tenant.schema_name):
                    sys_customer = get_tenant_billing_customer()

                    # Reuse a tenant NET-BILL invoice for the same period if it already exists.
                    new_invoice = _existing_net_bill_invoice_for_cycle(cycle)
                    invoice_was_reused = bool(new_invoice)
                    if not new_invoice:
                        new_invoice = Invoice.objects.create(
                            invoice_number=f'NET-BILL-{now.strftime("%y%m%d%H%M%S")}',
                            customer=sys_customer,
                            total_amount=total_due,
                            status='ISSUED',
                            service_period_start=cycle.start_date.date(),
                            service_period_end=cycle.end_date.date(),
                            due_date=grace_deadline.date(),
                            billing_date=now.date(),
                        )
                    else:
                        logger.warning(
                            f"[{tenant.name}] Reusing existing NET-BILL invoice #{new_invoice.id} "
                            f"for cycle {cycle.start_date.date()} - {cycle.end_date.date()}"
                        )
                        new_invoice = _sync_net_bill_invoice_usage_items(
                            cycle,
                            new_invoice,
                            actual_hotspot_revenue=actual_hotspot_revenue,
                        )

                    # Create exact line items (usage breakdown).
                    if not invoice_was_reused and pppoe_fee > 0:
                        InvoiceItem.objects.create(
                            invoice=new_invoice, 
                            description=f'PPPoE Client Footprint ({pppoe_count} users @ KES {cycle.snapshot_pppoe_price} each)',
                            quantity=pppoe_count,
                            unit_price=cycle.snapshot_pppoe_price, 
                            tax_rate=0, 
                            tax_amount=0, 
                            total=pppoe_fee
                        )
                    if not invoice_was_reused and hotspot_share > 0:
                        InvoiceItem.objects.create(
                            invoice=new_invoice, 
                            description=f'Hotspot Revenue Share ({cycle.snapshot_hotspot_share_pct}% of KES {actual_hotspot_revenue:,.0f})',
                            # ↑ Uses actual DB figure, not accumulator
                            quantity=1, 
                            unit_price=hotspot_share, 
                            tax_rate=0, 
                            tax_amount=0, 
                            total=hotspot_share
                        )
                    if not invoice_was_reused and minimum_adjustment > 0:
                        InvoiceItem.objects.create(
                            invoice=new_invoice,
                            description=f'Monthly Minimum Charge Adjustment (minimum KES {minimum_charge:,.2f})',
                            quantity=1,
                            unit_price=minimum_adjustment,
                            tax_rate=0,
                            tax_amount=0,
                            total=minimum_adjustment
                        )
                    if not invoice_was_reused:
                        new_invoice = _apply_cycle_pending_invoice_adjustments(cycle, new_invoice)

                with schema_context(get_public_schema_name()):
                    # Reconcile the accumulator with actual DB figures
                    if cycle.hotspot_revenue_accumulated != actual_hotspot_revenue:
                        logger.warning(
                            f"[{tenant.name}] Reconciling hotspot accumulator: "
                            f"KES {cycle.hotspot_revenue_accumulated} → KES {actual_hotspot_revenue}"
                        )
                        cycle.hotspot_revenue_accumulated = actual_hotspot_revenue

                    cycle.status = 'invoiced'
                    cycle.invoice_reference = str(new_invoice.id)
                    cycle.grace_ends_at = grace_deadline
                    cycle.save(update_fields=['status', 'invoice_reference', 'grace_ends_at', 'hotspot_revenue_accumulated'])
                    
                    logger.info(
                        f"[{tenant.name}] Invoiced KES {total_due} (Invoice #{new_invoice.id}). "
                        f"Billed {pppoe_count} PPPoE users, hotspot share KES {hotspot_share}, "
                        f"minimum adjustment KES {minimum_adjustment}. "
                        f"Grace period ends: {grace_deadline.date()}"
                    )
                    
                    # ─── SEND INVOICE EMAIL ───
                    try:
                        _send_lifecycle_email(
                            tenant=tenant,
                            template='emails/billing/invoice_generated.html',
                            subject='Your Monthly Netily Invoice is Ready',
                            context={
                                'activation_fee': minimum_charge,
                                'minimum_charge': minimum_charge,
                                'pppoe_count': pppoe_count,
                                'pppoe_unit_price': cycle.snapshot_pppoe_price,
                                'pppoe_fee': pppoe_fee,
                                'hotspot_share': hotspot_share,
                                'actual_hotspot_revenue': actual_hotspot_revenue,
                                'usage_subtotal': usage_subtotal,
                                'minimum_adjustment': minimum_adjustment,
                                'total_due': total_due,
                                'due_date': grace_deadline.date(),
                                'grace_days': max((grace_deadline.date() - now.date()).days, 0),
                                'days_before_due': max((grace_deadline.date() - now.date()).days, 0),
                                'cycle_start': cycle.start_date.date(),
                                'cycle_end': cycle.end_date.date(),
                            }
                        )
                    except Exception as mail_err:
                        logger.warning(f"[{tenant.name}] Failed to send invoice email: {mail_err}")

        except Exception as e:
            logger.error(f"Failed to process billing cycle for tenant {tenant.name}: {str(e)}", exc_info=True)

    return f"Processed {ended_cycles.count()} billing cycles."


@shared_task
def send_subscription_invoice_reminders():
    """
    Send platform subscription invoice reminders before tenant invoice due dates.

    Defaults are controlled by SystemSettings key `subscription_invoice_reminders`.
    A tenant gets at most one automatic reminder per channel per day (see
    _auto_reminder_already_handled), and only one sweep runs at a time.
    """
    from django.core.cache import cache

    lock_key = "lock:subscription-invoice-reminder-sweep"
    if not cache.add(lock_key, timezone.now().isoformat(), timeout=60 * 30):
        logger.info("Subscription reminder sweep already running; skipping this run.")
        return "Subscription invoice reminder sweep already running."
    try:
        return _run_subscription_invoice_reminder_sweep()
    finally:
        cache.delete(lock_key)


def _run_subscription_invoice_reminder_sweep():
    from apps.core.email_delivery import send_transactional_email
    from apps.messaging.services.platform_sms_sender import PlatformSMSSender

    settings_payload = _subscription_invoice_reminder_settings()
    if not settings_payload["enabled"]:
        return "Subscription invoice reminders disabled."

    today = timezone.localdate()
    target_days = set(settings_payload["days_before"])
    channels = set(settings_payload["channels"])
    send_expired_notice = settings_payload.get("send_expired_notice", True)
    cycles = BillingCycle.objects.filter(status__in=["active", "invoiced"]).exclude(
        subscription__status="trialing",
    ).exclude(
        perpetual_q("tenant__"),  # perpetual tenants (demo) never get reminders
    ).select_related(
        "tenant",
        "tenant__company",
        "subscription",
        "subscription__plan",
    ).order_by("tenant_id", "-end_date", "-id")

    sms_sender = PlatformSMSSender() if "sms" in channels else None
    sent = {"email": 0, "sms": 0, "in_app": 0, "failed": 0, "skipped": 0, "cycles": 0}
    reminded_tenants = set()
    for cycle in cycles:
        if cycle.tenant_id in reminded_tenants:
            continue  # one reminder per tenant per run, from its latest unpaid cycle
        try:
            invoice = None
            if cycle.invoice_reference:
                with schema_context(cycle.tenant.schema_name):
                    invoice = Invoice.objects.filter(pk=cycle.invoice_reference).first()
            if not invoice:
                invoice = _existing_net_bill_invoice_for_cycle(cycle)
                if invoice:
                    BillingCycle.objects.filter(pk=cycle.pk).update(invoice_reference=str(invoice.id))

            if _cycle_is_settled_or_renewed(cycle, invoice):
                continue

            invoice_status = str(invoice.status or "").upper() if invoice else ""
            if invoice and invoice_status in {"PAID", "VOIDED", "CANCELLED", "WRITTEN_OFF"}:
                continue
            amount_due = _decimal_money((invoice.balance or invoice.total_amount) if invoice else 0)
            if invoice and amount_due <= 0:
                continue

            milestone = _invoice_reminder_milestone(
                invoice,
                cycle,
                today,
                target_days,
                send_expired_notice,
            )
            if not milestone:
                continue
            reminded_tenants.add(cycle.tenant_id)
            target_date = _invoice_reminder_target_date(invoice, cycle)

            handled_channels = {}

            def already_handled(channel):
                # Decided once per channel before any recipient's delivery row is
                # written, so extra contacts are not mistaken for a repeat send.
                if channel not in handled_channels:
                    handled_channels[channel] = _auto_reminder_already_handled(
                        cycle.tenant, channel, milestone, target_date, today,
                    )
                    if handled_channels[channel]:
                        sent["skipped"] += 1
                return handled_channels[channel]

            tenant_name = getattr(getattr(cycle.tenant, "company", None), "name", None) or cycle.tenant.subdomain
            subject, message, sms_message = _invoice_reminder_copy(
                tenant_name=tenant_name,
                invoice=invoice,
                cycle=cycle,
                amount_due=amount_due,
                milestone=milestone,
            )
            recipients = _tenant_invoice_admins(cycle.tenant)
            if not recipients:
                logger.warning(
                    'Subscription reminder skipped: no eligible account owner for tenant=%s cycle=%s',
                    cycle.tenant_id, cycle.pk,
                )
                sent["skipped"] += 1
                continue

            with schema_context(cycle.tenant.schema_name):
                from apps.notifications.models import Notification
                from apps.notifications.services.notification_manager import NotificationManager

                manager = NotificationManager()
                for recipient in recipients:
                    email = recipient.get("email")
                    phone = recipient.get("phone_number")
                    user_id = recipient.get("id")

                    if "email" in channels and email and not already_handled("email"):
                        delivery = _get_or_create_reminder_delivery(
                            cycle=cycle,
                            invoice=invoice,
                            milestone=milestone,
                            channel="email",
                            recipient=recipient,
                            destination=email,
                        )
                        if _reminder_delivery_was_already_attempted(delivery):
                            sent["skipped"] += 1
                        else:
                            result = send_transactional_email(
                                subject=subject,
                                recipient=email,
                                plain_message=message,
                                html_message=_reminder_email_html(message, _tenant_renew_url(cycle.tenant)),
                            )
                            if result.get("sent"):
                                _mark_reminder_delivery(
                                    delivery.id,
                                    status="sent",
                                    provider_message_id=str(result.get("message_id") or ""),
                                    metadata={"email": email, "source": "subscription_invoice_auto_reminder"},
                                )
                                sent["email"] += 1
                            else:
                                _mark_reminder_delivery(
                                    delivery.id,
                                    status="failed",
                                    error_message=str(result.get("error") or "Email send failed"),
                                    metadata={"email": email, "source": "subscription_invoice_auto_reminder"},
                                )
                                sent["failed"] += 1

                    if "in_app" in channels and user_id and not already_handled("in_app"):
                        delivery = _get_or_create_reminder_delivery(
                            cycle=cycle,
                            invoice=invoice,
                            milestone=milestone,
                            channel="in_app",
                            recipient=recipient,
                            destination=str(user_id),
                        )
                        if _reminder_delivery_was_already_attempted(delivery):
                            sent["skipped"] += 1
                        else:
                            notification = Notification.objects.create(
                                user_id=user_id,
                                notification_type="in_app",
                                subject=subject,
                                message=message,
                                priority=4,
                                metadata={
                                    "source": "subscription_invoice_auto_reminder",
                                    "action_url": "/admin/settings/billing?renew=1",
                                    "billing_cycle_id": str(cycle.id),
                                    "invoice_id": invoice.id if invoice else None,
                                    "milestone": milestone,
                                },
                            )
                            ok = manager.send_notification(notification)
                            _mark_reminder_delivery(
                                delivery.id,
                                status="sent" if ok else "failed",
                                provider_message_id=str(notification.id),
                                error_message="" if ok else "In-app notification failed",
                                metadata={
                                    "notification_id": str(notification.id),
                                    "source": "subscription_invoice_auto_reminder",
                                },
                            )
                            if ok:
                                sent["in_app"] += 1
                            else:
                                sent["failed"] += 1

                    if "sms" in channels and phone and not already_handled("sms"):
                        delivery = _get_or_create_reminder_delivery(
                            cycle=cycle,
                            invoice=invoice,
                            milestone=milestone,
                            channel="sms",
                            recipient=recipient,
                            destination=phone,
                        )
                        if _reminder_delivery_was_already_attempted(delivery):
                            sent["skipped"] += 1
                        else:
                            templated_sms = _invoice_reminder_template_sms(
                                tenant_name=tenant_name,
                                invoice=invoice,
                                cycle=cycle,
                                amount_due=amount_due,
                                milestone=milestone,
                                recipient=recipient,
                            )
                            result = sms_sender.send_sms(
                                to=phone,
                                message=templated_sms,
                                reference=f"subscription-reminder:{delivery.id}",
                                reminder_delivery_id=str(delivery.id),
                                metadata={
                                    "tenant_id": str(cycle.tenant_id),
                                    "tenant_schema": cycle.tenant.schema_name,
                                    "billing_cycle_id": str(cycle.id),
                                    "milestone": milestone,
                                    "source": "subscription_invoice_auto_reminder",
                                },
                            ) if sms_sender else {
                                "success": False,
                                "error": "SMS channel requested but platform SMS sender is unavailable.",
                            }
                            ok = bool(result.get("success"))
                            _mark_reminder_delivery(
                                delivery.id,
                                status="sent" if ok else "failed",
                                provider_message_id=str(result.get("provider_message_id") or result.get("provider_id") or ""),
                                error_message="" if ok else str(result.get("error") or "SMS send failed"),
                                metadata={
                                    "phone": phone,
                                    "provider": result.get("provider", "bytewave_master"),
                                    "platform_sms_units": result.get("platform_sms_units", ""),
                                    "platform_sms_ledger_id": result.get("platform_sms_ledger_id", ""),
                                    "platform_sms_wallet_balance": result.get("platform_sms_wallet_balance", ""),
                                    "source": "subscription_invoice_auto_reminder",
                                },
                            )
                            if ok:
                                sent["sms"] += 1
                            else:
                                sent["failed"] += 1

            sent["cycles"] += 1
        except Exception as exc:
            logger.exception("Failed sending subscription invoice reminder for cycle %s: %s", cycle.id, exc)

    return (
        f"Subscription invoice reminders sent for {sent['cycles']} cycle(s): "
        f"email={sent['email']}, sms={sent['sms']}, in_app={sent['in_app']}, "
        f"failed={sent['failed']}, skipped={sent['skipped']}."
    )


# ═══════════════════════════════════════════════════════════════════════════
# HELPER: Send lifecycle emails to tenant admin(s)
# ═══════════════════════════════════════════════════════════════════════════

def _send_lifecycle_email(tenant, template, subject, context):
    """
    Send an email to the tenant's admin user(s) using template rendering.
    Falls back to Resend if configured, otherwise uses Django SMTP.
    """
    from django.core.mail import EmailMultiAlternatives
    from django.template.loader import render_to_string
    from django.utils.html import strip_tags
    from django.conf import settings

    company = tenant.company
    context.update({
        'company_name': company.name,
        'tenant_subdomain': tenant.subdomain,
        'platform_url': getattr(settings, 'FRONTEND_URL', 'https://app.netily.co.ke'),
    })

    html_body = render_to_string(template, context)
    text_body = strip_tags(html_body)
    from_email = getattr(settings, 'DEFAULT_FROM_EMAIL', 'billing@netily.co.ke')

    # Collect admin emails from the company
    admin_emails = []
    try:
        from django_tenants.utils import schema_context
        with schema_context(tenant.schema_name):
            admins = User.objects.filter(role__in=['admin', 'owner'], is_active=True)
            admin_emails = [u.email for u in admins if u.email]
    except Exception:
        pass

    # Fallback to company contact email
    if not admin_emails:
        contact = getattr(company, 'contact_email', None) or getattr(company, 'email', None)
        if contact:
            admin_emails = [contact]

    if not admin_emails:
        logger.warning(f"[{tenant.name}] No admin emails found, cannot send lifecycle email: {subject}")
        return

    # Send via Gmail SMTP
    msg = EmailMultiAlternatives(subject, text_body, from_email, admin_emails)
    msg.attach_alternative(html_body, 'text/html')
    msg.send(fail_silently=True)
    logger.info(f"[{tenant.name}] Sent lifecycle email via SMTP: {subject}")


# ═══════════════════════════════════════════════════════════════════════════
# TASK: Trial Lifecycle Checker
# Runs daily at 8 AM Nairobi time
# ═══════════════════════════════════════════════════════════════════════════

@shared_task
def check_trial_lifecycle():
    """
    Handles the full trial notification lifecycle:
    - Day 12: Send "trial ending in 48 hours" warning
    - Day 15 (trial_ends_at passed): Set status to expired, send lockout email
    """
    from apps.subscriptions.models import CompanySubscription
    now = timezone.now()
    _safe_ensure_perpetual_subscriptions()

    # ── Warning: 48 hours before trial ends (Day 12) ──
    warning_window_start = now + timedelta(hours=46)
    warning_window_end = now + timedelta(hours=50)

    expiring_soon = CompanySubscription.objects.filter(
        status='trialing',
        is_trial=True,
        trial_ends_at__gte=warning_window_start,
        trial_ends_at__lte=warning_window_end,
    ).exclude(perpetual_q('company__tenant__')).select_related('company')

    warned = 0
    for sub in expiring_soon:
        tenant = _get_tenant_for_company(sub.company)
        if tenant:
            try:
                _send_lifecycle_email(
                    tenant=tenant,
                    template='emails/billing/trial_warning.html',
                    subject='Your Free Trial Ends in 48 Hours',
                    context={
                        'trial_ends_at': sub.trial_ends_at,
                        'days_remaining': sub.trial_days_remaining,
                        'base_fee': sub.plan.base_license_fee,
                    }
                )
                warned += 1
            except Exception as e:
                logger.error(f"Failed to send trial warning to {sub.company.name}: {e}")

    # ── Lockout: Trial expired (Day 15+) ──
    expired_trials = CompanySubscription.objects.filter(
        status='trialing',
        is_trial=True,
        trial_ends_at__lt=now,
    ).exclude(perpetual_q('company__tenant__')).select_related('company')

    locked = 0
    for sub in expired_trials:
        tenant = _get_tenant_for_company(sub.company)
        if tenant:
            try:
                # Explicitly set status to 'expired' so the frontend and middleware
                # both consistently see the lockout state.
                if sub.status != 'expired':
                    sub.status = 'expired'
                    sub.save(update_fields=['status'])
                    logger.info(f"[{sub.company.name}] Trial expired — marked status='expired'")

                _send_lifecycle_email(
                    tenant=tenant,
                    template='emails/billing/trial_expired.html',
                    subject='Action Required: Your Netily Trial Has Expired',
                    context={
                        'trial_duration_days': _trial_duration_days(sub),
                        'base_fee': sub.plan.base_license_fee,
                    }
                )
                locked += 1
            except Exception as e:
                logger.error(f"Failed to send trial expired email to {sub.company.name}: {e}")

    return f"Trial lifecycle: {warned} warned, {locked} expired notifications sent."


# ═══════════════════════════════════════════════════════════════════════════
# TASK: Grace Period Enforcement
# Runs daily at 12:15 AM Nairobi time (after invoice generation at 12:05)
# ═══════════════════════════════════════════════════════════════════════════

@shared_task
def enforce_billing_grace_period():
    """
    Handles the billing grace period enforcement:
    - Day 33 (1 day before grace expires): Send urgent warning
    - Day 34 (grace_ends_at passed): Lock the account (past_due)
    """
    from apps.subscriptions.models import BillingCycle
    now = timezone.now()
    _safe_ensure_perpetual_subscriptions()

    # ── Day 33 Warning: Grace expires in ~24 hours ──
    warn_start = now + timedelta(hours=22)
    warn_end = now + timedelta(hours=26)

    warning_cycles = BillingCycle.objects.filter(
        status='invoiced',
        grace_ends_at__gte=warn_start,
        grace_ends_at__lte=warn_end,
    ).exclude(perpetual_q('tenant__')).select_related('tenant', 'subscription', 'subscription__company')

    warned = 0
    for cycle in warning_cycles:
        try:
            _send_lifecycle_email(
                tenant=cycle.tenant,
                template='emails/billing/grace_warning.html',
                subject='URGENT: 24 Hours Until Network Suspension',
                context={
                    'grace_ends_at': cycle.grace_ends_at,
                    'total_due': cycle.calculate_total_charge(),
                    'invoice_ref': cycle.invoice_reference,
                }
            )
            warned += 1
        except Exception as e:
            logger.error(f"Failed to send grace warning to {cycle.tenant.name}: {e}")

    # ── Day 34 Lockout: Grace has expired ──
    expired_cycles = BillingCycle.objects.filter(
        status='invoiced',
        grace_ends_at__lt=now,
    ).exclude(perpetual_q('tenant__')).select_related('tenant', 'subscription', 'subscription__company')

    locked = 0
    for cycle in expired_cycles:
        try:
            with transaction.atomic():
                sub = cycle.subscription
                sub.status = 'past_due'
                sub.save(update_fields=['status'])

                logger.info(
                    f"[{cycle.tenant.name}] Grace period expired. "
                    f"Subscription locked (past_due). Invoice: {cycle.invoice_reference}"
                )

                _send_lifecycle_email(
                    tenant=cycle.tenant,
                    template='emails/billing/suspension_notice.html',
                    subject='Notice of Network Suspension',
                    context={
                        'total_due': cycle.calculate_total_charge(),
                        'invoice_ref': cycle.invoice_reference,
                    }
                )
                locked += 1
        except Exception as e:
            logger.error(f"Failed to enforce grace period for {cycle.tenant.name}: {e}")

    return f"Grace enforcement: {warned} warned, {locked} locked."


# ═══════════════════════════════════════════════════════════════════════════
# TASK: Mid-Cycle PPPoE Ghost Record Sweep
# Runs daily at 12:10 AM — captures PPPoE users connecting mid-cycle
# ═══════════════════════════════════════════════════════════════════════════

@shared_task
def sweep_pppoe_ghost_records():
    """
    Daily sweep of RadAcct for PPPoE sessions during active billing cycles.
    Creates BillableClientRecord entries so the invoice total is always
    up-to-date even before the cycle ends.
    """
    from apps.subscriptions.models import BillingCycle, BillableClientRecord
    now = timezone.now()

    active_cycles = BillingCycle.objects.filter(
        status='active',
        start_date__lte=now,
        end_date__gt=now,
    ).select_related('tenant')

    total_created = 0
    for cycle in active_cycles:
        try:
            active_usernames = cycle.get_billable_pppoe_usernames()

            with schema_context(get_public_schema_name()):
                records = [
                    BillableClientRecord(cycle=cycle, username=uname)
                    for uname in active_usernames if uname
                ]
                if records:
                    created = BillableClientRecord.objects.bulk_create(records, ignore_conflicts=True)
                    total_created += len(created)

        except Exception as e:
            logger.error(f"Ghost record sweep failed for {cycle.tenant.name}: {e}")

    return f"Ghost record sweep: {total_created} new records across {active_cycles.count()} cycles."


# ═══════════════════════════════════════════════════════════════════════════
# HELPER: Get Tenant for a Company
# ═══════════════════════════════════════════════════════════════════════════

def _get_tenant_for_company(company):
    """Resolve the Tenant record for a Company."""
    from apps.core.models import Tenant
    try:
        return Tenant.objects.get(company=company)
    except Tenant.DoesNotExist:
        return None


# ═══════════════════════════════════════════════════════════════════════════
# One-shot email tasks (called from views/signals, not beat-scheduled)
# ═══════════════════════════════════════════════════════════════════════════

@shared_task(bind=True, max_retries=2, default_retry_delay=30)
def send_cycle_activated_email(self, company_id):
    """Send a cycle-activation confirmation email when subscription payment succeeds."""
    from apps.core.models import Company
    try:
        company = Company.objects.select_related('subscription', 'subscription__plan').get(id=company_id)
        tenant = _get_tenant_for_company(company)
        if not tenant:
            logger.warning(f"No tenant for company {company_id}, skipping cycle_activated email")
            return

        sub = company.subscription
        cycle = BillingCycle.objects.filter(
            subscription=sub, status='active'
        ).order_by('-start_date').first()

        # Get the most recent completed payment for context
        latest_payment = sub.payments.filter(status='completed').order_by('-completed_at').first()

        context = {
            'plan_name': sub.plan.name if sub.plan else 'Metered',
            'cycle_start': cycle.start_date if cycle else sub.current_period_start,
            'cycle_end': cycle.end_date if cycle else sub.current_period_end,
            'base_fee': str(sub.plan.base_license_fee) if sub.plan else '500',
            'pppoe_unit_price': str(sub.plan.pppoe_unit_price) if sub.plan else '25',
            'pppoe_min_clients': str(sub.plan.pppoe_min_clients) if sub.plan else '20',
            'amount_paid': str(latest_payment.amount) if latest_payment else '',
            'mpesa_receipt': latest_payment.mpesa_receipt if latest_payment else '',
        }
        _send_lifecycle_email(
            tenant,
            'emails/billing/cycle_activated.html',
            'Payment Received — Your Netily Cycle is Active',
            context,
        )
    except Company.DoesNotExist:
        logger.error(f"Company {company_id} not found for cycle_activated email")
    except Exception as exc:
        logger.error(f"send_cycle_activated_email failed for company {company_id}: {exc}")
        raise self.retry(exc=exc)


@shared_task(bind=True, max_retries=2, default_retry_delay=30)
def send_trial_welcome_email(self, company_id):
    """Send a welcome email when a new ISP signs up and gets a trial."""
    from apps.core.models import Company
    try:
        company = Company.objects.select_related('subscription').get(id=company_id)
        tenant = _get_tenant_for_company(company)
        if not tenant:
            logger.warning(f"No tenant for company {company_id}, skipping trial_welcome email")
            return

        sub = company.subscription
        trial_duration_days = _trial_duration_days(sub)
        context = {
            'trial_ends_at': sub.trial_ends_at,
            'trial_duration_days': trial_duration_days,
            'base_fee': str(sub.plan.base_license_fee) if sub.plan else '500',
            'setup_video_url': 'https://www.youtube.com/watch?v=cGfHPU1tJWM',
        }
        _send_lifecycle_email(
            tenant,
            'emails/billing/trial_welcome.html',
            f'Welcome to Netily! Your {trial_duration_days}-Day Free Trial Starts Now',
            context,
        )
    except Company.DoesNotExist:
        logger.error(f"Company {company_id} not found for trial_welcome email")
    except Exception as exc:
        logger.error(f"send_trial_welcome_email failed for company {company_id}: {exc}")
        raise self.retry(exc=exc)


@shared_task
def reconcile_hotspot_accumulators():
    """
    Periodic task: recalculate hotspot_revenue_accumulated from completed
    hotspot payments for all active billing cycles.

    This ensures the real-time accumulator stays in sync with the DB
    source of truth, catching any drift from bugs or race conditions.
    """
    active_cycles = BillingCycle.objects.filter(
        status='active',
    ).select_related('tenant')

    reconciled = 0
    for cycle in active_cycles:
        try:
            actual_details = cycle.get_actual_hotspot_revenue_details()
            actual = actual_details["revenue"]

            with schema_context(get_public_schema_name()):
                if cycle.hotspot_revenue_accumulated != actual:
                    logger.info(
                        f"[{cycle.tenant.schema_name}] Reconciling hotspot accumulator: "
                        f"KES {cycle.hotspot_revenue_accumulated} -> KES {actual} "
                        f"({actual_details['source']})"
                    )
                    BillingCycle.objects.filter(pk=cycle.pk).update(
                        hotspot_revenue_accumulated=actual
                    )
                    reconciled += 1
        except Exception as e:
            logger.error(f"[{cycle.tenant.schema_name}] Reconciliation failed: {e}")

    return f"Reconciled {reconciled}/{active_cycles.count()} active cycles"


@shared_task(name='apps.subscriptions.tasks.reconcile_pending_subscription_stk_payments')
def reconcile_pending_subscription_stk_payments(max_age_hours=24, min_age_seconds=45, limit=80):
    """
    Safety net for tenant subscription STK payments whose Daraja callback was
    delayed, dropped, or acknowledged before activation completed.
    """
    from .payment_recovery import reconcile_subscription_payment_from_gateway
    from .card_payments import reconcile_card_payment
    from django.db.models import Q

    now = timezone.now()
    oldest = now - timedelta(hours=max_age_hours)
    newest = now - timedelta(seconds=min_age_seconds)
    candidates = (
        SubscriptionPayment.objects
        .select_related('subscription__company', 'subscription__plan')
        .filter(
            status__in=['pending', 'processing'],
            created_at__gte=oldest,
            created_at__lte=newest,
        )
        .filter((Q(payment_method='mpesa_stk', payhero_checkout_id__isnull=False) & ~Q(payhero_checkout_id='')) |
                (Q(payment_method='card', paystack_reference__isnull=False) & ~Q(paystack_reference='')))
        .order_by('created_at')[:limit]
    )

    checked = activated = failed = skipped = errors = 0
    for payment in candidates:
        try:
            before_status = payment.status
            before_activation = payment.activation_applied_at
            if payment.payment_method == 'card':
                payment = reconcile_card_payment(payment)
                meta = {'checked': True}
            else:
                payment, meta = reconcile_subscription_payment_from_gateway(payment, throttle_seconds=0)
            if not meta.get('checked'):
                skipped += 1
                continue
            checked += 1
            if payment.status == 'completed' and payment.activation_applied_at and not before_activation:
                activated += 1
            elif before_status != 'failed' and payment.status == 'failed':
                failed += 1
        except Exception:
            errors += 1
            logger.exception("Pending subscription STK reconciliation failed: payment=%s", payment.id)

    return (
        f"Subscription STK reconciliation checked={checked}, activated={activated}, "
        f"failed={failed}, skipped={skipped}, errors={errors}"
    )


@shared_task(name='apps.subscriptions.tasks.refresh_metered_billing_estimates')
def refresh_metered_billing_estimates():
    """
    Periodic task: pre-compute metered billing estimates for all active
    metered-plan tenants and cache them in Redis for 8 hours.

    Scheduled 3× / day (see config/celery.py beat_schedule).
    """
    from django.core.cache import cache
    from apps.core.models import Company

    active_companies = Company.objects.filter(
        subscription__plan__is_metered=True,
        subscription__status__in=['active', 'trialing'],
    ).exclude(
        perpetual_q('tenant__')  # no billing cycles for perpetual tenants (demo)
    ).select_related('subscription__plan', 'tenant')

    refreshed = 0
    for company in active_companies:
        try:
            plan = company.subscription.plan
            tenant = getattr(company, 'tenant', None)
            schema = tenant.schema_name if tenant else None
            if not schema:
                continue

            with schema_context(schema):
                from apps.customers.models import Customer
                pppoe_count = Customer.objects.count()

            pppoe_unit = Decimal(str(plan.pppoe_unit_price))
            minimum_charge = Decimal(str(plan.base_license_fee or 500))
            hotspot_share_pct = Decimal(str(plan.hotspot_revenue_share_pct or 0)) or Decimal('3.00')
            hotspot_revenue = Decimal('0.00')
            cycle_id = None
            cycle_start = None
            cycle_end = None

            with schema_context(get_public_schema_name()):
                active_cycle = BillingCycle.get_current_active_cycle(
                    tenant,
                    company.subscription,
                    create=False,
                )

                if active_cycle:
                    updates = {}
                    if not active_cycle.snapshot_hotspot_share_pct:
                        active_cycle.snapshot_hotspot_share_pct = hotspot_share_pct
                        updates['snapshot_hotspot_share_pct'] = hotspot_share_pct
                    if not active_cycle.snapshot_base_fee:
                        active_cycle.snapshot_base_fee = minimum_charge
                        updates['snapshot_base_fee'] = minimum_charge
                    if not active_cycle.snapshot_pppoe_price:
                        active_cycle.snapshot_pppoe_price = pppoe_unit
                        updates['snapshot_pppoe_price'] = pppoe_unit
                    if updates:
                        BillingCycle.objects.filter(pk=active_cycle.pk).update(**updates)

                    hotspot_revenue = active_cycle.get_actual_hotspot_revenue()

                    if active_cycle.hotspot_revenue_accumulated != hotspot_revenue:
                        BillingCycle.objects.filter(pk=active_cycle.pk).update(
                            hotspot_revenue_accumulated=hotspot_revenue
                        )

                    hotspot_share_pct = active_cycle.snapshot_hotspot_share_pct
                    minimum_charge = active_cycle.snapshot_base_fee or minimum_charge
                    pppoe_unit = active_cycle.snapshot_pppoe_price or pppoe_unit
                    cycle_id = str(active_cycle.id)
                    cycle_start = active_cycle.start_date.isoformat()
                    cycle_end = active_cycle.end_date.isoformat()
                else:
                    active_cycle = BillingCycle.get_current_active_cycle(
                        tenant=tenant,
                        subscription=company.subscription,
                        create=True,
                    )
                    minimum_charge = active_cycle.snapshot_base_fee or minimum_charge
                    pppoe_unit = active_cycle.snapshot_pppoe_price or pppoe_unit
                    hotspot_share_pct = active_cycle.snapshot_hotspot_share_pct or hotspot_share_pct
                    cycle_id = str(active_cycle.id)
                    cycle_start = active_cycle.start_date.isoformat()
                    cycle_end = active_cycle.end_date.isoformat()
                    hotspot_revenue = active_cycle.get_actual_hotspot_revenue()
                    if hotspot_revenue:
                        BillingCycle.objects.filter(pk=active_cycle.pk).update(
                            hotspot_revenue_accumulated=hotspot_revenue
                        )

            billable_pppoe = pppoe_count
            pppoe_charge = Decimal(billable_pppoe) * pppoe_unit
            hotspot_share_amount = (hotspot_revenue * hotspot_share_pct / Decimal('100.0')).quantize(Decimal('0.01'))
            usage_subtotal = (pppoe_charge + hotspot_share_amount).quantize(Decimal('0.01'))
            minimum_adjustment = max(minimum_charge - usage_subtotal, Decimal('0.00')).quantize(Decimal('0.01'))
            total_estimate = max(usage_subtotal, minimum_charge).quantize(Decimal('0.01'))

            data = {
                'is_metered': True,
                'plan_name': plan.name,
                'billing_cycle_id': cycle_id,
                'billing_cycle_start': cycle_start,
                'billing_cycle_end': cycle_end,
                'activation_fee': str(minimum_charge),
                'minimum_charge': str(minimum_charge),
                'base_fee': '0.00',
                'pppoe_count': pppoe_count,
                'pppoe_min_clients': 0,
                'pppoe_unit_price': str(pppoe_unit),
                'billable_pppoe': billable_pppoe,
                'pppoe_charge': str(pppoe_charge),
                'hotspot_share_pct': str(hotspot_share_pct),
                'hotspot_revenue_accrued': str(hotspot_revenue),
                'hotspot_revenue_share_amount': str(hotspot_share_amount),
                'hotspot_billable_charge': str(hotspot_share_amount),
                'usage_subtotal': str(usage_subtotal),
                'minimum_adjustment': str(minimum_adjustment),
                'total_estimate': str(total_estimate),
                'note': 'Estimate uses current PPPoE footprint plus hotspot revenue reconciled from the 30-day reports window.',
            }
            cache_key = f'metered_estimate:v2:{company.pk}'
            cache.set(cache_key, data, timeout=60 * 5)
            refreshed += 1
        except Exception as exc:
            logger.error(f"refresh_metered_billing_estimates failed for company {company.pk}: {exc}")

    return f"Refreshed metered estimate cache for {refreshed} tenant(s)"


# ═══════════════════════════════════════════════════════════════════════════
# TASK: Subscription Expiry SMS Reminders (NEW)
# ═══════════════════════════════════════════════════════════════════════════

@shared_task(name='apps.subscriptions.tasks.send_subscription_expiry_sms_reminders')
def send_subscription_expiry_sms_reminders():
    """Backward-compatible alias for the invoice-based reminder sweep."""
    return send_subscription_invoice_reminders()


@shared_task(name='apps.subscriptions.tasks.audit_subscription_periods_daily')
def audit_subscription_periods_daily():
    """
    Daily safety net for the billing-day bug (Dec 2026): find any paid
    subscription whose current period is longer than one billing period and
    raise the alarm. Read-only; it never changes a subscription.

    ``inflated`` rows mean code granted more than one period for one payment,
    which should never happen again. ``unverified`` rows are usually manual
    super admin extensions and are only counted.
    """
    from django.core.mail import mail_admins

    from apps.subscriptions.period_audit import INFLATED, PAID_AHEAD, UNVERIFIED, find_extended

    with schema_context(get_public_schema_name()):
        findings = find_extended()

    inflated = [f for f in findings if f.category == INFLATED]
    counts = {
        'inflated': len(inflated),
        'unverified': sum(1 for f in findings if f.category == UNVERIFIED),
        'paid_ahead': sum(1 for f in findings if f.category == PAID_AHEAD),
    }
    if inflated:
        lines = [
            f"{f.company} [{f.schema}]: {f.period_start:%Y-%m-%d} -> {f.period_end:%Y-%m-%d} "
            f"({f.span_days} days, {f.excess_days} extra; {f.evidence})"
            for f in inflated
        ]
        logger.error(
            "SUBSCRIPTION PERIOD AUDIT: %d subscription(s) got more than one billing period for one payment:\n%s\n"
            "Review: python manage.py audit_subscription_periods ; fix: python manage.py trim_subscription_excess",
            len(inflated), "\n".join(lines),
        )
        mail_admins(
            subject=f"[Netily] {len(inflated)} subscription(s) with more than one billing period",
            message="\n".join(lines) + "\n\nReview with: python manage.py audit_subscription_periods\n"
                    "Fix with: python manage.py trim_subscription_excess (preview first)",
            fail_silently=True,
        )
    else:
        logger.info("Subscription period audit clean: %s", counts)
    return counts
