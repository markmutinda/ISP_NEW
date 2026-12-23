"""
HTTP layer for the tenant AI assistant. Contract: /api/v1/ai/ (see roadmap).

Tenant comes from ``request.tenant`` (host-based middleware). Request bodies are
read field by field; any ``tenant``/``schema`` style field is simply never read.
"""
from __future__ import annotations

import logging
import re
import uuid

from rest_framework import status as http
from rest_framework.exceptions import NotAuthenticated, AuthenticationFailed
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.ai_assistant import gateway, gemini, insights as insights_engine
from apps.ai_assistant.chat import build_context, run_turn
from apps.ai_assistant.gateway import AIError
from apps.ai_assistant.models import AIConversation, AIEvent, AIFeedback, AIMessage
from apps.ai_assistant.prompts import valid_page_context
from apps.ai_assistant.redaction import Redactor, configured_secrets
from apps.ai_assistant.tools.base import tools_for_user

logger = logging.getLogger(__name__)

NOTICE = "Answers use your own Netily data. Phone numbers are masked and secrets are never shared with the AI."
SUGGESTIONS = [
    ("get_business_snapshot", "How is my business doing, and what should I focus on?"),
    ("get_top_subscribers", "Who are my best subscribers?"),
    ("get_expiring_subscribers", "How many subscribers expire this week?"),
    ("get_hotspot_performance", "Which hotspot plans sell best, and when?"),
    ("get_retention_summary", "How many subscribers did not renew this month?"),
    ("get_router_status", "Which routers are offline?"),
    ("get_payment_summary", "How did payments do this month?"),
    ("get_ticket_summary", "How many support tickets are open?"),
    ("get_sms_summary", "What is my SMS balance?"),
    ("list_plans", "Which hotspot plans do I have and what do they cost?"),
    ("search_help_docs", "How do I add a hotspot plan?"),
]
INSIGHT_ID_RE = re.compile(r"^[A-Za-z0-9_:\-.]{1,160}$")


def _invalid(detail: str) -> AIError:
    return AIError("invalid_request", detail, 400)


class AIBaseView(APIView):
    permission_classes = [IsAuthenticated]

    def handle_exception(self, exc):
        if isinstance(exc, AIError):
            return Response(exc.payload(), status=exc.status)
        if isinstance(exc, (NotAuthenticated, AuthenticationFailed)):
            return Response({"code": "not_authenticated", "detail": "Authentication required."}, status=401)
        return super().handle_exception(exc)

    @staticmethod
    def _audit(request, action: str, object_id: str, meta: dict) -> None:
        """Metadata-only audit row (never message text)."""
        try:
            from apps.core.models import AuditLog

            AuditLog.log_action(
                user=request.user, action=action, model_name="AIAssistant", object_id=object_id,
                object_repr=meta.get("event", "ai"), changes=meta,
                ip_address=request.META.get("REMOTE_ADDR"), user_agent=request.META.get("HTTP_USER_AGENT", "")[:500],
                tenant=getattr(request, "tenant", None),
            )
        except Exception:
            logger.warning("ai audit write failed", exc_info=True)

    @staticmethod
    def _message_dict(m: AIMessage) -> dict:
        return {"id": str(m.id), "role": m.role, "content": m.content, "sources": m.sources or [],
                "created_at": m.created_at.isoformat()}

    @staticmethod
    def _own_conversation(request, pk) -> AIConversation:
        try:
            cid = uuid.UUID(str(pk))
        except ValueError:
            raise AIError("not_found", "Conversation not found.", 404)
        conv = AIConversation.objects.filter(pk=cid, user=request.user).first()
        if conv is None:
            raise AIError("not_found", "Conversation not found.", 404)
        return conv


class StatusView(AIBaseView):
    def get(self, request):
        avail = gateway.check_availability(request.user)
        ctx = build_context(request)
        tools = tools_for_user(request.user) if avail.enabled else []
        names = {t.name for t in tools}
        suggestions = [text for tool, text in SUGGESTIONS if tool in names][:4] or ["What can you help me with?"]
        return Response({
            "enabled": avail.enabled,
            "reason": avail.reason,
            "tenant_name": ctx.tenant_name,
            "role": str(getattr(request.user, "role", "")),
            "model": gemini.get_models()[0],
            "tools": [{"name": t.name, "label": t.label} for t in tools],
            "suggestions": suggestions,
            "notice": NOTICE,
        })


class ChatView(AIBaseView):
    @staticmethod
    def _record_event(request, kind, error):
        from django.db import connection, transaction
        from django_tenants.utils import get_public_schema_name

        if connection.schema_name == get_public_schema_name():
            return
        try:
            with transaction.atomic():
                AIEvent.objects.create(
                    kind=kind, code=error.code, user=request.user,
                    model_attempts=getattr(error, "model_attempts", []),
                )
        except Exception:
            logger.warning("ai telemetry event write failed: %s", kind)

    def post(self, request):
        try:
            gateway.require_available(request.user)
        except AIError as exc:
            self._record_event(request, "availability", exc)
            raise

        data = request.data if isinstance(request.data, dict) else {}
        message = data.get("message")
        if not isinstance(message, str) or not (1 <= len(message.strip()) <= 2000):
            raise _invalid("message must be 1 to 2000 characters.")
        conv_id = data.get("conversation_id")
        if conv_id not in (None, ""):
            try:
                uuid.UUID(str(conv_id))
            except ValueError:
                raise _invalid("conversation_id must be a UUID.")
        page_context = valid_page_context(data.get("page_context"))

        try:
            gateway.enforce_rate_limits(request.user)
        except AIError as exc:
            self._record_event(request, "rate_limit", exc)
            raise
        try:
            gateway.enforce_token_budget()
        except AIError as exc:
            self._record_event(request, "daily_budget", exc)
            raise

        conversation = self._own_conversation(request, conv_id) if conv_id not in (None, "") else None
        ctx = build_context(request)
        try:
            turn = run_turn(ctx=ctx, message=message.strip(), conversation=conversation, page_context=page_context)
        except AIError as exc:
            self._record_event(request, "turn_failed", exc)
            self._audit(request, "view", str(conv_id or ""), {"event": "ai_chat", "ok": False, "error": exc.code})
            raise

        self._audit(request, "view", str(turn.conversation.id), {
            "event": "ai_chat", "ok": True, "scope": turn.conversation.scope, "model": turn.model,
            "input_tokens": turn.input_tokens, "output_tokens": turn.output_tokens,
            "tools": [{"tool": r.tool, "status": r.status} for r in turn.tool_results],
            "redaction_hits": turn.redaction_hits,
        })
        from apps.ai_assistant.tools.base import all_tools

        tools = all_tools()
        return Response({
            "conversation_id": str(turn.conversation.id),
            "title": turn.conversation.title,
            "message": self._message_dict(turn.message),
            "tool_calls": [
                {"tool": r.tool, "label": tools[r.tool].label if r.tool in tools else r.tool, "status": r.status,
                 "duration_ms": r.duration_ms} for r in turn.tool_results
            ],
            "usage": {"input_tokens": turn.input_tokens, "output_tokens": turn.output_tokens},
        })


class ConversationListView(AIBaseView):
    def get(self, request):
        gateway.require_role(request.user)
        from django.db.models import Count

        rows = (AIConversation.objects.filter(user=request.user).annotate(n=Count("messages"))
                .order_by("-updated_at")[:50])
        return Response([
            {"id": str(c.id), "title": c.title, "updated_at": c.updated_at.isoformat(), "message_count": c.n}
            for c in rows
        ])


class ConversationDetailView(AIBaseView):
    def get(self, request, pk):
        gateway.require_role(request.user)
        conv = self._own_conversation(request, pk)
        return Response({
            "id": str(conv.id), "title": conv.title,
            "messages": [self._message_dict(m) for m in conv.messages.order_by("created_at")],
        })

    def delete(self, request, pk):
        gateway.require_role(request.user)
        conv = self._own_conversation(request, pk)
        conv.delete()
        self._audit(request, "delete", str(pk), {"event": "ai_conversation_delete"})
        return Response(status=http.HTTP_204_NO_CONTENT)


class InsightListView(AIBaseView):
    def get(self, request):
        gateway.require_available(request.user)
        ctx = build_context(request)
        return Response(insights_engine.insights_for_user(request.user, ctx.currency))


class InsightDismissView(AIBaseView):
    def post(self, request, insight_id):
        gateway.require_available(request.user)
        if not INSIGHT_ID_RE.match(insight_id):
            raise _invalid("Invalid insight id.")
        insights_engine.dismiss(request.user, insight_id)
        return Response(status=http.HTTP_204_NO_CONTENT)


class FeedbackView(AIBaseView):
    def post(self, request):
        gateway.require_available(request.user)
        data = request.data if isinstance(request.data, dict) else {}
        rating = data.get("rating")
        reason = data.get("reason") or ""
        if rating not in ("up", "down") or not isinstance(reason, str) or len(reason) > 300:
            raise _invalid("rating must be 'up' or 'down'; reason at most 300 characters.")
        try:
            mid = uuid.UUID(str(data.get("message_id")))
        except ValueError:
            raise _invalid("message_id must be a UUID.")
        msg = AIMessage.objects.filter(pk=mid, role="assistant", conversation__user=request.user).first()
        if msg is None:
            raise AIError("not_found", "Message not found.", 404)
        AIFeedback.objects.update_or_create(
            message=msg, user=request.user,
            defaults={"rating": rating, "reason": Redactor(configured_secrets()).scrub_text(reason)},
        )
        return Response(status=http.HTTP_204_NO_CONTENT)
