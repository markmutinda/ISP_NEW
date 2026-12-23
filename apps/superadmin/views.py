"""
Superadmin Views
────────────────
Platform-owner endpoints that operate in the PUBLIC schema.
Cross-schema reads use raw SQL to peek into tenant schemas.
"""

import csv
import hashlib
import io
import json
import logging
import os
import shutil
import subprocess
from datetime import datetime, time, timedelta
from decimal import Decimal

import requests as _requests  # For external API calls
from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.management import call_command
from django.core.validators import validate_email
from django.db import connection, transaction
from django.db.models import Sum, Count, Q, F
from django.db.models.functions import Coalesce, TruncMonth
from django.http import HttpResponse
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime
from django.utils.text import slugify
from rest_framework import status
from rest_framework.generics import ListAPIView, RetrieveUpdateDestroyAPIView
from rest_framework.permissions import IsAuthenticated, IsAdminUser
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.models import Tenant, Company, Domain, User, AuditLog, GlobalSystemSettings, SystemSettings, Changelog, FeatureRequest
from apps.core.rbac_defaults import normalize_role_access_policies
from .permissions import IsSuperAdmin
from .models import (
    BusinessAccountBalanceSnapshot,
    BusinessAccountTransfer,
    PlatformExpenditure,
    PlatformReceiptAllocation,
    TenantDeletionJob,
)
from .serializers import (
    TenantListSerializer,
    TenantDetailSerializer,
    TenantUpdateSerializer,
    TenantCreateSerializer,
    CompanyUpdateSerializer,
    NetilyPlanSerializer,
    UserListSerializer,
    UserDetailSerializer,
    DashboardKPISerializer,
    AuditLogSerializer,
    BusinessAccountBalanceSnapshotSerializer,
    PlatformExpenditureSerializer,
    PlatformReceiptAllocationSerializer,
)
from .financial_reporting import FinancialReportBuilder
from .financial_backup import build_financial_backup
from apps.core.serializers import ChangelogSerializer, FeatureRequestSerializer
from apps.subscriptions.models import BillingCycle
from apps.subscriptions.system_accounts import get_tenant_billing_customer
from django_tenants.utils import schema_context, get_public_schema_name
from django.shortcuts import get_object_or_404
from .tasks import queue_changelog_notifications, queue_tenant_deletion

# ── Performance helpers ──
from .perf import build_tenant_maps, cycle_metrics, run_across_schemas

# ── NEW: SMS models for cross-schema overview ──
from apps.messaging.models import SMSGatewayConfig, TenantSMSWallet, SMSUnitTopup

logger = logging.getLogger(__name__)

SUPERADMIN_PERMS = [IsAuthenticated, IsSuperAdmin]

PAGE_SIZE = 20  # Match DRF global setting

# ── CRITICAL SAFETY GUARD: Protected schemas that must never be deleted ──
PROTECTED_SCHEMAS = {'public', 'information_schema', 'pg_catalog', 'pg_toast'}

# ── Cache keys (dashboard and aggregate endpoints) ──
DASHBOARD_CACHE_KEY = "sa:dashboard:v3"
DASHBOARD_TOTALS_KEY = "sa:dashboard:totals:v2"
PAYMENT_SUMMARY_CACHE_KEY = "sa:payment_summary:v4"
LEAD_STATS_CACHE_KEY = "sa:lead_stats:v2"
REV_TREND_CACHE_KEY_TMPL = "sa:rev_trend:v3:{months}"


def _monthly_value(subscription, amount):
    """
    MRR is a monthly figure: a yearly fixed-price plan charges its yearly price
    once, so it contributes a twelfth of it each month. Metered plans bill monthly.
    """
    amount = amount or Decimal("0.00")
    plan = getattr(subscription, "plan", None)
    if (
        getattr(subscription, "billing_period", "monthly") == "yearly"
        and plan is not None and not getattr(plan, "is_metered", False)
    ):
        return (amount / Decimal("12")).quantize(Decimal("0.01"))
    return amount


def _ensure_public():
    """Ensure we are on the public schema."""
    connection.set_schema_to_public()


def _invalidate_dashboard_caches():
    """Drop dashboard-level caches after any tenant status change."""
    try:
        cache.delete_many([
            DASHBOARD_CACHE_KEY,
            DASHBOARD_TOTALS_KEY,
            PAYMENT_SUMMARY_CACHE_KEY,
        ])
    except Exception as exc:
        logger.warning("Dashboard cache invalidation failed: %s", exc)


def _log_action(user, action, model_name, object_repr=None, object_id=None, changes=None, request=None):
    """Write to AuditLog for superadmin actions."""
    ip = None
    ua = None
    if request:
        ip = request.META.get("HTTP_X_FORWARDED_FOR", request.META.get("REMOTE_ADDR"))
        if ip and "," in ip:
            ip = ip.split(",")[0].strip()
        ua = request.META.get("HTTP_USER_AGENT", "")
    try:
        AuditLog.log_action(
            user=user,
            action=action,
            model_name=model_name,
            object_id=str(object_id) if object_id else None,
            object_repr=object_repr,
            changes=changes,
            ip_address=ip,
            user_agent=ua,
        )
    except Exception as e:
        logger.error("Failed to write audit log: %s", e)


def _serialize_deletion_job(job: TenantDeletionJob) -> dict:
    return {
        "id": str(job.id),
        "tenant_id": str(job.tenant_id) if job.tenant_id else None,
        "company_name": job.company_name,
        "subdomain": job.subdomain,
        "schema_name": job.schema_name,
        "status": job.status,
        "current_step": job.current_step,
        "progress_percent": job.progress_percent,
        "status_message": job.status_message,
        "error_message": job.error_message,
        "requested_options": job.requested_options,
        "cleanup_summary": job.cleanup_summary,
        "step_history": job.step_history,
        "created_at": job.created_at.isoformat() if job.created_at else None,
        "updated_at": job.updated_at.isoformat() if job.updated_at else None,
        "started_at": job.started_at.isoformat() if job.started_at else None,
        "finished_at": job.finished_at.isoformat() if job.finished_at else None,
    }


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  SUPERADMIN AUTH PING
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━


class SuperadminPingView(APIView):
    """
    Lightweight token-validation endpoint. Returns 200 with {"ok": true}
    if the caller is an authenticated superadmin. Used by the frontend
    auth context so every page load does not trigger the heavy dashboard.
    """
    permission_classes = SUPERADMIN_PERMS

    def get(self, request):
        return Response({"ok": True})


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  SERVER STATS (Container + Host Resource Monitoring)
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def _parse_docker_size(value: str) -> float:
    """Convert a docker stats size like '516.1MiB' or '1.5GiB' to megabytes."""
    value = value.strip()
    units = {
        "TiB": 1024 * 1024, "TB": 1024 * 1024,
        "GiB": 1024, "GB": 1024,
        "MiB": 1, "MB": 1,
        "KiB": 1 / 1024, "KB": 1 / 1024,
        "B": 1 / (1024 * 1024),
    }
    for unit, factor in units.items():
        if value.endswith(unit):
            try:
                return round(float(value[: -len(unit)]) * factor, 2)
            except ValueError:
                return 0.0
    return 0.0


def _health_status(percent: float) -> str:
    if percent >= 85:
        return "critical"
    if percent >= 65:
        return "warning"
    return "healthy"


class ServerStatsView(APIView):
    """
    Container + host resource stats for the superadmin dashboard.
    Results are cached for a few seconds so multiple open tabs/polls
    don't each trigger a fresh `docker stats` sample (~1s blocking call).
    """
    permission_classes = SUPERADMIN_PERMS
    CACHE_KEY = "superadmin:server_stats"
    CACHE_TTL = 3  # seconds

    def get(self, request):
        _ensure_public()
        cached = cache.get(self.CACHE_KEY)
        if cached:
            return Response(cached)

        payload = {
            "containers": self._get_container_stats(),
            "host": self._get_host_stats(),
            "timestamp": timezone.now().isoformat(),
        }
        cache.set(self.CACHE_KEY, payload, timeout=self.CACHE_TTL)
        return Response(payload)

    def _get_container_stats(self):
        try:
            result = subprocess.run(
                [
                    "docker", "stats", "--no-stream",
                    "--format",
                    "{{.Name}}|{{.CPUPerc}}|{{.MemUsage}}|{{.MemPerc}}|{{.NetIO}}|{{.BlockIO}}|{{.PIDs}}",
                ],
                capture_output=True,
                text=True,
                timeout=8,
            )
        except (subprocess.TimeoutExpired, FileNotFoundError) as exc:
            logger.warning("docker stats unavailable: %s", exc)
            return []

        if result.returncode != 0:
            logger.warning("docker stats failed: %s", result.stderr)
            return []

        containers = []
        for line in result.stdout.strip().splitlines():
            parts = line.split("|")
            if len(parts) != 7:
                continue
            name, cpu_perc, mem_usage, mem_perc, net_io, block_io, pids = parts

            try:
                cpu_percent = float(cpu_perc.strip().rstrip("%"))
            except ValueError:
                cpu_percent = 0.0
            try:
                mem_percent = float(mem_perc.strip().rstrip("%"))
            except ValueError:
                mem_percent = 0.0

            mem_used_raw, _, mem_limit_raw = mem_usage.partition(" / ")
            net_in_raw, _, net_out_raw = net_io.partition(" / ")
            block_in_raw, _, block_out_raw = block_io.partition(" / ")

            containers.append({
                "name": name.strip(),
                "cpu_percent": cpu_percent,
                "mem_used_mb": _parse_docker_size(mem_used_raw),
                "mem_limit_mb": _parse_docker_size(mem_limit_raw),
                "mem_percent": mem_percent,
                "net_in_mb": _parse_docker_size(net_in_raw),
                "net_out_mb": _parse_docker_size(net_out_raw),
                "block_in_mb": _parse_docker_size(block_in_raw),
                "block_out_mb": _parse_docker_size(block_out_raw),
                "pids": int(pids.strip() or 0),
                "status": _health_status(max(cpu_percent, mem_percent)),
            })

        containers.sort(key=lambda c: c["mem_percent"], reverse=True)
        return containers

    def _get_host_stats(self):
        disk = shutil.disk_usage("/")
        disk_total_gb = round(disk.total / (1024 ** 3), 2)
        disk_used_gb = round(disk.used / (1024 ** 3), 2)
        disk_percent = round((disk.used / disk.total) * 100, 1) if disk.total else 0

        try:
            load1, load5, load15 = os.getloadavg()
        except (OSError, AttributeError):
            load1 = load5 = load15 = 0.0

        return {
            "disk_total_gb": disk_total_gb,
            "disk_used_gb": disk_used_gb,
            "disk_free_gb": round(disk_total_gb - disk_used_gb, 2),
            "disk_percent": disk_percent,
            "disk_status": _health_status(disk_percent),
            "cpu_count": os.cpu_count() or 1,
            "load_avg_1m": round(load1, 2),
            "load_avg_5m": round(load5, 2),
            "load_avg_15m": round(load15, 2),
        }


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  DASHBOARD KPI
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━


class DashboardView(APIView):
    permission_classes = SUPERADMIN_PERMS

    # ── Existing helpers, kept so external callers / tests still work ──
    def _get_subscription(self, tenant):
        try:
            return tenant.company.subscription
        except Exception:
            return None

    def _tenant_subscription_plan_name(self, tenant):
        subscription = self._get_subscription(tenant)
        if subscription and subscription.plan:
            return subscription.plan.name
        return getattr(getattr(tenant, "company", None), "subscription_plan", "")

    def _tenant_subscription_health(self, tenant, now):
        subscription = self._get_subscription(tenant)

        if tenant.status in {"suspended", "cancelled"}:
            return tenant.status, tenant.subscription_expiry, Decimal("0.00")

        if not subscription:
            return tenant.status, tenant.subscription_expiry, tenant.monthly_rate or Decimal("0.00")

        expiry = None
        if subscription.status == "trialing":
            expiry = subscription.trial_ends_at
            health = "trial" if expiry and expiry > now else "trial_expired"
        elif subscription.status == "active":
            expiry = subscription.current_period_end
            health = "active" if expiry and expiry > now else "expired"
        elif subscription.status in {"past_due", "expired", "cancelled"}:
            expiry = subscription.current_period_end or subscription.trial_ends_at
            health = subscription.status
        else:
            expiry = subscription.current_period_end or subscription.trial_ends_at
            health = subscription.status or tenant.status

        mrr = subscription.current_price
        try:
            latest_cycle = BillingCycle.objects.filter(
                tenant=tenant,
                subscription=subscription,
            ).order_by("-start_date", "-end_date").first()
            if latest_cycle:
                mrr = latest_cycle.calculate_total_charge()
        except Exception:
            pass

        return health, expiry.date() if hasattr(expiry, "date") else expiry, _monthly_value(subscription, mrr)

    # ── NEW: fast helpers for the rewritten get() ──
    def _health(self, tenant, sub, cycle, now):
        """Same rules as _tenant_subscription_health, with no per-tenant queries."""
        if tenant.status in {"suspended", "cancelled"}:
            return tenant.status, tenant.subscription_expiry, Decimal("0.00")
        if not sub:
            return tenant.status, tenant.subscription_expiry, tenant.monthly_rate or Decimal("0.00")

        if sub.status == "trialing":
            expiry = sub.trial_ends_at
            health = "trial" if expiry and expiry > now else "trial_expired"
        elif sub.status == "active":
            expiry = sub.current_period_end
            health = "active" if expiry and expiry > now else "expired"
        elif sub.status in {"past_due", "expired", "cancelled"}:
            expiry = sub.current_period_end or sub.trial_ends_at
            health = sub.status
        else:
            expiry = sub.current_period_end or sub.trial_ends_at
            health = sub.status or tenant.status

        mrr = sub.current_price
        if health == "active" and cycle:
            try:
                mrr = cycle_metrics(cycle)["total"]
            except Exception:
                pass
        return health, expiry.date() if hasattr(expiry, "date") else expiry, _monthly_value(sub, mrr)

    def _tenant_totals(self, schemas):
        cached = cache.get(DASHBOARD_TOTALS_KEY)
        if cached is not None:
            return cached
        if not schemas:
            totals = {
                "total_pppoe_users": 0,
                "total_hotspot_users": 0,
                "total_customers": 0,
                "total_tenant_revenue": 0.0,
            }
            cache.set(DASHBOARD_TOTALS_KEY, totals, 300)
            return totals
        rows = run_across_schemas(
            'SELECT '
            '(SELECT COUNT(*) FROM "{schema}".network_pppoeuser), '
            '(SELECT COUNT(*) FROM "{schema}".network_hotspotuser), '
            '(SELECT COUNT(*) FROM "{schema}".customers_customer), '
            "(SELECT COALESCE(SUM(amount),0) FROM \"{schema}\".billing_payment WHERE status='COMPLETED')",
            schemas,
        )
        totals = {
            "total_pppoe_users": sum(r[0] for r in rows),
            "total_hotspot_users": sum(r[1] for r in rows),
            "total_customers": sum(r[2] for r in rows),
            "total_tenant_revenue": float(sum(Decimal(str(r[3])) for r in rows)),
        }
        cache.set(DASHBOARD_TOTALS_KEY, totals, 300)
        return totals

    def get(self, request):
        _ensure_public()
        if request.query_params.get("refresh") != "1":
            cached = cache.get(DASHBOARD_CACHE_KEY)
            if cached is not None:
                return Response(cached)

        now = timezone.now()
        thirty_days_ago = now - timedelta(days=30)

        tenants = list(
            Tenant.objects.select_related("company")
            .exclude(schema_name__in=PROTECTED_SCHEMAS)
        )
        sub_map, cycle_map = build_tenant_maps()

        health_counts = {k: 0 for k in (
            "active", "trial", "trial_expired", "past_due",
            "expired", "suspended", "cancelled", "inactive")}
        mrr = Decimal("0.00")
        rows = []

        for tenant in tenants:
            sub = sub_map.get(tenant.company_id)
            cycle = cycle_map.get(tenant.pk)
            health, expiry, tenant_mrr = self._health(tenant, sub, cycle, now)
            if health not in {"active", "trial", "suspended", "cancelled",
                              "past_due", "expired", "trial_expired"}:
                health = "inactive"
            health_counts[health] += 1
            if health == "active":
                mrr += tenant_mrr or Decimal("0.00")

            company = tenant.company
            rows.append({
                "id": str(tenant.id),
                "company_name": getattr(company, "name", "") or tenant.schema_name,
                "subdomain": tenant.subdomain,
                "status": health,
                "subscription_plan": (sub.plan.name if sub and sub.plan
                                      else getattr(company, "subscription_plan", "")),
                "subscription_expiry": expiry.isoformat() if expiry else None,
                "days_left": (expiry - now.date()).days if expiry else None,
                "mrr": str(tenant_mrr or Decimal("0.00")),
                "company_email": getattr(company, "email", ""),
            })

        total_users = User.objects.count()
        recent_signups = sum(1 for t in tenants if t.created_at >= thirty_days_ago)

        total_revenue = Decimal("0.00")
        try:
            from apps.subscriptions.models import SubscriptionPayment
            total_revenue = (
                SubscriptionPayment.objects.filter(status="completed")
                .aggregate(total=Sum("amount"))["total"]
                or Decimal("0.00")
            )
        except Exception:
            pass

        live_schemas = [t.schema_name for t in tenants if t.status in ("active", "trial")]

        data = {
            "total_tenants": len(tenants),
            "active_tenants": health_counts["active"],
            "trial_tenants": health_counts["trial"],
            "suspended_tenants": health_counts["suspended"],
            "expired_tenants": health_counts["expired"] + health_counts["past_due"] + health_counts["trial_expired"],
            "past_due_tenants": health_counts["past_due"],
            "trial_expired_tenants": health_counts["trial_expired"],
            "inactive_tenants": health_counts["inactive"] + health_counts["cancelled"],
            "total_users": total_users,
            "total_revenue": total_revenue,
            "mrr": mrr,
            "recent_signups": recent_signups,
            "subscription_health": health_counts,
            "tenant_subscription_health": sorted(
                rows,
                key=lambda r: (r["status"] not in {"expired", "past_due", "trial_expired"},
                               r["days_left"] if r["days_left"] is not None else 99999),
            )[:12],
            **self._tenant_totals(live_schemas),
        }
        cache.set(DASHBOARD_CACHE_KEY, data, 60)
        return Response(data)


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  TENANTS
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━


class TenantListView(ListAPIView):
    permission_classes = SUPERADMIN_PERMS
    serializer_class = TenantListSerializer
    pagination_class = None  # Return flat array — frontend expects Tenant[]

    def get_serializer_context(self):
        ctx = super().get_serializer_context()
        try:
            ctx["sub_map"], ctx["cycle_map"] = build_tenant_maps()
        except Exception as exc:
            logger.warning("TenantListView: build_tenant_maps failed: %s", exc)
            ctx["sub_map"], ctx["cycle_map"] = {}, {}
        return ctx

    def get_queryset(self):
        _ensure_public()
        qs = Tenant.objects.select_related("company").prefetch_related("domains").exclude(
            schema_name__in=PROTECTED_SCHEMAS
        ).all()

        search = self.request.query_params.get("search")
        if search:
            qs = qs.filter(
                Q(subdomain__icontains=search)
                | Q(company__name__icontains=search)
                | Q(company__email__icontains=search)
            )

        tenant_status = self.request.query_params.get("status")
        if tenant_status:
            now = timezone.now()
            if tenant_status == "active":
                qs = qs.filter(company__subscription__status="active", company__subscription__current_period_end__gt=now).exclude(status__in=["suspended", "cancelled"])
            elif tenant_status == "trial":
                qs = qs.filter(company__subscription__status="trialing", company__subscription__trial_ends_at__gt=now).exclude(status__in=["suspended", "cancelled"])
            elif tenant_status == "expired":
                qs = qs.filter(
                    Q(company__subscription__status="expired")
                    | Q(company__subscription__status="past_due")
                    | Q(company__subscription__status="active", company__subscription__current_period_end__lte=now)
                    | Q(company__subscription__status="trialing", company__subscription__trial_ends_at__lte=now)
                ).exclude(status__in=["suspended", "cancelled"])
            elif tenant_status == "past_due":
                qs = qs.filter(company__subscription__status="past_due").exclude(status__in=["suspended", "cancelled"])
            elif tenant_status == "trial_expired":
                qs = qs.filter(company__subscription__status="trialing", company__subscription__trial_ends_at__lte=now).exclude(status__in=["suspended", "cancelled"])
            elif tenant_status == "inactive":
                qs = qs.filter(Q(status="cancelled") | Q(is_active=False))
            else:
                qs = qs.filter(status=tenant_status)

        ordering = self.request.query_params.get("ordering", "-created_at")
        allowed = {
            "created_at", "-created_at",
            "subdomain", "-subdomain",
            "company__name", "-company__name",
            "status", "-status",
            "monthly_rate", "-monthly_rate",
        }
        if ordering in allowed:
            qs = qs.order_by(ordering)
        else:
            qs = qs.order_by("-created_at")

        limit = self.request.query_params.get("limit")
        if limit and str(limit).isdigit():
            qs = qs[: min(int(limit), 200)]

        return qs


class TenantCreateView(APIView):
    """Create a new tenant: Company + Tenant + Domain + Admin User."""
    permission_classes = SUPERADMIN_PERMS

    def post(self, request):
        _ensure_public()
        ser = TenantCreateSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        d = ser.validated_data

        company = Company.objects.create(
            name=d["company_name"],
            slug=slugify(d["company_name"]),
            company_type=d["company_type"],
            email=d["company_email"],
            phone_number=d["company_phone"],
            address=d.get("address", ""),
            city=d.get("city", ""),
            county=d.get("county", ""),
        )

        schema_name = f"tenant_{d['subdomain'].replace('-', '_')}"
        if Tenant.objects.filter(schema_name=schema_name).exists():
            return Response({"detail": f"Schema {schema_name} already exists."}, status=400)

        tenant = Tenant(
            company=company,
            subdomain=d["subdomain"],
            schema_name=schema_name,
            database_name=d["subdomain"],
            status=d["status"],
            max_users=d["max_users"],
            max_customers=d["max_customers"],
            billing_cycle=d["billing_cycle"],
            monthly_rate=d["monthly_rate"],
        )
        tenant.save()
        try:
            with connection.cursor() as cur:
                cur.execute(f'CREATE SCHEMA "{tenant.schema_name}"')
            call_command("migrate_schemas_resilient", schema=tenant.schema_name)
            from apps.radius.services.tenant_radius_service import tenant_radius_service

            tenant_radius_service.configure_tenant_radius(
                schema_name=tenant.schema_name,
                tenant_name=company.name,
            )
        except Exception:
            with connection.cursor() as cur:
                cur.execute('SET search_path TO "public"')
                cur.execute(f'DROP SCHEMA IF EXISTS "{tenant.schema_name}" CASCADE')
            tenant.delete()
            company.delete()
            raise

        from django.conf import settings as conf
        base_domain = getattr(conf, 'TENANT_BASE_DOMAIN', 'localhost')
        Domain.objects.create(
            tenant=tenant,
            domain=f"{d['subdomain']}.{base_domain}",
            is_primary=True,
        )

        admin_user = User.objects.create_user(
            email=d["admin_email"],
            password=d["admin_password"],
            first_name=d.get("admin_first_name", "Admin"),
            last_name=d.get("admin_last_name", ""),
            phone_number=d["admin_phone"],
            role="admin",
            is_staff=True,
            is_verified=True,
            company=company,
            tenant=tenant,
            company_name=company.name,
            tenant_subdomain=tenant.subdomain,
        )

        try:
            from apps.subscriptions.models import CompanySubscription
            CompanySubscription.create_trial_subscription(company)
            try:
                from apps.subscriptions.tasks import send_trial_welcome_email
                send_trial_welcome_email.delay(company.id)
            except Exception as email_err:
                logger.warning("Could not queue trial welcome email: %s", email_err)
        except Exception as e:
            logger.warning("Could not create trial subscription: %s", e)

        _log_action(
            request.user, "create", "Tenant",
            object_repr=tenant.subdomain,
            object_id=tenant.id,
            changes={"company": company.name, "admin": d["admin_email"]},
            request=request,
        )
        _invalidate_dashboard_caches()

        return Response(
            TenantDetailSerializer(tenant).data,
            status=status.HTTP_201_CREATED,
        )


class TenantDetailView(RetrieveUpdateDestroyAPIView):
    permission_classes = SUPERADMIN_PERMS
    lookup_field = "pk"

    def get_queryset(self):
        _ensure_public()
        return Tenant.objects.select_related("company").prefetch_related("domains").exclude(
            schema_name__in=PROTECTED_SCHEMAS
        ).all()

    def get_serializer_class(self):
        if self.request.method in ("PATCH", "PUT"):
            return TenantUpdateSerializer
        return TenantDetailSerializer

    def perform_update(self, serializer):
        old_status = serializer.instance.status
        instance = serializer.save()
        changes = serializer.validated_data.copy()
        for k, v in changes.items():
            if isinstance(v, Decimal):
                changes[k] = str(v)
        _log_action(
            self.request.user, "update", "Tenant",
            object_repr=instance.subdomain,
            object_id=instance.id,
            changes=changes,
            request=self.request,
        )
        _invalidate_dashboard_caches()

    def perform_destroy(self, instance):
        from django.db import connection as db_conn, transaction
        from rest_framework.exceptions import PermissionDenied

        schema = instance.schema_name
        company = instance.company

        if schema in PROTECTED_SCHEMAS:
            raise PermissionDenied(
                f"Schema '{schema}' is protected and cannot be deleted. "
                f"This is a critical system schema."
            )

        logger.warning(
            "SUPERADMIN %s is deleting tenant %s (schema=%s)",
            self.request.user.email, instance.subdomain, schema,
        )
        _log_action(
            self.request.user, "delete", "Tenant",
            object_repr=instance.subdomain,
            object_id=instance.id,
            changes={"schema": schema, "company": company.name},
            request=self.request,
        )

        connection.set_schema_to_public()

        try:
            with connection.cursor() as cur:
                cur.execute('SET search_path TO "public"')
                cur.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
                logger.info("Dropped schema: %s", schema)
        except Exception as e:
            logger.error("Failed to drop schema %s: %s", schema, e)

        connection.set_schema_to_public()
        with transaction.atomic():
            try:
                instance.domains.all().delete()
            except Exception as e:
                logger.warning("Could not delete domains for %s: %s", schema, e)
            try:
                from apps.core.models import Tenant as TenantModel
                TenantModel.objects.filter(pk=instance.pk).delete()
            except Exception as e:
                logger.warning("Could not delete tenant %s: %s", schema, e)
            try:
                from apps.core.models import Company as CompanyModel
                CompanyModel.objects.filter(pk=company.pk).delete()
            except Exception as e:
                logger.warning("Could not delete company for %s: %s", schema, e)

        _invalidate_dashboard_caches()

    def destroy(self, request, *args, **kwargs):
        return Response(
            {
                "detail": "Permanent deletion now runs as a tracked background job. "
                "Use the tenant delete-request endpoint instead."
            },
            status=status.HTTP_405_METHOD_NOT_ALLOWED,
        )


class TenantDeletionRequestView(APIView):
    permission_classes = SUPERADMIN_PERMS

    def post(self, request, pk):
        _ensure_public()
        tenant = get_object_or_404(
            Tenant.objects.select_related("company").exclude(schema_name__in=PROTECTED_SCHEMAS),
            pk=pk,
        )

        confirmation_name = str(request.data.get("confirmation_name", "")).strip()
        allowed_confirmations = {tenant.company.name.strip().lower(), tenant.subdomain.strip().lower()}
        if confirmation_name.lower() not in allowed_confirmations:
            return Response(
                {
                    "detail": "Confirmation text does not match the tenant name.",
                    "expected": tenant.company.name,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        active_job = (
            TenantDeletionJob.objects.filter(
                tenant=tenant,
                status__in=[TenantDeletionJob.STATUS_QUEUED, TenantDeletionJob.STATUS_RUNNING],
            )
            .order_by("-created_at")
            .first()
        )
        if active_job:
            return Response(_serialize_deletion_job(active_job), status=status.HTTP_202_ACCEPTED)

        job = TenantDeletionJob.objects.create(
            tenant=tenant,
            requested_by=request.user,
            company_name=tenant.company.name,
            subdomain=tenant.subdomain,
            schema_name=tenant.schema_name,
            status=TenantDeletionJob.STATUS_QUEUED,
            current_step=TenantDeletionJob.STEP_QUEUED,
            progress_percent=0,
            status_message="Deletion queued. Access revocation will start shortly.",
            requested_options={
                "cleanup_media": True,
                "cleanup_integrations": True,
                "revoke_access_immediately": True,
            },
        )

        _log_action(
            request.user,
            "delete",
            "TenantDeletionJob",
            object_repr=tenant.subdomain,
            object_id=job.id,
            changes={
                "tenant_id": str(tenant.id),
                "schema_name": tenant.schema_name,
                "status": "queued",
            },
            request=request,
        )
        _invalidate_dashboard_caches()
        queue_tenant_deletion(str(job.id))
        return Response(_serialize_deletion_job(job), status=status.HTTP_202_ACCEPTED)


class TenantDeletionJobDetailView(APIView):
    permission_classes = SUPERADMIN_PERMS

    def get(self, request, job_id):
        _ensure_public()
        job = get_object_or_404(TenantDeletionJob.objects.select_related("tenant"), pk=job_id)
        return Response(_serialize_deletion_job(job))


class HardDeleteTenantView(APIView):
    """
    Synchronous hard-delete escape hatch.

    DELETE /api/v1/superadmin/tenants/<pk>/hard-delete/
    Body: { "confirmation_name": "<company name or subdomain>" }
    """
    permission_classes = SUPERADMIN_PERMS

    def delete(self, request, pk):
        _ensure_public()
        tenant = get_object_or_404(
            Tenant.objects.select_related("company").exclude(schema_name__in=PROTECTED_SCHEMAS),
            pk=pk,
        )

        confirmation_name = str(request.data.get("confirmation_name", "")).strip()
        company_name_val = tenant.company.name if tenant.company else ""
        expected = {tenant.subdomain.strip().lower(), company_name_val.strip().lower()}
        if confirmation_name.lower() not in expected:
            return Response(
                {
                    "detail": "Confirmation text does not match the tenant name or subdomain.",
                    "expected": company_name_val or tenant.subdomain,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not request.user.is_superuser:
            return Response(
                {"detail": "Only superusers may perform a hard delete."},
                status=status.HTTP_403_FORBIDDEN,
            )

        tenant_id = str(tenant.pk)
        subdomain = tenant.subdomain
        schema_name = tenant.schema_name

        logger.warning(
            "SUPERADMIN %s initiating HARD DELETE -- tenant=%s schema=%s",
            request.user.email, subdomain, schema_name,
        )

        try:
            from apps.core.tenant_purge import purge_tenant_completely
            result = purge_tenant_completely(pk)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as exc:
            logger.exception("Hard delete failed for tenant %s", subdomain)
            return Response(
                {"detail": f"Hard delete failed: {exc}"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        TenantDeletionJob.objects.filter(
            schema_name=schema_name,
            status__in=[TenantDeletionJob.STATUS_QUEUED, TenantDeletionJob.STATUS_RUNNING],
        ).update(
            status=TenantDeletionJob.STATUS_COMPLETED,
            status_message="Superseded by synchronous hard-delete.",
        )

        _log_action(
            request.user, "delete", "Tenant",
            object_repr=subdomain,
            object_id=tenant_id,
            changes={
                "method": "hard_delete",
                "schema_name": schema_name,
                "company_name": company_name_val,
                "purge_summary": result.as_dict(),
            },
            request=request,
        )
        _invalidate_dashboard_caches()

        return Response(
            {
                "detail": (
                    f"Tenant '{company_name_val}' ({subdomain}) has been permanently deleted."
                ),
                "purge_summary": result.as_dict(),
            },
            status=status.HTTP_200_OK,
        )

    def post(self, request, pk):
        return self.delete(request, pk)


class CompanyUpdateView(APIView):
    """PATCH company details for a tenant."""
    permission_classes = SUPERADMIN_PERMS

    def patch(self, request, pk):
        _ensure_public()
        try:
            tenant = Tenant.objects.select_related("company").get(pk=pk)
        except Tenant.DoesNotExist:
            return Response({"detail": "Tenant not found"}, status=status.HTTP_404_NOT_FOUND)

        ser = CompanyUpdateSerializer(tenant.company, data=request.data, partial=True)
        ser.is_valid(raise_exception=True)
        ser.save()

        _log_action(
            request.user, "update", "Company",
            object_repr=tenant.company.name,
            object_id=tenant.company.id,
            changes=ser.validated_data,
            request=request,
        )
        _invalidate_dashboard_caches()
        return Response(TenantDetailSerializer(tenant).data)


class TenantSuspendView(APIView):
    permission_classes = SUPERADMIN_PERMS

    def post(self, request, pk):
        _ensure_public()
        try:
            tenant = Tenant.objects.select_related("company").get(pk=pk)
        except Tenant.DoesNotExist:
            return Response({"detail": "Tenant not found"}, status=status.HTTP_404_NOT_FOUND)

        if tenant.schema_name in PROTECTED_SCHEMAS:
            return Response(
                {"detail": "Cannot suspend a protected schema."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        reason = request.data.get("reason", "")

        with transaction.atomic():
            tenant.status = "suspended"
            tenant.save(update_fields=["status", "updated_at"])

            try:
                from apps.subscriptions.models import CompanySubscription
                company = tenant.company
                if company:
                    sub = CompanySubscription.objects.filter(company=company).first()
                    if sub and sub.status not in ("cancelled", "expired"):
                        sub.status = "suspended"
                        sub.save(update_fields=["status", "updated_at"])
            except Exception as sync_err:
                logger.warning(
                    "TenantSuspend: CompanySubscription sync failed for %s: %s",
                    tenant.subdomain, sync_err,
                )

            try:
                User.objects.filter(
                    Q(tenant=tenant) | Q(company=tenant.company)
                ).update(is_active=False)
            except Exception as user_err:
                logger.warning(
                    "TenantSuspend: user deactivation failed for %s: %s",
                    tenant.subdomain, user_err,
                )

        try:
            from django.contrib.sessions.models import Session
            deactivated_ids = set(
                User.objects.filter(
                    Q(tenant=tenant) | Q(company=tenant.company)
                ).values_list("id", flat=True)
            )
            for sess in Session.objects.all().iterator():
                try:
                    data = sess.get_decoded()
                    uid = data.get("_auth_user_id")
                    if uid and int(uid) in deactivated_ids:
                        sess.delete()
                except Exception:
                    continue
        except Exception as sess_err:
            logger.warning(
                "TenantSuspend: session cleanup failed for %s: %s",
                tenant.subdomain, sess_err,
            )

        _log_action(
            request.user, "update", "Tenant",
            object_repr=tenant.subdomain,
            object_id=tenant.id,
            changes={"action": "suspend", "reason": reason},
            request=request,
        )
        _invalidate_dashboard_caches()

        tenant.refresh_from_db()
        serialized = TenantListSerializer(tenant).data
        serialized["detail"] = (
            "Users have been deactivated and will see a contact-support message."
        )
        return Response(serialized)


class TenantActivateView(APIView):
    permission_classes = SUPERADMIN_PERMS

    def post(self, request, pk):
        _ensure_public()
        try:
            tenant = Tenant.objects.select_related("company").get(pk=pk)
        except Tenant.DoesNotExist:
            return Response({"detail": "Tenant not found"}, status=status.HTTP_404_NOT_FOUND)

        tenant.status = "active"
        extend_days = request.data.get("extend_days")
        set_expiry_date = request.data.get("set_expiry_date")

        today = timezone.now().date()

        if set_expiry_date:
            import datetime as _dt
            try:
                parsed_date = _dt.date.fromisoformat(str(set_expiry_date))
                tenant.subscription_expiry = parsed_date
            except (ValueError, TypeError):
                return Response(
                    {"detail": "Invalid set_expiry_date format. Use YYYY-MM-DD."},
                    status=400,
                )
        elif extend_days:
            base = (
                tenant.subscription_expiry
                if tenant.subscription_expiry and tenant.subscription_expiry > today
                else today
            )
            tenant.subscription_expiry = base + timedelta(days=int(extend_days))

        tenant.save(update_fields=["status", "subscription_expiry", "updated_at"])

        try:
            from apps.subscriptions.models import CompanySubscription
            from django.utils import timezone as tz
            company = tenant.company
            if company:
                subscription = CompanySubscription.objects.filter(company=company).first()
                if subscription:
                    subscription.status = "active"
                    # A super admin choosing the expiry is a deliberate long period.
                    subscription._manual_period_override = True
                    sub_fields = ["status", "updated_at"]
                    new_expiry = tenant.subscription_expiry
                    if new_expiry:
                        subscription.current_period_end = tz.datetime.combine(
                            new_expiry,
                            tz.datetime.min.time(),
                            tzinfo=tz.get_current_timezone(),
                        )
                        sub_fields.append("current_period_end")
                    if not subscription.current_period_start:
                        subscription.current_period_start = tz.now()
                        sub_fields.append("current_period_start")
                    subscription.save(update_fields=sub_fields)
        except Exception as sync_err:
            logger.warning(
                "TenantActivate: CompanySubscription sync failed for %s: %s",
                tenant.subdomain, sync_err,
            )

        try:
            User.objects.filter(
                Q(tenant=tenant) | Q(company=tenant.company)
            ).update(is_active=True)
        except Exception as user_err:
            logger.warning(
                "TenantActivate: user reactivation failed for %s: %s",
                tenant.subdomain, user_err,
            )

        _log_action(
            request.user, "update", "Tenant",
            object_repr=tenant.subdomain,
            object_id=tenant.id,
            changes={
                "action": "activate",
                "extend_days": extend_days,
                "set_expiry_date": str(set_expiry_date) if set_expiry_date else None,
            },
            request=request,
        )
        _invalidate_dashboard_caches()

        tenant.refresh_from_db()
        return Response(TenantListSerializer(tenant).data)


class TenantSupportEmailView(APIView):
    permission_classes = SUPERADMIN_PERMS
    admin_roles = ["admin", "super_admin", "superadmin"]

    def _clean_email(self, value, field_name):
        if value in (None, ""):
            return None
        email = User.objects.normalize_email(str(value).strip()).lower()
        try:
            validate_email(email)
        except DjangoValidationError:
            raise ValueError(f"{field_name} must be a valid email address.")
        return email

    def _admin_payload(self, tenant):
        admins = []
        with schema_context(tenant.schema_name):
            for user in User.objects.filter(role__in=self.admin_roles).order_by("-is_superuser", "id"):
                admins.append({
                    "id": user.id,
                    "email": user.email,
                    "name": user.get_full_name() or user.email,
                    "is_superuser": user.is_superuser,
                    "is_active": user.is_active,
                })
        return admins

    def get(self, request, pk):
        _ensure_public()
        tenant = get_object_or_404(Tenant.objects.select_related("company"), pk=pk)
        try:
            admin_users = self._admin_payload(tenant)
        except Exception as exc:
            logger.warning("Failed to read tenant admins for %s: %s", tenant.schema_name, exc)
            admin_users = []

        return Response({
            "tenant_id": str(tenant.id),
            "tenant_subdomain": tenant.subdomain,
            "company_email": tenant.company.email if tenant.company else "",
            "admin_users": admin_users,
        })

    def patch(self, request, pk):
        _ensure_public()
        tenant = get_object_or_404(Tenant.objects.select_related("company"), pk=pk)

        try:
            company_email = self._clean_email(request.data.get("company_email"), "company_email")
            tenant_admin_email = self._clean_email(
                request.data.get("tenant_admin_email") or request.data.get("login_email"),
                "tenant_admin_email",
            )
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        user_id = request.data.get("user_id")
        if not company_email and not tenant_admin_email:
            return Response(
                {"detail": "Provide company_email or tenant_admin_email."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if company_email and Company.objects.filter(email__iexact=company_email).exclude(pk=tenant.company_id).exists():
            return Response(
                {"detail": "Another company already uses this email."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            with schema_context(tenant.schema_name):
                target_user = None
                if tenant_admin_email:
                    if user_id:
                        target_user = User.objects.filter(pk=user_id, role__in=self.admin_roles).first()
                    if not target_user:
                        target_user = (
                            User.objects.filter(role__in=self.admin_roles)
                            .order_by("-is_superuser", "id")
                            .first()
                        )
                    if not target_user:
                        return Response(
                            {"detail": "No tenant admin user was found to update."},
                            status=status.HTTP_400_BAD_REQUEST,
                        )
                    if User.objects.filter(email__iexact=tenant_admin_email).exclude(pk=target_user.pk).exists():
                        return Response(
                            {"detail": "Another tenant user already uses this login email."},
                            status=status.HTTP_400_BAD_REQUEST,
                        )
        except Exception as exc:
            logger.exception("Failed validating tenant admin email for %s", tenant.schema_name)
            return Response(
                {"detail": f"Could not inspect tenant users: {exc}"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        changes = {}
        with transaction.atomic():
            if company_email and tenant.company and (tenant.company.email or "").lower() != company_email:
                changes["company_email"] = {"from": tenant.company.email, "to": company_email}
                tenant.company.email = company_email
                tenant.company.save(update_fields=["email", "updated_at"])

            if tenant_admin_email:
                with schema_context(tenant.schema_name):
                    target_user = None
                    if user_id:
                        target_user = User.objects.filter(pk=user_id, role__in=self.admin_roles).first()
                    if not target_user:
                        target_user = (
                            User.objects.filter(role__in=self.admin_roles)
                            .order_by("-is_superuser", "id")
                            .first()
                        )
                    old_email = target_user.email
                    if (old_email or "").lower() != tenant_admin_email:
                        changes["tenant_admin_email"] = {"from": old_email, "to": tenant_admin_email}
                        target_user.email = tenant_admin_email
                        target_user.is_verified = True
                        target_user.save(update_fields=["email", "is_verified"])

        _ensure_public()
        if changes:
            _log_action(
                request.user,
                "update",
                "TenantSupportEmail",
                object_repr=tenant.subdomain,
                object_id=tenant.id,
                changes=changes,
                request=request,
            )
            _invalidate_dashboard_caches()

        tenant.refresh_from_db()
        data = TenantDetailSerializer(tenant).data
        data["support_email_info"] = {
            "company_email": tenant.company.email if tenant.company else "",
            "admin_users": self._admin_payload(tenant),
        }
        data["detail"] = "Tenant support email details updated."
        return Response(data)


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  PLANS (NetilyPlan CRUD)
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━


class PlanListView(APIView):
    permission_classes = SUPERADMIN_PERMS

    def get(self, request):
        _ensure_public()
        try:
            from apps.subscriptions.models import NetilyPlan, CompanySubscription
            plans = NetilyPlan.objects.all().order_by("sort_order", "price_monthly")
            data = []
            for p in plans:
                d = NetilyPlanSerializer(p).data
                d["subscriber_count"] = CompanySubscription.objects.filter(plan=p).count()
                data.append(d)
            return Response(data)
        except Exception as e:
            return Response({"detail": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    def post(self, request):
        _ensure_public()
        try:
            from apps.subscriptions.models import NetilyPlan
            ser = NetilyPlanSerializer(data=request.data)
            ser.is_valid(raise_exception=True)
            plan = NetilyPlan.objects.create(**ser.validated_data)
            _log_action(request.user, "create", "NetilyPlan", plan.name, plan.id, request=request)
            return Response(NetilyPlanSerializer(plan).data, status=status.HTTP_201_CREATED)
        except Exception as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)


class PlanDetailView(APIView):
    permission_classes = SUPERADMIN_PERMS

    def patch(self, request, pk):
        _ensure_public()
        try:
            from apps.subscriptions.models import NetilyPlan
            plan = NetilyPlan.objects.get(pk=pk)
        except Exception:
            return Response({"detail": "Plan not found"}, status=status.HTTP_404_NOT_FOUND)

        if request.data.get("is_selfie_activation_plan") is True:
            NetilyPlan.objects.exclude(pk=plan.pk).filter(is_selfie_activation_plan=True).update(is_selfie_activation_plan=False)
        for field, value in request.data.items():
            if hasattr(plan, field) and field not in ("id", "created_at"):
                setattr(plan, field, value)
        plan.save()
        _log_action(request.user, "update", "NetilyPlan", plan.name, plan.id, request=request)
        return Response(NetilyPlanSerializer(plan).data)

    def delete(self, request, pk):
        _ensure_public()
        try:
            from apps.subscriptions.models import NetilyPlan
            plan = NetilyPlan.objects.get(pk=pk)
        except Exception:
            return Response({"detail": "Plan not found"}, status=status.HTTP_404_NOT_FOUND)

        name = plan.name
        plan.delete()
        _log_action(request.user, "delete", "NetilyPlan", name, pk, request=request)
        return Response(status=status.HTTP_204_NO_CONTENT)


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  USERS  (cross-tenant, public schema)
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━


class UserListView(ListAPIView):
    permission_classes = SUPERADMIN_PERMS
    serializer_class = UserListSerializer

    def get_queryset(self):
        _ensure_public()
        qs = User.objects.exclude(pk=self.request.user.pk)

        search = self.request.query_params.get("search")
        if search:
            qs = qs.filter(
                Q(email__icontains=search)
                | Q(first_name__icontains=search)
                | Q(last_name__icontains=search)
                | Q(phone_number__icontains=search)
            )

        role = self.request.query_params.get("role")
        if role:
            qs = qs.filter(role=role)

        tenant = self.request.query_params.get("tenant")
        if tenant:
            qs = qs.filter(tenant_subdomain=tenant)

        is_active = self.request.query_params.get("is_active")
        if is_active is not None:
            qs = qs.filter(is_active=is_active.lower() == "true")

        ordering = self.request.query_params.get("ordering", "-date_joined")
        qs = qs.order_by(ordering)
        return qs


class UserDetailView(APIView):
    permission_classes = SUPERADMIN_PERMS

    def get(self, request, pk):
        _ensure_public()
        try:
            user = User.objects.get(pk=pk)
        except User.DoesNotExist:
            return Response({"detail": "User not found"}, status=status.HTTP_404_NOT_FOUND)
        return Response(UserDetailSerializer(user).data)

    def patch(self, request, pk):
        _ensure_public()
        try:
            user = User.objects.get(pk=pk)
        except User.DoesNotExist:
            return Response({"detail": "User not found"}, status=status.HTTP_404_NOT_FOUND)

        allowed = {"is_active", "role", "first_name", "last_name", "phone_number", "is_verified"}
        changes = {}
        for field in allowed:
            if field in request.data:
                old = getattr(user, field)
                setattr(user, field, request.data[field])
                changes[field] = {"old": str(old), "new": str(request.data[field])}
        user.save()

        _log_action(request.user, "update", "User", user.email, user.id, changes, request)
        return Response(UserDetailSerializer(user).data)


class UserDeactivateView(APIView):
    permission_classes = SUPERADMIN_PERMS

    def post(self, request, pk):
        _ensure_public()
        try:
            user = User.objects.get(pk=pk)
        except User.DoesNotExist:
            return Response({"detail": "User not found"}, status=status.HTTP_404_NOT_FOUND)

        if user.pk == request.user.pk:
            return Response(
                {"detail": "You cannot deactivate your own account."},
                status=status.HTTP_403_FORBIDDEN,
            )
        if user.is_superuser:
            return Response(
                {"detail": "Cannot deactivate a superadmin account."},
                status=status.HTTP_403_FORBIDDEN,
            )

        user.is_active = False
        user.save(update_fields=["is_active"])
        _log_action(request.user, "update", "User", user.email, user.id,
                     {"action": "deactivate"}, request)
        return Response({"detail": f"User {user.email} deactivated."})


class UserActivateView(APIView):
    permission_classes = SUPERADMIN_PERMS

    def post(self, request, pk):
        _ensure_public()
        try:
            user = User.objects.get(pk=pk)
        except User.DoesNotExist:
            return Response({"detail": "User not found"}, status=status.HTTP_404_NOT_FOUND)

        user.is_active = True
        user.save(update_fields=["is_active"])
        _log_action(request.user, "update", "User", user.email, user.id,
                     {"action": "activate"}, request)
        return Response({"detail": f"User {user.email} activated."})


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  PAYMENTS  (public schema — subscriptions)
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━


class PaymentListView(APIView):
    """List payments across the platform.

    Query params:
        source: 'platform' | 'tenant' | 'all' (default: 'all')
        status: filter by payment status
        search: search company name / receipt
        page, page_size: pagination
    """
    permission_classes = SUPERADMIN_PERMS

    def get(self, request):
        _ensure_public()
        source = request.query_params.get("source", "all")
        status_filter = request.query_params.get("status")
        search = request.query_params.get("search", "")
        page = int(request.query_params.get("page", 1))
        page_size = int(request.query_params.get("page_size", PAGE_SIZE))

        results = []

        if source in ("all", "platform"):
            results.extend(self._get_platform_payments(status_filter, search))

        if source in ("all", "tenant"):
            results.extend(self._get_tenant_payments(status_filter, search))

        results.sort(key=lambda x: x["created_at"], reverse=True)

        total = len(results)
        start = (page - 1) * page_size
        end = start + page_size

        return Response({
            "count": total,
            "page": page,
            "page_size": page_size,
            "results": results[start:end],
        })

    def _get_platform_payments(self, status_filter, search):
        data = []
        try:
            from apps.subscriptions.models import SubscriptionPayment
            qs = SubscriptionPayment.objects.select_related(
                "subscription", "subscription__company", "subscription__plan"
            ).order_by("-created_at")

            if status_filter:
                qs = qs.filter(status=status_filter.lower())
            if search:
                qs = qs.filter(
                    Q(subscription__company__name__icontains=search)
                    | Q(mpesa_receipt__icontains=search)
                    | Q(bank_reference__icontains=search)
                    | Q(payhero_reference__icontains=search)
                )

            for p in qs[:200]:
                ref = p.mpesa_receipt or p.payhero_reference or p.bank_reference or ""
                company_name = "—"
                plan_name = ""
                if p.subscription:
                    if p.subscription.company:
                        company_name = p.subscription.company.name
                    if p.subscription.plan:
                        plan_name = p.subscription.plan.name

                data.append({
                    "id": str(p.id),
                    "source": "platform",
                    "company_name": company_name,
                    "plan_name": plan_name,
                    "customer_name": "",
                    "amount": str(p.amount),
                    "currency": p.currency,
                    "status": p.status,
                    "payment_method": p.payment_method or "",
                    "service_type": "subscription",
                    "reference": ref,
                    "created_at": p.created_at.isoformat(),
                })
        except Exception as e:
            logger.exception("PaymentListView platform error: %s", e)
        return data

    def _get_tenant_payments(self, status_filter, search):
        data = []
        try:
            tenants = (
                Tenant.objects.filter(status__in=["active", "trial"])
                .exclude(schema_name__in=PROTECTED_SCHEMAS)
                .select_related("company")
            )

            for tenant in tenants:
                schema = tenant.schema_name
                company_name = tenant.company.name if tenant.company else tenant.subdomain

                where_clauses = []
                params = []

                if status_filter:
                    where_clauses.append("p.status = %s")
                    params.append(status_filter.upper())
                if search:
                    where_clauses.append(
                        "(p.payer_name ILIKE %s OR p.mpesa_receipt ILIKE %s OR p.payment_reference ILIKE %s)"
                    )
                    s = f"%{search}%"
                    params.extend([s, s, s])

                where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""

                try:
                    with connection.cursor() as cur:
                        cur.execute(f'SET search_path TO "{schema}"')
                        cur.execute(
                            'SELECT p.id, p.amount, p.status, p.mpesa_receipt, '
                            'p.payment_reference, p.payer_name, p.payment_date, '
                            'p.currency, '
                            'CASE WHEN p.hotspot_session_id IS NOT NULL '
                            "  THEN 'hotspot' "
                            '  WHEN p.customer_id IS NOT NULL '
                            "  THEN 'pppoe' "
                            "  ELSE 'other' END AS service_type "
                            'FROM billing_payment p '
                            f'{where_sql} '
                            'ORDER BY p.payment_date DESC LIMIT 100',
                            params,
                        )
                        for row in cur.fetchall():
                            data.append({
                                "id": str(row[0]),
                                "source": "tenant",
                                "company_name": company_name,
                                "plan_name": "",
                                "customer_name": row[5] or "",
                                "amount": str(row[1]),
                                "currency": row[7] or "KES",
                                "status": (row[2] or "").lower(),
                                "payment_method": "M-Pesa",
                                "service_type": row[8],
                                "reference": row[3] or row[4] or "",
                                "created_at": row[6].isoformat() if row[6] else "",
                            })
                except Exception as exc:
                    logger.warning("PaymentList tenant error for %s: %s", schema, exc)
        except Exception as e:
            logger.exception("PaymentListView tenant error: %s", e)
        return data


def _sms_topup_schemas():
    """Every tenant schema that can hold SMS top-ups (the same set Financial reports reads)."""
    return list(
        Tenant.objects.exclude(schema_name__in=PROTECTED_SCHEMAS).values_list("schema_name", flat=True)
    )


# Completed SMS top-ups are money tenants pay Netily, so they count as Netily
# revenue next to subscriptions, as they do in Financial reports.
_SMS_SUMMARY_SQL = (
    "SELECT COALESCE(SUM(amount_paid),0), "
    "COALESCE(SUM(amount_paid) FILTER (WHERE completed_at >= %s),0), "
    "COALESCE(SUM(amount_paid) FILTER (WHERE completed_at >= %s AND completed_at < %s),0) "
    "FROM \"{schema}\".messaging_smsunittopup "
    "WHERE status = 'completed' AND completed_at IS NOT NULL"
)
_SMS_MONTHLY_SQL = (
    "SELECT date_trunc('month', completed_at AT TIME ZONE %s), SUM(amount_paid), COUNT(*) "
    "FROM \"{schema}\".messaging_smsunittopup "
    "WHERE status = 'completed' AND completed_at >= %s GROUP BY 1"
)


class PaymentSummaryView(APIView):
    """Revenue summary for dashboard cards — includes platform + tenant revenue."""
    permission_classes = SUPERADMIN_PERMS

    def get(self, request):
        _ensure_public()
        cached = cache.get(PAYMENT_SUMMARY_CACHE_KEY)
        if cached is not None:
            return Response(cached)

        # Month boundaries in local (Nairobi) time, the same months the revenue chart uses.
        now = timezone.localtime()
        month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        last_month_start = (month_start - timedelta(days=1)).replace(day=1)

        platform_total = Decimal("0.00")
        platform_this_month = Decimal("0.00")
        platform_last_month = Decimal("0.00")
        try:
            from apps.subscriptions.models import SubscriptionPayment
            # Date platform revenue by when it was paid; manual payments are often
            # recorded days after the money arrived.
            agg = SubscriptionPayment.objects.filter(status="completed").annotate(
                paid_on=Coalesce("completed_at", "created_at"),
            ).aggregate(
                total=Sum("amount"),
                this_month=Sum("amount", filter=Q(paid_on__gte=month_start)),
                last_month=Sum("amount", filter=Q(paid_on__gte=last_month_start, paid_on__lt=month_start)),
            )
            platform_total = agg["total"] or Decimal("0.00")
            platform_this_month = agg["this_month"] or Decimal("0.00")
            platform_last_month = agg["last_month"] or Decimal("0.00")
        except Exception:
            logger.exception("PaymentSummary platform aggregate failed")

        sms_total = sms_this_month = sms_last_month = Decimal("0.00")
        try:
            sms_rows = run_across_schemas(
                _SMS_SUMMARY_SQL, _sms_topup_schemas(),
                params=(month_start, last_month_start, month_start),
            )
            sms_total = sum((Decimal(str(r[0])) for r in sms_rows), Decimal("0.00"))
            sms_this_month = sum((Decimal(str(r[1])) for r in sms_rows), Decimal("0.00"))
            sms_last_month = sum((Decimal(str(r[2])) for r in sms_rows), Decimal("0.00"))
        except Exception:
            logger.exception("PaymentSummary SMS aggregate failed")

        subs_total, subs_this_month, subs_last_month = platform_total, platform_this_month, platform_last_month
        platform_total = subs_total + sms_total
        platform_this_month = subs_this_month + sms_this_month
        platform_last_month = subs_last_month + sms_last_month

        schemas = list(
            Tenant.objects.filter(status__in=["active", "trial"])
            .exclude(schema_name__in=PROTECTED_SCHEMAS)
            .values_list("schema_name", flat=True)
        )

        tenant_total = Decimal("0.00")
        tenant_this_month = Decimal("0.00")
        tenant_last_month = Decimal("0.00")
        if schemas:
            try:
                rows = run_across_schemas(
                    'SELECT COALESCE(SUM(amount),0), '
                    'COALESCE(SUM(amount) FILTER (WHERE payment_date >= %s),0), '
                    'COALESCE(SUM(amount) FILTER (WHERE payment_date >= %s AND payment_date < %s),0) '
                    "FROM \"{schema}\".billing_payment WHERE status = 'COMPLETED'",
                    schemas,
                    params=(month_start, last_month_start, month_start),
                )
                tenant_total = sum((Decimal(str(r[0])) for r in rows), Decimal("0.00"))
                tenant_this_month = sum((Decimal(str(r[1])) for r in rows), Decimal("0.00"))
                tenant_last_month = sum((Decimal(str(r[2])) for r in rows), Decimal("0.00"))
            except Exception:
                logger.exception("PaymentSummary tenant aggregate failed")

        combined_last = platform_last_month + tenant_last_month
        combined_this = platform_this_month + tenant_this_month
        pct_change = 0.0
        if combined_last > 0:
            pct_change = round(float((combined_this - combined_last) / combined_last * 100), 1)

        data = {
            "total_revenue": float(platform_total + tenant_total),
            "this_month": float(combined_this),
            "last_month": float(combined_last),
            "pct_change": pct_change,
            "tenant_total_revenue": float(tenant_total),
            "tenant_this_month": float(tenant_this_month),
            "combined_total": float(platform_total + tenant_total),
            "combined_this_month": float(combined_this),
            # Netily's own revenue (subscriptions + SMS top-ups), without
            # tenants' customer payments.
            "platform_total": float(platform_total),
            "platform_this_month": float(platform_this_month),
            "platform_last_month": float(platform_last_month),
            "platform_pct_change": (
                round(float((platform_this_month - platform_last_month) / platform_last_month * 100), 1)
                if platform_last_month > 0 else None
            ),
            "platform_subscriptions_total": float(subs_total),
            "platform_subscriptions_this_month": float(subs_this_month),
            "platform_subscriptions_last_month": float(subs_last_month),
            "platform_sms_total": float(sms_total),
            "platform_sms_this_month": float(sms_this_month),
            "platform_sms_last_month": float(sms_last_month),
            "currency": "KES",
        }
        cache.set(PAYMENT_SUMMARY_CACHE_KEY, data, 300)
        return Response(data)


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  ANALYTICS
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━


class RevenueTrendView(APIView):
    """Monthly revenue for last N months."""
    permission_classes = SUPERADMIN_PERMS

    def get(self, request):
        _ensure_public()
        try:
            months = max(1, min(int(request.query_params.get("months", 12)), 36))
        except (TypeError, ValueError):
            months = 12
        key = REV_TREND_CACHE_KEY_TMPL.format(months=months)
        cached = cache.get(key)
        if cached is not None:
            return Response(cached)

        today = timezone.localdate()
        keys = []
        y, m = today.year, today.month
        for i in range(months - 1, -1, -1):
            mm, yy = m - i, y
            while mm <= 0:
                mm += 12
                yy -= 1
            keys.append((yy, mm))

        start = timezone.make_aware(datetime(keys[0][0], keys[0][1], 1))
        data_map = {}
        sms_map = {}
        try:
            from apps.subscriptions.models import SubscriptionPayment
            for r in (SubscriptionPayment.objects
                      .annotate(paid_on=Coalesce("completed_at", "created_at"))
                      .filter(status="completed", paid_on__gte=start)
                      .annotate(mo=TruncMonth("paid_on"))
                      .values("mo")
                      .annotate(revenue=Sum("amount"), count=Count("id"))):
                data_map[(r["mo"].year, r["mo"].month)] = r
        except Exception:
            logger.exception("RevenueTrend failed")
        try:
            tz_name = timezone.get_current_timezone_name()
            for mo, amount, count in run_across_schemas(
                _SMS_MONTHLY_SQL, _sms_topup_schemas(), params=(tz_name, start),
            ):
                if mo is None:
                    continue
                prev = sms_map.get((mo.year, mo.month), (Decimal("0"), 0))
                sms_map[(mo.year, mo.month)] = (prev[0] + Decimal(str(amount or 0)), prev[1] + int(count or 0))
        except Exception:
            logger.exception("RevenueTrend SMS failed")

        data = []
        for yy, mm in keys:
            subs = float(data_map.get((yy, mm), {}).get("revenue") or 0)
            sms_amount, sms_count = sms_map.get((yy, mm), (Decimal("0"), 0))
            data.append({
                "month": f"{yy}-{mm:02d}",
                # "revenue"/"count" stay subscription-only for existing consumers.
                "revenue": subs,
                "count": data_map.get((yy, mm), {}).get("count") or 0,
                "sms": float(sms_amount),
                "sms_count": sms_count,
                "total": subs + float(sms_amount),
            })
        cache.set(key, data, 300)
        return Response(data)


class TenantGrowthView(APIView):
    """New tenants per month over last 12 months."""
    permission_classes = SUPERADMIN_PERMS

    def get(self, request):
        _ensure_public()
        try:
            months = max(1, min(int(request.query_params.get("months", 12)), 36))
        except (TypeError, ValueError):
            months = 12
        today = timezone.localdate()
        keys = []
        for offset in range(months - 1, -1, -1):
            index = today.year * 12 + today.month - 1 - offset
            keys.append((index // 12, index % 12 + 1))
        data = []
        start = timezone.make_aware(datetime(keys[0][0], keys[0][1], 1))
        counts = {
            (row["month"].year, row["month"].month): row["total"]
            for row in Tenant.objects.filter(created_at__gte=start)
            .annotate(month=TruncMonth("created_at"))
            .values("month")
            .annotate(total=Count("id"))
        }
        cumulative = Tenant.objects.filter(created_at__lt=start).count()
        for year, month in keys:
            added = counts.get((year, month), 0)
            cumulative += added
            data.append({"month": f"{year}-{month:02d}", "new_tenants": added, "cumulative": cumulative})

        return Response(data)


class ChurnView(APIView):
    """Churn metrics."""
    permission_classes = SUPERADMIN_PERMS

    def get(self, request):
        _ensure_public()
        tenant_counts = Tenant.objects.aggregate(
            total=Count("id"),
            active=Count("id", filter=Q(status="active")),
            trial=Count("id", filter=Q(status="trial")),
            suspended=Count("id", filter=Q(status="suspended")),
            cancelled=Count("id", filter=Q(status="cancelled")),
        )
        total = tenant_counts["total"] or 0
        active = tenant_counts["active"] or 0
        trial = tenant_counts["trial"] or 0
        suspended = tenant_counts["suspended"] or 0
        cancelled = tenant_counts["cancelled"] or 0
        churn_rate = round(((suspended + cancelled) / total * 100), 2) if total > 0 else 0

        try:
            from apps.subscriptions.models import CompanySubscription
            total_trials = CompanySubscription.objects.filter(is_trial=True).count()
            converted = CompanySubscription.objects.filter(
                converted_from_trial_at__isnull=False
            ).count()
            converted += CompanySubscription.objects.filter(
                is_trial=False, status="active"
            ).count()
            conversion_rate = round((converted / max(total_trials + converted, 1)) * 100, 1)
        except Exception:
            total_trials = trial
            converted = 0
            conversion_rate = 0

        return Response({
            "total": total,
            "active": active,
            "trial": trial,
            "suspended": suspended,
            "cancelled": cancelled,
            "churn_rate": churn_rate,
            "total_trials": total_trials,
            "converted": converted,
            "conversion_rate": conversion_rate,
        })


class PlanDistributionView(APIView):
    """Tenants/subscriptions per plan."""
    permission_classes = SUPERADMIN_PERMS

    def get(self, request):
        _ensure_public()
        try:
            from apps.subscriptions.models import NetilyPlan, CompanySubscription
            plans = list(NetilyPlan.objects.all().order_by("sort_order"))
            grouped = {}
            for row in CompanySubscription.objects.values(
                "plan_id", "billing_period", "plan__is_metered"
            ).annotate(
                subscriber_count=Count("id"),
                active_count=Count("id", filter=Q(status="active", is_trial=False)),
                trial_count=Count("id", filter=Q(is_trial=True)),
            ):
                grouped.setdefault(row["plan_id"], []).append(row)
            data = []
            for plan in plans:
                stats = grouped.get(plan.id, [])
                price = plan.price_monthly or 0
                subscriber_count = sum(row["subscriber_count"] or 0 for row in stats)
                active_count = sum(row["active_count"] or 0 for row in stats)
                trial_count = sum(row["trial_count"] or 0 for row in stats)
                monthly_revenue = 0
                for row in stats:
                    count = row["active_count"] or 0
                    if row["plan__is_metered"]:
                        monthly_price = plan.base_license_fee or 0
                    elif row["billing_period"] == "yearly":
                        monthly_price = (plan.price_yearly or 0) / 12
                    else:
                        monthly_price = plan.price_monthly or 0
                    monthly_revenue += monthly_price * count
                data.append({
                    "plan_name": plan.name,
                    "plan_code": plan.code,
                    "subscriber_count": subscriber_count,
                    "active_count": active_count,
                    "trial_count": trial_count,
                    "monthly_revenue": float(monthly_revenue),
                    "price_monthly": float(price),
                })
            return Response(data)
        except Exception:
            return Response([])


class TopTenantsView(APIView):
    """Top tenants by revenue or customer count."""
    permission_classes = SUPERADMIN_PERMS

    def get(self, request):
        _ensure_public()
        metric = request.query_params.get("metric", "revenue")  # revenue | customers
        limit = int(request.query_params.get("limit", 10))

        if metric == "revenue":
            tenants = (
                Tenant.objects
                .select_related("company")
                .filter(status__in=["active", "trial"])
                .order_by("-monthly_rate")[:limit]
            )
            data = [
                {
                    "id": str(t.id),
                    "subdomain": t.subdomain,
                    "company_name": t.company.name,
                    "value": float(t.monthly_rate),
                    "metric": "monthly_rate",
                    "status": t.status,
                }
                for t in tenants
            ]
        else:
            tenants = Tenant.objects.select_related("company").filter(
                status__in=["active", "trial"]
            )
            scored = []
            for t in tenants:
                try:
                    with connection.cursor() as cur:
                        cur.execute(
                            f'SELECT COUNT(*) FROM "{t.schema_name}"."customers_customer"'
                        )
                        count = cur.fetchone()[0]
                except Exception:
                    count = 0
                scored.append({
                    "id": str(t.id),
                    "subdomain": t.subdomain,
                    "company_name": t.company.name,
                    "value": count,
                    "metric": "customers",
                    "status": t.status,
                })
            scored.sort(key=lambda x: x["value"], reverse=True)
            data = scored[:limit]

        return Response(data)


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  PER-TENANT STATS (cross-schema peek)
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━


class TenantStatsView(APIView):
    """Comprehensive cross-schema peek into a tenant's data."""
    permission_classes = SUPERADMIN_PERMS

    def get(self, request, pk):
        _ensure_public()
        try:
            tenant = Tenant.objects.select_related("company").get(pk=pk)
        except Tenant.DoesNotExist:
            return Response({"detail": "Tenant not found"}, status=status.HTTP_404_NOT_FOUND)

        schema = tenant.schema_name
        result = {
            "tenant_id": str(tenant.id),
            "subdomain": tenant.subdomain,
            "company_name": tenant.company.name,
        }

        from apps.subscriptions.models import BillingCycle

        metered_stats = {
            "is_metered": False,
            "pppoe_clients": 0,
            "hotspot_revenue": 0.0,
            "estimated_total": 0.0,
            "cycle_end": None
        }

        try:
            active_cycle = BillingCycle.objects.filter(tenant=tenant, status='active').first()

            if active_cycle and active_cycle.subscription and active_cycle.subscription.plan:
                metered_stats.update({
                    "is_metered": active_cycle.subscription.plan.is_metered,
                    "pppoe_clients": active_cycle.calculate_total_pppoe(),
                    "hotspot_revenue": float(active_cycle.hotspot_revenue_accumulated),
                    "estimated_total": float(active_cycle.calculate_total_charge()),
                    "cycle_end": active_cycle.end_date.isoformat() if active_cycle.end_date else None
                })
        except Exception as e:
            logger.warning(f"Could not fetch metered billing stats for tenant {tenant.subdomain}: {e}")

        result["metered_usage"] = metered_stats

        count_tables = {
            "customers": "customers_customer",
            "routers": "network_router",
            "invoices": "billing_invoice",
            "payments": "billing_payment",
            "tickets": "support_supportticket",
            "staff": "staff_employee",
            "pppoe_users": "network_pppoeuser",
            "hotspot_users": "network_hotspotuser",
            "ip_addresses": "network_ipaddress",
            "subnets": "network_subnet",
            "equipment_items": "inventory_equipmentitem",
            "plans": "billing_plan",
            "bandwidth_profiles": "bandwidth_bandwidthprofile",
            "olt_devices": "network_oltdevice",
            "support_tickets_open": None,
        }
        for label, table in count_tables.items():
            if table is None:
                continue
            try:
                with connection.cursor() as cur:
                    cur.execute(f'SELECT COUNT(*) FROM "{schema}"."{table}"')
                    result[label] = cur.fetchone()[0]
            except Exception:
                result[label] = 0

        try:
            with connection.cursor() as cur:
                cur.execute(
                    f"SELECT COUNT(*) FROM \"{schema}\".\"support_supportticket\" "
                    f"WHERE status IN ('open', 'in_progress', 'pending')"
                )
                result["support_tickets_open"] = cur.fetchone()[0]
        except Exception:
            result["support_tickets_open"] = 0

        try:
            with connection.cursor() as cur:
                cur.execute(f"SELECT status, COUNT(*) FROM \"{schema}\".\"network_router\" GROUP BY status")
                router_status = {}
                for row in cur.fetchall():
                    router_status[row[0]] = row[1]
                result["routers_online"] = router_status.get("online", 0)
                result["routers_offline"] = router_status.get("offline", 0)
        except Exception:
            result["routers_online"] = 0
            result["routers_offline"] = 0

        try:
            with connection.cursor() as cur:
                cur.execute(f"SELECT COUNT(*) FROM \"{schema}\".\"network_pppoeuser\" WHERE status = 'active'")
                result["pppoe_active"] = cur.fetchone()[0]
        except Exception:
            result["pppoe_active"] = 0

        try:
            with connection.cursor() as cur:
                cur.execute(f"SELECT COUNT(*) FROM \"{schema}\".\"network_hotspotuser\" WHERE status = 'active'")
                result["hotspot_active"] = cur.fetchone()[0]
        except Exception:
            result["hotspot_active"] = 0

        try:
            with connection.cursor() as cur:
                cur.execute(
                    f"SELECT COALESCE(SUM(amount), 0) FROM \"{schema}\".\"billing_payment\" WHERE status = 'COMPLETED'"
                )
                result["tenant_revenue"] = float(cur.fetchone()[0])
        except Exception:
            result["tenant_revenue"] = 0

        try:
            with connection.cursor() as cur:
                cur.execute(f"SELECT status, COUNT(*) FROM \"{schema}\".\"customers_customer\" GROUP BY status")
                customer_status = {}
                for row in cur.fetchall():
                    customer_status[row[0]] = row[1]
                result["customers_active"] = customer_status.get("ACTIVE", 0)
                result["customers_suspended"] = customer_status.get("SUSPENDED", 0)
                result["customers_pending"] = customer_status.get("PENDING", 0)
        except Exception:
            result["customers_active"] = 0
            result["customers_suspended"] = 0
            result["customers_pending"] = 0

        try:
            with connection.cursor() as cur:
                cur.execute(f"SELECT status, COUNT(*) FROM \"{schema}\".\"inventory_equipmentitem\" GROUP BY status")
                equip_status = {}
                for row in cur.fetchall():
                    equip_status[row[0]] = row[1]
                result["equipment_in_stock"] = equip_status.get("in_stock", 0)
                result["equipment_in_use"] = equip_status.get("in_use", 0)
                result["equipment_faulty"] = equip_status.get("faulty", 0)
        except Exception:
            result["equipment_in_stock"] = 0
            result["equipment_in_use"] = 0
            result["equipment_faulty"] = 0

        return Response(result)


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  AUDIT LOG
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━


class AuditLogView(APIView):
    """Real audit log from AuditLog model."""
    permission_classes = SUPERADMIN_PERMS

    def get(self, request):
        _ensure_public()
        page = int(request.query_params.get("page", 1))
        page_size = int(request.query_params.get("page_size", PAGE_SIZE))

        qs = AuditLog.objects.select_related("user").order_by("-timestamp")

        action = request.query_params.get("action")
        if action:
            qs = qs.filter(action=action)

        model = request.query_params.get("model")
        if model:
            qs = qs.filter(model_name__icontains=model)

        search = request.query_params.get("search")
        if search:
            qs = qs.filter(
                Q(user__email__icontains=search)
                | Q(object_repr__icontains=search)
                | Q(model_name__icontains=search)
            )

        total = qs.count()
        start = (page - 1) * page_size
        logs = qs[start:start + page_size]

        data = []
        for log in logs:
            data.append({
                "id": str(log.id),
                "timestamp": log.timestamp.isoformat(),
                "actor_email": log.user.email if log.user else "System",
                "action": log.action,
                "model_name": log.model_name,
                "object_repr": log.object_repr,
                "ip_address": log.ip_address,
                "changes": log.changes,
            })

        return Response({
            "count": total,
            "page": page,
            "page_size": page_size,
            "results": data,
        })


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  ACTIVITY (recent logins, tenant changes)
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━


class ActivityView(APIView):
    permission_classes = SUPERADMIN_PERMS

    def get(self, request):
        _ensure_public()
        limit = int(request.query_params.get("limit", 30))

        recent_logins = (
            User.objects
            .filter(last_login__isnull=False)
            .order_by("-last_login")[:limit]
            .values("email", "last_login", "role", "tenant_subdomain")
        )

        recent_tenants = (
            Tenant.objects
            .select_related("company")
            .order_by("-created_at")[:limit]
        )

        activity = []
        for u in recent_logins:
            activity.append({
                "type": "login",
                "timestamp": u["last_login"].isoformat() if u["last_login"] else None,
                "actor": u["email"],
                "detail": f"Logged in ({u['role']})",
                "target": u["tenant_subdomain"] or "—",
                "tenant": u["tenant_subdomain"] or "—",
            })
        for t in recent_tenants:
            activity.append({
                "type": "tenant_created",
                "timestamp": t.created_at.isoformat() if t.created_at else None,
                "actor": t.company.email,
                "detail": f"Tenant '{t.subdomain}' created ({t.status})",
                "target": t.subdomain,
                "tenant": t.subdomain,
            })

        activity.sort(key=lambda x: x.get("timestamp") or "", reverse=True)
        return Response(activity[:limit])


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  SETTINGS (GlobalSystemSettings)
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━


class SettingsView(APIView):
    """Platform-level settings (automation, notifications, billing)."""
    permission_classes = SUPERADMIN_PERMS

    def get(self, request):
        _ensure_public()
        settings_obj = GlobalSystemSettings.get_solo()
        fields = [
            "auto_renew", "auto_expiry", "auto_notifications",
            "auto_backup", "auto_reports", "grace_period",
            "backup_frequency", "report_frequency",
            "email_enabled", "sms_enabled", "payment_notifications",
            "expiry_notifications", "system_alerts", "marketing_emails",
            "admin_email", "sms_gateway",
        ]
        data = {}
        for f in fields:
            data[f] = getattr(settings_obj, f, None)
        return Response(data)

    def patch(self, request):
        _ensure_public()
        settings_obj = GlobalSystemSettings.get_solo()
        blocked = {
            "id", "primary_server", "primary_port", "primary_secret",
            "secondary_server", "secondary_port", "secondary_secret",
            "accounting_port", "timeout", "retries",
        }
        changes = {}
        for key, value in request.data.items():
            if key in blocked:
                continue
            if hasattr(settings_obj, key) and key != "id":
                old = getattr(settings_obj, key)
                setattr(settings_obj, key, value)
                changes[key] = {"old": str(old), "new": str(value)}
        settings_obj.save()

        _log_action(request.user, "update", "GlobalSystemSettings",
                     "Global Settings", 1, changes, request)
        return Response({"detail": "Settings updated"})


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  EXPORT (CSV downloads)
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━


class ExportTenantsView(APIView):
    permission_classes = SUPERADMIN_PERMS

    def get(self, request):
        _ensure_public()
        tenants = Tenant.objects.select_related("company").order_by("-created_at")

        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow([
            "Subdomain", "Company", "Email", "Phone", "Status",
            "Plan", "MRR", "Billing Cycle", "Expiry", "Max Users",
            "Max Customers", "Created",
        ])
        for t in tenants:
            writer.writerow([
                t.subdomain, t.company.name, t.company.email, t.company.phone_number,
                t.status, t.company.subscription_plan, t.monthly_rate,
                t.billing_cycle, t.subscription_expiry, t.max_users,
                t.max_customers, t.created_at.strftime("%Y-%m-%d"),
            ])

        _log_action(request.user, "export", "Tenant", "CSV Export", request=request)

        resp = HttpResponse(buf.getvalue(), content_type="text/csv")
        resp["Content-Disposition"] = 'attachment; filename="tenants_export.csv"'
        return resp


class ExportUsersView(APIView):
    permission_classes = SUPERADMIN_PERMS

    def get(self, request):
        _ensure_public()
        users = User.objects.all().order_by("-date_joined")

        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow([
            "Email", "First Name", "Last Name", "Phone", "Role",
            "Active", "Verified", "Company", "Tenant", "Joined",
        ])
        for u in users:
            writer.writerow([
                u.email, u.first_name, u.last_name, u.phone_number,
                u.role, u.is_active, u.is_verified,
                u.company_name, u.tenant_subdomain,
                u.date_joined.strftime("%Y-%m-%d"),
            ])

        _log_action(request.user, "export", "User", "CSV Export", request=request)

        resp = HttpResponse(buf.getvalue(), content_type="text/csv")
        resp["Content-Disposition"] = 'attachment; filename="users_export.csv"'
        return resp


class ExportPaymentsView(APIView):
    permission_classes = SUPERADMIN_PERMS

    def get(self, request):
        _ensure_public()
        try:
            from apps.subscriptions.models import SubscriptionPayment
            payments = SubscriptionPayment.objects.select_related(
                "subscription__company", "subscription__plan"
            ).order_by("-created_at")

            buf = io.StringIO()
            writer = csv.writer(buf)
            writer.writerow([
                "Reference", "Company", "Plan", "Amount", "Currency",
                "Method", "Status", "Date",
            ])
            for p in payments:
                ref = p.mpesa_receipt or p.payhero_reference or p.bank_reference or ""
                writer.writerow([
                    ref,
                    p.subscription.company.name if p.subscription and p.subscription.company else "",
                    p.subscription.plan.name if p.subscription and p.subscription.plan else "",
                    p.amount, p.currency, p.payment_method,
                    p.status, p.created_at.strftime("%Y-%m-%d %H:%M"),
                ])

            _log_action(request.user, "export", "SubscriptionPayment", "CSV Export", request=request)

            resp = HttpResponse(buf.getvalue(), content_type="text/csv")
            resp["Content-Disposition"] = 'attachment; filename="payments_export.csv"'
            return resp
        except Exception as e:
            return Response({"detail": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  PER-TENANT AUDIT LOG  (cross-schema peek)
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━


class TenantAuditLogView(APIView):
    """Audit log entries for a specific tenant's schema."""
    permission_classes = SUPERADMIN_PERMS

    def get(self, request, pk):
        _ensure_public()
        try:
            tenant = Tenant.objects.get(pk=pk)
        except Tenant.DoesNotExist:
            return Response({"detail": "Tenant not found"}, status=status.HTTP_404_NOT_FOUND)

        schema = tenant.schema_name
        page = int(request.query_params.get("page", 1))
        page_size = int(request.query_params.get("page_size", PAGE_SIZE))
        search = request.query_params.get("search", "")
        action_filter = request.query_params.get("action", "")

        offset = (page - 1) * page_size
        where_clauses = []
        params = []

        if search:
            where_clauses.append(
                "(al.object_repr ILIKE %s OR al.model_name ILIKE %s OR u.email ILIKE %s)"
            )
            s = f"%{search}%"
            params.extend([s, s, s])

        if action_filter:
            where_clauses.append("al.action = %s")
            params.append(action_filter)

        where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""

        try:
            with connection.cursor() as cur:
                cur.execute(
                    f'SELECT COUNT(*) FROM "{schema}"."core_auditlog" al '
                    f'LEFT JOIN "{schema}"."core_user" u ON al.user_id = u.id '
                    f'{where_sql}',
                    params,
                )
                total = cur.fetchone()[0]

                cur.execute(
                    f'SELECT al.id, al.timestamp, u.email, al.action, al.model_name, '
                    f'al.object_repr, al.ip_address, al.changes '
                    f'FROM "{schema}"."core_auditlog" al '
                    f'LEFT JOIN "{schema}"."core_user" u ON al.user_id = u.id '
                    f'{where_sql} '
                    f'ORDER BY al.timestamp DESC LIMIT %s OFFSET %s',
                    params + [page_size, offset],
                )
                rows = cur.fetchall()

            data = []
            for row in rows:
                data.append({
                    "id": str(row[0]),
                    "timestamp": row[1].isoformat() if row[1] else None,
                    "actor_email": row[2] or "System",
                    "action": row[3],
                    "model_name": row[4],
                    "object_repr": row[5],
                    "ip_address": row[6],
                    "changes": row[7],
                })

            return Response({
                "count": total,
                "page": page,
                "page_size": page_size,
                "results": data,
            })
        except Exception as e:
            logger.exception("TenantAuditLogView error for %s", schema)
            return Response({
                "count": 0, "page": 1, "page_size": page_size, "results": [],
                "error": str(e),
            })


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  PER-TENANT DETAILED DATA (cross-schema peek)
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━


class TenantNotificationContactsView(APIView):
    """Read-only list of a tenant's notification contacts (owner default + extras)."""
    permission_classes = SUPERADMIN_PERMS

    def get(self, request, pk):
        _ensure_public()
        tenant = Tenant.objects.filter(pk=pk).exclude(schema_name__in=PROTECTED_SCHEMAS).first()
        if not tenant:
            return Response({"detail": "Tenant not found"}, status=status.HTTP_404_NOT_FOUND)
        from apps.core.notification_contact_views import tenant_contact_payload
        return Response(tenant_contact_payload(tenant))


class TenantRoutersView(APIView):
    """List routers inside a tenant's schema."""
    permission_classes = SUPERADMIN_PERMS

    def get(self, request, pk):
        _ensure_public()
        try:
            tenant = Tenant.objects.get(pk=pk)
        except Tenant.DoesNotExist:
            return Response({"detail": "Tenant not found"}, status=status.HTTP_404_NOT_FOUND)

        schema = tenant.schema_name
        try:
            with connection.cursor() as cur:
                cur.execute(
                    f'SELECT id, name, ip_address, router_type, config_type, status, '
                    f'total_users, active_users, uptime, last_seen, location, '
                    f'enable_hotspot, enable_pppoe, routeros_version, model '
                    f'FROM "{schema}"."network_router" ORDER BY name'
                )
                columns = [
                    "id", "name", "ip_address", "router_type", "config_type",
                    "status", "total_users", "active_users", "uptime", "last_seen",
                    "location", "enable_hotspot", "enable_pppoe",
                    "routeros_version", "model",
                ]
                rows = cur.fetchall()

            data = []
            for row in rows:
                entry = {columns[i]: row[i] for i in range(len(columns))}
                entry["id"] = str(entry["id"])
                if entry.get("last_seen"):
                    entry["last_seen"] = entry["last_seen"].isoformat()
                data.append(entry)

            return Response(data)
        except Exception as e:
            logger.exception("TenantRoutersView error")
            return Response([])


class TenantPPPoEUsersView(APIView):
    """List PPPoE users inside a tenant's schema."""
    permission_classes = SUPERADMIN_PERMS

    def get(self, request, pk):
        _ensure_public()
        try:
            tenant = Tenant.objects.get(pk=pk)
        except Tenant.DoesNotExist:
            return Response({"detail": "Tenant not found"}, status=status.HTTP_404_NOT_FOUND)

        schema = tenant.schema_name
        page = int(request.query_params.get("page", 1))
        page_size = int(request.query_params.get("page_size", PAGE_SIZE))
        search = request.query_params.get("search", "")
        offset = (page - 1) * page_size

        where_sql = ""
        params = []
        if search:
            where_sql = "WHERE p.username ILIKE %s OR p.caller_id ILIKE %s OR p.remote_address ILIKE %s"
            s = f"%{search}%"
            params = [s, s, s]

        try:
            with connection.cursor() as cur:
                cur.execute(
                    f'SELECT COUNT(*) FROM "{schema}"."network_pppoeuser" p {where_sql}',
                    params,
                )
                total = cur.fetchone()[0]

                cur.execute(
                    f'SELECT p.id, p.username, p.caller_id, p.local_address, '
                    f'p.remote_address, p.bytes_in, p.bytes_out, p.status, '
                    f'p.profile, p.connected_since, p.last_seen, r.name as router_name '
                    f'FROM "{schema}"."network_pppoeuser" p '
                    f'LEFT JOIN "{schema}"."network_router" r ON p.router_id = r.id '
                    f'{where_sql} '
                    f'ORDER BY p.username LIMIT %s OFFSET %s',
                    params + [page_size, offset],
                )
                columns = [
                    "id", "username", "caller_id", "local_address",
                    "remote_address", "bytes_in", "bytes_out", "status",
                    "profile", "connected_since", "last_seen", "router_name",
                ]
                rows = cur.fetchall()

            data = []
            for row in rows:
                entry = {columns[i]: row[i] for i in range(len(columns))}
                entry["id"] = str(entry["id"])
                for dt_field in ("connected_since", "last_seen"):
                    if entry.get(dt_field):
                        entry[dt_field] = entry[dt_field].isoformat()
                data.append(entry)

            return Response({"count": total, "page": page, "page_size": page_size, "results": data})
        except Exception as e:
            logger.exception("TenantPPPoEUsersView error")
            return Response({"count": 0, "page": page, "page_size": page_size, "results": []})


class TenantHotspotUsersView(APIView):
    """List hotspot users inside a tenant's schema."""
    permission_classes = SUPERADMIN_PERMS

    def get(self, request, pk):
        _ensure_public()
        try:
            tenant = Tenant.objects.get(pk=pk)
        except Tenant.DoesNotExist:
            return Response({"detail": "Tenant not found"}, status=status.HTTP_404_NOT_FOUND)

        schema = tenant.schema_name
        page = int(request.query_params.get("page", 1))
        page_size = int(request.query_params.get("page_size", PAGE_SIZE))
        search = request.query_params.get("search", "")
        offset = (page - 1) * page_size

        where_sql = ""
        params = []
        if search:
            where_sql = "WHERE h.username ILIKE %s OR h.mac_address ILIKE %s OR h.ip_address ILIKE %s"
            s = f"%{search}%"
            params = [s, s, s]

        try:
            with connection.cursor() as cur:
                cur.execute(
                    f'SELECT COUNT(*) FROM "{schema}"."network_hotspotuser" h {where_sql}',
                    params,
                )
                total = cur.fetchone()[0]

                cur.execute(
                    f'SELECT h.id, h.username, h.mac_address, h.ip_address, '
                    f'h.bytes_in, h.bytes_out, h.status, h.profile, '
                    f'h.connected_since, h.last_seen, r.name as router_name '
                    f'FROM "{schema}"."network_hotspotuser" h '
                    f'LEFT JOIN "{schema}"."network_router" r ON h.router_id = r.id '
                    f'{where_sql} '
                    f'ORDER BY h.username LIMIT %s OFFSET %s',
                    params + [page_size, offset],
                )
                columns = [
                    "id", "username", "mac_address", "ip_address",
                    "bytes_in", "bytes_out", "status", "profile",
                    "connected_since", "last_seen", "router_name",
                ]
                rows = cur.fetchall()

            data = []
            for row in rows:
                entry = {columns[i]: row[i] for i in range(len(columns))}
                entry["id"] = str(entry["id"])
                for dt_field in ("connected_since", "last_seen"):
                    if entry.get(dt_field):
                        entry[dt_field] = entry[dt_field].isoformat()
                data.append(entry)

            return Response({"count": total, "page": page, "page_size": page_size, "results": data})
        except Exception as e:
            logger.exception("TenantHotspotUsersView error")
            return Response({"count": 0, "page": page, "page_size": page_size, "results": []})


class TenantInventoryView(APIView):
    """List inventory items inside a tenant's schema."""
    permission_classes = SUPERADMIN_PERMS

    def get(self, request, pk):
        _ensure_public()
        try:
            tenant = Tenant.objects.get(pk=pk)
        except Tenant.DoesNotExist:
            return Response({"detail": "Tenant not found"}, status=status.HTTP_404_NOT_FOUND)

        schema = tenant.schema_name
        page = int(request.query_params.get("page", 1))
        page_size = int(request.query_params.get("page_size", PAGE_SIZE))
        offset = (page - 1) * page_size

        try:
            with connection.cursor() as cur:
                cur.execute(f'SELECT COUNT(*) FROM "{schema}"."inventory_equipmentitem"')
                total = cur.fetchone()[0]

                cur.execute(
                    f'SELECT e.id, e.name, e.model, e.serial_number, e.asset_tag, '
                    f'e.status, e.condition, e.location, e.mac_address, e.ip_address, '
                    f'e.purchase_price, e.warranty_expiry, t.name as type_name '
                    f'FROM "{schema}"."inventory_equipmentitem" e '
                    f'LEFT JOIN "{schema}"."inventory_equipmenttype" t ON e.equipment_type_id = t.id '
                    f'ORDER BY e.name LIMIT %s OFFSET %s',
                    [page_size, offset],
                )
                columns = [
                    "id", "name", "model", "serial_number", "asset_tag",
                    "status", "condition", "location", "mac_address", "ip_address",
                    "purchase_price", "warranty_expiry", "type_name",
                ]
                rows = cur.fetchall()

            data = []
            for row in rows:
                entry = {columns[i]: row[i] for i in range(len(columns))}
                entry["id"] = str(entry["id"])
                if entry.get("warranty_expiry"):
                    entry["warranty_expiry"] = entry["warranty_expiry"].isoformat()
                if entry.get("purchase_price"):
                    entry["purchase_price"] = float(entry["purchase_price"])
                data.append(entry)

            return Response({"count": total, "page": page, "page_size": page_size, "results": data})
        except Exception as e:
            logger.exception("TenantInventoryView error")
            return Response({"count": 0, "page": page, "page_size": page_size, "results": []})


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  TENANT IMPERSONATION
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━


class TenantImpersonateView(APIView):
    """Generate a JWT so the superadmin can access a tenant's panel."""
    permission_classes = SUPERADMIN_PERMS

    def post(self, request, pk):
        _ensure_public()
        try:
            tenant = Tenant.objects.select_related("company").get(pk=pk)
        except Tenant.DoesNotExist:
            return Response({"detail": "Tenant not found"}, status=status.HTTP_404_NOT_FOUND)

        use_own = request.data.get("use_own_account", False)

        if use_own:
            target_user = request.user
        else:
            target_user = (
                User.objects
                .filter(tenant=tenant, role="admin", is_active=True)
                .order_by("date_joined")
                .first()
            )
            if not target_user:
                return Response(
                    {"detail": "No active admin user found for this tenant."},
                    status=status.HTTP_404_NOT_FOUND,
                )

        try:
            from apps.core.session_tokens import issue_refresh_token
            refresh = issue_refresh_token(target_user)
            refresh["impersonated_by"] = str(request.user.id)
            tokens = {
                "access": str(refresh.access_token),
                "refresh": str(refresh),
            }
        except Exception as e:
            return Response({"detail": f"Token generation failed: {e}"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        from django.conf import settings as conf
        frontend_url = getattr(conf, 'FRONTEND_URL', 'http://localhost:3000')
        base_domain = getattr(conf, 'TENANT_BASE_DOMAIN', 'localhost')
        protocol = 'https' if 'https' in frontend_url else 'http'
        panel_url = f"{protocol}://{tenant.subdomain}.{base_domain}/admin"

        _log_action(
            request.user, "login", "Tenant",
            object_repr=f"Impersonated {tenant.subdomain} as {target_user.email}",
            object_id=tenant.id,
            changes={"impersonated_user": target_user.email, "use_own_account": use_own},
            request=request,
        )

        return Response({
            "access": tokens["access"],
            "refresh": tokens["refresh"],
            "user": {
                "id": target_user.id,
                "email": target_user.email,
                "first_name": target_user.first_name,
                "last_name": target_user.last_name,
                "role": target_user.role,
                "is_superuser": target_user.is_superuser,
            },
            "tenant": {
                "subdomain": tenant.subdomain,
                "company_name": tenant.company.name,
            },
            "panel_url": panel_url,
        })


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  CHANGELOG MANAGEMENT (Superadmin CRUD)
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━


class TenantRoleAccessNormalizeView(APIView):
    """Normalize tenant role access policies from the public superadmin console."""
    permission_classes = SUPERADMIN_PERMS

    def post(self, request):
        mode = str(request.data.get("mode") or "normalize_legacy").strip().lower()
        reset_defaults = mode in {"reset", "reset_defaults", "force_reset"}
        dry_run_value = request.data.get("dry_run", False)
        dry_run = dry_run_value is True or str(dry_run_value).strip().lower() in {"1", "true", "yes"}
        tenant_id = request.data.get("tenant_id")
        schema_name = request.data.get("schema_name")

        _ensure_public()
        qs = (
            Tenant.objects
            .select_related("company")
            .exclude(schema_name__in=PROTECTED_SCHEMAS)
            .order_by("schema_name")
        )
        if tenant_id:
            qs = qs.filter(id=tenant_id)
        if schema_name:
            qs = qs.filter(schema_name=schema_name)
        tenants = list(qs)

        totals = {
            "tenants_total": len(tenants),
            "tenants_processed": 0,
            "created": 0,
            "updated": 0,
            "unchanged": 0,
            "custom_preserved": 0,
            "deduplicated": 0,
            "errors": 0,
        }
        results = []

        for tenant in tenants:
            tenant_result = {
                "tenant_id": str(tenant.id),
                "schema_name": tenant.schema_name,
                "company_name": tenant.company.name if tenant.company_id else tenant.subdomain,
            }
            try:
                with schema_context(tenant.schema_name):
                    summary = normalize_role_access_policies(
                        reset_defaults=reset_defaults,
                        dry_run=dry_run,
                    )
                totals["tenants_processed"] += 1
                for key in ("created", "updated", "unchanged", "custom_preserved", "deduplicated"):
                    totals[key] += int(summary.get(key, 0))
                tenant_result.update(summary)
            except Exception as exc:
                totals["errors"] += 1
                tenant_result["error"] = str(exc)
                logger.exception("Failed to normalize RBAC defaults for tenant %s", tenant.schema_name)
            finally:
                _ensure_public()

            results.append(tenant_result)

        _log_action(
            request.user,
            "normalize_role_access",
            "RoleAccessPolicy",
            object_repr="tenant role access defaults",
            changes={
                "mode": "reset_defaults" if reset_defaults else "normalize_legacy",
                "dry_run": dry_run,
                "tenant_id": str(tenant_id) if tenant_id else None,
                "schema_name": schema_name,
                "summary": totals,
            },
            request=request,
        )

        return Response({
            "mode": "reset_defaults" if reset_defaults else "normalize_legacy",
            "dry_run": dry_run,
            "summary": totals,
            "results": results[:100],
            "truncated": len(results) > 100,
        })


class SuperadminChangelogListView(APIView):
    """List and Create Changelogs from the Superadmin Panel"""
    permission_classes = SUPERADMIN_PERMS

    def get(self, request):
        _ensure_public()
        changelogs = Changelog.objects.all()
        return Response(ChangelogSerializer(changelogs, many=True).data)

    def post(self, request):
        _ensure_public()
        serializer = ChangelogSerializer(data=request.data)
        if serializer.is_valid():
            notification_channels = serializer.get_notification_channels_requested()
            changelog = serializer.save()
            if notification_channels and changelog.is_published:
                queue_changelog_notifications(changelog.id, notification_channels)
            _log_action(request.user, "create", "Changelog", changelog.title, changelog.id, request=request)
            response_data = ChangelogSerializer(changelog).data
            response_data["notification_request"] = {
                "channels": notification_channels,
                "queued": bool(notification_channels and changelog.is_published),
            }
            return Response(response_data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class SuperadminChangelogDetailView(APIView):
    """Update and Delete Changelogs from the Superadmin Panel"""
    permission_classes = SUPERADMIN_PERMS

    def patch(self, request, pk):
        _ensure_public()
        try:
            changelog = Changelog.objects.get(pk=pk)
        except Changelog.DoesNotExist:
            return Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)

        serializer = ChangelogSerializer(changelog, data=request.data, partial=True)
        if serializer.is_valid():
            serializer.save()
            _log_action(request.user, "update", "Changelog", changelog.title, changelog.id, request=request)
            return Response(serializer.data)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    def delete(self, request, pk):
        _ensure_public()
        try:
            changelog = Changelog.objects.get(pk=pk)
            title = changelog.title
            changelog.delete()
            _log_action(request.user, "delete", "Changelog", title, pk, request=request)
            return Response(status=status.HTTP_204_NO_CONTENT)
        except Changelog.DoesNotExist:
            return Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  FEATURE REQUEST MANAGEMENT (Superadmin)
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━


class SuperadminFeatureListView(APIView):
    """List all feature requests for the Superadmin Roadmap"""
    permission_classes = SUPERADMIN_PERMS

    def get(self, request):
        with schema_context(get_public_schema_name()):
            requests = FeatureRequest.objects.all()
            serializer = FeatureRequestSerializer(requests, many=True, context={'request': request})
            return Response(serializer.data)


class SuperadminFeatureDetailView(APIView):
    """Update status or add comments to a feature request"""
    permission_classes = SUPERADMIN_PERMS

    def patch(self, request, pk):
        with schema_context(get_public_schema_name()):
            feature = get_object_or_404(FeatureRequest, pk=pk)
            serializer = FeatureRequestSerializer(feature, data=request.data, partial=True)
            if serializer.is_valid():
                serializer.save()

                _log_action(
                    request.user,
                    "update",
                    "FeatureRequest",
                    object_repr=feature.title,
                    object_id=feature.id,
                    changes=serializer.validated_data,
                    request=request,
                )

                return Response(serializer.data)
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  BILLING CYCLES
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━


class BillingCycleListView(APIView):
    """List all billing cycles across tenants."""
    permission_classes = SUPERADMIN_PERMS

    def get(self, request):
        _ensure_public()
        from apps.subscriptions.models import BillingCycle
        from apps.superadmin.serializers import BillingCycleSerializer

        status_filter = request.query_params.get("status")
        search = request.query_params.get("search", "")
        page = int(request.query_params.get("page", 1))
        page_size = int(request.query_params.get("page_size", PAGE_SIZE))

        qs = BillingCycle.objects.select_related(
            "tenant", "tenant__company", "subscription", "subscription__plan",
        ).order_by("-start_date")

        if status_filter:
            qs = qs.filter(status=status_filter)
        if search:
            qs = qs.filter(
                Q(tenant__company__name__icontains=search)
                | Q(tenant__subdomain__icontains=search)
                | Q(invoice_reference__icontains=search)
            )

        total = qs.count()
        start = (page - 1) * page_size
        cycles = qs[start:start + page_size]

        return Response({
            "count": total,
            "page": page,
            "page_size": page_size,
            "results": BillingCycleSerializer(cycles, many=True).data,
        })


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  TENANT USER LEDGER (IMMUTABLE AUDIT TRAIL)
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━


class TenantUserLedgerListView(APIView):
    """List immutable tenant user ledger entries across all tenants."""
    permission_classes = SUPERADMIN_PERMS

    def get(self, request):
        _ensure_public()
        from apps.subscriptions.models import BillingCycle, CompanySubscription, TenantUserLedger
        from apps.superadmin.serializers import TenantUserLedgerSerializer

        tenant_id = request.query_params.get("tenant_id")
        event_filter = request.query_params.get("event")
        user_type_filter = request.query_params.get("user_type")
        search = request.query_params.get("search", "")
        date_from = request.query_params.get("date_from")
        date_to = request.query_params.get("date_to")
        try:
            page = max(int(request.query_params.get("page", 1)), 1)
            page_size = max(min(int(request.query_params.get("page_size", PAGE_SIZE)), 200), 1)
        except (TypeError, ValueError):
            page = 1
            page_size = PAGE_SIZE

        qs = TenantUserLedger.objects.select_related(
            "tenant", "tenant__company",
        ).order_by("-created_at")

        if tenant_id:
            qs = qs.filter(tenant_id=tenant_id)
        if event_filter:
            qs = qs.filter(event=event_filter)
        if user_type_filter:
            qs = qs.filter(user_type=user_type_filter)
        if date_from:
            qs = qs.filter(created_at__date__gte=date_from)
        if date_to:
            qs = qs.filter(created_at__date__lte=date_to)
        if search:
            qs = qs.filter(
                Q(customer_name__icontains=search)
                | Q(username__icontains=search)
                | Q(customer_code__icontains=search)
                | Q(phone_number__icontains=search)
                | Q(tenant__company__name__icontains=search)
            )

        total = qs.count()
        start = (page - 1) * page_size
        entries = qs[start:start + page_size]

        hotspot_revenue_total = Decimal("0.00")
        hotspot_share_total = Decimal("0.00")
        hotspot_tenants = []
        active_cycle_count = 0

        try:
            metered_subscriptions = CompanySubscription.objects.filter(
                status__in=['active', 'trialing'],
                plan__is_metered=True,
                company__tenant__isnull=False,
            ).select_related("company__tenant", "plan")
            if tenant_id:
                metered_subscriptions = metered_subscriptions.filter(company__tenant__id=tenant_id)

            for subscription in metered_subscriptions:
                tenant = getattr(subscription.company, "tenant", None)
                if not tenant:
                    continue
                cycle_start = subscription.current_period_start or timezone.now()
                cycle_end = subscription.current_period_end or subscription.next_period_end(cycle_start)
                active_cycle = (
                    BillingCycle.objects.filter(
                        tenant=tenant,
                        subscription=subscription,
                        status='active',
                        start_date=cycle_start,
                        end_date=cycle_end,
                    )
                    .order_by('-start_date', '-id')
                    .first()
                )
                if not active_cycle:
                    active_cycle = BillingCycle.objects.create(
                        tenant=tenant,
                        subscription=subscription,
                        status='active',
                        start_date=cycle_start,
                        end_date=cycle_end,
                    )
                BillingCycle.normalize_active_cycles(
                    tenant,
                    subscription,
                    preferred_cycle=active_cycle,
                )

            active_cycles = BillingCycle.objects.filter(status='active').select_related(
                "tenant", "tenant__company", "subscription__plan"
            )
            if tenant_id:
                active_cycles = active_cycles.filter(tenant_id=tenant_id)
            active_cycle_count = active_cycles.count()
        except Exception as exc:
            logger.warning("User ledger billing-cycle summary setup failed: %s", exc)
            active_cycles = BillingCycle.objects.none()

        for cycle in active_cycles:
            try:
                fallback_pct = (
                    Decimal(str(cycle.subscription.plan.hotspot_revenue_share_pct or 0))
                    if cycle.subscription and cycle.subscription.plan
                    else Decimal("0.00")
                ) or Decimal("3.00")
                if not cycle.snapshot_hotspot_share_pct:
                    cycle.snapshot_hotspot_share_pct = fallback_pct
                    BillingCycle.objects.filter(pk=cycle.pk).update(
                        snapshot_hotspot_share_pct=fallback_pct
                    )

                revenue = cycle.refresh_actual_hotspot_revenue()
                share = cycle.calculate_hotspot_revenue_share(revenue)
            except Exception as exc:
                logger.warning(
                    "User ledger hotspot summary failed for %s: %s",
                    getattr(cycle.tenant, "schema_name", cycle.tenant_id),
                    exc,
                )
                revenue = cycle.hotspot_revenue_accumulated or Decimal("0.00")
                share = Decimal("0.00")

            hotspot_revenue_total += revenue
            hotspot_share_total += share
            if revenue or share:
                hotspot_tenants.append({
                    "tenant_id": str(cycle.tenant_id),
                    "tenant_name": getattr(getattr(cycle.tenant, "company", None), "name", cycle.tenant.schema_name),
                    "tenant_schema": cycle.tenant.schema_name,
                    "billing_cycle_id": str(cycle.id),
                    "hotspot_revenue": str(revenue),
                    "hotspot_share_pct": str(cycle.snapshot_hotspot_share_pct),
                    "hotspot_share_amount": str(share),
                })

        hotspot_tenants.sort(
            key=lambda row: Decimal(str(row["hotspot_revenue"] or 0)),
            reverse=True,
        )

        return Response({
            "count": total,
            "page": page,
            "page_size": page_size,
            "summary": {
                "active_cycle_count": active_cycle_count,
                "hotspot_revenue_total": str(hotspot_revenue_total),
                "hotspot_share_total": str(hotspot_share_total),
                "hotspot_tenants": hotspot_tenants,
            },
            "results": TenantUserLedgerSerializer(entries, many=True).data,
        })


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  TUMA SUBSCRIPTION PAYMENTS (ISPs paying Netily)
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━


def _decimal_money(value):
    return Decimal(str(value or "0")).quantize(Decimal("0.01"))


def _parse_admin_date(value, field_name):
    if value in (None, ""):
        return None
    parsed = parse_date(str(value))
    if not parsed:
        raise ValueError(f"{field_name} must be a valid date in YYYY-MM-DD format.")
    return parsed


def _parse_admin_datetime(value, field_name, *, end_of_day=False):
    if value in (None, ""):
        return None
    raw = str(value)
    parsed_dt = parse_datetime(raw)
    if parsed_dt:
        return timezone.make_aware(parsed_dt) if timezone.is_naive(parsed_dt) else parsed_dt
    parsed_date = parse_date(raw)
    if parsed_date:
        clock = time.max if end_of_day else time.min
        return timezone.make_aware(datetime.combine(parsed_date, clock))
    raise ValueError(f"{field_name} must be a valid date or datetime.")


def _subscription_invoice_admins(tenant):
    from apps.subscriptions.reminder_recipients import tenant_billing_recipients
    return tenant_billing_recipients(tenant)


SUBSCRIPTION_INVOICE_REMINDER_KEY = "subscription_invoice_reminders"
DEFAULT_SUBSCRIPTION_INVOICE_REMINDERS = {
    "enabled": True,
    "days_before": [5, 3, 1],
    "channels": ["email", "sms", "in_app"],
    "send_expired_notice": True,
}


def _subscription_invoice_reminder_settings():
    raw = SystemSettings.get_setting(
        SUBSCRIPTION_INVOICE_REMINDER_KEY,
        default=DEFAULT_SUBSCRIPTION_INVOICE_REMINDERS,
    )
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            raw = {}
    if not isinstance(raw, dict):
        raw = {}

    def clean_days(values):
        cleaned = set()
        for value in values:
            try:
                day = int(value)
            except (TypeError, ValueError):
                continue
            if day > 0:
                cleaned.add(day)
        return sorted(cleaned, reverse=True)

    days = raw.get("days_before", DEFAULT_SUBSCRIPTION_INVOICE_REMINDERS["days_before"])
    channels = raw.get("channels", DEFAULT_SUBSCRIPTION_INVOICE_REMINDERS["channels"])
    return {
        "enabled": bool(raw.get("enabled", DEFAULT_SUBSCRIPTION_INVOICE_REMINDERS["enabled"])),
        "days_before": clean_days(days) or DEFAULT_SUBSCRIPTION_INVOICE_REMINDERS["days_before"],
        "channels": [ch for ch in channels if ch in {"email", "sms", "in_app"}],
        "send_expired_notice": bool(raw.get(
            "send_expired_notice",
            DEFAULT_SUBSCRIPTION_INVOICE_REMINDERS["send_expired_notice"],
        )),
    }


def _save_subscription_invoice_reminder_settings(data):
    def clean_days(values):
        cleaned = set()
        for value in values:
            try:
                day = int(value)
            except (TypeError, ValueError):
                continue
            if day > 0:
                cleaned.add(day)
        return sorted(cleaned, reverse=True)

    settings_payload = {
        "enabled": bool(data.get("enabled", True)),
        "days_before": clean_days(data.get("days_before", [5, 3, 1])),
        "channels": [ch for ch in data.get("channels", ["email", "sms", "in_app"]) if ch in {"email", "sms", "in_app"}],
        "send_expired_notice": bool(data.get("send_expired_notice", True)),
    }
    if not settings_payload["days_before"]:
        settings_payload["days_before"] = [5, 3, 1]
    if not settings_payload["channels"]:
        settings_payload["channels"] = ["email", "sms", "in_app"]
    SystemSettings.objects.update_or_create(
        key=SUBSCRIPTION_INVOICE_REMINDER_KEY,
        defaults={
            "name": "Subscription invoice reminders",
            "value": json.dumps(settings_payload),
            "setting_type": "billing",
            "data_type": "json",
            "is_public": False,
            "description": "Controls automatic tenant subscription invoice reminders.",
        },
    )
    return settings_payload


def _find_existing_subscription_invoice(cycle):
    with schema_context(cycle.tenant.schema_name):
        from apps.billing.models import Invoice

        return (
            Invoice.objects.filter(
                invoice_number__startswith="NET-BILL",
                service_period_start=cycle.start_date.date(),
                service_period_end=cycle.end_date.date(),
            )
            .exclude(status__in=["VOIDED", "CANCELLED", "WRITTEN_OFF"])
            .order_by("-created_at", "-id")
            .first()
        )


def _sync_subscription_invoice_usage_items(cycle, invoice):
    if not invoice:
        return invoice
    stable_statuses = {"PAID", "PARTIAL", "OVERDUE", "VOIDED", "CANCELLED", "WRITTEN_OFF"}
    if str(invoice.status).upper() in stable_statuses or _decimal_money(getattr(invoice, "amount_paid", 0)) > 0:
        return invoice

    actual_hotspot_revenue = _decimal_money(cycle.refresh_actual_hotspot_revenue())
    pppoe_count = cycle.calculate_total_pppoe()
    pppoe_charge = _decimal_money(cycle.calculate_pppoe_charge())
    hotspot_share = _decimal_money(cycle.calculate_hotspot_revenue_share(actual_hotspot_revenue))
    minimum_adjustment = _decimal_money(cycle.calculate_minimum_adjustment(actual_hotspot_revenue))

    with schema_context(cycle.tenant.schema_name):
        from apps.billing.models import Invoice, InvoiceItem

        invoice = Invoice.objects.get(pk=invoice.pk)
        invoice.items.filter(
            Q(description__istartswith="PPPoE Client Footprint")
            | Q(description__istartswith="Hotspot Revenue Share")
            | Q(description__istartswith="Monthly Minimum Charge Adjustment")
        ).exclude(service_type="netily_manual_adjustment").delete()

        if pppoe_charge > 0:
            InvoiceItem.objects.create(
                invoice=invoice,
                description=f"PPPoE Client Footprint ({pppoe_count} users @ KES {cycle.snapshot_pppoe_price} each)",
                quantity=pppoe_count,
                unit_price=cycle.snapshot_pppoe_price,
                tax_rate=0,
                tax_amount=0,
                total=pppoe_charge,
            )
        if hotspot_share > 0:
            InvoiceItem.objects.create(
                invoice=invoice,
                description=f"Hotspot Revenue Share ({cycle.snapshot_hotspot_share_pct}% of KES {actual_hotspot_revenue:,.2f})",
                quantity=1,
                unit_price=hotspot_share,
                tax_rate=0,
                tax_amount=0,
                total=hotspot_share,
            )
        if minimum_adjustment > 0:
            InvoiceItem.objects.create(
                invoice=invoice,
                description=f"Monthly Minimum Charge Adjustment (minimum KES {cycle.snapshot_base_fee or Decimal('500.00'):,.2f})",
                quantity=1,
                unit_price=minimum_adjustment,
                tax_rate=0,
                tax_amount=0,
                total=minimum_adjustment,
            )

        invoice = _recalculate_subscription_invoice_totals_preserving_state(invoice)
        invoice = _apply_subscription_invoice_pending_adjustments(cycle, invoice, append_notes=False)
        invoice.refresh_from_db()
        return invoice


def _recalculate_subscription_invoice_totals_preserving_state(invoice):
    if not invoice:
        return invoice

    from apps.billing.models import Invoice

    original_invoice_state = {
        "status": invoice.status,
        "is_overdue": invoice.is_overdue,
        "overdue_days": invoice.overdue_days,
        "paid_at": invoice.paid_at,
    }
    invoice.calculate_totals()
    Invoice.objects.filter(pk=invoice.pk).update(**original_invoice_state)
    invoice.refresh_from_db()
    return invoice


def _apply_subscription_invoice_pending_adjustments(cycle, invoice, *, append_notes=False):
    if not invoice:
        return invoice

    adjustment_amount = _decimal_money(getattr(cycle, "pending_manual_adjustment_amount", 0))
    adjustment_description = (
        getattr(cycle, "pending_manual_adjustment_description", "")
        or "Manual custom charge"
    ).strip()
    discount_amount = _decimal_money(getattr(cycle, "pending_discount_amount", 0))
    discount_reason = (getattr(cycle, "pending_discount_reason", "") or "").strip()

    with schema_context(cycle.tenant.schema_name):
        from apps.billing.models import Invoice, InvoiceItem

        invoice = Invoice.objects.get(pk=invoice.pk)
        original_invoice_state = {
            "status": invoice.status,
            "is_overdue": invoice.is_overdue,
            "overdue_days": invoice.overdue_days,
            "paid_at": invoice.paid_at,
        }

        manual_items = invoice.items.filter(service_type="netily_manual_adjustment")
        existing_adjustment = manual_items.aggregate(total=Sum("total"))["total"] or Decimal("0.00")
        base_subtotal = _decimal_money((invoice.subtotal or invoice.total_amount) - existing_adjustment)
        intended_subtotal = _decimal_money(base_subtotal + adjustment_amount)
        if discount_amount > intended_subtotal:
            raise ValueError("discount_amount cannot exceed invoice subtotal.")

        if adjustment_amount > 0:
            item = manual_items.order_by("id").first()
            if item:
                item.description = adjustment_description
                item.quantity = Decimal("1.00")
                item.unit_price = adjustment_amount
                item.tax_rate = Decimal("0.00")
                item.tax_amount = Decimal("0.00")
                item.total = adjustment_amount
                item.save()
                manual_items.exclude(pk=item.pk).delete()
            else:
                InvoiceItem.objects.create(
                    invoice=invoice,
                    description=adjustment_description,
                    quantity=1,
                    unit_price=adjustment_amount,
                    tax_rate=0,
                    tax_amount=0,
                    total=adjustment_amount,
                    service_type="netily_manual_adjustment",
                )
        else:
            manual_items.delete()

        invoice.discount_amount = discount_amount
        invoice.calculate_totals()
        Invoice.objects.filter(pk=invoice.pk).update(**original_invoice_state)
        invoice.refresh_from_db()

        if append_notes:
            notes = []
            if adjustment_amount > 0:
                notes.append(f"Manual charge applied by superadmin: KES {adjustment_amount} - {adjustment_description}")
            if discount_amount > 0:
                note = f"Manual discount applied by superadmin: KES {discount_amount}"
                if discount_reason:
                    note = f"{note} - {discount_reason}"
                notes.append(note)
            if notes:
                invoice.internal_notes = f"{invoice.internal_notes or ''}\n" + "\n".join(notes)
                invoice.internal_notes = invoice.internal_notes.strip()
                invoice.save(update_fields=["internal_notes", "updated_at"])
                Invoice.objects.filter(pk=invoice.pk).update(**original_invoice_state)
                invoice.refresh_from_db()

        return invoice


def _get_or_create_subscription_invoice(cycle, *, create=False):
    invoice_id = cycle.invoice_reference
    invoice = None

    actual_hotspot_revenue = _decimal_money(cycle.refresh_actual_hotspot_revenue())
    pppoe_count = cycle.calculate_total_pppoe()
    pppoe_charge = _decimal_money(cycle.calculate_pppoe_charge())
    hotspot_share = _decimal_money(cycle.calculate_hotspot_revenue_share(actual_hotspot_revenue))
    minimum_adjustment = _decimal_money(cycle.calculate_minimum_adjustment(actual_hotspot_revenue))
    total_due = _decimal_money(cycle.calculate_billable_usage_charge(actual_hotspot_revenue))

    with schema_context(cycle.tenant.schema_name):
        from apps.billing.models import Invoice, InvoiceItem
        from apps.customers.models import Customer

        if invoice_id:
            try:
                invoice = Invoice.objects.filter(pk=invoice_id).first()
            except (TypeError, ValueError):
                invoice = None
        if not invoice:
            invoice = _find_existing_subscription_invoice(cycle)
            if invoice:
                cycle.__class__.objects.filter(pk=cycle.pk).update(invoice_reference=str(invoice.id))
                cycle.invoice_reference = str(invoice.id)
        if invoice and create:
            invoice = _sync_subscription_invoice_usage_items(cycle, invoice)
        if invoice or not create:
            return invoice

        sys_customer = get_tenant_billing_customer()

        now_ts = timezone.now()
        due_date = (
            cycle.grace_ends_at.date()
            if cycle.grace_ends_at
            else max(cycle.end_date, now_ts + timedelta(days=1)).date()
        )

        invoice = Invoice.objects.create(
            invoice_number=f'NET-BILL-{now_ts.strftime("%y%m%d%H%M%S")}',
            customer=sys_customer,
            subtotal=total_due,
            total_amount=total_due,
            status="ISSUED",
            service_period_start=cycle.start_date.date(),
            service_period_end=cycle.end_date.date(),
            due_date=due_date,
            billing_date=now_ts.date(),
            notes="Netily platform subscription invoice.",
        )
        if pppoe_charge:
            InvoiceItem.objects.create(
                invoice=invoice,
                description=f"PPPoE Client Footprint ({pppoe_count} users @ KES {cycle.snapshot_pppoe_price} each)",
                quantity=pppoe_count,
                unit_price=cycle.snapshot_pppoe_price,
                tax_rate=0,
                tax_amount=0,
                total=pppoe_charge,
            )
        if hotspot_share:
            InvoiceItem.objects.create(
                invoice=invoice,
                description=f"Hotspot Revenue Share ({cycle.snapshot_hotspot_share_pct}% of KES {actual_hotspot_revenue:,.2f})",
                quantity=1,
                unit_price=hotspot_share,
                tax_rate=0,
                tax_amount=0,
                total=hotspot_share,
            )
        if minimum_adjustment:
            InvoiceItem.objects.create(
                invoice=invoice,
                description=f"Monthly Minimum Charge Adjustment (minimum KES {cycle.snapshot_base_fee or Decimal('500.00'):,.2f})",
                quantity=1,
                unit_price=minimum_adjustment,
                tax_rate=0,
                tax_amount=0,
                total=minimum_adjustment,
            )
        invoice = _apply_subscription_invoice_pending_adjustments(cycle, invoice, append_notes=False)

    update_fields = {"invoice_reference": str(invoice.id)}
    if cycle.status == "active":
        update_fields["status"] = "invoiced"
    if not cycle.grace_ends_at:
        update_fields["grace_ends_at"] = max(cycle.end_date, timezone.now() + timedelta(days=1))
    cycle.__class__.objects.filter(pk=cycle.pk).update(**update_fields)
    for field, value in update_fields.items():
        setattr(cycle, field, value)
    return invoice


def _subscription_invoice_payload(cycle, *, include_recipients=False):
    tenant = cycle.tenant
    company = getattr(tenant, "company", None)
    invoice_snapshot = None
    receipt_snapshot = None

    try:
        actual_hotspot_revenue = _decimal_money(cycle.refresh_actual_hotspot_revenue())
    except Exception as exc:
        logger.warning("Failed to refresh hotspot revenue for cycle %s: %s", cycle.id, exc)
        actual_hotspot_revenue = _decimal_money(cycle.hotspot_revenue_accumulated)

    pppoe_count = cycle.calculate_total_pppoe()
    pppoe_charge = _decimal_money(cycle.calculate_pppoe_charge())
    hotspot_share = _decimal_money(cycle.calculate_hotspot_revenue_share(actual_hotspot_revenue))
    usage_subtotal = _decimal_money(cycle.calculate_usage_subtotal(actual_hotspot_revenue))
    minimum_adjustment = _decimal_money(cycle.calculate_minimum_adjustment(actual_hotspot_revenue))
    calculated_total = _decimal_money(cycle.calculate_billable_usage_charge(actual_hotspot_revenue))

    try:
        invoice = _get_or_create_subscription_invoice(cycle, create=False)
    except Exception as exc:
        logger.warning("Failed to load linked tenant invoice for cycle %s: %s", cycle.id, exc)
        invoice = None
    try:
        from apps.subscriptions.billing_lifecycle import latest_subscription_receipt

        receipt_snapshot = latest_subscription_receipt(cycle.subscription)
    except Exception as exc:
        logger.warning("Failed loading subscription receipt for cycle %s: %s", cycle.id, exc)
    effective_total = calculated_total
    if invoice:
        invoice = _sync_subscription_invoice_usage_items(cycle, invoice)
        with schema_context(tenant.schema_name):
            from apps.billing.models import Invoice

            tenant_invoice = Invoice.objects.filter(pk=invoice.pk).first()
            if tenant_invoice:
                manual_adjustment = tenant_invoice.items.filter(service_type="netily_manual_adjustment").aggregate(
                    total=Sum("total")
                )["total"] or Decimal("0.00")
                manual_adjustment_item = (
                    tenant_invoice.items.filter(service_type="netily_manual_adjustment")
                    .order_by("-id")
                    .first()
                )
                invoice_snapshot = {
                    "id": tenant_invoice.id,
                    "invoice_number": tenant_invoice.invoice_number,
                    "status": tenant_invoice.status,
                    "subtotal": str(_decimal_money(tenant_invoice.subtotal or calculated_total)),
                    "discount_amount": str(_decimal_money(tenant_invoice.discount_amount)),
                    "manual_adjustment_amount": str(_decimal_money(manual_adjustment)),
                    "manual_adjustment_description": manual_adjustment_item.description if manual_adjustment_item else "",
                    "total_amount": str(_decimal_money(tenant_invoice.total_amount)),
                    "amount_paid": str(_decimal_money(tenant_invoice.amount_paid)),
                    "balance": str(_decimal_money(tenant_invoice.balance)),
                    "billing_date": tenant_invoice.billing_date.isoformat() if tenant_invoice.billing_date else None,
                    "due_date": tenant_invoice.due_date.isoformat() if tenant_invoice.due_date else None,
                    "paid_at": tenant_invoice.paid_at.isoformat() if tenant_invoice.paid_at else None,
                    "created_at": tenant_invoice.created_at.isoformat() if tenant_invoice.created_at else None,
                    "updated_at": tenant_invoice.updated_at.isoformat() if tenant_invoice.updated_at else None,
                    "is_overdue": tenant_invoice.is_overdue,
                    "overdue_days": tenant_invoice.overdue_days,
                    "notes": tenant_invoice.notes or "",
                    "internal_notes": tenant_invoice.internal_notes or "",
                    "receipt": receipt_snapshot,
                }
                effective_total = _decimal_money(tenant_invoice.total_amount)
    else:
        pending_adjustment = _decimal_money(getattr(cycle, "pending_manual_adjustment_amount", 0))
        pending_discount = _decimal_money(getattr(cycle, "pending_discount_amount", 0))
        effective_total = max(
            _decimal_money(calculated_total + pending_adjustment - pending_discount),
            Decimal("0.00"),
        )

    recipients = _subscription_invoice_admins(tenant) if include_recipients else []

    return {
        "id": str(cycle.id),
        "tenant_id": str(tenant.id),
        "tenant_name": getattr(company, "name", tenant.subdomain),
        "tenant_subdomain": tenant.subdomain,
        "tenant_schema": tenant.schema_name,
        "company_email": getattr(company, "email", ""),
        "company_phone": getattr(company, "phone_number", ""),
        "status": cycle.status,
        "subscription_status": cycle.subscription.status,
        "plan_name": getattr(cycle.subscription.plan, "name", ""),
        "billing_period": cycle.subscription.billing_period,
        "start_date": cycle.start_date.isoformat() if cycle.start_date else None,
        "end_date": cycle.end_date.isoformat() if cycle.end_date else None,
        "grace_ends_at": cycle.grace_ends_at.isoformat() if cycle.grace_ends_at else None,
        "invoice_reference": cycle.invoice_reference,
        "pppoe_count": pppoe_count,
        "pppoe_unit_price": str(_decimal_money(cycle.snapshot_pppoe_price)),
        "pppoe_charge": str(pppoe_charge),
        "hotspot_revenue": str(actual_hotspot_revenue),
        "hotspot_share_pct": str(_decimal_money(cycle.snapshot_hotspot_share_pct)),
        "hotspot_share": str(hotspot_share),
        "usage_subtotal": str(usage_subtotal),
        "monthly_minimum": str(_decimal_money(cycle.snapshot_base_fee or Decimal("500.00"))),
        "minimum_adjustment": str(minimum_adjustment),
        "calculated_total": str(calculated_total),
        "effective_total": str(effective_total),
        "pending_discount_amount": str(_decimal_money(getattr(cycle, "pending_discount_amount", 0))),
        "pending_discount_reason": getattr(cycle, "pending_discount_reason", "") or "",
        "pending_manual_adjustment_amount": str(_decimal_money(getattr(cycle, "pending_manual_adjustment_amount", 0))),
        "pending_manual_adjustment_description": getattr(cycle, "pending_manual_adjustment_description", "") or "",
        "invoice": invoice_snapshot,
        "receipt": receipt_snapshot,
        "recipients": recipients,
    }


class SubscriptionInvoiceListView(APIView):
    permission_classes = SUPERADMIN_PERMS

    def _dedupe_cycles(self, cycles):
        seen = {}
        status_rank = {"paid": 3, "invoiced": 2, "active": 1}
        for cycle in cycles:
            key = (
                cycle.tenant_id,
                cycle.subscription_id,
                cycle.start_date.date() if cycle.start_date else None,
                cycle.end_date.date() if cycle.end_date else None,
            )
            existing = seen.get(key)
            if not existing:
                seen[key] = cycle
                continue

            existing_rank = status_rank.get(existing.status, 0)
            cycle_rank = status_rank.get(cycle.status, 0)
            if (
                cycle_rank > existing_rank
                or (cycle_rank == existing_rank and cycle.invoice_reference and not existing.invoice_reference)
                or (cycle_rank == existing_rank and cycle.start_date > existing.start_date)
            ):
                seen[key] = cycle
        return sorted(seen.values(), key=lambda c: c.start_date or timezone.now(), reverse=True)

    def get(self, request):
        _ensure_public()
        from apps.subscriptions.models import BillingCycle

        page = int(request.query_params.get("page", 1))
        page_size = int(request.query_params.get("page_size", PAGE_SIZE))
        status_filter = request.query_params.get("status")
        tenant_id = request.query_params.get("tenant_id")
        search = request.query_params.get("search", "").strip()

        qs = BillingCycle.objects.select_related(
            "tenant",
            "tenant__company",
            "subscription",
            "subscription__plan",
        ).order_by("-start_date")

        derived_status_filters = {"partial", "overdue", "outstanding", "past_due"}
        if status_filter and status_filter != "all" and status_filter not in derived_status_filters:
            qs = qs.filter(status=status_filter)
        if tenant_id:
            qs = qs.filter(tenant_id=tenant_id)
        if search:
            qs = qs.filter(
                Q(tenant__subdomain__icontains=search)
                | Q(tenant__schema_name__icontains=search)
                | Q(tenant__company__name__icontains=search)
                | Q(tenant__company__email__icontains=search)
                | Q(invoice_reference__icontains=search)
            )

        deduped_cycles = self._dedupe_cycles(list(qs))
        all_rows = [_subscription_invoice_payload(cycle) for cycle in deduped_cycles]
        if status_filter in {"partial", "overdue", "outstanding", "past_due"}:
            def matches(row):
                invoice = row.get("invoice") or {}
                invoice_status = str(invoice.get("status") or "").upper()
                balance = _decimal_money(invoice.get("balance") or row.get("effective_total") or row.get("calculated_total") or 0)
                if status_filter == "partial":
                    return invoice_status == "PARTIAL"
                if status_filter == "overdue":
                    return invoice_status == "OVERDUE" or bool(invoice.get("is_overdue"))
                if status_filter == "outstanding":
                    return balance > 0 and invoice_status != "PAID"
                if status_filter == "past_due":
                    return row.get("subscription_status") == "past_due"
                return True

            all_rows = [row for row in all_rows if matches(row)]

        total = len(all_rows)
        start = (page - 1) * page_size
        results = all_rows[start:start + page_size]
        summary_rows = all_rows

        return Response({
            "count": total,
            "page": page,
            "page_size": page_size,
            "summary": {
                "count": total,
                "active": sum(1 for row in all_rows if row["status"] == "active"),
                "invoiced": sum(1 for row in all_rows if row["status"] == "invoiced"),
                "paid": sum(1 for row in all_rows if row["status"] == "paid"),
                "partial": sum(1 for row in all_rows if str((row.get("invoice") or {}).get("status") or "").upper() == "PARTIAL"),
                "past_due": sum(1 for row in all_rows if row.get("subscription_status") == "past_due"),
                "outstanding_total": str(_decimal_money(sum(
                    _decimal_money((row.get("invoice") or {}).get("balance") or 0)
                    for row in all_rows
                    if str((row.get("invoice") or {}).get("status") or "").upper() != "PAID"
                ))),
                "calculated_total": str(_decimal_money(sum(Decimal(row.get("effective_total") or row["calculated_total"]) for row in summary_rows))),
                "hotspot_revenue": str(_decimal_money(sum(Decimal(row["hotspot_revenue"]) for row in summary_rows))),
                "duplicates_hidden": qs.count() - total,
            },
            "results": results,
        })


class SubscriptionInvoiceReminderSettingsView(APIView):
    permission_classes = SUPERADMIN_PERMS

    def get(self, request):
        _ensure_public()
        return Response(_subscription_invoice_reminder_settings())

    def patch(self, request):
        _ensure_public()
        payload = _save_subscription_invoice_reminder_settings(request.data)
        _log_action(
            request.user,
            "update",
            "SystemSettings",
            object_repr="Subscription invoice reminders",
            object_id=SUBSCRIPTION_INVOICE_REMINDER_KEY,
            changes=payload,
            request=request,
        )
        return Response(payload)


class SubscriptionInvoiceDetailView(APIView):
    permission_classes = SUPERADMIN_PERMS

    def get_cycle(self, pk):
        _ensure_public()
        from apps.subscriptions.models import BillingCycle
        return get_object_or_404(
            BillingCycle.objects.select_related("tenant", "tenant__company", "subscription", "subscription__plan"),
            pk=pk,
        )

    def get(self, request, pk):
        cycle = self.get_cycle(pk)
        return Response(_subscription_invoice_payload(cycle, include_recipients=True))

    def patch(self, request, pk):
        cycle = self.get_cycle(pk)
        discount_amount = _decimal_money(request.data.get("discount_amount", "0"))
        discount_reason = (request.data.get("discount_reason") or "").strip()
        adjustment_amount = _decimal_money(request.data.get("manual_adjustment_amount", "0"))
        adjustment_description = (
            request.data.get("manual_adjustment_description")
            or request.data.get("adjustment_description")
            or "Manual custom charge"
        ).strip()
        if discount_amount < 0:
            return Response({"detail": "discount_amount cannot be negative."}, status=status.HTTP_400_BAD_REQUEST)
        if adjustment_amount < 0:
            return Response({"detail": "manual_adjustment_amount cannot be negative."}, status=status.HTTP_400_BAD_REQUEST)

        pending_total = _decimal_money(cycle.calculate_billable_usage_charge(cycle.refresh_actual_hotspot_revenue()))
        pending_total = _decimal_money(pending_total + adjustment_amount)
        if discount_amount > pending_total:
            return Response({"detail": "discount_amount cannot exceed invoice subtotal."}, status=status.HTTP_400_BAD_REQUEST)

        BillingCycle.objects.filter(pk=cycle.pk).update(
            pending_discount_amount=discount_amount,
            pending_discount_reason=discount_reason,
            pending_manual_adjustment_amount=adjustment_amount,
            pending_manual_adjustment_description=adjustment_description,
        )
        cycle.pending_discount_amount = discount_amount
        cycle.pending_discount_reason = discount_reason
        cycle.pending_manual_adjustment_amount = adjustment_amount
        cycle.pending_manual_adjustment_description = adjustment_description

        invoice = _get_or_create_subscription_invoice(cycle, create=False)
        if invoice:
            try:
                _apply_subscription_invoice_pending_adjustments(cycle, invoice, append_notes=True)
            except ValueError as exc:
                return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        _log_action(
            request.user,
            "update",
            "SubscriptionInvoice",
            object_repr=f"{cycle.tenant.subdomain} invoice adjustment",
            object_id=cycle.id,
            changes={
                "discount_amount": str(discount_amount),
                "discount_reason": discount_reason,
                "manual_adjustment_amount": str(adjustment_amount),
                "manual_adjustment_description": adjustment_description,
            },
            request=request,
        )
        cycle.refresh_from_db()
        return Response(_subscription_invoice_payload(cycle, include_recipients=True))

    def delete(self, request, pk):
        cycle = self.get_cycle(pk)
        reason = (request.data.get("reason") if hasattr(request, "data") else None) or "Duplicate/unissued subscription invoice cleanup"
        invoice = _get_or_create_subscription_invoice(cycle, create=False)

        invoice_snapshot = None
        if invoice:
            with schema_context(cycle.tenant.schema_name):
                from apps.billing.models import Invoice

                tenant_invoice = Invoice.objects.filter(pk=invoice.pk).first()
                if tenant_invoice:
                    status_upper = str(tenant_invoice.status or "").upper()
                    amount_paid = _decimal_money(tenant_invoice.amount_paid)
                    if status_upper in {"PAID", "PARTIAL"} or amount_paid > 0:
                        return Response(
                            {"detail": "Paid or partially paid subscription invoices cannot be deleted. Use reconciliation instead."},
                            status=status.HTTP_400_BAD_REQUEST,
                        )
                    invoice_snapshot = {
                        "id": tenant_invoice.id,
                        "invoice_number": tenant_invoice.invoice_number,
                        "status": tenant_invoice.status,
                        "total_amount": str(_decimal_money(tenant_invoice.total_amount)),
                        "balance": str(_decimal_money(tenant_invoice.balance)),
                    }
                    tenant_invoice.delete()

        cycle_snapshot = {
            "id": str(cycle.id),
            "tenant": cycle.tenant.schema_name,
            "status": cycle.status,
            "start_date": cycle.start_date.isoformat() if cycle.start_date else None,
            "end_date": cycle.end_date.isoformat() if cycle.end_date else None,
            "invoice_reference": cycle.invoice_reference,
        }
        cycle.delete()

        _log_action(
            request.user,
            "delete",
            "SubscriptionInvoice",
            object_repr=f"{cycle_snapshot['tenant']} duplicate invoice cleanup",
            object_id=cycle_snapshot["id"],
            changes={
                "reason": reason,
                "cycle": cycle_snapshot,
                "invoice": invoice_snapshot,
            },
            request=request,
        )
        return Response(status=status.HTTP_204_NO_CONTENT)


class SubscriptionInvoiceHoldView(APIView):
    permission_classes = SUPERADMIN_PERMS

    def post(self, request, pk):
        _ensure_public()
        from apps.subscriptions.models import BillingCycle

        cycle = get_object_or_404(
            BillingCycle.objects.select_related("tenant", "tenant__company", "subscription", "subscription__plan"),
            pk=pk,
        )
        amount_paid = _decimal_money(request.data.get("amount_paid", "0"))
        reason = (request.data.get("reason") or "").strip()
        if amount_paid < 0:
            return Response({"detail": "amount_paid cannot be negative."}, status=status.HTTP_400_BAD_REQUEST)

        invoice = _get_or_create_subscription_invoice(cycle, create=True)
        with schema_context(cycle.tenant.schema_name):
            from apps.billing.models import Invoice

            invoice = Invoice.objects.get(pk=invoice.pk)
            total_amount = _decimal_money(invoice.total_amount)
            if amount_paid > total_amount:
                return Response({"detail": "amount_paid cannot exceed invoice total."}, status=status.HTTP_400_BAD_REQUEST)

            balance = _decimal_money(total_amount - amount_paid)
            invoice.amount_paid = amount_paid
            invoice.balance = balance
            invoice.status = "PAID" if balance <= 0 else "PARTIAL"
            invoice.paid_at = timezone.now() if balance <= 0 else None
            note = (
                f"Superadmin account hold applied by {getattr(request.user, 'email', request.user)}. "
                f"Recorded payment KES {amount_paid}; remaining balance KES {balance}."
            )
            if reason:
                note = f"{note} Reason: {reason}"
            invoice.internal_notes = f"{invoice.internal_notes or ''}\n{note}".strip()
            invoice.save(update_fields=["amount_paid", "balance", "status", "paid_at", "internal_notes", "updated_at"])
            if balance > 0 and invoice.status != "PARTIAL":
                Invoice.objects.filter(pk=invoice.pk).update(status="PARTIAL")
                invoice.status = "PARTIAL"

        update_fields = {"status": "invoiced"}
        if not cycle.grace_ends_at:
            update_fields["grace_ends_at"] = timezone.now()
        BillingCycle.objects.filter(pk=cycle.pk).update(**update_fields)

        subscription = cycle.subscription
        if amount_paid < _decimal_money(invoice.total_amount):
            subscription.status = "past_due"
            subscription.save(update_fields=["status", "updated_at"])

        _log_action(
            request.user,
            "update",
            "SubscriptionInvoice",
            object_repr=f"{cycle.tenant.subdomain} invoice partial hold",
            object_id=cycle.id,
            changes={
                "amount_paid": str(amount_paid),
                "balance": str(_decimal_money(invoice.total_amount) - amount_paid),
                "subscription_status": subscription.status,
                "reason": reason,
            },
            request=request,
        )

        cycle.refresh_from_db()
        return Response(_subscription_invoice_payload(cycle, include_recipients=True))


class SubscriptionInvoiceReconcileView(APIView):
    permission_classes = SUPERADMIN_PERMS

    INVOICE_STATUSES = {"DRAFT", "ISSUED", "SENT", "PARTIAL", "PAID", "OVERDUE", "VOIDED", "WRITTEN_OFF"}
    CYCLE_STATUSES = {"active", "invoiced", "paid"}
    SUBSCRIPTION_STATUSES = {"active", "past_due", "cancelled", "expired", "trialing"}

    def post(self, request, pk):
        _ensure_public()
        from apps.subscriptions.models import BillingCycle

        reason = (request.data.get("reason") or "").strip()
        if not reason:
            return Response({"detail": "reason is required for manual reconciliation."}, status=status.HTTP_400_BAD_REQUEST)

        cycle = get_object_or_404(
            BillingCycle.objects.select_related("tenant", "tenant__company", "subscription", "subscription__plan"),
            pk=pk,
        )
        invoice = _get_or_create_subscription_invoice(cycle, create=True)

        invoice_status = (request.data.get("invoice_status") or "").strip().upper()
        cycle_status = (request.data.get("cycle_status") or "").strip().lower()
        subscription_status = (request.data.get("subscription_status") or "").strip().lower()
        sync_raw = request.data.get("sync_tenant_access", False)
        sync_tenant_access = sync_raw if isinstance(sync_raw, bool) else str(sync_raw).lower() in {"1", "true", "yes", "on"}

        if invoice_status and invoice_status not in self.INVOICE_STATUSES:
            return Response({"detail": f"invoice_status must be one of {sorted(self.INVOICE_STATUSES)}."}, status=status.HTTP_400_BAD_REQUEST)
        if cycle_status and cycle_status not in self.CYCLE_STATUSES:
            return Response({"detail": f"cycle_status must be one of {sorted(self.CYCLE_STATUSES)}."}, status=status.HTTP_400_BAD_REQUEST)
        if subscription_status and subscription_status not in self.SUBSCRIPTION_STATUSES:
            return Response({"detail": f"subscription_status must be one of {sorted(self.SUBSCRIPTION_STATUSES)}."}, status=status.HTTP_400_BAD_REQUEST)

        try:
            billing_date = _parse_admin_date(request.data.get("billing_date"), "billing_date")
            due_date = _parse_admin_date(request.data.get("due_date"), "due_date")
            start_date = _parse_admin_datetime(request.data.get("start_date"), "start_date")
            end_date = _parse_admin_datetime(request.data.get("end_date"), "end_date", end_of_day=True)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        amount_paid_supplied = "amount_paid" in request.data and request.data.get("amount_paid") not in (None, "")
        balance_supplied = "balance" in request.data and request.data.get("balance") not in (None, "")
        amount_paid = _decimal_money(request.data.get("amount_paid")) if amount_paid_supplied else None
        balance = _decimal_money(request.data.get("balance")) if balance_supplied else None
        if amount_paid is not None and amount_paid < 0:
            return Response({"detail": "amount_paid cannot be negative."}, status=status.HTTP_400_BAD_REQUEST)
        if balance is not None and balance < 0:
            return Response({"detail": "balance cannot be negative."}, status=status.HTTP_400_BAD_REQUEST)

        with schema_context(cycle.tenant.schema_name):
            from apps.billing.models import Invoice

            tenant_invoice = Invoice.objects.get(pk=invoice.pk)
            total_amount = _decimal_money(tenant_invoice.total_amount)
            before_invoice = {
                "status": tenant_invoice.status,
                "amount_paid": str(_decimal_money(tenant_invoice.amount_paid)),
                "balance": str(_decimal_money(tenant_invoice.balance)),
                "billing_date": tenant_invoice.billing_date.isoformat() if tenant_invoice.billing_date else None,
                "due_date": tenant_invoice.due_date.isoformat() if tenant_invoice.due_date else None,
            }

            if amount_paid is None and balance is not None:
                amount_paid = _decimal_money(total_amount - balance)
            if amount_paid is not None:
                if amount_paid > total_amount:
                    return Response({"detail": "amount_paid cannot exceed invoice total."}, status=status.HTTP_400_BAD_REQUEST)
                tenant_invoice.amount_paid = amount_paid
                tenant_invoice.balance = _decimal_money(total_amount - amount_paid)
            elif balance is not None:
                if balance > total_amount:
                    return Response({"detail": "balance cannot exceed invoice total."}, status=status.HTTP_400_BAD_REQUEST)
                tenant_invoice.balance = balance
                tenant_invoice.amount_paid = _decimal_money(total_amount - balance)

            if billing_date:
                tenant_invoice.billing_date = billing_date
            if due_date:
                tenant_invoice.due_date = due_date

            if invoice_status:
                tenant_invoice.status = invoice_status
                if invoice_status == "PAID":
                    tenant_invoice.amount_paid = total_amount
                    tenant_invoice.balance = Decimal("0.00")
                    tenant_invoice.paid_at = timezone.now()
                elif invoice_status in {"PARTIAL", "OVERDUE"}:
                    if _decimal_money(tenant_invoice.balance) <= 0:
                        tenant_invoice.balance = _decimal_money(total_amount - _decimal_money(tenant_invoice.amount_paid))
                    tenant_invoice.paid_at = None
                elif invoice_status in {"ISSUED", "SENT", "DRAFT"} and not amount_paid_supplied and not balance_supplied:
                    tenant_invoice.paid_at = None

            note = (
                f"Manual subscription invoice reconciliation by {getattr(request.user, 'email', request.user)}. "
                f"Reason: {reason}"
            )
            tenant_invoice.internal_notes = f"{tenant_invoice.internal_notes or ''}\n{note}".strip()
            tenant_invoice.save()
            if invoice_status:
                overdue_days = 0
                is_overdue = invoice_status == "OVERDUE"
                if is_overdue and tenant_invoice.due_date:
                    overdue_days = max((timezone.now().date() - tenant_invoice.due_date).days, 0)
                Invoice.objects.filter(pk=tenant_invoice.pk).update(
                    status=invoice_status,
                    is_overdue=is_overdue,
                    overdue_days=overdue_days,
                )
                tenant_invoice.status = invoice_status
                tenant_invoice.is_overdue = is_overdue
                tenant_invoice.overdue_days = overdue_days

        before_cycle = {
            "status": cycle.status,
            "start_date": cycle.start_date.isoformat() if cycle.start_date else None,
            "end_date": cycle.end_date.isoformat() if cycle.end_date else None,
            "subscription_status": cycle.subscription.status,
        }
        cycle_updates = {}
        if cycle_status:
            cycle_updates["status"] = cycle_status
        if start_date:
            cycle_updates["start_date"] = start_date
        if end_date:
            cycle_updates["end_date"] = end_date
        if cycle_updates:
            BillingCycle.objects.filter(pk=cycle.pk).update(**cycle_updates)
            for field, value in cycle_updates.items():
                setattr(cycle, field, value)

        subscription = cycle.subscription
        if subscription_status:
            subscription.status = subscription_status
            update_fields = ["status", "updated_at"]
            if subscription_status == "active":
                now = timezone.now()
                if subscription.is_trial:
                    subscription.is_trial = False
                    subscription.converted_from_trial_at = subscription.converted_from_trial_at or now
                    update_fields.extend(["is_trial", "converted_from_trial_at"])
                if not subscription.current_period_end or subscription.current_period_end <= now:
                    subscription.begin_new_period(now)
                    update_fields.extend(["current_period_start", "current_period_end", "billing_anchor_day"])
            subscription.save(update_fields=list(dict.fromkeys(update_fields)))
        elif sync_tenant_access:
            current_balance = _decimal_money(getattr(tenant_invoice, "balance", 0))
            current_invoice_status = str(getattr(tenant_invoice, "status", "")).upper()
            subscription.status = "active" if current_invoice_status == "PAID" and current_balance <= 0 else "past_due"
            update_fields = ["status", "updated_at"]
            if subscription.status == "active":
                now = timezone.now()
                if subscription.is_trial:
                    subscription.is_trial = False
                    subscription.converted_from_trial_at = subscription.converted_from_trial_at or now
                    update_fields.extend(["is_trial", "converted_from_trial_at"])
                if not subscription.current_period_end or subscription.current_period_end <= now:
                    subscription.begin_new_period(now)
                    update_fields.extend(["current_period_start", "current_period_end", "billing_anchor_day"])
            subscription.save(update_fields=list(dict.fromkeys(update_fields)))

        if (
            str(getattr(tenant_invoice, "status", "")).upper() == "PAID"
            and _decimal_money(getattr(tenant_invoice, "balance", 0)) <= 0
        ):
            matching_cycles = BillingCycle.objects.filter(
                tenant=cycle.tenant,
                subscription=subscription,
                start_date__date=cycle.start_date.date(),
                end_date__date=cycle.end_date.date(),
                status="invoiced",
            )
            matching_cycles.update(status="paid")
            if cycle.status == "invoiced":
                cycle.status = "paid"

            next_start = cycle.end_date
            subscription.ensure_billing_anchor(next_start)
            next_end = subscription.next_period_end(next_start)
            subscription.current_period_start = next_start
            subscription.current_period_end = next_end
            subscription.status = "active"
            subscription.save(update_fields=["current_period_start", "current_period_end", "billing_anchor_day", "status", "updated_at"])

            BillingCycle.objects.filter(
                tenant=cycle.tenant,
                subscription=subscription,
                status="active",
                start_date__lt=cycle.end_date,
            ).exclude(pk=cycle.pk).update(status="paid")

            next_cycle = (
                BillingCycle.objects.filter(
                    tenant=cycle.tenant,
                    subscription=subscription,
                    status="active",
                    start_date=next_start,
                    end_date=next_end,
                )
                .order_by("-start_date", "-id")
                .first()
            )
            if not next_cycle:
                next_cycle = BillingCycle.objects.create(
                    tenant=cycle.tenant,
                    subscription=subscription,
                    status="active",
                    start_date=next_start,
                    end_date=next_end,
                    is_first_paid_cycle=False,
                )
            BillingCycle.normalize_active_cycles(
                cycle.tenant,
                subscription,
                preferred_cycle=next_cycle,
            )

        _log_action(
            request.user,
            "update",
            "SubscriptionInvoice",
            object_repr=f"{cycle.tenant.subdomain} invoice reconciliation",
            object_id=cycle.id,
            changes={
                "reason": reason,
                "sync_tenant_access": sync_tenant_access,
                "before_invoice": before_invoice,
                "after_invoice": {
                    "status": getattr(tenant_invoice, "status", None),
                    "amount_paid": str(_decimal_money(getattr(tenant_invoice, "amount_paid", 0))),
                    "balance": str(_decimal_money(getattr(tenant_invoice, "balance", 0))),
                    "billing_date": tenant_invoice.billing_date.isoformat() if tenant_invoice.billing_date else None,
                    "due_date": tenant_invoice.due_date.isoformat() if tenant_invoice.due_date else None,
                },
                "before_cycle": before_cycle,
                "after_cycle": {
                    "status": cycle_updates.get("status", cycle.status),
                    "start_date": cycle_updates.get("start_date", cycle.start_date).isoformat() if (cycle_updates.get("start_date", cycle.start_date)) else None,
                    "end_date": cycle_updates.get("end_date", cycle.end_date).isoformat() if (cycle_updates.get("end_date", cycle.end_date)) else None,
                    "subscription_status": subscription.status,
                },
            },
            request=request,
        )

        cycle.refresh_from_db()
        return Response(_subscription_invoice_payload(cycle, include_recipients=True))


class SubscriptionInvoiceSendView(APIView):
    permission_classes = SUPERADMIN_PERMS

    def post(self, request, pk):
        _ensure_public()
        from apps.subscriptions.models import BillingCycle
        from apps.core.email_delivery import send_transactional_email

        cycle = get_object_or_404(
            BillingCycle.objects.select_related("tenant", "tenant__company", "subscription", "subscription__plan"),
            pk=pk,
        )
        invoice = _get_or_create_subscription_invoice(cycle, create=True)
        channel = (request.data.get("channel") or "email").lower()
        if channel not in {"email", "sms", "in_app", "all"}:
            return Response({"detail": "channel must be email, sms, in_app or all."}, status=status.HTTP_400_BAD_REQUEST)

        payload = _subscription_invoice_payload(cycle, include_recipients=True)
        invoice_payload = payload.get("invoice") or {}
        receipt_payload = payload.get("receipt") or invoice_payload.get("receipt") or {}
        invoice_status = str(invoice_payload.get("status") or "").upper()
        invoice_is_paid = cycle.status == "paid" or invoice_status == "PAID" or _decimal_money(invoice_payload.get("balance")) <= 0

        if invoice_is_paid:
            subject = f"Netily payment receipt for {payload['tenant_name']} - {invoice_payload.get('invoice_number')}"
            message = (
                "Your Netily subscription payment has been received.\n\n"
                f"Invoice: {invoice_payload.get('invoice_number')}\n"
                f"Paid amount: KES {invoice_payload.get('amount_paid') or invoice_payload.get('total_amount')}\n"
                f"Receipt: {receipt_payload.get('receipt_number') or 'Payment confirmed'}\n"
                f"Paid at: {receipt_payload.get('completed_at') or invoice_payload.get('paid_at') or 'Confirmed'}\n"
                f"Period: {cycle.start_date.date()} to {cycle.end_date.date()}\n\n"
                "Your account is active. This is your payment confirmation and receipt record."
            )
        else:
            subject = f"Netily invoice for {payload['tenant_name']} - KES {invoice_payload['total_amount']}"
            message = (
                "Your Netily subscription invoice is ready.\n\n"
                f"Invoice: {invoice_payload['invoice_number']}\n"
                f"Amount due: KES {invoice_payload['total_amount']}\n"
                f"Period: {cycle.start_date.date()} to {cycle.end_date.date()}\n"
                f"Due date: {invoice_payload['due_date'] or 'Pending'}\n\n"
                "Please open your Netily admin billing page to review and settle it."
            )
        recipients = payload["recipients"]
        email_count = 0
        notification_count = 0
        sms_count = 0

        with schema_context(cycle.tenant.schema_name):
            from apps.notifications.models import Notification
            from apps.notifications.services.notification_manager import NotificationManager

            notification_manager = NotificationManager()

            for recipient in recipients:
                email = recipient.get("email")
                phone = recipient.get("phone_number")
                user_id = recipient.get("id")

                if channel in {"email", "all"} and email:
                    result = send_transactional_email(
                        subject=subject,
                        recipient=email,
                        plain_message=message,
                        html_message=message.replace("\n", "<br>"),
                    )
                    if result.get("sent"):
                        email_count += 1

                if channel in {"in_app", "all"}:
                    notification = Notification.objects.create(
                        user_id=user_id,
                        notification_type="in_app",
                        subject=subject,
                        message=message,
                        priority=4,
                        metadata={
                            "source": "superadmin_subscription_invoice",
                            "billing_cycle_id": str(cycle.id),
                            "invoice_id": invoice.id,
                        },
                    )
                    notification_manager.send_notification(notification)
                    notification_count += 1

                if channel in {"sms", "all"} and phone:
                    notification = Notification.objects.create(
                        user_id=user_id,
                        notification_type="sms",
                        subject=subject,
                        message=(
                            (
                                f"Netily receipt {invoice_payload.get('invoice_number')}: "
                                f"KES {invoice_payload.get('amount_paid') or invoice_payload.get('total_amount')} paid. "
                                f"Receipt {receipt_payload.get('receipt_number') or 'confirmed'}."
                            )
                            if invoice_is_paid
                            else (
                                f"Netily invoice {invoice_payload['invoice_number']}: "
                                f"KES {invoice_payload['total_amount']} due {invoice_payload['due_date'] or 'soon'}. "
                                "Open admin billing to pay."
                            )
                        ),
                        recipient_phone=phone,
                        priority=4,
                        metadata={
                            "source": "superadmin_subscription_invoice",
                            "billing_cycle_id": str(cycle.id),
                            "invoice_id": invoice.id,
                        },
                    )
                    notification_manager.send_notification(notification)
                    sms_count += 1

            if not invoice_is_paid and invoice.status in {"DRAFT", "ISSUED"}:
                invoice.status = "SENT"
                invoice.save(update_fields=["status", "updated_at"])

        _log_action(
            request.user,
            "update",
            "SubscriptionInvoice",
            object_repr=f"Sent invoice {payload['invoice']['invoice_number']} to {cycle.tenant.subdomain}",
            object_id=cycle.id,
            changes={"channel": channel, "email_count": email_count, "notification_count": notification_count, "sms_count": sms_count},
            request=request,
        )

        return Response({
            "detail": "Receipt send action completed." if invoice_is_paid else "Invoice send action completed.",
            "channel": channel,
            "email_count": email_count,
            "notification_count": notification_count,
            "sms_count": sms_count,
            "invoice": _subscription_invoice_payload(cycle, include_recipients=True),
        })


class SubscriptionStkPushView(APIView):
    """Initiate an STK push to the ISP's phone via Tuma MASTER account."""
    permission_classes = SUPERADMIN_PERMS

    def post(self, request):
        _ensure_public()
        from apps.subscriptions.models import CompanySubscription, SubscriptionPayment
        from apps.billing.services.tuma_service import TumaClient, TumaError

        sub_id = request.data.get("subscription_id")
        phone = request.data.get("phone", "").strip()
        amount = request.data.get("amount")

        if not sub_id or not phone or not amount:
            return Response(
                {"detail": "subscription_id, phone and amount are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            subscription = CompanySubscription.objects.select_related("plan", "company").get(pk=sub_id)
        except CompanySubscription.DoesNotExist:
            return Response({"detail": "Subscription not found."}, status=status.HTTP_404_NOT_FOUND)

        payment = SubscriptionPayment.objects.create(
            subscription=subscription,
            amount=amount,
            currency="KES",
            payment_method="mpesa_stk",
            phone_number=phone,
            status="processing",
        )

        try:
            client = TumaClient()
            token = client.get_master_token()
            callback_url = getattr(settings, "TUMA_SUBSCRIPTION_CALLBACK", "")
            if not callback_url:
                callback_url = getattr(settings, "TUMA_CALLBACK_URL", "").replace(
                    "/callback/", "/subscription-callback/"
                )
            description = f"Netily-{subscription.company.name[:20]}"

            logger.info(
                "Superadmin STK Push: phone=%s, amount=%s, callback=%s",
                phone, amount, callback_url,
            )

            result = client.stk_push(token, amount, phone, callback_url, description)
            data = result.get("data", result)

            payment.payhero_checkout_id = data.get("checkout_request_id", "")
            payment.payhero_reference = data.get("merchant_request_id", "")
            payment.save(update_fields=["payhero_checkout_id", "payhero_reference"])

            return Response({
                "payment_id": str(payment.id),
                "merchant_request_id": data.get("merchant_request_id"),
                "checkout_request_id": data.get("checkout_request_id"),
                "status": "processing",
                "message": "STK push sent. Awaiting confirmation.",
            })
        except TumaError as e:
            payment.mark_failed(str(e))
            return Response({"detail": str(e)}, status=status.HTTP_502_BAD_GATEWAY)
        except Exception as e:
            logger.exception("SubscriptionStkPush error")
            payment.mark_failed(str(e))
            return Response({"detail": "Payment initiation failed."}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class SubscriptionStkCallbackView(APIView):
    """Legacy subscription callback using the shared settlement lifecycle."""
    authentication_classes = []
    permission_classes = []

    def post(self, request):
        from apps.subscriptions.webhook_views import SubscriptionPaybillCallbackView

        response = SubscriptionPaybillCallbackView().post(request)
        if response.status_code != 200:
            return response
        return Response({"success": True})


class SubscriptionPaymentListView(APIView):
    """List all ISP-to-Netily subscription payments from the public schema."""
    permission_classes = SUPERADMIN_PERMS
    payment_methods = {"mpesa_paybill", "bank_transfer", "card"}
    billing_periods = {"monthly", "yearly"}

    def _payment_row(self, payment, cutover_at=None):
        reference = (
            payment.mpesa_receipt
            or payment.bank_reference
            or payment.payhero_reference
            or ""
        )
        effective_account = payment.business_account
        if not effective_account and payment.status == "completed" and payment.completed_at and cutover_at:
            effective_account = "primary" if payment.completed_at <= cutover_at else "new_business"
        return {
            "id": str(payment.id),
            "company_name": payment.subscription.company.name if payment.subscription and payment.subscription.company else "-",
            "plan_name": payment.intended_plan.name if payment.intended_plan else (
                payment.subscription.plan.name if payment.subscription and payment.subscription.plan else "-"
            ),
            "amount": str(payment.amount),
            "currency": payment.currency,
            "payment_method": payment.payment_method,
            "business_account": payment.business_account,
            "effective_business_account": effective_account,
            "status": payment.status,
            "reference": reference,
            "mpesa_receipt": payment.mpesa_receipt or "",
            "bank_reference": payment.bank_reference or "",
            "phone_number": payment.phone_number or "",
            "period_start": payment.period_start.isoformat() if payment.period_start else None,
            "period_end": payment.period_end.isoformat() if payment.period_end else None,
            "created_at": payment.created_at.isoformat() if payment.created_at else None,
            "completed_at": payment.completed_at.isoformat() if payment.completed_at else None,
        }

    def _reference_q(self, reference):
        return (
            Q(mpesa_receipt__iexact=reference)
            | Q(bank_reference__iexact=reference)
            | Q(payhero_reference__iexact=reference)
        )

    def _reference_values(self, payment_method, reference):
        if payment_method == "mpesa_paybill":
            return reference, None, None
        if payment_method == "bank_transfer":
            return None, reference, None
        return None, None, reference

    def _parse_amount(self, value):
        try:
            amount = Decimal(str(value)).quantize(Decimal("0.01"))
        except Exception:
            return None
        return amount if amount > 0 else None

    def _parse_paid_at(self, value):
        raw = str(value or "").strip()
        if not raw:
            return timezone.now()
        parsed = parse_datetime(raw)
        if parsed is None:
            parsed_date = parse_date(raw)
            if parsed_date:
                parsed = timezone.make_aware(datetime.combine(parsed_date, time.min))
        if parsed and timezone.is_naive(parsed):
            parsed = timezone.make_aware(parsed)
        return parsed

    def _account_for_paid_at(self, paid_at):
        cutover = PlatformExpenditureView()._cutover_payment()
        cutover_at = cutover.completed_at if cutover else datetime.fromisoformat("2026-09-29T16:39:59+03:00")
        return "primary" if paid_at <= cutover_at else "new_business"

    def _apply_payment_fields(
        self,
        payment,
        *,
        subscription,
        intended_plan,
        billing_period,
        amount,
        payment_method,
        reference,
        phone_number,
        paid_at,
        business_account=None,
    ):
        receipt_value, bank_value, card_value = self._reference_values(payment_method, reference)
        period_anchor = (
            subscription.current_period_end
            if subscription.current_period_end and subscription.current_period_end > paid_at
            else paid_at
        )
        previous_anchor_day = subscription.billing_anchor_day
        subscription.ensure_billing_anchor(paid_at)
        if subscription.billing_anchor_day != previous_anchor_day:
            subscription.save(update_fields=["billing_anchor_day", "updated_at"])
        payment.subscription = subscription
        payment.intended_plan = intended_plan
        payment.intended_billing_period = billing_period
        payment.amount = amount
        payment.currency = "KES"
        payment.payment_method = payment_method
        payment.phone_number = phone_number or None
        if business_account is not None:
            payment.business_account = business_account
        payment.mpesa_receipt = receipt_value
        payment.bank_reference = bank_value
        payment.payhero_reference = card_value
        payment.status = "completed"
        payment.completed_at = paid_at
        payment.period_start = period_anchor
        payment.period_end = subscription.next_period_end(period_anchor)
        update_fields = [
            "subscription",
            "intended_plan",
            "intended_billing_period",
            "amount",
            "currency",
            "payment_method",
            "phone_number",
            "business_account",
            "mpesa_receipt",
            "bank_reference",
            "payhero_reference",
            "status",
            "completed_at",
            "period_start",
            "period_end",
        ]
        if payment._state.adding:
            payment.save()
        else:
            payment.save(update_fields=update_fields)
        return payment

    def get(self, request):
        _ensure_public()
        from apps.subscriptions.models import SubscriptionPayment

        page = int(request.query_params.get("page", 1))
        page_size = int(request.query_params.get("page_size", PAGE_SIZE))
        search = request.query_params.get("search", "").strip()
        status_filter = request.query_params.get("status", "").strip()
        tenant_id = request.query_params.get("tenant", "").strip()

        with schema_context(get_public_schema_name()):
            qs = SubscriptionPayment.objects.select_related(
                "subscription__company", "subscription__plan", "intended_plan"
            ).order_by("-created_at")

            if search:
                qs = qs.filter(
                    Q(subscription__company__name__icontains=search)
                    | Q(mpesa_receipt__icontains=search)
                    | Q(bank_reference__icontains=search)
                    | Q(payhero_reference__icontains=search)
                    | Q(phone_number__icontains=search)
                )
            if status_filter:
                qs = qs.filter(status=status_filter)
            if tenant_id:
                qs = qs.filter(subscription__company__tenant__id=tenant_id)

            total = qs.count()
            start = (page - 1) * page_size
            payments = qs[start: start + page_size]
            boundary = PlatformExpenditureView()._cutover_payment()
            cutover_at = boundary.completed_at if boundary else datetime.fromisoformat("2026-09-29T16:39:59+03:00")
            results = [self._payment_row(payment, cutover_at) for payment in payments]

        return Response({
            "count": total,
            "page": page,
            "page_size": page_size,
            "total_pages": (total + page_size - 1) // page_size,
            "results": results,
        })

    def post(self, request):
        _ensure_public()
        from apps.subscriptions.models import CompanySubscription, NetilyPlan, SubscriptionPayment
        from apps.subscriptions.billing_lifecycle import (
            sync_subscription_invoice_payment,
            subscription_invoice_is_fully_paid,
        )

        data = request.data or {}
        tenant_id = str(data.get("tenant_id") or "").strip()
        subscription_id = str(data.get("subscription_id") or "").strip()
        company_id = str(data.get("company_id") or "").strip()
        payment_method = str(data.get("payment_method") or "mpesa_paybill").strip()
        reference = str(data.get("reference") or "").strip()
        billing_period = str(data.get("billing_period") or "monthly").strip()
        plan_id = str(data.get("plan_id") or "").strip()
        phone_number = str(data.get("phone_number") or "").strip()
        notes = str(data.get("notes") or "").strip()
        business_account = str(data.get("business_account") or "").strip()
        apply_to_subscription = data.get("apply_to_subscription", True) is not False
        notify_tenant = data.get("notify_tenant", True) is not False

        if not (tenant_id or subscription_id or company_id):
            return Response(
                {"detail": "Choose the tenant whose subscription this payment belongs to."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if payment_method not in self.payment_methods:
            return Response(
                {"detail": "Manual payments must use Paybill, bank transfer, or card."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if billing_period not in self.billing_periods:
            return Response({"detail": "Billing period must be monthly or yearly."}, status=status.HTTP_400_BAD_REQUEST)
        if not reference:
            return Response({"detail": "Payment reference is required."}, status=status.HTTP_400_BAD_REQUEST)
        if business_account and business_account not in ("primary", "new_business"):
            return Response({"detail": "Choose a valid business account."}, status=status.HTTP_400_BAD_REQUEST)

        amount = self._parse_amount(data.get("amount"))
        if amount is None:
            return Response({"detail": "Enter a valid payment amount."}, status=status.HTTP_400_BAD_REQUEST)

        paid_at = self._parse_paid_at(data.get("completed_at"))
        if paid_at is None:
            return Response({"detail": "Payment date is invalid."}, status=status.HTTP_400_BAD_REQUEST)

        with schema_context(get_public_schema_name()):
            business_account = business_account or self._account_for_paid_at(paid_at)
            subscription_qs = CompanySubscription.objects.select_related("company", "plan")
            try:
                if subscription_id:
                    subscription = subscription_qs.get(pk=subscription_id)
                elif company_id:
                    subscription = subscription_qs.get(company_id=company_id)
                else:
                    tenant = Tenant.objects.select_related("company").get(pk=tenant_id)
                    subscription = subscription_qs.get(company=tenant.company)
            except Tenant.DoesNotExist:
                return Response({"detail": "Tenant not found."}, status=status.HTTP_404_NOT_FOUND)
            except CompanySubscription.DoesNotExist:
                return Response({"detail": "Subscription not found for this tenant."}, status=status.HTTP_404_NOT_FOUND)

            intended_plan = subscription.plan
            if plan_id:
                try:
                    intended_plan = NetilyPlan.objects.get(pk=plan_id)
                except NetilyPlan.DoesNotExist:
                    return Response({"detail": "Selected plan was not found."}, status=status.HTTP_404_NOT_FOUND)

            existing_payment = (
                SubscriptionPayment.objects.select_related(
                    "subscription__company", "subscription__plan", "intended_plan"
                )
                .filter(self._reference_q(reference))
                .first()
            )
            if existing_payment and "ACCD33A971EF0" in (
                (existing_payment.mpesa_receipt or "").upper(),
                (existing_payment.bank_reference or "").upper(),
                (existing_payment.payhero_reference or "").upper(),
            ):
                return Response({"detail": "The account cutover payment cannot be replaced."}, status=status.HTTP_400_BAD_REQUEST)
            replaced_existing = existing_payment is not None
            previous_snapshot = self._payment_row(existing_payment) if existing_payment else None
            with transaction.atomic():
                if existing_payment:
                    payment = SubscriptionPayment.objects.select_for_update().get(id=existing_payment.id)
                else:
                    payment = SubscriptionPayment()
                payment = self._apply_payment_fields(
                    payment,
                    subscription=subscription,
                    intended_plan=intended_plan,
                    billing_period=billing_period,
                    amount=amount,
                    payment_method=payment_method,
                    reference=reference,
                    phone_number=phone_number,
                    paid_at=paid_at,
                    business_account=business_account,
                )

            invoice = None
            invoice_fully_paid = False
            subscription_activated = False
            if not replaced_existing:
                invoice = sync_subscription_invoice_payment(payment, notify=notify_tenant)
                invoice_fully_paid = subscription_invoice_is_fully_paid(invoice)

            if apply_to_subscription and invoice_fully_paid and not replaced_existing:
                with transaction.atomic():
                    payment = SubscriptionPayment.objects.select_for_update().select_related(
                        "subscription__company", "subscription__plan", "intended_plan"
                    ).get(id=payment.id)
                    payment.apply_intended_plan()
                    subscription = payment.subscription

                    subscription.apply_paid_period(
                        billing_period=subscription.billing_period or billing_period,
                        paid_at=payment.completed_at,
                    )

                    payment.period_start = subscription.current_period_start
                    payment.period_end = subscription.current_period_end
                    payment.save(update_fields=["period_start", "period_end"])
                    subscription_activated = True

                try:
                    from apps.subscriptions.tasks import send_cycle_activated_email
                    send_cycle_activated_email.delay(str(subscription.company_id))
                except Exception as email_err:
                    logger.warning("Failed to queue manual payment activation email: %s", email_err)

            _log_action(
                request.user,
                "create",
                "SubscriptionPayment",
                object_repr=f"Manual payment {reference} for {subscription.company.name}",
                object_id=payment.id,
                changes={
                    "amount": str(amount),
                    "payment_method": payment_method,
                    "reference": reference,
                    "business_account": business_account,
                    "replaced_existing": replaced_existing,
                    "previous": previous_snapshot,
                    "subscription_activated": subscription_activated,
                    "invoice_number": getattr(invoice, "invoice_number", None),
                    "notes": notes,
                },
                request=request,
            )
            _invalidate_dashboard_caches()

            row = self._payment_row(
                SubscriptionPayment.objects.select_related(
                    "subscription__company", "subscription__plan", "intended_plan"
                ).get(id=payment.id)
            )

        return Response(
            {
                "detail": (
                    "Existing transaction reference replaced. Review the linked invoice if this payment had already been reconciled."
                    if replaced_existing
                    else (
                        "Manual payment recorded and subscription updated."
                        if subscription_activated
                        else "Manual payment recorded."
                    )
                ),
                "replaced_existing": replaced_existing,
                "subscription_activated": subscription_activated,
                "invoice_fully_paid": invoice_fully_paid,
                "invoice_number": getattr(invoice, "invoice_number", None),
                "payment": row,
            },
            status=status.HTTP_201_CREATED,
        )


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  LEADS
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━


class SubscriptionPaymentDetailView(SubscriptionPaymentListView):
    """Edit a platform subscription payment record without creating a duplicate."""
    permission_classes = SUPERADMIN_PERMS

    def patch(self, request, pk):
        _ensure_public()
        from apps.subscriptions.models import CompanySubscription, NetilyPlan, SubscriptionPayment

        data = request.data or {}
        payment_method = str(data.get("payment_method") or "").strip()
        reference = str(data.get("reference") or "").strip()
        billing_period = str(data.get("billing_period") or "").strip()
        plan_id = str(data.get("plan_id") or "").strip()
        tenant_id = str(data.get("tenant_id") or "").strip()
        company_id = str(data.get("company_id") or "").strip()
        subscription_id = str(data.get("subscription_id") or "").strip()
        phone_number = str(data.get("phone_number") or "").strip()
        notes = str(data.get("notes") or "").strip()
        business_account = str(data.get("business_account") or "").strip()
        if business_account and business_account not in ("primary", "new_business"):
            return Response({"detail": "Choose a valid business account."}, status=status.HTTP_400_BAD_REQUEST)

        if payment_method and payment_method not in self.payment_methods:
            return Response(
                {"detail": "Manual payments must use Paybill, bank transfer, or card."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if billing_period and billing_period not in self.billing_periods:
            return Response({"detail": "Billing period must be monthly or yearly."}, status=status.HTTP_400_BAD_REQUEST)

        with schema_context(get_public_schema_name()):
            try:
                payment = SubscriptionPayment.objects.select_related(
                    "subscription__company", "subscription__plan", "intended_plan"
                ).get(pk=pk)
            except SubscriptionPayment.DoesNotExist:
                return Response({"detail": "Payment not found."}, status=status.HTTP_404_NOT_FOUND)

            if "ACCD33A971EF0" in (
                (payment.mpesa_receipt or "").upper(),
                (payment.bank_reference or "").upper(),
                (payment.payhero_reference or "").upper(),
            ):
                return Response({"detail": "The account cutover payment cannot be edited."}, status=status.HTTP_400_BAD_REQUEST)

            amount = self._parse_amount(data.get("amount", payment.amount))
            if amount is None:
                return Response({"detail": "Enter a valid payment amount."}, status=status.HTTP_400_BAD_REQUEST)

            paid_at = self._parse_paid_at(data.get("completed_at") or payment.completed_at)
            if paid_at is None:
                return Response({"detail": "Payment date is invalid."}, status=status.HTTP_400_BAD_REQUEST)
            effective_account = business_account or payment.business_account or self._account_for_paid_at(paid_at)

            next_method = payment_method or payment.payment_method
            next_reference = reference or self._payment_row(payment)["reference"]
            if not next_reference:
                return Response({"detail": "Payment reference is required."}, status=status.HTTP_400_BAD_REQUEST)

            conflicting = (
                SubscriptionPayment.objects
                .filter(self._reference_q(next_reference))
                .exclude(pk=payment.pk)
                .first()
            )
            if conflicting:
                return Response(
                    {"detail": "That reference belongs to another payment. Use Manual Payment to replace by reference."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            subscription = payment.subscription
            if subscription_id or company_id or tenant_id:
                subscription_qs = CompanySubscription.objects.select_related("company", "plan")
                try:
                    if subscription_id:
                        subscription = subscription_qs.get(pk=subscription_id)
                    elif company_id:
                        subscription = subscription_qs.get(company_id=company_id)
                    else:
                        tenant = Tenant.objects.select_related("company").get(pk=tenant_id)
                        subscription = subscription_qs.get(company=tenant.company)
                except Tenant.DoesNotExist:
                    return Response({"detail": "Tenant not found."}, status=status.HTTP_404_NOT_FOUND)
                except CompanySubscription.DoesNotExist:
                    return Response({"detail": "Subscription not found for this tenant."}, status=status.HTTP_404_NOT_FOUND)

            intended_plan = payment.intended_plan or subscription.plan
            if plan_id:
                try:
                    intended_plan = NetilyPlan.objects.get(pk=plan_id)
                except NetilyPlan.DoesNotExist:
                    return Response({"detail": "Selected plan was not found."}, status=status.HTTP_404_NOT_FOUND)

            previous_snapshot = self._payment_row(payment)
            with transaction.atomic():
                payment = SubscriptionPayment.objects.select_for_update().get(pk=payment.pk)
                payment = self._apply_payment_fields(
                    payment,
                    subscription=subscription,
                    intended_plan=intended_plan,
                    billing_period=billing_period or payment.intended_billing_period or subscription.billing_period or "monthly",
                    amount=amount,
                    payment_method=next_method,
                    reference=next_reference,
                    phone_number=phone_number,
                    paid_at=paid_at,
                    business_account=effective_account,
                )

            _log_action(
                request.user,
                "update",
                "SubscriptionPayment",
                object_repr=f"Edited payment {next_reference} for {subscription.company.name}",
                object_id=payment.id,
                changes={
                    "previous": previous_snapshot,
                    "updated": self._payment_row(payment),
                    "notes": notes,
                },
                request=request,
            )
            _invalidate_dashboard_caches()

            return Response({
                "detail": "Payment updated.",
                "payment": self._payment_row(
                    SubscriptionPayment.objects.select_related(
                        "subscription__company", "subscription__plan", "intended_plan"
                    ).get(pk=payment.pk)
                ),
            })


class PlatformExpenditureView(APIView):
    """Hidden company expenditure workspace for superadmin profit tracking."""
    permission_classes = SUPERADMIN_PERMS
    ledger_key = PlatformExpenditure.LEDGER_PRIMARY

    LEDGER_CONFIG = {
        PlatformExpenditure.LEDGER_PRIMARY: {
            "label": "Original Business Account",
            "route": "/superadmin/expenditure",
            "description": "Original account, including receipts explicitly confirmed there and its recorded costs.",
        },
        PlatformExpenditure.LEDGER_NEW_BUSINESS: {
            "label": "New Business Account",
            "route": "/superadmin/expenditure-2",
            "description": "New account, including receipts explicitly confirmed there and its recorded costs.",
        },
    }

    def _parse_range(self, request):
        start = parse_date(str(request.query_params.get("start") or "").strip())
        end = parse_date(str(request.query_params.get("end") or "").strip())
        if start and end and start > end:
            start, end = end, start
        return start, end

    def _apply_date_filter(self, qs, field_name, start_date, end_date):
        if start_date:
            qs = qs.filter(**{f"{field_name}__date__gte": start_date})
        if end_date:
            qs = qs.filter(**{f"{field_name}__date__lte": end_date})
        return qs

    def _money(self, value):
        return str((value or Decimal("0.00")).quantize(Decimal("0.01")))

    def _cutover_payment(self):
        from apps.subscriptions.models import SubscriptionPayment

        return (
            SubscriptionPayment.objects
            .select_related("subscription__company")
            .filter(status="completed", completed_at__isnull=False)
            .filter(
                Q(mpesa_receipt__iexact="ACCD33A971EF0")
                | Q(bank_reference__iexact="ACCD33A971EF0")
                | Q(payhero_reference__iexact="ACCD33A971EF0")
            )
            .first()
        )

    def _apply_ledger_window(self, qs, field_name, cutover_at):
        if not cutover_at:
            return qs.none() if self.ledger_key == PlatformExpenditure.LEDGER_NEW_BUSINESS else qs
        if self.ledger_key == PlatformExpenditure.LEDGER_NEW_BUSINESS:
            return qs.filter(**{f"{field_name}__gt": cutover_at})
        return qs.filter(**{f"{field_name}__lte": cutover_at})

    def _subscription_total(self, start_date, end_date, cutover_at):
        from apps.subscriptions.models import SubscriptionPayment

        qs = SubscriptionPayment.objects.filter(status="completed", completed_at__isnull=False)
        qs = self._apply_date_filter(qs, "completed_at", start_date, end_date)
        overrides = dict(
            PlatformReceiptAllocation.objects.filter(source_type=PlatformReceiptAllocation.SOURCE_SUBSCRIPTION)
            .values_list("source_id", "ledger")
        )
        total = Decimal("0.00")
        for payment in qs.iterator():
            account = overrides.get(str(payment.id)) or payment.business_account
            if not account:
                account = (
                    PlatformExpenditure.LEDGER_NEW_BUSINESS
                    if cutover_at and payment.completed_at > cutover_at
                    else PlatformExpenditure.LEDGER_PRIMARY
                )
            if account == self.ledger_key:
                total += payment.amount
        return total

    def _sms_topup_total(self, start_date, end_date, cutover_at):
        total = Decimal("0.00")
        tenants = Tenant.objects.exclude(schema_name__in=PROTECTED_SCHEMAS)
        overrides = dict(
            PlatformReceiptAllocation.objects.filter(source_type=PlatformReceiptAllocation.SOURCE_SMS)
            .values_list("source_id", "ledger")
        )
        for tenant in tenants.only("schema_name"):
            try:
                with schema_context(tenant.schema_name):
                    qs = SMSUnitTopup.objects.filter(status="completed")
                    qs = self._apply_date_filter(qs, "completed_at", start_date, end_date)
                    for topup in qs.filter(completed_at__isnull=False).iterator():
                        source_id = f"{tenant.schema_name}:{topup.id}"
                        account = overrides.get(source_id)
                        if not account:
                            account = (
                                PlatformExpenditure.LEDGER_NEW_BUSINESS
                                if cutover_at and topup.completed_at > cutover_at
                                else PlatformExpenditure.LEDGER_PRIMARY
                            )
                        if account == self.ledger_key:
                            total += topup.amount_paid
            except Exception as exc:
                logger.warning("Expenditure SMS total skipped schema %s: %s", tenant.schema_name, exc)
        return total

    def _manual_qs(self, start_date, end_date):
        qs = PlatformExpenditure.objects.select_related("created_by").filter(ledger=self.ledger_key)
        if start_date:
            qs = qs.filter(incurred_on__gte=start_date)
        if end_date:
            qs = qs.filter(incurred_on__lte=end_date)
        return qs

    def _transfer_totals(self, start_date, end_date):
        qs = BusinessAccountTransfer.objects.all()
        qs = self._apply_date_filter(qs, "effective_at", start_date, end_date)
        transfer_in = qs.filter(to_ledger=self.ledger_key).aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
        transfer_out = qs.filter(from_ledger=self.ledger_key).aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
        return transfer_in, transfer_out

    def _transfer_rows(self, start_date, end_date, limit=100):
        """This ledger's transfers, signed from its own side (out of it or into it)."""
        qs = BusinessAccountTransfer.objects.filter(
            Q(from_ledger=self.ledger_key) | Q(to_ledger=self.ledger_key)
        )
        qs = self._apply_date_filter(qs, "effective_at", start_date, end_date).order_by("-effective_at")[:limit]
        names = {PlatformExpenditure.LEDGER_PRIMARY: "Account 1", PlatformExpenditure.LEDGER_NEW_BUSINESS: "Account 2"}
        rows = []
        for t in qs:
            outgoing = t.from_ledger == self.ledger_key
            other = t.to_ledger if outgoing else t.from_ledger
            rows.append({
                "id": str(t.id),
                "direction": "out" if outgoing else "in",
                "counter_account": other,
                "counter_account_label": names.get(other, other),
                "amount": self._money(t.amount),
                "reference": t.reference,
                "notes": t.notes or "",
                "effective_at": t.effective_at.isoformat(),
            })
        return rows

    def _manual_totals(self, queryset):
        operating = queryset.filter(
            entry_type__in=(PlatformExpenditure.ENTRY_OPERATING_EXPENSE, PlatformExpenditure.ENTRY_BANK_FEE)
        ).aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
        owner_draws = queryset.filter(entry_type=PlatformExpenditure.ENTRY_OWNER_DRAW).aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
        cash_adjustments = queryset.filter(entry_type=PlatformExpenditure.ENTRY_CASH_ADJUSTMENT).aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
        return operating, owner_draws, cash_adjustments

    def get(self, request):
        _ensure_public()
        start_date, end_date = self._parse_range(request)
        cutover_payment = self._cutover_payment()
        cutover_at = cutover_payment.completed_at if cutover_payment else datetime.fromisoformat("2026-09-29T16:39:59+03:00")
        page = max(int(request.query_params.get("page", 1)), 1)
        page_size = min(max(int(request.query_params.get("page_size", PAGE_SIZE)), 1), 100)

        manual_qs = self._manual_qs(start_date, end_date)
        manual_total, owner_draw_total, cash_adjustment_total = self._manual_totals(manual_qs)
        subscription_total = self._subscription_total(start_date, end_date, cutover_at)
        sms_total = self._sms_topup_total(start_date, end_date, cutover_at)
        accrued_total = subscription_total + sms_total
        net_profit = accrued_total - manual_total
        transfer_in, transfer_out = self._transfer_totals(start_date, end_date)
        calculated_position = net_profit - owner_draw_total - cash_adjustment_total + transfer_in - transfer_out

        count = manual_qs.count()
        start = (page - 1) * page_size
        results = PlatformExpenditureSerializer(manual_qs[start:start + page_size], many=True).data
        ledger_config = self.LEDGER_CONFIG.get(self.ledger_key, self.LEDGER_CONFIG[PlatformExpenditure.LEDGER_PRIMARY])

        return Response({
            "summary": {
                "currency": "KES",
                "ledger": self.ledger_key,
                "ledger_label": ledger_config["label"],
                "ledger_description": ledger_config["description"],
                "ledger_route": ledger_config["route"],
                "cutover_at": cutover_at.isoformat() if cutover_at else None,
                "cutover_verified": bool(cutover_payment),
                "cutover_reference": (
                    cutover_payment.mpesa_receipt
                    or cutover_payment.bank_reference
                    or cutover_payment.payhero_reference
                    or ""
                ) if cutover_payment else "ACCD33A971EF0",
                "cutover_company": (
                    cutover_payment.subscription.company.name
                    if cutover_payment and cutover_payment.subscription and cutover_payment.subscription.company
                    else ""
                ),
                "subscription_payments_total": self._money(subscription_total),
                "sms_topups_total": self._money(sms_total),
                "accrued_total": self._money(accrued_total),
                "manual_expenditure_total": self._money(manual_total),
                "owner_draw_total": self._money(owner_draw_total),
                "cash_adjustment_total": self._money(cash_adjustment_total),
                "net_profit": self._money(net_profit),
                "transfer_in_total": self._money(transfer_in),
                "transfer_out_total": self._money(transfer_out),
                "calculated_position": self._money(calculated_position),
            },
            "count": count,
            "page": page,
            "page_size": page_size,
            "total_pages": (count + page_size - 1) // page_size,
            "results": results,
            "transfers": self._transfer_rows(start_date, end_date),
        })

    def post(self, request):
        _ensure_public()
        serializer = PlatformExpenditureSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        expenditure = serializer.save(created_by=request.user, ledger=self.ledger_key)
        _log_action(
            request.user,
            "create",
            "PlatformExpenditure",
            object_repr=f"{expenditure.title} - {expenditure.currency} {expenditure.amount}",
            object_id=expenditure.id,
            changes=serializer.data,
            request=request,
        )
        return Response(PlatformExpenditureSerializer(expenditure).data, status=status.HTTP_201_CREATED)


class PlatformFinancialReportView(APIView):
    """Combined operating-performance and reconciled cash-position report."""

    permission_classes = SUPERADMIN_PERMS

    def _range(self, request):
        today = timezone.localdate()
        start = parse_date(str(request.query_params.get("start") or "").strip()) or today.replace(month=1, day=1)
        end = parse_date(str(request.query_params.get("end") or "").strip()) or today
        if start > end:
            start, end = end, start
        return start, end

    def get(self, request):
        _ensure_public()
        start, end = self._range(request)
        return Response(FinancialReportBuilder(start, end, PROTECTED_SCHEMAS).build())

    def post(self, request):
        _ensure_public()
        serializer = BusinessAccountBalanceSnapshotSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        values = serializer.validated_data
        previous = BusinessAccountBalanceSnapshot.objects.filter(
            ledger=values["ledger"], balance_at__lt=values["balance_at"]
        ).order_by("-balance_at", "-created_at").first()
        system_balance_before = None
        reconciliation_difference = None
        if previous:
            report_builder = FinancialReportBuilder(
                timezone.localdate(previous.balance_at), timezone.localdate(values["balance_at"]), PROTECTED_SCHEMAS
            )
            movement = report_builder.cash_movements(values["ledger"], previous.balance_at, values["balance_at"])["net"]
            system_balance_before = previous.balance + movement
            reconciliation_difference = values["balance"] - system_balance_before
        snapshot, created = BusinessAccountBalanceSnapshot.objects.update_or_create(
            ledger=values["ledger"],
            balance_at=values["balance_at"],
            defaults={
                "balance": values["balance"],
                "reference": values.get("reference", ""),
                "notes": values.get("notes", ""),
                "system_balance_before": system_balance_before,
                "reconciliation_difference": reconciliation_difference,
                "created_by": request.user,
            },
        )
        _log_action(
            request.user,
            "create" if created else "update",
            "BusinessAccountBalanceSnapshot",
            object_repr=f"{snapshot.get_ledger_display()} - KES {snapshot.balance} at {snapshot.balance_at.isoformat()}",
            object_id=snapshot.id,
            changes=BusinessAccountBalanceSnapshotSerializer(snapshot).data,
            request=request,
        )
        return Response(
            BusinessAccountBalanceSnapshotSerializer(snapshot).data,
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class PlatformFinancialAllocationView(APIView):
    """Audited account mapping for otherwise-correct platform receipts."""

    permission_classes = SUPERADMIN_PERMS

    def post(self, request):
        _ensure_public()
        serializer = PlatformReceiptAllocationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        values = serializer.validated_data
        allocation, created = PlatformReceiptAllocation.objects.update_or_create(
            source_type=values["source_type"],
            source_id=values["source_id"],
            defaults={
                "reference": values.get("reference", ""),
                "ledger": values["ledger"],
                "occurred_at": values.get("occurred_at"),
                "notes": values.get("notes", ""),
                "created_by": request.user,
            },
        )
        _log_action(
            request.user,
            "create" if created else "update",
            "PlatformReceiptAllocation",
            object_repr=f"{allocation.source_type} {allocation.reference or allocation.source_id} -> {allocation.ledger}",
            object_id=allocation.id,
            changes=PlatformReceiptAllocationSerializer(allocation).data,
            request=request,
        )
        return Response(
            PlatformReceiptAllocationSerializer(allocation).data,
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class PlatformFinancialBackupView(APIView):
    """Download an audited recovery bundle for reporting-only financial records."""

    permission_classes = SUPERADMIN_PERMS

    def get(self, request):
        _ensure_public()
        payload = build_financial_backup()
        response = HttpResponse(
            json.dumps(payload, indent=2), content_type="application/json; charset=utf-8"
        )
        response["Content-Disposition"] = (
            f'attachment; filename="internetily-financial-backup-{timezone.localdate().isoformat()}.json"'
        )
        response["Cache-Control"] = "no-store"
        _log_action(
            request.user, "export", "PlatformFinancialBackup",
            object_repr="Platform financial recovery backup", request=request,
        )
        return response


class PlatformExpenditureDetailView(APIView):
    permission_classes = SUPERADMIN_PERMS
    ledger_key = PlatformExpenditure.LEDGER_PRIMARY

    def post(self, request, pk):
        _ensure_public()
        reason = str((request.data or {}).get("reason") or "").strip()
        if not reason:
            return Response({"detail": "Give a reason for this correction."}, status=status.HTTP_400_BAD_REQUEST)
        with transaction.atomic():
            expenditure = get_object_or_404(
                PlatformExpenditure.objects.select_for_update(), pk=pk, ledger=self.ledger_key
            )
            if expenditure.reverses_id or PlatformExpenditure.objects.filter(reverses=expenditure).exists():
                return Response({"detail": "This entry is already a correction or has been reversed."}, status=status.HTTP_400_BAD_REQUEST)
            correction = PlatformExpenditure.objects.create(
                ledger=expenditure.ledger,
                entry_type=expenditure.entry_type,
                category=expenditure.category,
                title=f"Reversal: {expenditure.title}"[:160],
                reference=f"REV-{expenditure.reference}"[:120] if expenditure.reference else "",
                amount=-expenditure.amount,
                currency=expenditure.currency,
                incurred_on=timezone.localdate(),
                notes=reason,
                reverses=expenditure,
                created_by=request.user,
            )
        _log_action(
            request.user, "reverse", "PlatformExpenditure",
            object_repr=f"{expenditure.title} - {expenditure.currency} {expenditure.amount}",
            object_id=expenditure.id,
            changes={"reason": reason, "correction_id": str(correction.id)}, request=request,
        )
        return Response(PlatformExpenditureSerializer(correction).data, status=status.HTTP_201_CREATED)

    def patch(self, request, pk):
        _ensure_public()
        expenditure = get_object_or_404(PlatformExpenditure, pk=pk, ledger=self.ledger_key)
        if expenditure.reverses_id or PlatformExpenditure.objects.filter(reverses=expenditure).exists():
            return Response({"detail": "A reversed entry cannot be edited."}, status=status.HTTP_400_BAD_REQUEST)
        before = PlatformExpenditureSerializer(expenditure).data
        serializer = PlatformExpenditureSerializer(expenditure, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        expenditure = serializer.save()
        _log_action(
            request.user,
            "update",
            "PlatformExpenditure",
            object_repr=f"{expenditure.title} - {expenditure.currency} {expenditure.amount}",
            object_id=expenditure.id,
            changes={"previous": before, "updated": serializer.data},
            request=request,
        )
        return Response(serializer.data)

    def delete(self, request, pk):
        return Response({"detail": "Use a reversal to correct an expenditure entry."}, status=status.HTTP_405_METHOD_NOT_ALLOWED)


class LeadListView(APIView):
    """List leads from the public schema with pagination."""
    permission_classes = SUPERADMIN_PERMS

    def get(self, request):
        _ensure_public()
        from apps.core.models import Lead

        page = int(request.query_params.get("page", 1))
        page_size = int(request.query_params.get("page_size", PAGE_SIZE))
        search = request.query_params.get("search", "").strip()

        qs = Lead.objects.prefetch_related(
            "affiliatereferral_set__affiliate__user"
        ).order_by("-created_at")
        if search:
            qs = qs.filter(
                Q(name__icontains=search) |
                Q(email__icontains=search) |
                Q(company_name__icontains=search) |
                Q(lead_source__icontains=search) |
                Q(referral_name__icontains=search) |
                Q(affiliatereferral__affiliate__referral_code__icontains=search) |
                Q(affiliatereferral__affiliate__user__email__icontains=search) |
                Q(phone__icontains=search)
            ).distinct()

        contacted = request.query_params.get("contacted")
        if contacted == "true":
            qs = qs.filter(is_contacted=True)
        elif contacted == "false":
            qs = qs.filter(is_contacted=False)

        affiliate_referral = request.query_params.get("affiliate_referral")
        if affiliate_referral == "true":
            qs = qs.filter(affiliatereferral__isnull=False).distinct()
        elif affiliate_referral == "false":
            qs = qs.filter(affiliatereferral__isnull=True)

        from apps.affiliate.services import affiliate_lead_data

        total = qs.count()
        start = (page - 1) * page_size
        leads = qs[start:start + page_size]

        results = [
            {
                "id": l.id,
                "name": l.name,
                "email": l.email,
                "phone": l.phone,
                "company_name": l.company_name,
                "lead_source": l.lead_source,
                "referral_name": l.referral_name,
                "affiliate_referral": affiliate_lead_data(l),
                "message": l.message,
                "is_contacted": l.is_contacted,
                "contacted_at": l.contacted_at.isoformat() if l.contacted_at else None,
                "created_at": l.created_at.isoformat(),
            }
            for l in leads
        ]

        return Response({
            "count": total,
            "next": None if (start + page_size) >= total else f"?page={page + 1}",
            "previous": None if page <= 1 else f"?page={page - 1}",
            "results": results,
        })


class LeadStatsView(APIView):
    """Lead analytics — totals, recent counts, and trend."""
    permission_classes = SUPERADMIN_PERMS

    def get(self, request):
        _ensure_public()
        cached = cache.get(LEAD_STATS_CACHE_KEY)
        if cached is not None:
            return Response(cached)

        from apps.core.models import Lead

        now = timezone.now()
        month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

        agg = Lead.objects.aggregate(
            total=Count("id"),
            this_month=Count("id", filter=Q(created_at__gte=month_start)),
            last_30=Count("id", filter=Q(created_at__gte=now - timedelta(days=30))),
            last_7=Count("id", filter=Q(created_at__gte=now - timedelta(days=7))),
            contacted=Count("id", filter=Q(is_contacted=True)),
            affiliate=Count("id", filter=Q(affiliatereferral__isnull=False), distinct=True),
        )
        total = agg["total"]
        contacted = agg["contacted"]
        affiliate = agg["affiliate"]

        sources = list(
            Lead.objects.exclude(lead_source="").values("lead_source")
            .annotate(count=Count("id")).order_by("-count", "lead_source")[:6]
        )

        y, m = month_start.year, month_start.month
        keys = []
        for i in range(5, -1, -1):
            mm, yy = m - i, y
            while mm <= 0:
                mm += 12
                yy -= 1
            keys.append((yy, mm))
        trend_start = timezone.make_aware(datetime(keys[0][0], keys[0][1], 1))
        counts = {
            (r["mo"].year, r["mo"].month): r["c"]
            for r in Lead.objects.filter(created_at__gte=trend_start)
            .annotate(mo=TruncMonth("created_at")).values("mo").annotate(c=Count("id"))
        }

        data = {
            "total": total,
            "this_month": agg["this_month"],
            "last_30_days": agg["last_30"],
            "last_7_days": agg["last_7"],
            "contacted": contacted,
            "not_contacted": total - contacted,
            "affiliate_referrals": affiliate,
            "source_breakdown": sources,
            "trend": [{"month": datetime(yy, mm, 1).strftime("%b %Y"),
                       "count": counts.get((yy, mm), 0)} for yy, mm in keys],
        }
        cache.set(LEAD_STATS_CACHE_KEY, data, 120)
        return Response(data)


class LeadDetailView(APIView):
    """Update a single lead (e.g., toggle contacted status)."""
    permission_classes = SUPERADMIN_PERMS

    def patch(self, request, pk):
        _ensure_public()
        from apps.core.models import Lead

        try:
            lead = Lead.objects.get(pk=pk)
        except Lead.DoesNotExist:
            return Response({"detail": "Lead not found."}, status=404)

        if "is_contacted" in request.data:
            lead.is_contacted = bool(request.data["is_contacted"])
            if lead.is_contacted and not lead.contacted_at:
                lead.contacted_at = timezone.now()
            elif not lead.is_contacted:
                lead.contacted_at = None
            lead.save(update_fields=["is_contacted", "contacted_at"])

        from apps.affiliate.services import affiliate_lead_data

        return Response({
            "id": lead.id,
            "name": lead.name,
            "email": lead.email,
            "phone": lead.phone,
            "company_name": lead.company_name,
            "lead_source": lead.lead_source,
            "referral_name": lead.referral_name,
            "affiliate_referral": affiliate_lead_data(lead),
            "message": lead.message,
            "is_contacted": lead.is_contacted,
            "contacted_at": lead.contacted_at.isoformat() if lead.contacted_at else None,
            "created_at": lead.created_at.isoformat(),
        })


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  SMS OVERVIEW (Superadmin)
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━


class SuperadminSMSOverviewView(APIView):
    """
    GET /api/v1/superadmin/sms/overview/
    Returns all tenants using inbuilt SMS, their wallet balances,
    SMS topup payment history, and the master Bytewave provider balance.
    """
    permission_classes = SUPERADMIN_PERMS

    def get(self, request):
        _ensure_public()
        tenants = (
            Tenant.objects.select_related("company")
            .exclude(schema_name__in=PROTECTED_SCHEMAS)
            .filter(is_active=True)
        )

        tenant_rows = []
        total_inbuilt_units = Decimal("0.00")

        for tenant in tenants:
            try:
                with schema_context(tenant.schema_name):
                    from apps.messaging.models import SMSGatewayConfig, TenantSMSWallet, SMSUnitTopup

                    gateway = SMSGatewayConfig.objects.filter(
                        is_active=True, use_inbuilt_system=True
                    ).first()

                    if not gateway:
                        continue

                    wallet = TenantSMSWallet.objects.filter(is_active=True).first()
                    units = wallet.sms_units if wallet else Decimal("0.00")
                    total_inbuilt_units += units

                    topups = list(
                        SMSUnitTopup.objects.order_by("-created_at")[:5].values(
                            "id", "units_purchased", "amount_paid",
                            "status", "payment_method", "created_at",
                        )
                    )
                    for t in topups:
                        t["created_at"] = t["created_at"].isoformat()
                        t["amount_paid"] = str(t["amount_paid"])

                    tenant_rows.append({
                        "tenant_id": str(tenant.id),
                        "tenant_name": tenant.company.name if tenant.company else tenant.subdomain,
                        "tenant_subdomain": tenant.subdomain,
                        "sms_units": str(units),
                        "sell_price_per_unit": str(wallet.sell_price_per_unit) if wallet else "0.40",
                        "recent_topups": topups,
                    })
            except Exception as exc:
                logger.warning("SMS overview error for %s: %s", tenant.schema_name, exc)

        provider_balance = self._get_bytewave_balance()
        all_topups = self._get_all_topup_history(tenants)

        return Response({
            "total_inbuilt_units": str(total_inbuilt_units),
            "inbuilt_tenant_count": len(tenant_rows),
            "provider_balance": provider_balance,
            "tenants": tenant_rows,
            "all_topups": all_topups,
        })

    def _get_bytewave_balance(self) -> dict:
        from apps.messaging.services.platform_sms_sender import PlatformSMSSender

        return PlatformSMSSender().get_balance()

    def _get_all_topup_history(self, tenants, limit_per_tenant: int = 50) -> list:
        rows = []
        for tenant in tenants:
            try:
                with schema_context(tenant.schema_name):
                    from apps.messaging.models import SMSUnitTopup, SMSGatewayConfig

                    if not SMSGatewayConfig.objects.filter(
                        is_active=True, use_inbuilt_system=True
                    ).exists():
                        continue

                    for t in SMSUnitTopup.objects.order_by("-created_at")[:limit_per_tenant].values(
                        "id", "units_purchased", "amount_paid",
                        "status", "payment_method", "payment_reference",
                        "checkout_request_id", "created_at",
                    ):
                        rows.append({
                            **t,
                            "created_at": t["created_at"].isoformat(),
                            "amount_paid": str(t["amount_paid"]),
                            "tenant_name": tenant.company.name if tenant.company else tenant.subdomain,
                            "tenant_subdomain": tenant.subdomain,
                        })
            except Exception as exc:
                logger.warning("Topup history error for %s: %s", tenant.schema_name, exc)

        rows.sort(key=lambda x: x["created_at"], reverse=True)
        return rows


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  SUBSCRIPTION REMINDERS (Superadmin)
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━


class SubscriptionReminderTemplateView(APIView):
    """GET/PATCH the SMS copy used for subscription payment reminders."""
    permission_classes = SUPERADMIN_PERMS

    def get(self, request):
        _ensure_public()
        from apps.subscriptions.models import SubscriptionReminderTemplate
        from apps.subscriptions.reminder_service import TEMPLATE_VARIABLES

        template = SubscriptionReminderTemplate.get_active()
        return Response({
            'content': template.content,
            'updated_at': template.updated_at,
            'variables': TEMPLATE_VARIABLES,
        })

    def patch(self, request):
        _ensure_public()
        from apps.subscriptions.models import SubscriptionReminderTemplate
        from apps.subscriptions.reminder_service import TEMPLATE_VARIABLES

        content = (request.data.get('content') or '').strip()
        if not content:
            return Response({'detail': 'Template content cannot be empty.'}, status=status.HTTP_400_BAD_REQUEST)

        template = SubscriptionReminderTemplate.get_active()
        template.content = content
        template.save(update_fields=['content', 'updated_at'])

        _log_action(request.user, "update", "SubscriptionReminderTemplate",
                     object_repr="SMS reminder template", changes={'content': content}, request=request)
        return Response({
            'content': template.content,
            'updated_at': template.updated_at,
            'variables': TEMPLATE_VARIABLES,
        })


class SubscriptionReminderBalanceView(APIView):
    """Bytewave master balance — reuses the same lookup as the SMS overview page."""
    permission_classes = SUPERADMIN_PERMS

    def get(self, request):
        _ensure_public()
        from apps.messaging.services.platform_sms_sender import PlatformSMSSender
        from apps.subscriptions.models import PlatformSMSLedger, PlatformSMSWallet

        provider_balance = PlatformSMSSender().get_balance()
        platform_wallet = PlatformSMSWallet.get_active()
        provider_units = None
        if provider_balance.get("success"):
            provider_currency = str(provider_balance.get("currency") or "SMS_UNITS").upper()
            if provider_currency != "KES":
                try:
                    provider_units = Decimal(str(provider_balance.get("balance") or "0"))
                except Exception:
                    provider_units = None
        if provider_units is not None and not platform_wallet.enforce_balance:
            platform_wallet.sms_units = provider_units
            platform_wallet.save(update_fields=["sms_units", "updated_at"])
        ledger_totals = PlatformSMSLedger.objects.aggregate(
            debited_units=Sum('units', filter=Q(entry_type='debit')),
            refunded_units=Sum('units', filter=Q(entry_type='refund')),
        )
        pooled_units = Decimal("0.00")
        inbuilt_tenant_count = 0
        failed_tenants = []

        tenants = (
            Tenant.objects.select_related("company")
            .exclude(schema_name__in=PROTECTED_SCHEMAS)
            .filter(is_active=True)
        )
        for tenant in tenants:
            try:
                with schema_context(tenant.schema_name):
                    gateway = SMSGatewayConfig.objects.filter(
                        is_active=True,
                        use_inbuilt_system=True,
                    ).first()
                    if not gateway:
                        continue

                    inbuilt_tenant_count += 1
                    wallet = TenantSMSWallet.objects.filter(is_active=True).first()
                    if wallet:
                        pooled_units += Decimal(str(wallet.sms_units or "0"))
            except Exception as exc:
                failed_tenants.append({
                    "tenant": tenant.schema_name,
                    "error": str(exc),
                })
                logger.warning("Subscription reminder balance scan failed for %s: %s", tenant.schema_name, exc)

        return Response({
            "success": bool(provider_balance.get("success", False)),
            "balance": float(provider_balance.get("balance") or 0),
            "currency": provider_balance.get("currency") or "SMS_UNITS",
            "error": provider_balance.get("error", ""),
            "provider": provider_balance.get("provider", "bytewave_master"),
            "raw": provider_balance.get("raw"),
            "platform_balance": provider_balance,
            "platform_wallet": {
                "sms_units": str(platform_wallet.sms_units),
                "sell_price_per_unit": str(platform_wallet.sell_price_per_unit),
                "enforce_balance": platform_wallet.enforce_balance,
                "is_active": platform_wallet.is_active,
                "updated_at": platform_wallet.updated_at,
                "debited_units": str(abs(ledger_totals.get('debited_units') or Decimal("0.00"))),
                "refunded_units": str(ledger_totals.get('refunded_units') or Decimal("0.00")),
            },
            "spendable_balance_source": "platform_wallet",
            "total_inbuilt_units": str(pooled_units),
            "tenant_inbuilt_units": {
                "total_units": str(pooled_units),
                "tenant_count": inbuilt_tenant_count,
                "note": "Visibility only. Subscription reminders do not debit tenant SMS wallets.",
            },
            "inbuilt_tenant_count": inbuilt_tenant_count,
            "failed_tenant_count": len(failed_tenants),
            "failed_tenants": failed_tenants[:5],
        })


class SubscriptionReminderLogListView(APIView):
    permission_classes = SUPERADMIN_PERMS

    def get(self, request):
        _ensure_public()
        from apps.subscriptions.models import SubscriptionInvoiceReminderDelivery

        page = int(request.query_params.get('page', 1))
        page_size = min(int(request.query_params.get('page_size', PAGE_SIZE)), 100)
        status_filter = request.query_params.get('status')

        qs = SubscriptionInvoiceReminderDelivery.objects.select_related(
            'subscription__company',
            'tenant',
            'billing_cycle',
        ).order_by('-created_at')
        if status_filter:
            qs = qs.filter(status=status_filter)
        channel_filter = request.query_params.get('channel')
        if channel_filter:
            qs = qs.filter(channel=channel_filter)

        total = qs.count()
        start = (page - 1) * page_size
        rows = qs[start:start + page_size]
        results = []
        for row in rows:
            subscription = getattr(row, 'subscription', None)
            company = getattr(subscription, 'company', None) if subscription else None
            tenant = getattr(row, 'tenant', None)
            billing_cycle = getattr(row, 'billing_cycle', None)
            results.append({
                'id': str(row.id),
                'company_name': getattr(company, 'name', '') or '',
                'tenant_name': getattr(tenant, 'name', '') or getattr(tenant, 'subdomain', '') or '',
                'tenant_subdomain': getattr(tenant, 'subdomain', '') or '',
                'invoice_number': row.invoice_number or '',
                'milestone': row.milestone or '',
                'channel': row.channel or '',
                'recipient_name': row.recipient_name or '',
                'phone_number': row.recipient_phone or '',
                'recipient_phone': row.recipient_phone or '',
                'recipient_email': row.recipient_email or '',
                'status': row.status or '',
                'error': row.error_message or '',
                'period_end': billing_cycle.end_date.isoformat() if billing_cycle and billing_cycle.end_date else None,
                'sent_at': row.sent_at.isoformat() if row.sent_at else None,
                'created_at': row.created_at.isoformat() if row.created_at else None,
            })

        return Response({
            'count': total,
            'page': page,
            'page_size': page_size,
            'results': results,
        })


class SubscriptionReminderRecipientListView(APIView):
    """List tenant subscription contacts and the channels available for a manual reminder."""
    permission_classes = SUPERADMIN_PERMS

    def get(self, request):
        _ensure_public()
        from apps.billing.models import Invoice
        from apps.subscriptions.models import BillingCycle, CompanySubscription
        from apps.subscriptions.reminder_recipients import tenant_billing_recipients
        from apps.subscriptions.tasks import _cycle_is_settled_or_renewed, _decimal_money, _invoice_reminder_target_date

        today = timezone.localdate()
        search = str(request.query_params.get("search") or "").strip().lower()
        status_filter = str(request.query_params.get("status") or "all").strip().lower()
        subscriptions = CompanySubscription.objects.select_related(
            "company",
            "company__tenant",
            "plan",
        ).exclude(company__tenant__schema_name__in=PROTECTED_SCHEMAS)

        results = []
        for subscription in subscriptions:
            tenant = getattr(subscription.company, "tenant", None)
            if not tenant:
                continue

            subscription_expiry = (
                subscription.trial_ends_at
                if subscription.status == "trialing" and subscription.trial_ends_at
                else subscription.current_period_end
            )
            cycle = (
                BillingCycle.objects.filter(
                    tenant=tenant,
                    subscription=subscription,
                    status__in=["active", "invoiced"],
                )
                .order_by("-start_date", "-end_date", "-id")
                .first()
            )
            invoice = None
            if cycle and cycle.invoice_reference:
                try:
                    with schema_context(tenant.schema_name):
                        invoice = Invoice.objects.filter(pk=cycle.invoice_reference).first()
                except Exception as exc:
                    logger.warning("Could not resolve subscription invoice for tenant=%s: %s", tenant.pk, exc)
            due_date = _invoice_reminder_target_date(invoice, cycle) if cycle else (
                subscription_expiry.date() if subscription_expiry else tenant.subscription_expiry
            )
            days_left = (due_date - today).days if due_date else None
            is_settled = bool(cycle and _cycle_is_settled_or_renewed(cycle, invoice))
            amount_due = _decimal_money((invoice.balance or invoice.total_amount) if invoice else 0)
            if subscription.status == "cancelled" or tenant.status == "cancelled":
                reminder_status = "cancelled"
            elif subscription.status == "trialing":
                reminder_status = "trial"
            elif subscription.status in {"expired", "past_due"} or (days_left is not None and days_left < 0):
                reminder_status = "expired"
            elif days_left is not None and days_left <= 5:
                reminder_status = "due_soon"
            else:
                reminder_status = "active"

            recipient_error = ""
            try:
                recipients = tenant_billing_recipients(tenant)
            except Exception as exc:
                logger.warning("Could not resolve reminder contact for tenant=%s: %s", tenant.pk, exc)
                recipients = []
                recipient_error = "The tenant account contact could not be loaded."
            recipient = recipients[0] if recipients else {}
            recipient_name = " ".join(filter(None, [
                str(recipient.get("first_name") or "").strip(),
                str(recipient.get("last_name") or "").strip(),
            ])).strip()
            available_channels = {
                "sms": bool(recipient.get("phone_number")),
                "email": bool(recipient.get("email")),
                "in_app": bool(recipient.get("id")),
            }
            if not recipient and not recipient_error:
                recipient_error = "No active tenant account admin was found."

            row = {
                "tenant_id": str(tenant.pk),
                "cycle_id": str(cycle.pk) if cycle else "",
                "company_name": subscription.company.name,
                "subdomain": tenant.subdomain,
                "plan_name": subscription.plan.name if subscription.plan else "Subscription",
                "subscription_status": subscription.status,
                "reminder_status": reminder_status,
                "expiry": due_date.isoformat() if due_date else None,
                "due_date": due_date.isoformat() if due_date else None,
                "days_left": days_left,
                "invoice_number": invoice.invoice_number if invoice else "",
                "amount_due": str(amount_due),
                "is_settled": is_settled,
                "recipient_name": recipient_name or recipient.get("email") or "Tenant account admin",
                "recipient_email": recipient.get("email") or "",
                "recipient_phone": recipient.get("phone_number") or "",
                "available_channels": available_channels,
                "recipient_error": recipient_error,
                "can_send": reminder_status != "cancelled" and not is_settled and any(available_channels.values()),
            }
            if is_settled:
                row["recipient_error"] = "This billing cycle is already settled or renewed."
            haystack = " ".join([
                row["company_name"], row["subdomain"], row["recipient_name"],
                row["recipient_email"], row["recipient_phone"],
            ]).lower()
            if search and search not in haystack:
                continue
            if status_filter not in {"", "all"} and reminder_status != status_filter:
                continue
            results.append(row)

        priority = {"expired": 0, "due_soon": 1, "active": 2, "trial": 3, "cancelled": 4}
        results.sort(key=lambda row: (
            priority.get(row["reminder_status"], 9),
            row["days_left"] if row["days_left"] is not None else 999999,
            row["company_name"].lower(),
        ))
        counts = {key: 0 for key in ["all", "expired", "due_soon", "active", "trial", "cancelled"]}
        for row in results:
            counts["all"] += 1
            counts[row["reminder_status"]] = counts.get(row["reminder_status"], 0) + 1
        return Response({"count": len(results), "counts": counts, "results": results})


class SubscriptionReminderTestSendView(APIView):
    """Manually trigger the reminder sweep now."""
    permission_classes = SUPERADMIN_PERMS

    def post(self, request):
        from apps.subscriptions.tasks import send_subscription_invoice_reminders
        result = send_subscription_invoice_reminders.delay()
        _log_action(request.user, "trigger", "SubscriptionReminderSweep",
                     object_repr="Manual reminder sweep", request=request)
        return Response({'detail': 'Reminder sweep queued.', 'task_id': result.id})


class SubscriptionReminderManualSendView(APIView):
    """Send a reminder immediately for a selected subscription invoice."""
    permission_classes = SUPERADMIN_PERMS

    def post(self, request):
        _ensure_public()
        from apps.subscriptions.tasks import send_subscription_invoice_reminder_for_cycle

        cycle_id = request.data.get("cycle_id") or request.data.get("invoice_id")
        tenant_id = request.data.get("tenant_id")
        if not cycle_id and not tenant_id:
            return Response({"detail": "tenant_id is required."}, status=status.HTTP_400_BAD_REQUEST)

        channels = request.data.get("channels") or ["sms"]
        if isinstance(channels, str):
            channels = [channels]

        message = str(request.data.get("message") or "").strip()
        if len(message) > 1200:
            return Response(
                {"detail": "The one-off reminder message cannot exceed 1,200 characters."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            result = send_subscription_invoice_reminder_for_cycle(
                cycle_id,
                tenant_id=tenant_id,
                channels=channels,
                message_override=message or None,
            )
        except Exception as exc:
            logger.exception("Manual subscription reminder failed for cycle=%s tenant=%s: %s", cycle_id, tenant_id, exc)
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        _log_action(
            request.user,
            "trigger",
            "SubscriptionReminderManualSend",
            object_repr=f"Manual reminder for {result.get('tenant_name')} {result.get('invoice_number')}",
            object_id=cycle_id or tenant_id,
            changes={"channels": channels, "custom_message": bool(message), "result": result},
            request=request,
        )
        return Response(result)
