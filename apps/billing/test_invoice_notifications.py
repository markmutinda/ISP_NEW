"""
DB-free tests for customer invoice notifications, reminders and the invoice PDF.
Run: python manage.py test apps.billing.test_invoice_notifications
"""
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

from django.template.loader import render_to_string
from django.test import SimpleTestCase

from apps.billing.services import invoice_notifications as svc


def _settings(**kw):
    base = dict(notify_sms=True, notify_email=True, notify_portal=True, attach_pdf=True,
                reminders_enabled=True, reminder_sms=False, reminder_days_before_due=2,
                overdue_reminder_days=[3, 7])
    base.update(kw)
    return SimpleNamespace(**base)


class _Items(list):
    def all(self):
        return self


def _invoice(**kw):
    item = SimpleNamespace(description='Home 10 Mbps - Internet Subscription', quantity=Decimal('1'),
                           unit_price=Decimal('2500'), total=Decimal('2500'),
                           service_period_start=date(2026, 12, 1), service_period_end=date(2026, 12, 31))
    base = dict(
        pk=42, id=42, invoice_number='INV-202612-00042', status='ISSUED',
        billing_date=date(2026, 12, 1), due_date=date(2026, 12, 5),
        service_period_start=date(2026, 12, 1), service_period_end=date(2026, 12, 31),
        subtotal=Decimal('2500'), tax_amount=Decimal('0'), discount_amount=Decimal('0'),
        total_amount=Decimal('2500'), amount_paid=Decimal('0'), balance=Decimal('2500'),
        plan_id=1, plan=SimpleNamespace(name='Home 10 Mbps'), notes='',
        items=_Items([item]), service_connection=None,
        customer=SimpleNamespace(id=7, customer_code='CUST-0007', full_name='Wanjiku Kamau',
                                 user=SimpleNamespace(phone_number='0712345678', email='wanjiku@example.com',
                                                      first_name='Wanjiku', get_full_name=lambda: 'Wanjiku Kamau')),
    )
    base.update(kw)
    return SimpleNamespace(**base)


class ReminderScheduleTests(SimpleTestCase):
    def test_stages(self):
        s = _settings()
        inv = _invoice(due_date=date(2026, 12, 10))
        self.assertEqual(svc.reminder_stage(inv, s, date(2026, 12, 8)), 'before:2')
        self.assertIsNone(svc.reminder_stage(inv, s, date(2026, 12, 7)))
        self.assertEqual(svc.reminder_stage(inv, s, date(2026, 12, 10)), 'due')
        self.assertEqual(svc.reminder_stage(inv, s, date(2026, 12, 13)), 'overdue:3')
        self.assertIsNone(svc.reminder_stage(inv, s, date(2026, 12, 14)))
        self.assertEqual(svc.reminder_stage(inv, s, date(2026, 12, 17)), 'overdue:7')

    def test_no_due_date(self):
        self.assertIsNone(svc.reminder_stage(_invoice(due_date=None), _settings(), date(2026, 12, 1)))


class ChannelDefaultTests(SimpleTestCase):
    def test_issued_uses_all_enabled(self):
        self.assertEqual(svc.default_channels(_settings(), 'issued'), ['portal', 'email', 'sms'])

    def test_reminders_skip_sms_unless_enabled(self):
        self.assertEqual(svc.default_channels(_settings(), 'reminder'), ['portal', 'email'])
        self.assertIn('sms', svc.default_channels(_settings(reminder_sms=True), 'reminder'))

    def test_paid_is_portal_only(self):
        self.assertEqual(svc.default_channels(_settings(), 'paid'), ['portal'])
        self.assertEqual(svc.default_channels(_settings(notify_portal=False), 'paid'), [])

    def test_portal_can_be_switched_off(self):
        self.assertEqual(svc.default_channels(_settings(notify_portal=False, notify_email=False), 'issued'), ['sms'])


class CopyTests(SimpleTestCase):
    def test_overdue_copy(self):
        c = svc._copy(_invoice(status='OVERDUE'), 'reminder', 'overdue:3', 'KES')
        self.assertEqual(c['tone'], 'danger')
        self.assertIn('3 days overdue', c['headline'])
        self.assertIn('2,500.00', c['subject'])

    def test_issued_copy(self):
        c = svc._copy(_invoice(), 'issued', None, 'KES')
        self.assertEqual(c['headline'], 'You have a new invoice')
        self.assertIn('05 Dec 2026', c['intro'])


class SmsLengthTests(SimpleTestCase):
    """Default texts must fit one 160-character SMS (with a typical portal link)."""

    def _render(self, fn, *args):
        sent = {}

        def fake_send_once(key, phone, msg, **kw):
            sent['msg'] = msg
            return True

        from apps.messaging.services import notification_sender as ns
        with mock.patch.object(ns, '_send_once', side_effect=fake_send_once), \
             mock.patch.object(ns, '_get_rendered_message', side_effect=lambda ev, default, **c: default), \
             mock.patch.object(ns, '_get_customer_context', return_value={'name': 'Wanjiku Kamau', 'first_name': 'Wanjiku'}):
            fn(*args)
        return sent['msg']

    def test_issued_fits(self):
        from apps.messaging.services.notification_sender import SMSNotifier
        inv = _invoice()
        msg = self._render(lambda: SMSNotifier.pppoe_invoice_issued(
            inv.customer, inv, portal_link='https://pink4.netily.co.ke/customer/invoices?invoice=42'))
        self.assertLessEqual(len(msg), 160, msg)
        self.assertIn('INV-202612-00042', msg)

    def test_overdue_reminder_fits(self):
        from apps.messaging.services.notification_sender import SMSNotifier
        inv = _invoice(status='OVERDUE')
        msg = self._render(lambda: SMSNotifier.pppoe_invoice_reminder(
            inv.customer, inv, 'overdue:7', portal_link='https://pink4.netily.co.ke/customer/invoices?invoice=42'))
        self.assertLessEqual(len(msg), 160, msg)
        self.assertIn('7 days overdue', msg)


class EmailTemplateTests(SimpleTestCase):
    def test_renders_with_branding(self):
        html = render_to_string('emails/billing/invoice_customer.html', {
            'company_name': 'Pink4 Networks', 'company_logo': '', 'company_contact': 'Tel: 0700 000 000',
            'customer_name': 'Wanjiku', 'invoice_number': 'INV-1', 'currency': 'KES',
            'rows': [('Invoice', 'INV-1'), ('Due', '05 Dec 2026')], 'pay_lines': [('M-Pesa Paybill', '123456')],
            'cta_url': 'https://pink4.netily.co.ke/customer/invoices?invoice=1', 'footnote': 'Thanks',
            'headline': 'You have a new invoice', 'badge': 'New invoice', 'tone': 'info', 'intro': 'Hi',
            'preheader': 'Hi', 'amount_label': 'Amount due', 'amount_display': '2,500.00', 'cta_label': 'View & pay',
            'attached': True,
        })
        self.assertIn('Powered by', html)
        self.assertIn('internetily-lockup.png', html)
        self.assertIn('View &amp; pay', html)
        self.assertIn('The invoice PDF is attached', html)


class InvoicePdfTests(SimpleTestCase):
    def test_pdf_builds_with_netily_footer(self):
        from apps.billing.services.billing_pdfs import build_invoice_pdf
        company = SimpleNamespace(name='Pink4 Networks', address='Moi Avenue', city='Nairobi',
                                  phone_number='0700000000', email='billing@pink4.co.ke', website='',
                                  tax_pin='', base_currency='KES', logo=None, pk=1)
        with mock.patch('apps.billing.services.billing_pdfs._payment_lines',
                        return_value=[('M-Pesa Paybill', '123456'), ('Account number', 'CUST-0007')]):
            pdf = build_invoice_pdf(_invoice(), company=company, portal_url='https://pink4.netily.co.ke')
        self.assertTrue(pdf.startswith(b'%PDF'))
        self.assertGreater(len(pdf), 3000)
        from apps.core.pdf_reports import _netily_lockup
        self.assertIsNotNone(_netily_lockup(), 'Netily lockup asset should load')
