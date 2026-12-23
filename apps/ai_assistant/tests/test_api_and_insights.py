"""
View-level and insight tests. The ORM is not touched: gateway/DB helpers are
patched, so these run in any environment (no tenant schema needed).
"""
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.core.cache import cache
from django.test import SimpleTestCase, override_settings
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.ai_assistant import gateway, insights, views
from apps.ai_assistant.gateway import AIError
from apps.ai_assistant.tools.base import ToolContext
from apps.core.rbac_defaults import DEFAULT_ROLE_ACCESS_POLICIES

factory = APIRequestFactory()


def make_user(role, pk=1):
    return SimpleNamespace(
        is_authenticated=True, is_superuser=False, role=role, access_level=None, pk=pk, id=pk,
        is_staff=role == "admin", custom_allowed_paths=DEFAULT_ROLE_ACCESS_POLICIES.get(role),
    )


def call(view, method, path, user=None, data=None, tenant=None, **kwargs):
    req = getattr(factory, method)(path, data=data, format="json")
    req.tenant = tenant or SimpleNamespace(schema_name="alpha", company=SimpleNamespace(name="Alpha ISP"))
    if user is not None:
        force_authenticate(req, user=user)
    return view.as_view()(req, **kwargs)


@override_settings(GEMINI_API_KEY="k" * 20, AI_ASSISTANT_ENABLED=True)
class ApiGateTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        self.flag = patch.object(gateway, "tenant_flag_enabled", return_value=True)
        self.flag.start()
        self.addCleanup(self.flag.stop)

    def test_unauthenticated_is_401(self):
        r = call(views.ChatView, "post", "/api/v1/ai/chat/", None, {"message": "hi"})
        self.assertEqual(r.status_code, 401)

    def test_customer_gets_403_ai_forbidden_everywhere(self):
        u = make_user("customer")
        for view, method, path, data, kw in [
            (views.ChatView, "post", "/api/v1/ai/chat/", {"message": "hi"}, {}),
            (views.InsightListView, "get", "/api/v1/ai/insights/", None, {}),
            (views.ConversationListView, "get", "/api/v1/ai/conversations/", None, {}),
            (views.FeedbackView, "post", "/api/v1/ai/feedback/", {"message_id": "x", "rating": "up"}, {}),
        ]:
            r = call(view, method, path, u, data, **kw)
            self.assertEqual(r.status_code, 403, path)
            self.assertEqual(r.data["code"], "ai_forbidden")

    def test_status_reports_role_not_allowed_for_customer(self):
        with patch.object(views, "build_context", return_value=ToolContext(user=None, tenant_name="Alpha ISP")):
            r = call(views.StatusView, "get", "/api/v1/ai/status/", make_user("customer"))
        self.assertEqual((r.status_code, r.data["enabled"], r.data["reason"]), (200, False, "role_not_allowed"))
        self.assertEqual(r.data["tools"], [])

    def test_status_enabled_lists_only_permitted_tools(self):
        with patch.object(views, "build_context", return_value=ToolContext(user=None, tenant_name="Alpha ISP")):
            r = call(views.StatusView, "get", "/api/v1/ai/status/", make_user("technician"))
        self.assertTrue(r.data["enabled"])
        tools = {t["name"] for t in r.data["tools"]}
        self.assertIn("get_router_status", tools)
        self.assertNotIn("get_payment_summary", tools)
        for key in ("reason", "tenant_name", "role", "model", "suggestions", "notice"):
            self.assertIn(key, r.data)

    def test_tenant_flag_off_returns_ai_disabled(self):
        self.flag.stop()
        with patch.object(gateway, "tenant_flag_enabled", return_value=False):
            r = call(views.ChatView, "post", "/api/v1/ai/chat/", make_user("admin"), {"message": "hi"})
        self.assertEqual((r.status_code, r.data["code"]), (403, "ai_disabled"))
        self.flag.start()

    @override_settings(AI_ASSISTANT_ENABLED=False)
    def test_kill_switch_returns_ai_disabled(self):
        r = call(views.ChatView, "post", "/api/v1/ai/chat/", make_user("admin"), {"message": "hi"})
        self.assertEqual((r.status_code, r.data["code"]), (403, "ai_disabled"))

    @override_settings(GEMINI_API_KEY="")
    def test_missing_key_returns_503_not_configured(self):
        r = call(views.ChatView, "post", "/api/v1/ai/chat/", make_user("admin"), {"message": "hi"})
        self.assertEqual((r.status_code, r.data["code"]), (503, "ai_not_configured"))

    def test_invalid_bodies_are_400(self):
        u = make_user("admin")
        for body in ({}, {"message": ""}, {"message": "x" * 2001}, {"message": 5},
                     {"message": "hi", "conversation_id": "not-a-uuid"}):
            r = call(views.ChatView, "post", "/api/v1/ai/chat/", u, body)
            self.assertEqual((r.status_code, r.data["code"]), (400, "invalid_request"), body)

    def test_forged_tenant_and_schema_fields_are_ignored(self):
        captured = {}

        def fake_turn(*, ctx, message, conversation, page_context, **kw):
            captured["ctx"], captured["page"] = ctx, page_context
            raise AIError("model_unavailable", "stop here", 502)

        tenant = SimpleNamespace(schema_name="alpha", company=SimpleNamespace(name="Alpha ISP"))
        body = {"message": "hi", "tenant": "beta", "schema_name": "beta", "tenant_id": 99,
                "company": "beta", "page_context": "/admin/payments"}
        with patch.object(views, "run_turn", fake_turn), \
                patch("apps.core.country_utils.get_tenant_base_currency", return_value="KES"), \
                patch.object(gateway, "enforce_token_budget"), \
                patch.object(views.AIBaseView, "_audit"):
            r = call(views.ChatView, "post", "/api/v1/ai/chat/", make_user("admin"), body, tenant=tenant)
        self.assertEqual(r.status_code, 502)
        self.assertEqual(captured["ctx"].schema_name, "alpha")
        self.assertEqual(captured["ctx"].tenant_name, "Alpha ISP")
        self.assertEqual(captured["page"], "/admin/payments")

    def test_bad_page_context_is_dropped(self):
        from apps.ai_assistant.prompts import valid_page_context

        self.assertIsNone(valid_page_context("https://evil.example/admin"))
        self.assertIsNone(valid_page_context("/admin/../../etc/passwd"))
        self.assertIsNone(valid_page_context("/customer"))
        self.assertEqual(valid_page_context("/admin/payments"), "/admin/payments")


@override_settings(AI_USER_RATE_PER_MINUTE=3, AI_TENANT_RATE_PER_HOUR=5)
class RateLimitTests(SimpleTestCase):
    def setUp(self):
        cache.clear()

    def test_user_limit_then_retry_after(self):
        u = make_user("admin", pk=7)
        for _ in range(3):
            gateway.enforce_rate_limits(u)
        with self.assertRaises(AIError) as cm:
            gateway.enforce_rate_limits(u)
        self.assertEqual((cm.exception.code, cm.exception.status), ("rate_limited", 429))
        self.assertTrue(1 <= cm.exception.retry_after <= 60)
        self.assertEqual(cm.exception.payload()["retry_after"], cm.exception.retry_after)

    def test_users_have_separate_buckets_but_share_tenant_bucket(self):
        for pk in (1, 2):
            for _ in range(2):
                gateway.enforce_rate_limits(make_user("admin", pk=pk))  # 4 of 5 tenant calls
        gateway.enforce_rate_limits(make_user("admin", pk=3))  # 5th ok
        with self.assertRaises(AIError) as cm:
            gateway.enforce_rate_limits(make_user("admin", pk=4))  # 6th: tenant cap
        self.assertEqual(cm.exception.code, "rate_limited")
        self.assertGreaterEqual(cm.exception.retry_after, 1)

    def test_daily_token_budget(self):
        with override_settings(AI_TENANT_DAILY_TOKEN_BUDGET=100), \
                patch("apps.ai_assistant.models.AIMessage.objects") as objs:
            objs.filter.return_value.aggregate.return_value = {"t": 80, "o": 30}
            with self.assertRaises(AIError) as cm:
                gateway.enforce_token_budget()
            self.assertEqual(cm.exception.code, "rate_limited")
            objs.filter.return_value.aggregate.return_value = {"t": 10, "o": 5}
            gateway.enforce_token_budget()  # under budget: no raise


class InsightTests(SimpleTestCase):
    def setUp(self):
        cache.clear()

    def run_with(self, **patches):
        defaults = {
            "expiring_subscribers": {"count": 0, "count_3d": 0, "revenue_at_risk": 0, "revenue_at_risk_3d": 0, "rows": [], "window_days": 7},
            "expired_recently": {"count": 0, "revenue_potential": 0, "window_days": 7},
            "router_status": {"total": 4, "rows": []},
            "failure_rate": {"today_failed": 0, "today_attempts": 0, "today_rate_pct": 0.0, "baseline_failed": 0,
                             "baseline_attempts": 0, "baseline_rate_pct": 0.0},
            "sms_summary": {"wallet_configured": True, "wallet_units": 500.0, "period_days": 30},
            "revenue_trend": {"previous": {"amount": 0}, "current": {"amount": 0}, "change_pct": None},
            "idle_hotspot_plans": {"count": 0, "names": [], "window_days": 14},
            "failure_breakdown": {"total": 0, "groups": [], "other_reasons": []},
        }
        defaults.update(patches)
        ctxs = [patch.object(insights.queries, name, val if isinstance(val, MagicMock) else MagicMock(return_value=val))
                for name, val in defaults.items()]
        for c in ctxs:
            c.start()
        try:
            return insights.compute_insights("KES")
        finally:
            for c in ctxs:
                c.stop()

    def test_nothing_to_report_is_empty(self):
        self.assertEqual(self.run_with(), [])

    def test_expiring_soon_matches_facts(self):
        out = self.run_with(expiring_subscribers={"count": 38, "count_3d": 12, "revenue_at_risk": 41200, "revenue_at_risk_3d": 0, "rows": [], "window_days": 7})
        (i,) = out
        self.assertEqual(i["kind"], "expiring_soon")
        self.assertTrue(i["id"].startswith("expiring_7d:"))
        self.assertEqual(i["severity"], "warning")  # 12 expire within 3 days
        self.assertEqual(i["title"], "38 subscribers expire in the next 7 days")
        self.assertIn("KES 41,200", i["body"])
        self.assertIn("12 expire in the next 3 days", i["body"])
        self.assertEqual(i["facts"]["count_7d"], 38)
        self.assertEqual(i["action"]["href"], "/admin/users?status=expiring")
        for key in ("id", "kind", "severity", "title", "body", "facts", "action", "created_at"):
            self.assertIn(key, i)

    def test_routers_offline_id_changes_with_condition(self):
        a = self.run_with(router_status={"total": 10, "rows": [{"pk": "1", "name": "R1"}]})
        cache.clear()
        b = self.run_with(router_status={"total": 10, "rows": [{"pk": "2", "name": "R2"}]})
        self.assertEqual(a[0]["severity"], "warning")
        self.assertNotEqual(a[0]["id"], b[0]["id"])
        cache.clear()
        c = self.run_with(router_status={"total": 4, "rows": [{"pk": "1", "name": "R1"}, {"pk": "2", "name": "R2"}]})
        self.assertEqual(c[0]["severity"], "critical")  # half of the fleet

    def test_payment_failure_thresholds(self):
        quiet = {"today_failed": 2, "today_attempts": 4, "today_rate_pct": 50.0, "baseline_failed": 0, "baseline_attempts": 40, "baseline_rate_pct": 0.0}
        self.assertEqual(self.run_with(failure_rate=quiet), [])  # too few attempts
        cache.clear()
        spike = {"today_failed": 8, "today_attempts": 10, "today_rate_pct": 80.0, "baseline_failed": 4, "baseline_attempts": 40, "baseline_rate_pct": 10.0}
        (i,) = self.run_with(failure_rate=spike)
        self.assertEqual((i["kind"], i["severity"]), ("payment_failures", "critical"))
        cache.clear()
        normal = {"today_failed": 4, "today_attempts": 10, "today_rate_pct": 40.0, "baseline_failed": 16, "baseline_attempts": 40, "baseline_rate_pct": 40.0}
        self.assertEqual(self.run_with(failure_rate=normal), [])  # same as baseline

    def test_payment_failures_explain_causes(self):
        spike = {"today_failed": 8, "today_attempts": 10, "today_rate_pct": 80.0, "baseline_failed": 4, "baseline_attempts": 40, "baseline_rate_pct": 10.0}
        causes = {"total": 8, "other_reasons": [{"reason": "Insufficient funds", "count": 1}], "groups": [
            {"key": "cancelled", "label": "Cancelled by customer", "count": 2, "pct": 25.0},
            {"key": "timeout", "label": "No response / timed out", "count": 4, "pct": 50.0},
            {"key": "wrong_pin", "label": "Wrong PIN", "count": 1, "pct": 12.5},
            {"key": "other", "label": "Other", "count": 1, "pct": 12.5}]}
        (i,) = self.run_with(failure_rate=spike, failure_breakdown=causes)
        self.assertEqual([b["key"] for b in i["breakdown"]], ["cancelled", "timeout", "wrong_pin", "other"])
        self.assertEqual(i["facts"]["causes"], {"cancelled": 2, "timeout": 4, "wrong_pin": 1, "other": 1})
        self.assertIn("4 no response / timed out, 2 cancelled by customer", i["body"])
        self.assertIn("got no answer", i["tip"])  # timeouts dominate
        self.assertEqual(i["breakdown_note"], "Other: insufficient funds 1")

    def test_sms_wallet_low_levels(self):
        (i,) = self.run_with(sms_summary={"wallet_configured": True, "wallet_units": 20.0, "period_days": 30})
        self.assertEqual((i["kind"], i["severity"], i["id"]), ("sms_wallet_low", "warning", "sms_wallet_low:warning"))
        cache.clear()
        (j,) = self.run_with(sms_summary={"wallet_configured": True, "wallet_units": 3.0, "period_days": 30})
        self.assertEqual(j["severity"], "critical")

    def test_revenue_trend_needs_a_meaningful_change(self):
        small = {"previous": {"amount": 1000.0}, "current": {"amount": 1050.0}, "change_pct": 5.0}
        self.assertEqual(self.run_with(revenue_trend=small), [])
        cache.clear()
        (i,) = self.run_with(revenue_trend={"previous": {"amount": 1000.0}, "current": {"amount": 600.0}, "change_pct": -40.0})
        self.assertEqual((i["kind"], i["severity"]), ("revenue_trend", "warning"))
        self.assertIn("down 40%", i["title"])

    def test_idle_hotspot_and_expired_recently(self):
        out = self.run_with(
            idle_hotspot_plans={"count": 2, "names": ["Daily", "Weekly"], "window_days": 14},
            expired_recently={"count": 9, "revenue_potential": 9000.0, "window_days": 7})
        self.assertEqual({i["kind"] for i in out}, {"idle_hotspot_plans", "expired_recently"})

    def test_a_failing_builder_does_not_kill_the_rest(self):
        out = self.run_with(
            router_status=MagicMock(side_effect=RuntimeError("x")),
            expired_recently={"count": 1, "revenue_potential": 10.0, "window_days": 7})
        self.assertEqual([i["kind"] for i in out], ["expired_recently"])

    def test_per_role_visibility_and_dismissals(self):
        everything = [
            {"id": "a", "kind": "routers_offline"}, {"id": "b", "kind": "payment_failures"},
            {"id": "c", "kind": "idle_hotspot_plans"}, {"id": "d", "kind": "expiring_soon"},
        ]
        qs = MagicMock()
        qs.filter.return_value.values_list.return_value = ["d"]
        with patch.object(insights, "compute_insights", return_value=everything), \
                patch("apps.ai_assistant.models.AIInsightDismissal.objects", qs):
            ids = lambda role: [i["id"] for i in insights.insights_for_user(make_user(role))]
            self.assertEqual(ids("admin"), ["a", "b", "c"])        # 'd' dismissed
            self.assertEqual(ids("technician"), ["a"])             # routers only
            self.assertEqual(ids("accountant"), ["b"])             # payments only
            self.assertEqual(ids("support"), [])                   # none of these


class FailureClassifierTests(SimpleTestCase):
    def test_codes_win_then_text(self):
        from apps.ai_assistant.queries import classify_failure as c
        self.assertEqual(c(1032), ("cancelled", ""))
        self.assertEqual(c("1037"), ("timeout", ""))
        self.assertEqual(c(1019), ("timeout", ""))
        self.assertEqual(c(2001), ("wrong_pin", ""))
        self.assertEqual(c(1), ("other", "Insufficient funds"))
        self.assertEqual(c(None, "Request cancelled by user"), ("cancelled", ""))
        self.assertEqual(c(None, "DS timeout user cannot be reached"), ("timeout", ""))
        self.assertEqual(c(None, "The initiator information is invalid."), ("wrong_pin", ""))
        self.assertEqual(c(None, "The balance is insufficient for the transaction"), ("other", "Insufficient funds"))
        self.assertEqual(c("abc", ""), ("other", "Unknown or not reported"))
