"""
Unified SMS Notification Sender

Reads SMSNotificationSettings for every toggle, then dispatches
via GatewayDispatcher (inbuilt Bytewave or custom provider).

FIX: All PPPoE notification methods now fetch the saved tenant template
     and pass a comprehensive set of variable aliases so any variable
     a tenant puts in their template will be substituted correctly.
"""

import logging
from decimal import Decimal
from django.core.cache import cache as _cache

logger = logging.getLogger(__name__)


# ── HELPERS ──────────────────────────────────────────────────────────────────

def _get_notif_settings():
    """Fetch SMSNotificationSettings, return None on failure."""
    try:
        from apps.messaging.models import SMSNotificationSettings
        return SMSNotificationSettings.get_settings()
    except Exception:
        return None


def _log_sms(phone: str, message: str, status: str = 'sent',
             msg_type: str = 'automated', recipient_name: str = '',
             customer_id=None, provider_id: str = '', error: str = ''):
    """Persist every outbound SMS (with failure reason) so History shows why it failed."""
    try:
        from apps.messaging.models import SMSMessage
        from django.utils import timezone as tz
        from django.db import transaction

        with transaction.atomic():
            SMSMessage.objects.create(
                recipient=str(phone or '')[:20],
                recipient_name=str(recipient_name or '')[:120],
                message=message,
                status=str(status or 'sent')[:20],
                type=str(msg_type or 'automated')[:20],
                provider='system',
                provider_message_id=str(provider_id or '')[:100],
                error_message=(str(error)[:500] if error else None),
                sent_at=tz.now() if status == 'sent' else None,
                customer_id=customer_id or None,
            )
    except Exception as exc:
        logger.warning("[SMS Log] could not persist message: %s", exc)


def _render(template: str, **ctx) -> str:
    """Substitute {key} placeholders. Unknown keys are left as-is."""
    for key, value in ctx.items():
        template = template.replace('{' + key + '}', str(value or ''))
    return template


def _get_rendered_message(event_type: str, default_msg: str, **context) -> str:
    """
    Fetch the active custom template for event_type from the DB.
    Prefers tenant-customised rows (is_system=False) over system defaults.
    Substitutes all {variable} placeholders with context values.
    Falls back to default_msg if no template found or template is blank.

    FIX: Deterministic ordering — if duplicate active templates exist for the
    same event_type, pick the one most recently updated, then highest id.
    Prevents non-deterministic template selection when duplicates exist.
    """
    from apps.messaging.models import SMSTemplate

    # Prefer tenant-customised template, fall back to system default.
    # Deterministic tie-break: newest updated_at, then highest id.
    template = (
        SMSTemplate.objects
        .filter(event_type=event_type, is_active=True)
        .order_by('is_system', '-updated_at', '-id')
        .first()
    )

    if not template or not template.content.strip():
        rendered = default_msg
    else:
        rendered = template.content

    # Substitute all {key} placeholders
    for key, value in context.items():
        rendered = rendered.replace('{' + key + '}', str(value) if value is not None else '')

    return rendered


def _get_settings():
    from apps.messaging.models import SMSNotificationSettings
    return SMSNotificationSettings.get_settings()


def _dispatch_result(phone: str, message: str, schema_name: str = None) -> dict:
    """Send via active gateway; always returns a result dict (never raises)."""
    if not phone:
        return {'success': False, 'error': 'No phone number'}
    try:
        from apps.messaging.services.gateway_dispatcher import GatewayDispatcher
        from django.db import connection

        _schema = schema_name or getattr(connection, 'schema_name', None)
        result = GatewayDispatcher(schema_name=_schema).send_sms(to=phone, message=message)
        if result.get('success'):
            logger.info("SMS sent to %s***", phone[:6])
        else:
            logger.warning("SMS failed to %s***: %s", phone[:6], result.get('error'))
        return result
    except ValueError as e:
        logger.warning("SMS not sent (no gateway): %s", e)
        return {'success': False, 'error': str(e)}
    except Exception as e:
        logger.error("SMS dispatch error: %s", e, exc_info=True)
        return {'success': False, 'error': str(e)}


def _dispatch(phone: str, message: str, schema_name: str = None) -> bool:
    return bool(_dispatch_result(phone, message, schema_name).get('success'))


def _send_once(dedup_key: str, phone: str, message: str, ttl: int = 600,
               schema_name: str = None, customer_id=None, recipient_name: str = '') -> bool:
    """
    Send exactly once per dedup_key. If the send FAILS, the dedup marker is
    released so a later run can retry (previously a failed send blocked retries
    until the dedup row was purged).
    """
    from django.db import IntegrityError, transaction as _tx
    from apps.messaging.models import SMSDeduplicationLog

    full_key = f"sms_once:{dedup_key}"

    if _cache.get(full_key):
        return False

    try:
        with _tx.atomic():
            SMSDeduplicationLog.objects.create(dedup_key=full_key)
    except IntegrityError:
        return False
    except Exception as e:
        logger.warning("SMS dedup DB check failed (non-fatal): %s", e)

    _cache.set(full_key, 1, ttl)

    result = _dispatch_result(phone, message, schema_name=schema_name)
    ok = bool(result.get('success'))

    _log_sms(phone, message,
             status='sent' if ok else 'failed',
             msg_type='automated',
             customer_id=customer_id, recipient_name=recipient_name,
             provider_id=str(result.get('provider_id') or ''),
             error='' if ok else str(result.get('error') or 'Unknown error'))

    if not ok:
        try:
            SMSDeduplicationLog.objects.filter(dedup_key=full_key).delete()
        except Exception:
            pass
        _cache.delete(full_key)

    return ok


def _fmt_phone(phone: str) -> str:
    """Normalize to standard 254XXXXXXXXX format."""
    if not phone:
        return ""

    raw = str(phone).strip()
    if raw.startswith('+'):
        raw = raw[1:]

    digits = "".join(c for c in raw if c.isdigit())

    if len(digits) < 9 or len(digits) > 12:
        return ""

    if digits.startswith("00"):
        digits = digits[2:]

    if digits.startswith("0") and len(digits) == 10:
        digits = "254" + digits[1:]
    elif (digits.startswith("7") or digits.startswith("1")) and len(digits) == 9:
        digits = "254" + digits
    elif digits.startswith("254") and len(digits) == 12:
        pass
    else:
        return ""

    if len(digits) != 12 or not digits.startswith("254"):
        return ""

    return digits


def _customer_phone(customer, service=None) -> str:
    """Extract best available phone from a Customer instance."""
    try:
        if customer.user and getattr(customer.user, 'phone_number', None):
            val = str(customer.user.phone_number).strip()
            if len(val) <= 15:
                return val
    except Exception:
        pass

    try:
        alt = customer.alternative_phone or ""
        if len(alt) <= 15:
            return alt
    except Exception:
        pass

    try:
        if service and hasattr(service, 'phone_number') and service.phone_number:
            val = str(service.phone_number).strip()
            if len(val) <= 15:
                return val
    except Exception:
        pass

    return ""


def _get_customer_context(customer) -> dict:
    """
    Build a comprehensive context dict for a customer so ALL reasonable
    variable names a tenant might use in their template are populated.
    """
    name = ""
    first_name = ""
    last_name = ""
    full_name = ""
    phone = ""

    try:
        first_name = customer.user.first_name or ""
        last_name = customer.user.last_name or ""
        full_name = customer.user.get_full_name() or ""
        name = first_name or full_name or "Customer"
        phone = getattr(customer.user, 'phone_number', '') or ""
    except Exception:
        name = "Customer"

    # Billing account number
    customer_account = ""
    try:
        service = customer.services.filter(status='ACTIVE').first()
        if service and service.billing_account_number:
            customer_account = service.billing_account_number
        elif hasattr(customer, 'billing_account_number') and customer.billing_account_number:
            customer_account = customer.billing_account_number
    except Exception:
        pass

    return {
        # Name aliases
        'name': name,
        'customer_name': name,
        'first_name': first_name,
        'last_name': last_name,
        'full_name': full_name,
        # Account aliases
        'customer_account': customer_account,
        'account': customer_account,
        'account_number': customer_account,
        'billing_account': customer_account,
        'paybill_account': customer_account,
        # Phone
        'phone': phone,
        'phone_number': phone,
    }


def _get_plan_context(service=None, customer=None) -> dict:
    """Build plan-related context variables."""
    plan_name = ""
    amount = ""
    amount_due = ""

    try:
        if service and service.plan:
            plan_name = service.plan.name or ""
            price = float(service.plan.base_price or 0)
            amount = f"{price:,.0f}"
            amount_due = f"KES {price:,.0f}"
        elif customer:
            svc = customer.services.filter(status='ACTIVE', plan__isnull=False).first()
            if svc and svc.plan:
                plan_name = svc.plan.name or ""
                price = float(svc.plan.base_price or 0)
                amount = f"{price:,.0f}"
                amount_due = f"KES {price:,.0f}"
    except Exception:
        pass

    return {
        'plan_name': plan_name,
        'plan': plan_name,
        'amount': amount,
        'amount_due': amount_due,
        'renewal_amount': amount,
        'subscription_amount': amount,
    }


def _get_expiry_context(expiration_date=None) -> dict:
    """
    Build all expiry-related context variables from a datetime.
    
    FIX: Uses calendar date comparison (local timezone) instead of hour delta
    to decide "today" vs "tomorrow" vs a full date. This prevents incorrect
    "today at 09:59" messages when expiry is actually tomorrow.
    """
    if not expiration_date:
        return {
            'expiry_date': 'N/A',
            'expiry_time': 'N/A',
            'expiry_full': 'N/A',
            'expiry_display': 'soon',
            'new_expiry': 'N/A',
            'expires_at': 'N/A',
            'expiration': 'N/A',
            'expiry': 'N/A',
            'valid_until': 'N/A',
        }

    from django.utils import timezone as _tz
    local_tz = _tz.get_current_timezone()
    local_expiry = expiration_date.astimezone(local_tz)

    expiry_date_str = local_expiry.strftime('%d %b %Y')
    expiry_time_str = local_expiry.strftime('%H:%M')
    expiry_full_str = local_expiry.strftime('%d %b %Y at %H:%M')

    now = _tz.now()
    now_local = now.astimezone(local_tz)
    hours_left = (expiration_date - now).total_seconds() / 3600
    
    expiry_day = local_expiry.date()
    today = now_local.date()
    days_diff = (expiry_day - today).days

    # ============================================================
    # FIX: Use calendar date comparison for "today" vs "tomorrow"
    # This prevents "today at 09:59" when expiry is actually tomorrow
    # ============================================================
    if hours_left <= 1:
        expiry_display = f"in less than 1 hour (at {expiry_time_str})"
    elif days_diff <= 0:
        expiry_display = f"today at {expiry_time_str}"
    elif days_diff == 1:
        expiry_display = f"tomorrow at {expiry_time_str}"
    else:
        expiry_display = f"on {expiry_date_str} at {expiry_time_str}"

    return {
        'expiry_date': expiry_date_str,
        'expiry_time': expiry_time_str,
        'expiry_full': expiry_full_str,
        'expiry_display': expiry_display,
        # Common aliases tenants might use
        'new_expiry': expiry_display,          # "today at 20:59" or "on 15 Jan 2026 at 20:59"
        'expires_at': expiry_display,
        'expiration': expiry_full_str,
        'expiry': expiry_full_str,
        'valid_until': expiry_full_str,
        'expiry_date_only': expiry_date_str,
        'expiry_time_only': expiry_time_str,
    }


# ─────────────────────────────────────────────────────────────────────────────
# MAIN NOTIFIER CLASS
# ─────────────────────────────────────────────────────────────────────────────

class SMSNotifier:
    """
    All automated SMS go through this class.
    Each method:
      1. Checks its toggle
      2. Fetches the saved template for that event type
      3. Builds a comprehensive context with ALL variable aliases
      4. Renders and sends
    """

    # ─────────────────────────────────────────────────────────────────
    # PPPOE / STATIC
    # ─────────────────────────────────────────────────────────────────

    @staticmethod
    def pppoe_welcome(customer, username: str = "", password: str = "",
                      schema_name: str = None) -> bool:
        """Called when a new PPPoE/Static service is activated."""
        s = _get_notif_settings()
        if s and not s.pppoe_welcome:
            return False
        phone = _fmt_phone(_customer_phone(customer))
        if not phone:
            return False

        ctx = _get_customer_context(customer)

        default_msg = (
            f"Hi {ctx['name']}, welcome aboard! Your account number is {ctx['customer_account']}."
        )
        msg = _get_rendered_message('pppoe_welcome', default_msg, **ctx)
        return _send_once(f"pppoe_welcome:{customer.id}", phone, msg, ttl=3600,
                          schema_name=schema_name, customer_id=customer.id, 
                          recipient_name=ctx['name'])

    # REMOVED: pppoe_new_subscription (no longer used)

    @staticmethod
    def pppoe_payment(customer, amount: float, reference: str = "",
                      service=None, schema_name: str = None) -> bool:
        """Called after a PPPoE payment is completed."""
        s = _get_notif_settings()
        if s and not s.pppoe_payment_confirmation:
            return False
        phone = _fmt_phone(_customer_phone(customer, service=service))
        if not phone:
            return False

        ctx = _get_customer_context(customer)
        ctx.update(_get_plan_context(service=service, customer=customer))

        # Expiry from credentials
        try:
            creds = customer.radius_credentials
            ctx.update(_get_expiry_context(creds.expiration_date))
        except Exception:
            ctx.update(_get_expiry_context(None))

        amount_fmt = f"{float(amount):,.0f}"
        ctx['amount'] = amount_fmt
        ctx['amount_paid'] = amount_fmt
        ctx['reference'] = reference or ''
        ctx['payment_ref'] = reference or ''
        ctx['receipt'] = reference or ''

        default_msg = (
            f"Hi {ctx['name']}, payment of KES {amount_fmt} received. "
            f"Reference: {reference}. Thank you!"
        )
        msg = _get_rendered_message('pppoe_payment', default_msg, **ctx)
        return _send_once(f"pppoe_pay:{customer.id}:{reference}", phone, msg, ttl=3600,
                          schema_name=schema_name, customer_id=customer.id, 
                          recipient_name=ctx['name'])

    @staticmethod
    def pppoe_renewal(customer, plan_name: str, expires_at=None, reference: str = "",
                      schema_name: str = None) -> bool:
        """
        Called after successful renewal - uses the merged payment/renewal toggle.
        (FIXED: now checks pppoe_payment_confirmation instead of removed pppoe_renewal_confirmation)
        """
        s = _get_notif_settings()
        # FIX: Use merged payment_confirmation toggle
        if s and not s.pppoe_payment_confirmation:
            return False
        phone = _fmt_phone(_customer_phone(customer))
        if not phone:
            return False

        ctx = _get_customer_context(customer)
        ctx.update(_get_expiry_context(expires_at))
        ctx['plan_name'] = plan_name
        ctx['plan'] = plan_name
        ctx['reference'] = reference or ''
        ctx['receipt'] = reference or ''
        ctx['mpesa_receipt'] = reference or ''

        # Amount from plan
        try:
            svc = customer.services.filter(status='ACTIVE', plan__isnull=False).first()
            if svc and svc.plan:
                price = float(svc.plan.base_price or 0)
                ctx['amount'] = f"{price:,.0f}"
                ctx['amount_due'] = f"KES {price:,.0f}"
        except Exception:
            pass

        default_msg = (
            f"Hi {ctx['name']}, payment of KES {ctx.get('amount','')} received for {plan_name}. "
            f"Your subscription is now valid until {ctx['expiry_full']}. Thank you!"
        )
        msg = _get_rendered_message('pppoe_payment', default_msg, **ctx)
        from django.utils import timezone as _tz
        ts = int(_tz.now().timestamp() // 3600)
        return _send_once(f"pppoe_renew:{customer.id}:{ts}", phone, msg, ttl=3600,
                          schema_name=schema_name, customer_id=customer.id, 
                          recipient_name=ctx['name'])

    @staticmethod
    def pppoe_expiry_reminder(customer, days_left: int, plan_name: str = "",
                               schema_name: str = None) -> bool:
        """
        Called X days/hours before PPPoE expiry.
        Uses the saved 'pppoe_expiry_reminder' template with ALL variable aliases.
        """
        s = _get_notif_settings()
        if s and not s.pppoe_expiry_reminder:
            return False
        phone = _fmt_phone(_customer_phone(customer))
        if not phone:
            return False

        ctx = _get_customer_context(customer)

        # Fetch expiry date from RADIUS credentials
        expiration_date = None
        try:
            creds = customer.radius_credentials
            expiration_date = creds.expiration_date
        except Exception:
            pass

        ctx.update(_get_expiry_context(expiration_date))

        # Plan context
        amount_due_str = ""
        try:
            svc = customer.services.filter(status='ACTIVE', plan__isnull=False).first()
            if svc and svc.plan:
                if not plan_name:
                    plan_name = svc.plan.name or ""
                price = float(svc.plan.base_price or 0)
                amount_due_str = f"KES {price:,.0f}"
                ctx['amount'] = f"{price:,.0f}"
                ctx['amount_due'] = amount_due_str
                ctx['renewal_amount'] = f"{price:,.0f}"
                ctx['price'] = f"{price:,.0f}"
        except Exception:
            pass

        ctx['plan_name'] = plan_name
        ctx['plan'] = plan_name
        ctx['days_left'] = days_left
        ctx['days'] = days_left

        default_msg = (
            f"Hi {ctx['name']}, your {plan_name} plan expires {ctx['expiry_display']}. "
            f"Renew now{' - ' + amount_due_str if amount_due_str else ''} to avoid disconnection."
        )
        msg = _get_rendered_message('pppoe_expiry_reminder', default_msg, **ctx)

        # ── FIXED: use _dispatch_result so we can persist the failure reason ──
        result = _dispatch_result(phone, msg, schema_name=schema_name)
        ok = bool(result.get('success'))
        _log_sms(phone, msg, status='sent' if ok else 'failed', msg_type='automated',
                 recipient_name=ctx['name'], customer_id=customer.id,
                 provider_id=str(result.get('provider_id') or ''),
                 error='' if ok else str(result.get('error') or 'Unknown error'))
        return ok

    @staticmethod
    def pppoe_expired_notice(customer, plan_name: str = "", schema_name: str = None) -> bool:
        """
        Called once when a customer's subscription has actually expired
        (not a reminder — the period is over).
        """
        s = _get_notif_settings()
        if s and not s.pppoe_expiry_notification:
            return False
        phone = _fmt_phone(_customer_phone(customer))
        if not phone:
            return False

        ctx = _get_customer_context(customer)

        if not plan_name:
            try:
                svc = customer.services.filter(plan__isnull=False).order_by('-updated_at').first()
                if svc and svc.plan:
                    plan_name = svc.plan.name or ""
            except Exception:
                pass

        try:
            svc = customer.services.filter(plan__isnull=False).order_by('-updated_at').first()
            if svc and svc.plan:
                price = float(svc.plan.base_price or 0)
                ctx['amount'] = f"{price:,.0f}"
                ctx['amount_due'] = f"KES {price:,.0f}"
        except Exception:
            pass

        ctx['plan_name'] = plan_name
        ctx['plan'] = plan_name

        default_msg = (
            f"Hi {ctx['name']}, your internet subscription ({plan_name}) has expired. "
            f"Please renew to restore your connection."
        )
        msg = _get_rendered_message('pppoe_expiry_notification', default_msg, **ctx)

        # Build a dedup key that includes the expiry date to allow a new notice after renewal
        expiry_timestamp = None
        try:
            creds = customer.radius_credentials
            if creds and creds.expiration_date:
                expiry_timestamp = int(creds.expiration_date.timestamp())
        except Exception:
            pass

        if expiry_timestamp:
            dedup_key = f"pppoe_expired:{customer.id}:{expiry_timestamp}"
        else:
            dedup_key = f"pppoe_expired:{customer.id}"

        return _send_once(dedup_key, phone, msg, ttl=3600, schema_name=schema_name,
                          customer_id=customer.id, recipient_name=ctx['name'])

    # REMOVED: pppoe_suspended, pppoe_resumed, pppoe_plan_changed (no longer used)

    @staticmethod
    def _invoice_context(customer, invoice, portal_link: str = "") -> dict:
        ctx = _get_customer_context(customer)
        balance = invoice.balance if invoice.balance is not None else invoice.total_amount
        amount_fmt = f"{float(invoice.total_amount or 0):,.0f}"
        balance_fmt = f"{float(balance or 0):,.0f}"
        invoice_no = invoice.invoice_number or str(invoice.id)
        ctx.update({
            'amount': amount_fmt,
            'amount_due': f"KES {balance_fmt}",
            'balance': balance_fmt,
            'invoice_number': invoice_no,
            'invoice_no': invoice_no,
            'due_date': invoice.due_date.strftime('%d %b %Y') if invoice.due_date else 'N/A',
            'portal_link': portal_link or '',
        })
        return ctx

    @staticmethod
    def pppoe_invoice_issued(customer, invoice, schema_name: str = None,
                             portal_link: str = "", force: bool = False) -> bool:
        """
        New invoice SMS. Whether it is sent at all is decided by the tenant's
        invoice settings (see billing.services.invoice_notifications).
        `force` bypasses the once-per-invoice guard for a deliberate admin resend.
        """
        phone = _fmt_phone(_customer_phone(customer))
        if not phone:
            return False

        ctx = SMSNotifier._invoice_context(customer, invoice, portal_link)
        first = ctx.get('first_name') or ctx['name']
        link = f" View & pay: {portal_link}" if portal_link else " Pay to stay connected."
        default_msg = (
            f"Hi {first}, invoice {ctx['invoice_no']} for KES {ctx['amount']} "
            f"is due {ctx['due_date']}.{link}"
        )
        msg = _get_rendered_message('pppoe_invoice_issued', default_msg, **ctx)
        from django.utils import timezone as _tz
        key = f"invoice:{invoice.id}" + (f":resend:{_tz.now():%Y%m%d%H%M%S}" if force else "")
        return _send_once(key, phone, msg, ttl=3600,
                          schema_name=schema_name, customer_id=customer.id,
                          recipient_name=ctx['name'])

    @staticmethod
    def pppoe_invoice_reminder(customer, invoice, stage: str, schema_name: str = None,
                               portal_link: str = "") -> bool:
        """Reminder for an unpaid invoice. `stage` is e.g. 'before:2', 'due', 'overdue:3'."""
        phone = _fmt_phone(_customer_phone(customer))
        if not phone:
            return False

        ctx = SMSNotifier._invoice_context(customer, invoice, portal_link)
        first = ctx.get('first_name') or ctx['name']
        if stage.startswith('overdue'):
            days = stage.split(':', 1)[-1]
            when = f"is {days} days overdue"
        elif stage == 'due':
            when = "is due today"
        else:
            when = f"is due {ctx['due_date']}"
        ctx['when'] = when
        link = f" Pay: {portal_link}" if portal_link else ""
        default_msg = f"Hi {first}, invoice {ctx['invoice_no']} (KES {ctx['balance']}) {when}.{link}"
        msg = _get_rendered_message('pppoe_invoice_reminder', default_msg, **ctx)
        return _send_once(f"invoice:{invoice.id}:reminder:{stage}", phone, msg, ttl=86400,
                          schema_name=schema_name, customer_id=customer.id,
                          recipient_name=ctx['name'])

    # ─────────────────────────────────────────────────────────────────
    # HOTSPOT
    # ─────────────────────────────────────────────────────────────────

    @staticmethod
    def hotspot_welcome(session, schema_name: str = None) -> bool:
        """Welcome SMS when a hotspot session activates (includes device logins)."""
        s = _get_notif_settings()
        if s and not s.hotspot_welcome:
            return False
        phone = _fmt_phone(session.phone_number)
        if not phone:
            return False

        from apps.billing.services.hotspot_credentials import build_device_credentials

        plan = session.plan

        expiry_time = 'N/A'
        if session.expires_at:
            from django.utils import timezone as _tz
            local_tz = _tz.get_current_timezone()
            expiry_time = session.expires_at.astimezone(local_tz).strftime('%d %b %Y %H:%M')

        duration = plan.duration_display if plan and hasattr(plan, 'duration_display') else ''
        speed = plan.speed_display if plan and hasattr(plan, 'speed_display') else (
            f"{plan.speed_limit_mbps} Mbps" if plan else ''
        )
        plan_name = plan.name if plan else ''
        access_code = session.access_code or ''

        amount_val = float(session.amount or 0)
        amount_fmt = f"{amount_val:,.0f}"

        # ── Device credentials (1 login per allowed device) ──
        creds = build_device_credentials(session)
        if len(creds) == 1:
            credentials_text = f"User: {creds[0]['username']} Pass: {creds[0]['password']}"
        else:
            credentials_text = "\n".join(
                f"Device {c['slot']}: User {c['username']} Pass {c['password']}" for c in creds
            )

        default_msg = (
            f"WiFi Active!\n{credentials_text}\n"
            f"Plan: {plan_name} ({duration}). Expires: {expiry_time}. Speed: {speed}. Enjoy!"
        )
        msg = _get_rendered_message(
            'hotspot_welcome',
            default_msg,
            access_code=access_code,
            username=creds[0]['username'],
            password=creds[0]['password'],
            credentials=credentials_text,
            device_count=len(creds),
            plan_name=plan_name,
            duration=duration,
            expiry_time=expiry_time,
            speed=speed,
            amount=amount_fmt,
            amount_due=f"KES {amount_fmt}",
            amount_paid=amount_fmt,
        )
        return _send_once(
            f"hs_welcome:{session.session_id}",
            phone, msg, ttl=3600,
            schema_name=schema_name,
        )

    # REMOVED METHODS:
    # - hotspot_session_expired
    # - hotspot_new_subscription
    # - hotspot_expiry_warning
    # - hotspot_payment_failed

    # ─────────────────────────────────────────────────────────────────
    # VOUCHERS
    # ─────────────────────────────────────────────────────────────────

    @staticmethod
    def hotspot_voucher_sold(voucher, schema_name: str = None) -> bool:
        try:
            customer = voucher.sold_to
            if not customer:
                return False
            phone = _fmt_phone(_customer_phone(customer))
            if not phone:
                return False
            plan = voucher.batch.hotspot_plan if (
                voucher.batch and hasattr(voucher.batch, 'hotspot_plan')
            ) else None
            default_msg = (
                f"Voucher: {voucher.code} | PIN: {voucher.pin or ''} | "
                f"Plan: {plan.name if plan else 'Hotspot'} | "
                f"Value: KES {float(voucher.face_value):,.0f}. Enjoy!"
            )
            msg = _get_rendered_message(
                'hotspot_voucher_sold', default_msg,
                code=voucher.code,
                pin=voucher.pin or '',
                plan_name=plan.name if plan else 'Hotspot',
                face_value=f"{float(voucher.face_value):,.0f}",
            )
            return _send_once(f"voucher_sold:{voucher.id}", phone, msg, ttl=3600,
                              schema_name=schema_name)
        except Exception as exc:
            logger.warning("hotspot_voucher_sold SMS failed: %s", exc)
            return False

    @staticmethod
    def voucher_sold(voucher, schema_name: str = None) -> bool:
        try:
            customer = voucher.sold_to
            if not customer:
                return False
            phone = _fmt_phone(_customer_phone(customer))
            if not phone:
                return False
            default_msg = (
                f"Your voucher is ready! Code: {voucher.code} | PIN: {voucher.pin or ''} | "
                f"Value: KES {float(voucher.face_value):,.0f}."
            )
            msg = _get_rendered_message(
                'voucher_sold', default_msg,
                code=voucher.code,
                pin=voucher.pin or '',
                face_value=f"{float(voucher.face_value):,.0f}",
            )
            return _send_once(f"voucher:{voucher.id}", phone, msg, ttl=3600,
                              schema_name=schema_name)
        except Exception as exc:
            logger.warning("voucher_sold SMS failed: %s", exc)
            return False