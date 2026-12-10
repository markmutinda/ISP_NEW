"""
Advisor tools (top subscribers, hotspot performance, retention, payment health,
business snapshot): RBAC per role, per-section hiding inside the snapshot,
argument clamping and the advisor prompt. No database: query functions are
patched, users carry the default role paths.
"""
from datetime import date
from unittest.mock import patch

from django.test import SimpleTestCase

from apps.ai_assistant.prompts import build_system_prompt
from apps.ai_assistant.tests.test_tools_and_chat import make_user, names
from apps.ai_assistant.tools.base import ToolContext, execute_tool

ADVISOR_TOOLS = {"get_top_subscribers", "get_hotspot_performance", "get_retention_summary",
                 "get_payment_health", "get_business_snapshot"}

Q = "apps.ai_assistant.queries"


def ctx(role):
    return ToolContext(user=make_user(role), tenant_name="Test ISP", schema_name="t", currency="KES")


def fake_queries():
    """Patch every query the snapshot uses with small fixed results."""
    return [
        patch(f"{Q}.subscriber_counts", return_value={"pppoe": {"active": 10, "expired": 2, "suspended": 0},
                                                       "pppoe_by_plan": [], "hotspot": {"active_sessions": 5},
                                                       "hotspot_by_plan": []}),
        patch(f"{Q}.expiring_subscribers", return_value={"count": 1, "revenue_at_risk": 1500.0}),
        patch(f"{Q}.expired_recently", return_value={"count": 3, "revenue_potential": 4500.0}),
        patch(f"{Q}.revenue_trend", return_value={"current": {"amount": 100.0, "payments": 2},
                                                  "previous": {"amount": 50.0, "payments": 1}, "change_pct": 100.0}),
        patch(f"{Q}.payment_health", return_value={"failure_rate_pct": 5.0, "previous_failure_rate_pct": 2.0,
                                                   "attempts": 20, "stuck_pending_over_30min": 1, "failed": 1,
                                                   "top_failure_codes": []}),
        patch(f"{Q}.hotspot_performance", return_value={"sales": 9, "revenue": 270.0, "unique_buyers": 6,
                                                        "repeat_buyer_pct": 50.0, "avg_sale": 30.0, "peak_hours": [],
                                                        "by_plan": [], "idle_plans": {"count": 0}}),
        patch(f"{Q}.router_status", return_value={"total": 2, "rows": [
            {"name": "Core", "status": "offline", "last_seen": None, "offline_minutes": 40},
            {"name": "Edge", "status": "online", "last_seen": None, "offline_minutes": None}]}),
        patch(f"{Q}.ticket_summary", return_value={"open_total": 4, "by_priority": {"high": 1}}),
        patch(f"{Q}.sms_summary", return_value={"wallet_units": 80.0, "wallet_configured": True, "sent": 10, "failed": 0}),
        patch("apps.ai_assistant.tools.read_tools._money_sum_pppoe", return_value=900.0),
    ]


class AdvisorRbacTests(SimpleTestCase):
    def test_admin_gets_all_advisor_tools(self):
        self.assertTrue(ADVISOR_TOOLS <= names(make_user("admin")))

    def test_accountant_gets_money_and_retention_tools(self):
        n = names(make_user("accountant"))
        for tool in ("get_top_subscribers", "get_payment_health", "get_retention_summary",
                     "get_hotspot_performance", "get_business_snapshot"):
            self.assertIn(tool, n)

    def test_technician_gets_snapshot_only(self):
        n = names(make_user("technician"))
        self.assertIn("get_business_snapshot", n)
        for tool in ("get_top_subscribers", "get_payment_health", "get_retention_summary", "get_hotspot_performance"):
            self.assertNotIn(tool, n)

    def test_support_sees_retention_not_money(self):
        n = names(make_user("support"))
        self.assertIn("get_retention_summary", n)
        self.assertNotIn("get_top_subscribers", n)
        self.assertNotIn("get_payment_health", n)


class SnapshotTests(SimpleTestCase):
    def run_snapshot(self, role):
        patches = fake_queries()
        for p in patches:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in patches])
        res = execute_tool("get_business_snapshot", {}, ctx(role))
        self.assertEqual(res.status, "ok")
        return res.data

    def test_admin_sees_every_section_with_arpu(self):
        d = self.run_snapshot("admin")
        for key in ("subscribers", "revenue", "payments", "hotspot", "network", "support", "sms"):
            self.assertIn(key, d)
        self.assertEqual(d["sections_hidden_for_role"], [])
        self.assertEqual(d["revenue"]["pppoe_arpu_30d"], 90.0)  # 900 / 10 active
        self.assertEqual(d["network"]["routers_offline"], 1)
        self.assertEqual(d["network"]["offline_names"], ["Core"])

    def test_technician_snapshot_hides_money_and_subscribers(self):
        d = self.run_snapshot("technician")
        self.assertIn("network", d)
        self.assertIn("support", d)
        for key in ("subscribers", "revenue", "payments", "hotspot", "sms"):
            self.assertNotIn(key, d)
            self.assertIn(key, d["sections_hidden_for_role"])

    def test_one_failing_section_does_not_hide_the_rest(self):
        patches = fake_queries()
        for p in patches:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in patches])
        with patch(f"{Q}.router_status", side_effect=RuntimeError("boom")):
            res = execute_tool("get_business_snapshot", {}, ctx("admin"))
        self.assertEqual(res.status, "ok")
        self.assertEqual(res.data["network"], {"error": "unavailable"})
        self.assertIn("revenue", res.data)


class ArgumentAndMappingTests(SimpleTestCase):
    def test_top_subscribers_args_are_clamped(self):
        with patch(f"{Q}.top_subscribers", return_value={"period_days": 365, "pppoe": [], "hotspot": []}) as q:
            execute_tool("get_top_subscribers", {"days": 9999, "service": "everyone; drop", "limit": 500}, ctx("admin"))
        q.assert_called_once_with(days=365, service="all", limit=10)

    def test_payment_health_explains_codes_in_plain_language(self):
        data = {"period_days": 7, "failed": 3, "attempts": 10, "failure_rate_pct": 30.0, "previous_failure_rate_pct": 5.0,
                "stuck_pending_over_30min": 0, "top_failure_codes": [{"code": 1032, "count": 2}, {"code": None, "count": 1}]}
        with patch(f"{Q}.payment_health", return_value=data):
            res = execute_tool("get_payment_health", {"days": 7}, ctx("admin"))
        codes = res.data["top_failure_codes"]
        self.assertIn("cancelled", codes[0]["plain_language_cause"])
        self.assertEqual(codes[1]["plain_language_cause"], "No gateway code recorded")


class AdvisorPromptTests(SimpleTestCase):
    def test_prompt_routes_rankings_and_asks_for_grounded_advice(self):
        p = build_system_prompt(tenant_name="T", currency="KES", role="admin", today=date(2026, 12, 10),
                                tool_names=["get_top_subscribers"], page_context=None)
        self.assertIn("get_top_subscribers", p)
        self.assertIn("get_business_snapshot", p)
        self.assertIn("What I'd do", p)
        self.assertIn("KES 18,000", p)  # currency substituted into the example
        self.assertIn("/admin/retention", p)
        self.assertNotIn("{", p.split("Rules,")[1])  # no unformatted placeholders
