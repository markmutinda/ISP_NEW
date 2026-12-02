"""
Regression tests: a tenant subscription payment must never buy more than one
period. Lapsed renewals used to keep the old billing day, so a tenant with a
28th anchor paying on the 2nd was given until the 28th of the *next* month.
"""
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone as dt_timezone
from unittest.mock import patch

from django.test import SimpleTestCase

from .models import CompanySubscription


def _dt(y, m, d, h=10):
    return datetime(y, m, d, h, 0, tzinfo=dt_timezone.utc)


def _sub(**kwargs):
    defaults = dict(billing_period="monthly", status="active", is_trial=False)
    defaults.update(kwargs)
    return CompanySubscription(**defaults)


class NextPeriodEndCapTests(SimpleTestCase):
    def test_off_anchor_start_never_exceeds_31_days(self):
        # Every start day x every anchor day across a leap and non-leap year.
        for year in (2026, 2028):
            for month in range(1, 13):
                for day in (1, 2, 15, 27, 28):
                    start = _dt(year, month, day)
                    for anchor in range(1, 32):
                        end = _sub(billing_anchor_day=anchor).next_period_end(start)
                        days = (end - start).days
                        self.assertGreater(end, start)
                        self.assertLessEqual(days, 31, f"start={start.date()} anchor={anchor} end={end.date()}")

    def test_reported_case_is_capped(self):
        start = _dt(2026, 12, 2)
        end = _sub(billing_anchor_day=28).next_period_end(start)
        self.assertEqual(end.date().isoformat(), "2026-12-28")

    def test_yearly_never_exceeds_366_days(self):
        start = _dt(2026, 12, 2)
        end = _sub(billing_period="yearly", billing_anchor_day=28).next_period_end(start)
        self.assertLessEqual((end - start).days, 366)

    def test_on_anchor_periods_unchanged(self):
        sub = _sub(billing_anchor_day=31)
        feb = sub.next_period_end(_dt(2026, 1, 31))
        mar = sub.next_period_end(feb)
        self.assertEqual((feb.date().isoformat(), mar.date().isoformat()), ("2026-02-28", "2026-03-31"))

    def test_multiple_periods_stay_on_anchor(self):
        end = _sub(billing_anchor_day=12).next_period_end(_dt(2026, 9, 12), periods=3)
        self.assertEqual(end.date().isoformat(), "2026-12-12")


class BeginNewPeriodTests(SimpleTestCase):
    def test_resets_billing_day_and_gives_one_full_month(self):
        sub = _sub(billing_anchor_day=28)
        end = sub.begin_new_period(_dt(2026, 12, 2))
        self.assertEqual(sub.billing_anchor_day, 2)
        self.assertEqual(sub.current_period_start, _dt(2026, 12, 2))
        self.assertEqual(end.date().isoformat(), "2027-01-02")

    def test_late_payer_with_early_anchor_is_not_shortchanged(self):
        sub = _sub(billing_anchor_day=12)
        end = sub.begin_new_period(_dt(2026, 11, 20))
        self.assertEqual(end.date().isoformat(), "2026-12-20")


class ExtendSubscriptionTests(SimpleTestCase):
    def _extend(self, sub, now):
        sub.save = lambda *a, **k: None
        with (
            patch("django.db.transaction.atomic", return_value=nullcontext()),
            patch("apps.subscriptions.models.timezone.now", return_value=now),
            patch.object(CompanySubscription, "company", None, create=True),
        ):
            CompanySubscription.extend_subscription(sub)

    def test_lapsed_renewal_gets_one_month_from_payment(self):
        now = _dt(2026, 12, 2)
        sub = _sub(
            billing_anchor_day=28,
            status="past_due",
            current_period_start=_dt(2026, 10, 28),
            current_period_end=_dt(2026, 11, 28),
        )
        self._extend(sub, now)
        self.assertEqual(sub.current_period_start, now)
        self.assertEqual(sub.current_period_end.date().isoformat(), "2027-01-02")
        self.assertEqual(sub.billing_anchor_day, 2)
        self.assertEqual(sub.status, "active")

    def test_early_renewal_keeps_billing_day_and_adds_one_month(self):
        now = _dt(2026, 11, 25)
        sub = _sub(
            billing_anchor_day=28,
            current_period_start=_dt(2026, 10, 28),
            current_period_end=_dt(2026, 11, 28),
        )
        self._extend(sub, now)
        self.assertEqual(sub.current_period_start, _dt(2026, 11, 28))
        self.assertEqual(sub.current_period_end.date().isoformat(), "2026-12-28")
        self.assertEqual(sub.billing_anchor_day, 28)


class ConvertFromTrialTests(SimpleTestCase):
    def _convert(self, sub, now, **kwargs):
        sub.save = lambda *a, **k: None
        with (
            patch("django.db.transaction.atomic", return_value=nullcontext()),
            patch("apps.subscriptions.models.timezone.now", return_value=now),
            patch.object(CompanySubscription, "company", None, create=True),
        ):
            CompanySubscription.convert_from_trial(sub, **kwargs)

    def test_expired_tenant_reconverting_gets_one_month(self):
        now = _dt(2026, 12, 2)
        sub = _sub(billing_anchor_day=28, status="expired", current_period_end=_dt(2026, 11, 28))
        self._convert(sub, now)
        self.assertEqual(sub.current_period_end.date().isoformat(), "2027-01-02")

    def test_deferred_trial_starts_billing_day_at_trial_end(self):
        now = _dt(2026, 12, 2)
        sub = _sub(is_trial=True, status="trialing", trial_ends_at=_dt(2026, 12, 9), current_period_end=_dt(2026, 12, 9))
        self._convert(sub, now, defer_to_trial_end=True)
        self.assertEqual(sub.billing_anchor_day, 9)
        self.assertEqual(sub.current_period_end.date().isoformat(), "2027-01-09")
