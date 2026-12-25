"""Hosted Paystack checkout for platform subscription invoices."""
from django.conf import settings
from django.utils import timezone
from django_tenants.utils import get_public_schema_name, schema_context

from apps.shop.services import paystack
from .billing_lifecycle import complete_subscription_stk_payment


def start_card_payment(payment, email):
    reference = f"netily-sub-{payment.id}"
    data = paystack._request('POST', '/transaction/initialize', payload={
        'email': email,
        'amount': paystack.minor_units(payment.amount),
        'currency': payment.currency,
        'reference': reference,
        'channels': ['card'],
        'callback_url': f"{settings.FRONTEND_URL.rstrip('/')}/subscription-payment-complete",
        'metadata': {'subscription_payment_id': str(payment.id)},
    })
    if not data.get('authorization_url') or data.get('reference') != reference:
        raise paystack.PaystackError('Card checkout could not be opened. Please try again.')
    with schema_context(get_public_schema_name()):
        payment.paystack_reference = reference
        payment.status = 'processing'
        payment.save(update_fields=['paystack_reference', 'status'])
    return data['authorization_url']


def reconcile_card_payment(payment):
    if payment.status not in ('pending', 'processing') or not payment.paystack_reference:
        return payment
    data = paystack.verify(payment.paystack_reference)
    if data.get('status') == 'success':
        if (data.get('reference') != payment.paystack_reference
                or data.get('amount') != paystack.minor_units(payment.amount)
                or data.get('currency') != payment.currency):
            raise paystack.PaystackError('Card payment details do not match the invoice.')
        with schema_context(get_public_schema_name()):
            payment, _invoice = complete_subscription_stk_payment(payment)
            payment.refresh_from_db()
    elif data.get('status') in ('failed', 'abandoned', 'reversed'):
        with schema_context(get_public_schema_name()):
            payment.status = 'failed'
            payment.failure_reason = 'Card payment was not completed.'
            payment.save(update_fields=['status', 'failure_reason'])
    return payment
