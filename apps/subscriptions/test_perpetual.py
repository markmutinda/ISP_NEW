from datetime import timedelta
from types import SimpleNamespace

from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from apps.subscriptions.models import CompanySubscription
from apps.subscriptions.perpetual import (
    PERPETUAL_PERIOD_END,
    is_perpetual_tenant,
    perpetual_identifiers,
)


class PerpetualHelperTests(SimpleTestCase):
    @override_settings(PERPETUAL_SUBSCRIPTION_TENANTS=["Demo"])
    def test_identifiers_are_lowercased(self):
        self.assertEqual(perpetual_identifiers(), {"demo"})

    @override_settings(PERPETUAL_SUBSCRIPTION_TENANTS=None, DEMO_MODE_TENANTS=["demo", "sandbox"])
    def test_defaults_to_demo_mode_tenants(self):
        self.assertEqual(perpetual_identifiers(), {"demo", "sandbox"})

    @override_settings(PERPETUAL_SUBSCRIPTION_TENANTS=["demo"])
    def test_matches_tenant_schema_or_subdomain_and_strings(self):
        self.assertTrue(is_perpetual_tenant(SimpleNamespace(schema_name="demo", subdomain="x")))
        self.assertTrue(is_perpetual_tenant(SimpleNamespace(schema_name="x", subdomain="DEMO")))
        self.assertTrue(is_perpetual_tenant("demo"))
        self.assertFalse(is_perpetual_tenant(SimpleNamespace(schema_name="acme", subdomain="acme")))
        self.assertFalse(is_perpetual_tenant("acme"))
        self.assertFalse(is_perpetual_tenant(None))

    @override_settings(PERPETUAL_SUBSCRIPTION_TENANTS=["demo"])
    def test_resolves_through_company_and_subscription(self):
        company = SimpleNamespace(tenant=SimpleNamespace(schema_name="demo", subdomain="demo"))
        self.assertTrue(is_perpetual_tenant(company))
        self.assertTrue(is_perpetual_tenant(SimpleNamespace(company=company)))
        other = SimpleNamespace(company=SimpleNamespace(tenant=SimpleNamespace(schema_name="acme", subdomain="acme")))
        self.assertFalse(is_perpetual_tenant(other))


@override_settings(PERPETUAL_SUBSCRIPTION_TENANTS=["demo"])
class SubscriptionIsActiveGuardTests(SimpleTestCase):
    """Unsaved instances: no DB access needed."""

    def _sub(self, schema):
        company = SimpleNamespace(tenant=SimpleNamespace(schema_name=schema, subdomain=schema))
        sub = CompanySubscription(
            status="expired",
            is_trial=True,
            trial_ends_at=timezone.now() - timedelta(days=30),
            current_period_end=timezone.now() - timedelta(days=30),
        )
        # Seed the FK cache so no DB/Company instance is required.
        sub._state.fields_cache["company"] = company
        return sub

    def test_demo_is_always_active(self):
        self.assertTrue(self._sub("demo").is_active)

    def test_other_tenant_expired_stays_inactive(self):
        self.assertFalse(self._sub("acme").is_active)

    def test_demo_trial_never_reports_expired(self):
        sub = self._sub("demo")
        sub.status = "trialing"
        self.assertFalse(sub.trial_expired)
        other = self._sub("acme")
        other.status = "trialing"
        self.assertTrue(other.trial_expired)

    def test_far_future_constant(self):
        self.assertEqual(PERPETUAL_PERIOD_END.year, 2099)
