"""Superadmin per-tenant assistant switch. No database: tenant, settings row,
cache and activity log are stand-ins."""
import contextlib
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase
from rest_framework.test import APIRequestFactory, force_authenticate

from .assistant_views import AssistantTenantControlsView

TENANT_ID = "6f1f6f6e-8b5e-4f7a-9a49-1d2f9b0f3c11"


class AssistantControlsTests(SimpleTestCase):
    def setUp(self):
        self.row = SimpleNamespace(ai_assistant_enabled=True, save=MagicMock())
        self.tenant = SimpleNamespace(pk=TENANT_ID, schema_name="acme", subdomain="acme", company=SimpleNamespace(name="Acme ISP"))
        self.user = SimpleNamespace(is_authenticated=True, is_superuser=True, pk=1)
        patches = [
            patch("apps.superadmin.assistant_views.AssistantTenantControlsView.permission_classes", []),
            patch("apps.superadmin.assistant_views.get_object_or_404", return_value=self.tenant),
            patch("apps.core.models.GlobalSystemSettings.get_solo", return_value=self.row),
            patch("django_tenants.utils.schema_context", lambda schema: contextlib.nullcontext()),
            patch("django.core.cache.cache.delete"),
            patch("apps.superadmin.models.SuperAdminActivityLog.objects.create"),
        ]
        self.mocks = [p.start() for p in patches]
        self.addCleanup(lambda: [p.stop() for p in patches])
        self.cache_delete, self.log = self.mocks[4], self.mocks[5]

    def call(self, method, body=None):
        factory = APIRequestFactory()
        request = getattr(factory, method)(f"/x/{TENANT_ID}/controls/", body or {}, format="json")
        force_authenticate(request, user=self.user)
        return AssistantTenantControlsView.as_view()(request, tenant_id=TENANT_ID)

    def test_get_reports_state_and_platform_limits(self):
        r = self.call("get")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.data["enabled"])
        self.assertIn("daily_token_budget", r.data["platform"])

    def test_turning_off_saves_clears_cache_and_logs(self):
        r = self.call("patch", {"enabled": False})
        self.assertEqual((r.status_code, r.data["enabled"], r.data["changed"]), (200, False, True))
        self.assertFalse(self.row.ai_assistant_enabled)
        self.row.save.assert_called_once_with(update_fields=["ai_assistant_enabled"])
        self.assertTrue(self.cache_delete.call_args.args[0].startswith("ai:flag:"))
        kwargs = self.log.call_args.kwargs
        self.assertEqual(kwargs["action"], "assistant_disabled")
        self.assertEqual(kwargs["metadata"], {"tenant_id": TENANT_ID, "previous": True, "enabled": False})

    def test_no_change_is_not_logged(self):
        r = self.call("patch", {"enabled": True})
        self.assertFalse(r.data["changed"])
        self.row.save.assert_not_called()
        self.log.assert_not_called()

    def test_rejects_non_boolean(self):
        for bad in ({"enabled": "false"}, {"enabled": 0}, {}):
            self.assertEqual(self.call("patch", bad).status_code, 400)
        self.row.save.assert_not_called()
