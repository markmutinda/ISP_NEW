from contextlib import nullcontext
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase, override_settings

from .card_payments import reconcile_card_payment, start_card_payment
from apps.shop.services.paystack import PaystackError


class SubscriptionCardPaymentTests(SimpleTestCase):
    def setUp(self):
        self.payment = MagicMock(
            id='payment-id', amount=Decimal('1250.50'), currency='KES',
            status='processing', paystack_reference='netily-sub-payment-id',
        )

    @override_settings(FRONTEND_URL='https://example.test')
    def test_starts_hosted_card_checkout(self):
        response = {'reference': 'netily-sub-payment-id', 'authorization_url': 'https://checkout.example.test'}
        with (
            patch('apps.subscriptions.card_payments.paystack._request', return_value=response) as request,
            patch('apps.subscriptions.card_payments.schema_context', return_value=nullcontext()),
        ):
            url = start_card_payment(self.payment, 'tenant@example.test')
        self.assertEqual(url, response['authorization_url'])
        payload = request.call_args.kwargs['payload']
        self.assertEqual(payload['amount'], 125050)
        self.assertEqual(payload['channels'], ['card'])
        self.assertEqual(self.payment.status, 'processing')

    def test_completed_card_payment_uses_subscription_lifecycle(self):
        result = {'status': 'success', 'reference': self.payment.paystack_reference, 'amount': 125050, 'currency': 'KES'}
        with (
            patch('apps.subscriptions.card_payments.paystack.verify', return_value=result),
            patch('apps.subscriptions.card_payments.schema_context', return_value=nullcontext()),
            patch('apps.subscriptions.card_payments.complete_subscription_stk_payment', return_value=(self.payment, None)) as complete,
        ):
            reconcile_card_payment(self.payment)
        complete.assert_called_once_with(self.payment)

    def test_mismatched_payment_does_not_renew(self):
        result = {'status': 'success', 'reference': self.payment.paystack_reference, 'amount': 1, 'currency': 'KES'}
        with (
            patch('apps.subscriptions.card_payments.paystack.verify', return_value=result),
            patch('apps.subscriptions.card_payments.complete_subscription_stk_payment') as complete,
        ):
            with self.assertRaises(PaystackError):
                reconcile_card_payment(self.payment)
        complete.assert_not_called()
