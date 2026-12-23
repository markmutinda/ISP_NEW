from datetime import date
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from .assistant_rollup import refresh_usage_day


class AssistantRollupTests(SimpleTestCase):
    @override_settings(TIME_ZONE="Africa/Nairobi")
    @patch("apps.superadmin.assistant_rollup.AIUsageDaily.objects.bulk_create")
    @patch("apps.superadmin.assistant_rollup.run_across_schemas")
    def test_refresh_upserts_only_successfully_scanned_tenants(self, scan, upsert):
        scan.return_value = [("tenant_a", '{"questions": 2, "turns": 2}')]
        self.assertEqual(refresh_usage_day(date(2026, 12, 10), {"tenant_a": 1, "tenant_b": 2}), 1)

        query, schemas, (start, end, known_tools) = scan.call_args.args
        self.assertEqual(schemas, ["tenant_a", "tenant_b"])
        self.assertEqual(start.isoformat(), "2026-12-10T00:00:00+03:00")
        self.assertEqual(end.isoformat(), "2026-12-11T00:00:00+03:00")
        self.assertIn("get_business_snapshot", known_tools)
        self.assertNotRegex(query, r"\b(content|title|reason|args)\b")
        rows = upsert.call_args.args[0]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].tenant_id, 1)
        self.assertEqual(rows[0].metrics, {"questions": 2, "turns": 2})
        self.assertTrue(upsert.call_args.kwargs["update_conflicts"])
        self.assertEqual(upsert.call_args.kwargs["unique_fields"], ["tenant", "date"])
