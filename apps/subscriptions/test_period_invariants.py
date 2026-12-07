"""
Invariant tests: whatever day a tenant pays and whatever their billing day,
one payment buys exactly one period. Not more (the Dec 2026 bug gave up to
57 days) and not noticeably less (a tenant must never be short-changed).

These sweep thousands of combinations so a future change to the period
maths cannot quietly reintroduce the bug.
"""
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone as dt_timezone
from unittest.mock import patch

from django.test import SimpleTestCase

from .models import CompanySubscription

MONTH_MIN, MONTH_MAX = timedelta(days=28), timedelta(days=31)


def _dt(y, m, d, h=10):
    return datetime(y, m, d, h, 0, tzinfo=dt_timezone.utc)


class OnePaymentBuysOnePeriodTests(SimpleTestCase):
    def setUp(self):
        self.now = [None]
        patches = [
            patch("django.db.transaction.atomic", return_value=nullcontext()),
            patch("apps.subscriptions.models.timezone.now", side_effect=lambda: self.now[0]),
            patch.object(CompanySubscription, "company", None, create=True),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def _extend(self, *, anchor, old_end, now, period="monthly"):
        self.now[0] = now
        sub = CompanySubscription(
            billing_period=period, status="active", is_trial=False, billing_anchor_day=anchor,
            current_period_start=old_end - timedelta(days=30), current_period_end=old_end,
        )
        sub.save = lambda *a, **k: None
        CompanySubscription.extend_subscription(sub)
        return sub

    def test_lapsed_payment_always_buys_one_month_from_payment_day(self):
        start = _dt(2026, 1, 1)
        for offset in range(0, 366, 2):          # every other day for a year (covers leap/short months)
            now = start + timedelta(days=offset)
            for anchor in range(1, 32):
                for late_by in (1, 3, 17):
                    sub = self._extend(anchor=anchor, old_end=now - timedelta(days=late_by), now=now)
                    granted = sub.current_period_end - now
                    self.assertTrue(
                        MONTH_MIN <= granted <= MONTH_MAX,
                        f"lapsed: paid {now.date()} anchor {anchor} late {late_by}d -> {sub.current_period_end.date()} ({granted.days}d)",
                    )

    def test_early_payment_adds_exactly_one_month_after_current_end(self):
        start = _dt(2026, 1, 1)
        for offset in range(0, 366, 2):
            old_end = start + timedelta(days=offset)
            for anchor in {old_end.day, 28, 29, 30, 31, 1}:
                for early_by in (1, 5, 20):
                    sub = self._extend(anchor=anchor, old_end=old_end, now=old_end - timedelta(days=early_by))
                    added = sub.current_period_end - old_end
                    self.assertTrue(
                        timedelta(days=1) <= added <= MONTH_MAX,
                        f"early: end {old_end.date()} anchor {anchor} -> {sub.current_period_end.date()} (+{added.days}d)",
                    )
                    if anchor == old_end.day:   # an on-anchor tenant always gets a full calendar month
                        self.assertGreaterEqual(added, MONTH_MIN)

    def test_yearly_payment_never_buys_more_than_a_year(self):
        start = _dt(2026, 1, 1)
        for offset in range(0, 366, 7):
            now = start + timedelta(days=offset)
            for anchor in (1, 15, 28, 31):
                sub = self._extend(anchor=anchor, old_end=now - timedelta(days=2), now=now, period="yearly")
                granted = sub.current_period_end - now
                self.assertTrue(timedelta(days=365) <= granted <= timedelta(days=366), f"{now.date()} anchor {anchor}: {granted.days}d")


class SaveGuardTests(SimpleTestCase):
    def _sub(self, days, **extra):
        start = _dt(2026, 12, 1)
        return CompanySubscription(
            billing_period="monthly", status="active", is_trial=False,
            current_period_start=start, current_period_end=start + timedelta(days=days), **extra,
        )

    def test_long_paid_period_is_logged(self):
        with self.assertLogs("apps.subscriptions.models", level="ERROR") as logs:
            self._sub(59)._check_period_length()
        self.assertIn("SUBSCRIPTION PERIOD TOO LONG", logs.output[0])

    def test_normal_month_is_silent(self):
        with patch("apps.subscriptions.models.logger") as log:
            self._sub(31)._check_period_length()
        log.error.assert_not_called()

    def test_manual_super_admin_extension_is_allowed(self):
        sub = self._sub(90)
        sub._manual_period_override = True
        with patch("apps.subscriptions.models.logger") as log:
            sub._check_period_length()
        log.error.assert_not_called()

    def test_trial_is_ignored(self):
        with patch("apps.subscriptions.models.logger") as log:
            sub = self._sub(60)
            sub.is_trial = True
            sub._check_period_length()
        log.error.assert_not_called()
