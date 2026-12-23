from collections import Counter
from datetime import timedelta

from django.shortcuts import get_object_or_404
from django.db.models import Q
from rest_framework.pagination import PageNumberPagination
from django.utils import timezone
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from django_tenants.utils import get_public_schema_name

from apps.core.models import Tenant
from .assistant_rollup import collect_usage_day
from .models import AIUsageDaily
from .permissions import IsSuperAdmin


def _period(request):
    days = {"7": 7, "30": 30, "90": 90}.get(request.query_params.get("days"), 30)
    today = timezone.localdate(timezone=timezone.get_default_timezone())
    return days, today - timedelta(days=days - 1), today


def _summary(rows):
    totals = Counter()
    for row in rows:
        totals.update({key: value for key, value in row.metrics.items()
                       if type(value) is int and key not in {"active_users", "conversations"}})
        totals["feedback_up"] += (row.metrics.get("ratings") or {}).get("up", 0)
        totals["feedback_down"] += (row.metrics.get("ratings") or {}).get("down", 0)
    return dict(totals)


class AssistantAnalyticsView(APIView):
    permission_classes = [IsAuthenticated, IsSuperAdmin]
    section = "overview"

    def get(self, request, tenant_id=None):
        days, start, end = _period(request)
        query = AIUsageDaily.objects.filter(date__range=(start, end))
        tenant = None
        if tenant_id is not None:
            tenant = get_object_or_404(
                Tenant.objects.exclude(schema_name=get_public_schema_name()), pk=tenant_id,
            )
            query = query.filter(tenant=tenant)
        rows = list(query.order_by("date", "tenant_id"))
        if tenant is not None:
            live = collect_usage_day(end, {tenant.schema_name: tenant.pk})
            if live:
                rows = [row for row in rows if row.date != end] + live
        response = {
            "days": days,
            "start": start,
            "end": end,
            "data_as_of": max((row.computed_at for row in rows), default=None),
            "latest_daily_data_as_of": max(
                (row.computed_at for row in rows if row.date == end), default=None,
            ),
            "totals": _summary(rows),
        }
        if tenant is not None:
            response["tenant_id"] = tenant.pk
            response["daily"] = [
                {"date": row.date, **row.metrics} for row in rows
            ]
        elif self.section == "quality":
            topics, events, model_attempt_codes = Counter(), Counter(), Counter()
            tools, models = {}, {}
            for row in rows:
                topics.update(row.metrics.get("topics") or {})
                model_attempt_codes.update(row.metrics.get("model_attempt_codes") or {})
                for event in row.metrics.get("events") or []:
                    events[event["kind"], event["code"]] += event["count"]
                for tool, metrics in (row.metrics.get("tools") or {}).items():
                    tools.setdefault(tool, Counter()).update(
                        {key: metrics[key] for key in ("ok", "denied", "error")}
                    )
                for model, metrics in (row.metrics.get("models") or {}).items():
                    models.setdefault(model, Counter()).update(metrics)
            response.update(
                topics=dict(topics), tools=tools, models=models,
                model_attempt_codes=dict(model_attempt_codes),
                events=[{"kind": kind, "code": code, "count": count}
                        for (kind, code), count in events.most_common()],
            )
        else:
            by_date = {}
            for row in rows:
                by_date.setdefault(row.date, []).append(row)
            response["daily"] = [
                {"date": date, **_summary(day_rows)}
                for date, day_rows in by_date.items()
            ]
            response["tenants_using"] = len({
                row.tenant_id for row in rows if row.metrics["questions"] > 0
            })
        return Response(response)


class AssistantTenantListView(APIView):
    permission_classes = [IsAuthenticated, IsSuperAdmin]

    def get(self, request):
        _, start, end = _period(request)
        tenants = Tenant.objects.exclude(schema_name=get_public_schema_name())
        search = request.query_params.get("search", "").strip()[:120]
        if search:
            tenants = tenants.filter(Q(subdomain__icontains=search) | Q(company__name__icontains=search))
        tenants = tenants.order_by("company__name", "pk").values("pk", "subdomain", "company__name")
        paginator = PageNumberPagination()
        paginator.page_size = 20
        page = paginator.paginate_queryset(tenants, request, view=self)
        daily = {}
        for row in AIUsageDaily.objects.filter(
            tenant_id__in=[tenant["pk"] for tenant in page], date__range=(start, end),
        ).order_by("date"):
            daily.setdefault(row.tenant_id, []).append(row)
        return paginator.get_paginated_response([
            {
                "tenant_id": tenant["pk"],
                "name": tenant["company__name"],
                "subdomain": tenant["subdomain"],
                "totals": _summary(daily.get(tenant["pk"], [])),
                "daily_questions": [
                    {"date": row.date, "questions": row.metrics["questions"]}
                    for row in daily.get(tenant["pk"], [])
                ],
            }
            for tenant in page
        ])


class AssistantTenantControlsView(APIView):
    """Read or change whether one tenant can use the assistant. Every change is logged."""

    permission_classes = [IsAuthenticated, IsSuperAdmin]

    @staticmethod
    def _tenant(tenant_id):
        return get_object_or_404(
            Tenant.objects.select_related("company").exclude(schema_name=get_public_schema_name()), pk=tenant_id,
        )

    @staticmethod
    def _platform():
        from django.conf import settings

        from apps.ai_assistant import gemini

        return {
            "kill_switch_on": not getattr(settings, "AI_ASSISTANT_ENABLED", True),
            "configured": gemini.is_configured(),
            "models": gemini.get_models()[:3],
            "daily_token_budget": int(getattr(settings, "AI_TENANT_DAILY_TOKEN_BUDGET", 400000)),
            "user_rate_per_minute": int(getattr(settings, "AI_USER_RATE_PER_MINUTE", 20)),
            "tenant_rate_per_hour": int(getattr(settings, "AI_TENANT_RATE_PER_HOUR", 120)),
        }

    @staticmethod
    def _enabled(tenant) -> bool:
        from django_tenants.utils import schema_context

        from apps.core.models import GlobalSystemSettings

        with schema_context(tenant.schema_name):
            return bool(GlobalSystemSettings.get_solo().ai_assistant_enabled)

    def get(self, request, tenant_id):
        tenant = self._tenant(tenant_id)
        return Response({"tenant_id": tenant.pk, "enabled": self._enabled(tenant), "platform": self._platform()})

    def patch(self, request, tenant_id):
        from django.core.cache import cache
        from django.db import connection
        from django_tenants.utils import schema_context

        from apps.core.models import GlobalSystemSettings
        from .models import SuperAdminActivityLog

        enabled = (request.data or {}).get("enabled")
        if not isinstance(enabled, bool):
            return Response({"detail": "enabled must be true or false."}, status=400)
        tenant = self._tenant(tenant_id)
        with schema_context(tenant.schema_name):
            settings_row = GlobalSystemSettings.get_solo()
            previous = bool(settings_row.ai_assistant_enabled)
            if previous != enabled:
                settings_row.ai_assistant_enabled = enabled
                settings_row.save(update_fields=["ai_assistant_enabled"])
            # Same key the gateway reads (ai:flag:{schema}), cleared inside the
            # tenant schema so a schema-aware cache prefix matches too.
            cache.delete(f"ai:flag:{connection.schema_name}")
        name = getattr(getattr(tenant, "company", None), "name", "") or tenant.subdomain
        if previous != enabled:
            forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
            SuperAdminActivityLog.objects.create(
                actor=request.user,
                action="assistant_enabled" if enabled else "assistant_disabled",
                summary=f"Assistant turned {'on' if enabled else 'off'} for {name}"[:255],
                metadata={"tenant_id": str(tenant.pk), "previous": previous, "enabled": enabled},
                ip_address=(forwarded.split(",")[0].strip() or request.META.get("REMOTE_ADDR")) or None,
                user_agent=request.META.get("HTTP_USER_AGENT", "")[:500],
            )
        return Response({"tenant_id": tenant.pk, "enabled": enabled, "changed": previous != enabled,
                         "platform": self._platform()})
