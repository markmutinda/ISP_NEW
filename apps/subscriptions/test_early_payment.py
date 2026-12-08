"""
Paying before the period ends must add a period on top of the days left,
whatever the subscription status says at that moment and whichever route
(M-Pesa callback or superadmin manual payment) records the money.
"""
from contextlib import nullcontext
from datetime import datetime, timezone as dt_timezone
from unittest.mock import patch

from django.test import SimpleTestCase

from .models import CompanySubscription

NOW = datetime(2026, 12, 9, 10, 0, tzinfo=dt_timezone.utc)
END_IN_3_DAYS = datetime(2026, 12, 12, 10, 0, tzinfo=dt_timezone.utc)


class ApplyPaidPeriodTests(SimpleTestCase):
    def setUp(self):
        patches = [
            patch("django.db.transaction.atomic", return_value=nullcontext()),
            patch("apps.subscriptions.models.timezone.now", return_value=NOW),
            patch.object(CompanySubscription, "company", None, create=True),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def _sub(self, *, status, end=END_IN_3_DAYS, is_trial=False):
        sub = CompanySubscription(
            billing_period="monthly", status=status, is_trial=is_trial, billing_anchor_day=12,
            current_period_start=datetime(2026, 11, 12, 10, 0, tzinfo=dt_timezone.utc),
            current_period_end=end, trial_ends_at=end if is_trial else None,
        )
        sub.save = lambda *a, **k: None
        return sub

    def test_early_payer_keeps_days_left_for_every_status(self):
        for status in ("active", "past_due", "expired", "pending"):
            with self.subTest(status=status):
                sub = self._sub(status=status)
                self.assertEqual(sub.apply_paid_period(), "extended")
                self.assertEqual(sub.current_period_start, END_IN_3_DAYS)
                self.assertEqual(sub.current_period_end, datetime(2027, 1, 12, 10, 0, tzinfo=dt_timezone.utc))
                self.assertEqual(sub.status, "active")
                # 3 days left + one month, not one month from today
                self.assertEqual((sub.current_period_end - NOW).days, 34)

    def test_period_ending_at_nairobi_midnight_buys_a_full_month(self):
        # Dec 2026 regression: period ended 11 Dec 00:00 EAT (10 Dec 21:00 UTC),
        # billing day 11, paid early on 8 Dec. The tenant was given one day.
        sub = self._sub(status="active", end=datetime(2026, 12, 10, 21, 0, tzinfo=dt_timezone.utc))
        sub.billing_anchor_day = 11
        sub.apply_paid_period()
        self.assertEqual(sub.current_period_end, datetime(2027, 1, 10, 21, 0, tzinfo=dt_timezone.utc))

    def test_local_midnight_ends_never_give_a_stub_or_a_stretch(self):
        from datetime import timedelta
        start = datetime(2026, 1, 1, 21, 0, tzinfo=dt_timezone.utc)  # 2 Jan 00:00 EAT
        for offset in range(366):
            end = start + timedelta(days=offset)
            for anchor in (1, 2, 15, 28, 29, 30, 31):
                with self.subTest(end=end, anchor=anchor):
                    sub = self._sub(status="active", end=end)
                    sub.billing_anchor_day = anchor
                    new_end = sub.next_period_end(end)
                    self.assertGreaterEqual(new_end - end, timedelta(days=28))
                    self.assertLessEqual(new_end - end, timedelta(days=31))

    def test_lapsed_past_due_starts_fresh_today(self):
        sub = self._sub(status="past_due", end=datetime(2026, 12, 1, 10, 0, tzinfo=dt_timezone.utc))
        self.assertEqual(sub.apply_paid_period(), "extended")
        self.assertEqual(sub.current_period_start, NOW)
        self.assertEqual(sub.current_period_end, datetime(2027, 1, 9, 10, 0, tzinfo=dt_timezone.utc))

    def test_trials_and_lapsed_expired_still_convert(self):
        cases = [
            self._sub(status="trialing", is_trial=True),
            self._sub(status="expired", is_trial=True, end=datetime(2026, 12, 1, tzinfo=dt_timezone.utc)),
            self._sub(status="expired", end=datetime(2026, 12, 1, tzinfo=dt_timezone.utc)),
        ]
        for sub in cases:
            with self.subTest(status=sub.status, is_trial=sub.is_trial):
                with patch.object(CompanySubscription, "convert_from_trial") as convert:
                    self.assertEqual(sub.apply_paid_period(billing_period="monthly"), "converted")
                    convert.assert_called_once()
