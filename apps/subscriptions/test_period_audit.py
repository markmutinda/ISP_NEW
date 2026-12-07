"""
Tests for the extended-subscription audit: the bug fingerprint must catch
periods the old code made, and must NOT flag manual extensions or tenants who
paid early, which are legitimate.
"""
import io
from datetime import datetime, timedelta, timezone as dt_timezone
from types import SimpleNamespace
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase

from .period_audit import (
    INFLATED,
    PAID_AHEAD,
    UNVERIFIED,
    classify,
    has_bug_fingerprint,
)


def _dt(y, m, d, h=10, minute=0):
    return datetime(y, m, d, h, minute, tzinfo=dt_timezone.utc)


def _sub(start, end, *, anchor=None, period="monthly", status="active", payments=(), converted=None, trial_end=None):
    return SimpleNamespace(
        pk="sub-1",
        company=SimpleNamespace(name="Acme ISP", tenant=SimpleNamespace(schema_name="acme")),
        plan=SimpleNamespace(name="Metered"),
        billing_period=period,
        status=status,
        current_period_start=start,
        current_period_end=end,
        billing_anchor_day=anchor,
        converted_from_trial_at=converted,
        trial_ends_at=trial_end,
        _completed_payments=list(payments),
    )


def _payment(at, amount=1500, receipt="TLK123"):
    return SimpleNamespace(
        id="pay-1", amount=amount, completed_at=at, activation_applied_at=at,
        mpesa_receipt=receipt, bank_reference=None,
    )


class FingerprintTests(SimpleTestCase):
    def test_reported_case_has_fingerprint(self):
        # Paid 2 Dec with a 28th billing day, old code gave 28 Jan.
        self.assertTrue(has_bug_fingerprint(_dt(2026, 12, 2), _dt(2027, 1, 28), "monthly"))

    def test_midnight_manual_expiry_has_no_fingerprint(self):
        # Super admin "set expiry" stores midnight, not the payment time.
        self.assertFalse(has_bug_fingerprint(_dt(2026, 12, 2, 10, 17), _dt(2027, 1, 28, 0), "monthly"))

    def test_multi_month_manual_extension_has_no_fingerprint(self):
        self.assertFalse(has_bug_fingerprint(_dt(2026, 12, 2), _dt(2027, 3, 2), "monthly"))

    def test_yearly_fingerprint(self):
        self.assertTrue(has_bug_fingerprint(_dt(2026, 12, 2), _dt(2027, 12, 28), "yearly"))


class ClassifyTests(SimpleTestCase):
    NOW = _dt(2026, 12, 3)

    def test_normal_month_is_not_reported(self):
        sub = _sub(_dt(2026, 11, 28), _dt(2026, 12, 28), anchor=28)
        self.assertIsNone(classify(sub, now=self.NOW))

    def test_inflated_period_is_trimmed_to_one_month(self):
        start = _dt(2026, 12, 2)
        sub = _sub(start, _dt(2027, 1, 28), anchor=28, payments=[_payment(start)])
        f = classify(sub, now=self.NOW)
        self.assertEqual(f.category, INFLATED)
        self.assertEqual(f.correct_end.date().isoformat(), "2027-01-02")
        self.assertEqual(f.trim_to.date().isoformat(), "2027-01-02")
        self.assertEqual(f.new_anchor_day, 2)
        self.assertEqual(f.days_removed, 26)
        self.assertIn("TLK123", f.evidence)

    def test_never_trims_into_the_past(self):
        # Correct end (2 Dec) is a day away: keep 7 days' notice instead.
        sub = _sub(_dt(2026, 11, 2), _dt(2026, 12, 28), anchor=28)
        now = _dt(2026, 12, 1)
        f = classify(sub, now=now)
        self.assertEqual(f.category, INFLATED)
        self.assertEqual(f.trim_to, now + timedelta(days=7))
        self.assertEqual(f.new_anchor_day, 8)
        self.assertTrue(f.notes)

    def test_nothing_to_trim_inside_notice_window(self):
        start = _dt(2026, 10, 20)
        sub = _sub(start, _dt(2026, 11, 28), anchor=28)
        f = classify(sub, now=_dt(2026, 11, 26))
        self.assertEqual(f.category, INFLATED)
        self.assertFalse(f.trimmable)

    def test_manual_extension_is_unverified_not_inflated(self):
        sub = _sub(_dt(2026, 12, 2, 10, 17), _dt(2027, 2, 15, 0), anchor=2)
        f = classify(sub, now=self.NOW)
        self.assertEqual(f.category, UNVERIFIED)

    def test_early_renewal_is_paid_ahead(self):
        # Period 28 Dec -> 28 Jan, paid on 1 Dec: 56 days left but legitimate.
        sub = _sub(_dt(2026, 12, 28), _dt(2027, 1, 28), anchor=28, payments=[_payment(_dt(2026, 12, 1))])
        f = classify(sub, now=self.NOW)
        self.assertEqual(f.category, PAID_AHEAD)
        self.assertFalse(f.trimmable)
        self.assertIn("renewed early", f.evidence)


class TrimCommandGuardTests(SimpleTestCase):
    def test_apply_without_tenant_needs_all_inflated(self):
        with patch("apps.subscriptions.management.commands.trim_subscription_excess.find_extended", return_value=[]):
            with self.assertRaises(CommandError):
                call_command("trim_subscription_excess", "--apply")

    def test_unverified_needs_named_tenant(self):
        with self.assertRaises(CommandError):
            call_command("trim_subscription_excess", "--include-unverified")

    def test_preview_never_trims(self):
        start = _dt(2026, 12, 2)
        finding = classify(_sub(start, _dt(2027, 1, 28), anchor=28), now=_dt(2026, 12, 3))
        mod = "apps.subscriptions.management.commands.trim_subscription_excess"
        with (
            patch(f"{mod}.find_extended", return_value=[finding]),
            patch(f"{mod}.trim_subscription") as trim,
            patch(f"{mod}.schema_context"),
        ):
            call_command("trim_subscription_excess", stdout=io.StringIO())
        trim.assert_not_called()
