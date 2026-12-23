"""
Tool registry / RBAC / Gemini loop tests. No database and no network: users are
stand-ins carrying ``custom_allowed_paths`` (so ``HasRoleAccessPolicy`` never
queries RoleAccessPolicy) and Gemini is a scripted fake.
"""
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase, override_settings

from apps.ai_assistant import chat, gemini
from apps.ai_assistant.gateway import AIError
from apps.ai_assistant.tools import base
from apps.ai_assistant.tools.base import ToolContext, execute_tool, tools_for_user
from apps.core.rbac_defaults import DEFAULT_ROLE_ACCESS_POLICIES

CANARY = "AIzaSyCANARYCANARYCANARY1234567890abc"


def make_user(role, **extra):
    return SimpleNamespace(
        is_authenticated=True, is_superuser=False, role=role, access_level=None, pk=1,
        is_staff=role == "admin",
        custom_allowed_paths=DEFAULT_ROLE_ACCESS_POLICIES.get(role),
        **extra,
    )


def names(user):
    return {t.name for t in tools_for_user(user)}


class ToolRbacTests(SimpleTestCase):
    def test_admin_gets_every_tool(self):
        self.assertEqual(names(make_user("admin")), set(base.all_tools()))
        self.assertEqual(len(base.all_tools()), 16)

    def test_customer_gets_nothing(self):
        self.assertEqual(names(make_user("customer")), set())

    def test_accountant_sees_money_not_routers(self):
        n = names(make_user("accountant"))
        self.assertIn("get_payment_summary", n)
        self.assertIn("explain_payment_failure", n)
        self.assertIn("get_revenue_trend", n)
        self.assertNotIn("get_router_status", n)
        self.assertNotIn("list_plans", n)

    def test_technician_sees_routers_and_tickets_not_payments(self):
        n = names(make_user("technician"))
        self.assertIn("get_router_status", n)
        self.assertIn("get_ticket_summary", n)
        self.assertNotIn("get_payment_summary", n)
        self.assertNotIn("get_subscriber_counts", n)

    def test_support_and_staff(self):
        for role in ("support", "staff"):
            n = names(make_user(role))
            self.assertIn("get_expiring_subscribers", n)
            self.assertIn("get_ticket_summary", n)
            self.assertNotIn("get_payment_summary", n)
            self.assertIn("get_assistant_context", n)

    def test_call_time_recheck_denies_unlisted_tool(self):
        ctx = ToolContext(user=make_user("technician"))
        with patch.object(base.all_tools()["get_payment_summary"], "handler") as handler:
            res = execute_tool("get_payment_summary", {}, ctx)
        self.assertEqual(res.status, "denied")
        handler.assert_not_called()

    def test_unknown_tool_is_error(self):
        self.assertEqual(execute_tool("drop_database", {}, ToolContext(user=make_user("admin"))).status, "error")

    def test_forged_tenant_args_never_reach_handler(self):
        seen = {}

        def handler(ctx, args):
            seen.update(args)
            return {"count": 1, "window_days": 7, "revenue_at_risk": 0, "count_3d": 0, "revenue_at_risk_3d": 0, "rows": []}

        tool = base.all_tools()["get_expiring_subscribers"]
        with patch.object(tool, "handler", handler):
            res = execute_tool("get_expiring_subscribers", {"days": 3, "tenant": "other", "schema_name": "other"},
                               ToolContext(user=make_user("admin")))
        self.assertEqual(res.status, "ok")
        self.assertEqual(seen, {"days": 3})

    def test_output_allow_list_row_cap_and_scrub(self):
        tool = base.all_tools()["get_expiring_subscribers"]

        def handler(ctx, args):
            return {
                "count": 99, "window_days": 7,
                "rows": [{"customer_code": "C1", "username": "0712345678", "password": "x"}] * 40,
                "internal_secret_field": "nope",
            }

        with patch.object(tool, "handler", handler):
            res = execute_tool("get_expiring_subscribers", {}, ToolContext(user=make_user("admin")))
        self.assertNotIn("internal_secret_field", res.data)
        self.assertEqual(len(res.data["rows"]), 10)
        self.assertNotIn("password", res.data["rows"][0])
        self.assertEqual(res.data["rows"][0]["username"], "[phone]")
        self.assertGreater(res.redaction_hits, 0)

    def test_handler_exception_fails_closed(self):
        tool = base.all_tools()["get_sms_summary"]
        with patch.object(tool, "handler", side_effect=RuntimeError("db down with secret")):
            res = execute_tool("get_sms_summary", {}, ToolContext(user=make_user("admin")))
        self.assertEqual(res.status, "error")
        self.assertEqual(res.data, {})
        self.assertNotIn("secret", res.error)

    def test_no_tool_exposes_tenant_parameters(self):
        for tool in base.all_tools().values():
            props = set((tool.parameters.get("properties") or {}).keys())
            self.assertFalse(props & {"tenant", "schema", "schema_name", "tenant_id", "company"}, tool.name)
            self.assertEqual(tool.mode, "read")


class FakeClient:
    """Scripted Gemini: returns the queued GeminiResponse objects in order."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def generate(self, **kwargs):
        self.calls.append(kwargs)
        return self.responses.pop(0)


def fcall(name, args=None):
    return gemini.GeminiResponse(parts=[{"functionCall": {"name": name, "args": args or {}}}], input_tokens=10, output_tokens=2, model="m1")


def text(t):
    return gemini.GeminiResponse(parts=[{"text": t}], input_tokens=20, output_tokens=5, model="m1")


class ModelLoopTests(SimpleTestCase):
    def ctx(self, role="admin"):
        return ToolContext(user=make_user(role), tenant_name="Alpha ISP", schema_name="alpha", currency="KES")

    def test_tool_calling_round_trip(self):
        client = FakeClient(fcall("get_assistant_context"), text("You are in Alpha ISP."))
        decls = [t.declaration() for t in tools_for_user(make_user("admin"))]
        out, results, i, o, model = chat.run_model_loop(client, "sys", [{"role": "user", "parts": [{"text": "hi"}]}], decls, self.ctx())
        self.assertEqual(out, "You are in Alpha ISP.")
        self.assertEqual([r.status for r in results], ["ok"])
        self.assertEqual(results[0].data["tenant_name"], "Alpha ISP")
        self.assertEqual((i, o, model), (30, 7, "m1"))
        # second request carried the functionResponse back to the model
        last = client.calls[1]["contents"][-1]
        self.assertIn("functionResponse", last["parts"][0])

    def test_denied_tool_is_reported_to_model_not_executed(self):
        client = FakeClient(fcall("get_payment_summary"), text("I cannot access that."))
        out, results, *_ = chat.run_model_loop(client, "s", [], [{"name": "x"}], self.ctx("technician"))
        self.assertEqual(results[0].status, "denied")
        resp = client.calls[1]["contents"][-1]["parts"][0]["functionResponse"]["response"]
        self.assertEqual(resp["status"], "denied")

    def test_rounds_are_bounded(self):
        client = FakeClient(*[fcall("get_assistant_context") for _ in range(chat.MAX_ROUNDS)], text("done"))
        out, results, *_ = chat.run_model_loop(client, "s", [], [{"name": "x"}], self.ctx())
        self.assertEqual(out, "done")
        self.assertEqual(len(client.calls), chat.MAX_ROUNDS + 1)
        self.assertIsNone(client.calls[-1]["tool_declarations"])  # last pass offers no tools

    def test_calls_per_round_are_capped(self):
        many = gemini.GeminiResponse(
            parts=[{"functionCall": {"name": "get_assistant_context", "args": {}}} for _ in range(chat.MAX_CALLS_PER_ROUND + 3)])
        client = FakeClient(many, text("ok"))
        _, results, *_ = chat.run_model_loop(client, "s", [], [{"name": "x"}], self.ctx())
        self.assertEqual(len(results), chat.MAX_CALLS_PER_ROUND)

    def test_gemini_failure_maps_to_model_unavailable(self):
        client = MagicMock()
        client.generate.side_effect = gemini.GeminiError("down")
        with self.assertRaises(AIError) as cm:
            chat.run_model_loop(client, "s", [], [], self.ctx())
        self.assertEqual((cm.exception.code, cm.exception.status), ("model_unavailable", 502))


@override_settings(GEMINI_API_KEY=CANARY, GEMINI_MODEL="model-a,model-b")
class GeminiClientTests(SimpleTestCase):
    def resp(self, status, body=None):
        r = MagicMock()
        r.status_code = status
        r.json.return_value = body or {}
        return r

    def test_key_in_header_never_in_url_and_fallback_models(self):
        ok = {"candidates": [{"content": {"parts": [{"text": "hello"}]}}],
              "usageMetadata": {"promptTokenCount": 7, "candidatesTokenCount": 3}}
        session = MagicMock()
        session.post.side_effect = [self.resp(404), self.resp(200, ok)]
        out = gemini.GeminiClient(session).generate(system="s", contents=[{"role": "user", "parts": [{"text": "x"}]}])
        self.assertEqual((out.text, out.input_tokens, out.output_tokens, out.model), ("hello", 7, 3, "model-b"))
        self.assertEqual(out.attempts, [{"model": "model-a", "code": 404}, {"model": "model-b", "code": 200}])
        for call in session.post.call_args_list:
            self.assertNotIn(CANARY, call.args[0])
            self.assertNotIn("key=", call.args[0])
            self.assertEqual(call.kwargs["headers"]["x-goog-api-key"], CANARY)
            self.assertNotIn(CANARY, repr(call.kwargs["json"]))
            self.assertIn("timeout", call.kwargs)

    def test_error_does_not_leak_key(self):
        session = MagicMock()
        session.post.return_value = self.resp(500)
        with self.assertLogs("apps.ai_assistant.gemini", level="WARNING") as logs:
            with self.assertRaises(gemini.GeminiError) as cm:
                gemini.GeminiClient(session).generate(system="s", contents=[])
        self.assertNotIn(CANARY, str(cm.exception))
        self.assertNotIn(CANARY, "\n".join(logs.output))

    @override_settings(GEMINI_API_KEY="")
    def test_not_configured(self):
        with self.assertRaises(gemini.GeminiNotConfigured):
            gemini.GeminiClient(MagicMock()).generate(system="s", contents=[])

    def test_auth_failure_stops_fallbacks(self):
        session = MagicMock()
        session.post.return_value = self.resp(403)
        with self.assertRaises(gemini.GeminiError):
            gemini.GeminiClient(session).generate(system="s", contents=[])
        self.assertEqual(session.post.call_count, 1)
