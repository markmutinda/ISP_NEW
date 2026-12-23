"""Dashboard revenue figures: MRR is monthly, SMS top-ups count as Netily revenue."""
from decimal import Decimal
from types import SimpleNamespace

from django.test import SimpleTestCase

from apps.superadmin import views


def sub(period, metered=False):
    return SimpleNamespace(billing_period=period, plan=SimpleNamespace(is_metered=metered))


class MonthlyValueTests(SimpleTestCase):
    def test_yearly_fixed_plan_counts_a_twelfth(self):
        self.assertEqual(views._monthly_value(sub("yearly"), Decimal("12000")), Decimal("1000.00"))

    def test_monthly_and_metered_plans_are_unchanged(self):
        self.assertEqual(views._monthly_value(sub("monthly"), Decimal("1500")), Decimal("1500"))
        self.assertEqual(views._monthly_value(sub("yearly", metered=True), Decimal("900")), Decimal("900"))
        self.assertEqual(views._monthly_value(None, None), Decimal("0.00"))


class SmsRevenueSqlTests(SimpleTestCase):
    def test_sms_queries_read_completed_topups_per_schema(self):
        for sql in (views._SMS_SUMMARY_SQL, views._SMS_MONTHLY_SQL):
            self.assertIn('"{schema}".messaging_smsunittopup', sql)
            self.assertIn("status = 'completed'", sql)
        # Month buckets in local time, like the subscription series.
        self.assertIn("AT TIME ZONE %s", views._SMS_MONTHLY_SQL)
