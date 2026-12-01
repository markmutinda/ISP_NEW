"""
Customer invoice notifications: SMS, email (with the PDF) and the customer portal.

One entry point, `notify_invoice`, used by:
  - the post-save signal when an invoice becomes ISSUED (via a Celery task, after commit)
  - the admin "Send" action (synchronous, so the admin sees per-channel results)
  - the daily reminder task (dunning schedule)
  - the payment signal when an invoice becomes PAID (portal receipt)

Every attempt is written to InvoiceActivity, which doubles as the invoice timeline
in the admin and as the guard that stops reminders going out twice.
"""
import logging

from django.db import connection
from django.utils import timezone

logger = logging.getLogger(__name__)

CHANNELS = ('sms', 'email', 'portal')
OPEN_STATUSES = ('ISSUED', 'SENT', 'PARTIAL', 'OVERDUE')


def _money(value):
    try:
        return f"{float(value or 0):,.2f}"
    except Exception:
        return str(value)


def _date(value):
    return value.strftime('%d %b %Y') if value else '-'


def default_channels(settings, event):
    if event == 'paid':
        return ['portal'] if settings.notify_portal else []
    chosen = []
    if settings.notify_portal:
        chosen.append('portal')
    if settings.notify_email:
        chosen.append('email')
    if settings.notify_sms and (event != 'reminder' or settings.reminder_sms):
        chosen.append('sms')
    return chosen


def _log(invoice, event, channel, status, detail='', actor=None, **metadata):
    from apps.billing.models.billing_models import InvoiceActivity
    try:
        InvoiceActivity.objects.create(
            invoice=invoice, event=event, channel=channel, status=status,
            detail=str(detail or '')[:255], actor=actor if getattr(actor, 'pk', None) else None,
            metadata=metadata,
        )
    except Exception:
        logger.warning('Could not record invoice activity', exc_info=True)


def _copy(invoice, event, stage, cur):
    """Headline, intro and tone for each kind of message."""
    number = invoice.invoice_number or invoice.pk
    balance = invoice.balance if invoice.balance is not None else invoice.total_amount
    due = _date(invoice.due_date)
    if event == 'paid':
        return {
            'subject': f"Payment received: invoice {number} is paid",
            'headline': 'Thank you, your invoice is paid',
            'badge': 'Paid', 'tone': 'success',
            'intro': f"We've received your payment for invoice {number}. No further action is needed.",
            'amount_label': 'Amount paid', 'amount': invoice.amount_paid or invoice.total_amount,
            'cta': 'View receipt',
        }
    if event == 'reminder':
        if stage and stage.startswith('overdue'):
            days = stage.split(':', 1)[-1]
            return {
                'subject': f"Overdue: invoice {number} ({cur} {_money(balance)})",
                'headline': f"Your invoice is {days} days overdue",
                'badge': 'Overdue', 'tone': 'danger',
                'intro': f"Invoice {number} was due on {due}. Please pay {cur} {_money(balance)} to keep your connection active.",
                'amount_label': 'Balance due', 'amount': balance, 'cta': 'Pay now',
            }
        when = 'today' if stage == 'due' else f"on {due}"
        return {
            'subject': f"Reminder: invoice {number} is due {when}",
            'headline': f"Your invoice is due {when}",
            'badge': 'Reminder', 'tone': 'info',
            'intro': f"A friendly reminder that invoice {number} for {cur} {_money(balance)} is due {when}.",
            'amount_label': 'Balance due', 'amount': balance, 'cta': 'View & pay',
        }
    return {
        'subject': f"New invoice {number}: {cur} {_money(invoice.total_amount)} due {due}",
        'headline': 'You have a new invoice',
        'badge': 'New invoice', 'tone': 'info',
        'intro': f"Here's your invoice {number}. Please pay by {due} to stay connected.",
        'amount_label': 'Amount due', 'amount': balance, 'cta': 'View & pay',
    }


def _send_portal(invoice, customer, event, copy, link, priority):
    user = getattr(customer, 'user', None)
    if not user:
        return False, 'Customer has no portal login'
    from django.contrib.contenttypes.models import ContentType
    from apps.notifications.models import Notification
    now = timezone.now()
    Notification.objects.create(
        user=user,
        content_type=ContentType.objects.get_for_model(invoice),
        object_id=invoice.pk,
        notification_type='in_app',
        subject=copy['headline'][:200],
        message=copy['intro'],
        status='sent',
        sent_at=now,
        priority=priority,
        metadata={
            'kind': f'invoice_{event}',
            'invoice_id': invoice.pk,
            'invoice_number': invoice.invoice_number,
            'amount': str(copy['amount'] or 0),
            'due_date': invoice.due_date.isoformat() if invoice.due_date else None,
            'tone': copy['tone'],
            'url': link,
        },
    )
    return True, ''


def _send_email(invoice, customer, event, copy, ctx):
    from django.conf import settings as dj
    from django.core.mail import EmailMultiAlternatives
    from django.template.loader import render_to_string
    from django.utils.html import strip_tags

    user = getattr(customer, 'user', None)
    email = (getattr(customer, 'email', None) or getattr(user, 'email', None) or '').strip()
    if not email:
        return False, 'No email address on file'

    pdf = None
    if ctx['attach_pdf']:
        try:
            from apps.billing.services.billing_pdfs import build_invoice_pdf
            pdf = build_invoice_pdf(invoice, company=ctx['company'], portal_url=ctx['portal_url'])
        except Exception:
            logger.warning('Invoice PDF for email failed (sending without it)', exc_info=True)

    html = render_to_string('emails/billing/invoice_customer.html', {
        **ctx['template'],
        'headline': copy['headline'],
        'badge': copy['badge'],
        'tone': copy['tone'],
        'intro': copy['intro'],
        'preheader': copy['intro'],
        'amount_label': copy['amount_label'],
        'amount_display': _money(copy['amount']),
        'cta_label': copy['cta'],
        'attached': bool(pdf),
    })
    from_name = ctx['template']['company_name']
    from_addr = getattr(dj, 'DEFAULT_FROM_EMAIL', 'billing@netily.co.ke')
    if '<' not in from_addr and from_name:
        from_addr = f'"{from_name}" <{from_addr}>'
    msg = EmailMultiAlternatives(copy['subject'], strip_tags(html), from_addr, [email])
    msg.attach_alternative(html, 'text/html')
    if pdf:
        msg.attach(f"invoice-{invoice.invoice_number or invoice.pk}.pdf", pdf, 'application/pdf')
    msg.send(fail_silently=False)
    return True, email


def _send_sms(invoice, customer, event, stage, schema, link, force):
    from apps.messaging.services.notification_sender import SMSNotifier
    if event == 'reminder':
        ok = SMSNotifier.pppoe_invoice_reminder(customer, invoice, stage or 'due', schema_name=schema, portal_link=link)
    else:
        ok = SMSNotifier.pppoe_invoice_issued(customer, invoice, schema_name=schema, portal_link=link, force=force)
    return ok, '' if ok else 'Not sent (no valid phone, no SMS gateway/credit, or already sent)'


def notify_invoice(invoice, event='issued', channels=None, *, actor=None, stage=None,
                   force=False, request=None):
    """
    Notify the invoice's customer. Returns {channel: {'ok': bool, 'detail': str}}.
    event: 'issued' | 'reminder' | 'paid'
    channels: subset of CHANNELS; defaults to the tenant's invoice settings.
    """
    from apps.billing.models.billing_models import Invoice, InvoiceSettings
    from apps.core.pdf_reports import (get_company_profile, resolve_tenant_company,
                                       tenant_portal_url)

    schema = connection.schema_name
    settings = InvoiceSettings.get_settings(schema)
    chosen = [c for c in (channels if channels is not None else default_channels(settings, event)) if c in CHANNELS]
    customer = invoice.customer
    results = {}
    if not customer or not chosen:
        return results

    # Company + links, resolved once
    company = getattr(request, 'company', None) if request is not None else None
    if company is None:
        _tenant, company = resolve_tenant_company(schema)
    portal_url = tenant_portal_url(schema, request=request)
    link = f"{portal_url}/customer/invoices?invoice={invoice.pk}" if portal_url else ''
    prof = get_company_profile(request, company=company)
    cur = prof['currency'] or 'KES'
    copy = _copy(invoice, event, stage, cur)

    logo_url = ''
    try:
        if company is not None and company.logo and company.logo.name:
            logo_url = company.logo.url
            if logo_url.startswith('/') and portal_url:
                logo_url = portal_url + logo_url
    except Exception:
        logo_url = ''

    rows = [('Invoice', invoice.invoice_number or str(invoice.pk)),
            ('Issued', _date(invoice.billing_date)),
            ('Due', _date(invoice.due_date))]
    if invoice.plan_id and invoice.plan:
        rows.insert(1, ('Plan', invoice.plan.name))
    if event != 'paid' and (invoice.amount_paid or 0) > 0:
        rows.append(('Already paid', f"{cur} {_money(invoice.amount_paid)}"))

    pay_lines = []
    if event != 'paid':
        try:
            from apps.billing.services.billing_pdfs import _payment_lines
            pay_lines = _payment_lines(invoice)
        except Exception:
            pay_lines = []

    first_name = ''
    try:
        first_name = (customer.user.first_name or '').strip()
    except Exception:
        pass
    ctx = {
        'company': company,
        'portal_url': portal_url,
        'attach_pdf': settings.attach_pdf and event != 'paid',
        'template': {
            'company_name': prof['name'],
            'company_logo': logo_url,
            'company_contact': next((l for l in prof['lines'] if 'Tel:' in l or '@' in l), ''),
            'customer_name': first_name or getattr(customer, 'full_name', '') or 'there',
            'invoice_number': invoice.invoice_number or invoice.pk,
            'currency': cur,
            'rows': rows,
            'pay_lines': pay_lines,
            'cta_url': link,
            'footnote': ('If you have already paid, thank you, you can ignore this message.'
                         if event != 'paid' else 'Thank you for staying connected with us.'),
        },
    }
    priority = 4 if (stage or '').startswith('overdue') else 3 if event != 'paid' else 2

    for channel in chosen:
        try:
            if channel == 'portal':
                ok, detail = _send_portal(invoice, customer, event, copy, link or f"/customer/invoices?invoice={invoice.pk}", priority)
            elif channel == 'email':
                ok, detail = _send_email(invoice, customer, event, copy, ctx)
            else:
                ok, detail = _send_sms(invoice, customer, event, stage, schema, link, force)
        except Exception as exc:
            logger.warning('Invoice %s %s via %s failed', invoice.pk, event, channel, exc_info=True)
            ok, detail = False, str(exc)[:200]
        results[channel] = {'ok': ok, 'detail': detail}
        log_event = 'sent' if event == 'issued' else event
        _log(invoice, log_event, channel, 'success' if ok else 'failed', detail, actor=actor,
             stage=stage, kind=event)

    if any(r['ok'] for r in results.values()):
        now = timezone.now()
        Invoice.objects.filter(pk=invoice.pk).update(last_notified_at=now)
        # Delivered to the customer: ISSUED -> SENT (queryset update keeps signals quiet)
        if event == 'issued':
            Invoice.objects.filter(pk=invoice.pk, status='ISSUED').update(status='SENT')
    return results


def reminder_stage(invoice, settings, today):
    """Which reminder (if any) is due today for this invoice: 'before:N' | 'due' | 'overdue:N' | None."""
    if not invoice.due_date:
        return None
    days_to_due = (invoice.due_date - today).days
    if days_to_due > 0:
        return f"before:{days_to_due}" if days_to_due == settings.reminder_days_before_due else None
    if days_to_due == 0:
        return 'due'
    overdue = -days_to_due
    try:
        steps = {int(d) for d in (settings.overdue_reminder_days or [])}
    except Exception:
        steps = {3, 7}
    return f"overdue:{overdue}" if overdue in steps else None


def enqueue_invoice_notification(invoice_id, event='issued', **kwargs):
    """Queue the Celery task after the current transaction commits (falls back to inline)."""
    from django.db import transaction
    schema = connection.schema_name

    def _go():
        try:
            from apps.billing.tasks import send_invoice_notifications
            send_invoice_notifications.delay(invoice_id, schema, event, **kwargs)
        except Exception:
            logger.warning('Celery unavailable, sending invoice %s notification inline', invoice_id, exc_info=True)
            try:
                from apps.billing.models.billing_models import Invoice
                invoice = Invoice.objects.select_related('customer__user', 'plan').get(pk=invoice_id)
                notify_invoice(invoice, event, **kwargs)
            except Exception:
                logger.exception('Inline invoice notification failed for %s', invoice_id)

    transaction.on_commit(_go)
