"""
Middleware for core functionality: audit logging, tenant switching, company context
"""

import json
import re
import logging
from django.utils.deprecation import MiddlewareMixin
from django.db import connection
from django.conf import settings
from django.http import JsonResponse, HttpResponseNotFound
from django.core.exceptions import PermissionDenied
from django.utils import timezone

from .models import AuditLog, Tenant, Domain, Company

# Get logger for this module
logger = logging.getLogger(__name__)


# ================================
# Public machine-to-server endpoints
# These MUST bypass tenancy, audit logs, company checks, and auth assumptions
# ================================
PUBLIC_ROUTER_PATHS = (
    '/api/v1/network/routers/auth/',
    '/api/v1/network/routers/heartbeat/',
    '/api/v1/network/routers/script/',
    '/api/v1/network/routers/config/',
    '/api/v1/hotspot/captive-portal/',
    '/api/v1/hotspot/login-page/',
    '/api/v1/hotspot/purchase/',
    '/api/v1/hotspot/routers/',
    # ── TR-069 / GenieACS webhooks ────────────────────────────
    # These are called by the GenieACS container on every CWMP
    # auth check and every Inform. They run BEFORE any tenant is
    # known, so they must bypass tenant resolution, audit logging,
    # and subscription enforcement entirely.
    '/api/v1/tr069/webhook/credentials/',
    '/api/v1/tr069/webhook/inform/',
    # ── OpenVPN auth-user-pass-verify ────────────────────────
    # Called ONLY by the openvpn container's auth.sh on every
    # (re)connect. Runs from the container's network namespace
    # without any tenant context, so it must bypass tenancy,
    # audit, and subscription enforcement.
    '/api/v1/vpn/openvpn-auth/',
    # ── ADDED: these were falling through to full tenant DB resolution
    # + SubscriptionEnforcementMiddleware's cross-schema CompanySubscription
    # query on every single request — the actual cause of slowdowns under
    # concurrent hotspot traffic. None of these need that check; they're
    # anonymous end-customer captive-portal actions, not ISP admin actions.
    '/api/v1/hotspot/auto-login/',
    '/api/v1/hotspot/return-trip/',
    '/api/v1/hotspot/phone-reconnect/',
    '/api/v1/hotspot/voucher-redeem/',
    '/api/v1/hotspot/free-trial/',
    '/api/v1/hotspot/device-auth/',
    '/api/v1/hotspot/ads/',
    '/api/v1/hotspot/loyalty-info/',
    '/api/v1/hotspot/loyalty-redeem/',
    '/api/v1/hotspot/scan-devices/',
    '/api/v1/hotspot/chat/',
    '/api/v1/shop/',
)

# Known exploit/secret-scanning probes — reject before any DB/schema work
BOT_SCAN_PREFIXES = (
    '/.env', '/.git', '/.aws', '/.docker', '/wp-admin', '/wp-login',
    '/xmlrpc.php', '/config.php', '/.ssh', '/vendor/', '/.well-known/security.txt',
)


class TenantMainMiddleware(MiddlewareMixin):
    """
    Custom tenant middleware that handles both local and production subdomains.
    - Local:      bluenet.localhost:8000
    - Production: bluenet.netily.co.ke
    - API host:   api.netily.co.ke  → public schema
    - Custom domains: bentrextechnologies.com → tenant lookup via Domain model
    
    FIX: Properly distinguishes between "main app domain" and "unresolved tenant subdomain"
    - Only the main app domain (netily.co.ke, localhost) should fall back to public schema
    - Unresolved subdomains (unknown.netily.co.ke) should 404/error, NOT fallback to public schema
    This replaces django_tenants.middleware.main.TenantMainMiddleware
    """

    # Known base domains — add more as needed
    BASE_DOMAINS = ['localhost', 'netily.co.ke', 'netily.io', 'netily.com']
    # Subdomains that should NOT be treated as tenants
    RESERVED_SUBDOMAINS = {'www', 'api', 'admin', 'app', 'mail', 'smtp', 'ftp', 'cdn', 'static'}

    def _extract_subdomain(self, host):
        """Return (subdomain, base_domain) or (None, host) for main/API domain."""
        for base in self.BASE_DOMAINS:
            if host == base:
                return None, base
            if host.endswith(f'.{base}'):
                sub = host[: -(len(base) + 1)]
                if sub and sub not in self.RESERVED_SUBDOMAINS:
                    return sub, base
                return None, base
        return None, host

    def _resolve_tenant(self, subdomain, full_host):
        """Try to find a tenant by subdomain, then by Domain record.

        Cache-first: routes through apps.core.tenant_cache.resolve_tenant_cached
        which is Redis-backed (10-minute TTL for hits, 30s for negative lookups).
        On a cache hit we only do one indexed PK lookup plus the company join;
        on a miss the cache helper populates Redis for the next 10 minutes.

        The Domain fallback is preserved for custom tenant domains
        (e.g. bentrextechnologies.com) that don't match Tenant.subdomain.
        """
        from .tenant_cache import resolve_tenant_cached

        cached = resolve_tenant_cached(subdomain)
        connection.set_schema_to_public()

        if cached:
            try:
                tenant = Tenant.objects.select_related('company').get(pk=cached['id'])
            except Tenant.DoesNotExist:
                tenant = None
            if tenant:
                company = None
                try:
                    company = tenant.company
                except Exception:
                    pass
                return tenant, company
            # cached id stale (tenant deleted) — fall through to full lookup

        try:
            tenant = Tenant.objects.select_related('company').get(subdomain=subdomain, is_active=True)
        except Tenant.DoesNotExist:
            try:
                domain = Domain.objects.select_related('tenant__company').get(domain=full_host)
                tenant = domain.tenant
            except Domain.DoesNotExist:
                return None, None

        company = None
        try:
            company = tenant.company
        except Exception:
            pass
        return tenant, company

    def process_request(self, request):
        # Block known exploit/secret-scanning probes before any DB/schema work
        if request.path.startswith(BOT_SCAN_PREFIXES):
            return HttpResponseNotFound()

        # Skip public machine-to-server endpoints
        if any(request.path.startswith(p) for p in PUBLIC_ROUTER_PATHS):
            connection.set_schema_to_public()
            request.tenant = None
            request.company = None
            return None

        host = request.get_host().split(':')[0].lower()
        subdomain, base_domain = self._extract_subdomain(host)

        # ============================================================
        # FIX 1 (critical): Don't fall back to public schema for 
        # unresolved tenant subdomains
        # ============================================================
        if subdomain:
            # This host LOOKS like a tenant subdomain pattern (sub.netily.co.ke).
            # If it doesn't resolve to a real tenant, this is NOT a fallback case —
            # it's an unknown/mistyped tenant and must be rejected, never routed
            # to the public schema.
            tenant, company = self._resolve_tenant(subdomain, host)
            if not tenant:
                connection.set_schema_to_public()
                request.tenant = None
                request.company = None
                request.tenant_not_found = True  # flag for views/middleware downstream
                return None
        else:
            # No subdomain pattern detected — could be the main domain (netily.co.ke)
            # or a custom tenant domain (bentrextechnologies.com). Try Domain lookup;
            # if nothing matches, this really is the main app domain — safe to use public schema.
            connection.set_schema_to_public()
            try:
                domain = Domain.objects.select_related('tenant').get(domain=host)
                tenant = domain.tenant
                if tenant and not tenant.is_active:
                    tenant = None
                company = None
                if tenant:
                    try:
                        company = tenant.company
                    except Exception:
                        pass
            except Domain.DoesNotExist:
                tenant, company = None, None

        # If we found a valid tenant, switch to it
        if tenant:
            connection.set_tenant(tenant)
            request.tenant = tenant
            request.company = company
            return None

        # Genuine main/API domain — public schema is correct here.
        connection.set_schema_to_public()
        request.tenant = None
        request.company = None
        return None


class DemoModeReadOnlyMiddleware(MiddlewareMixin):
    """
    Keeps demo workspaces fully browsable while preventing persistent changes.

    This is enforced server-side so direct API calls, stale clients, and hidden
    controls cannot mutate demo tenant data.
    """

    SAFE_METHODS = {'GET', 'HEAD', 'OPTIONS'}
    DEFAULT_DEMO_HOSTS = {'demo.netily.co.ke'}
    DEFAULT_DEMO_TENANTS = {'demo'}
    ALLOWED_WRITE_PATH_PREFIXES = (
        '/api/v1/core/auth/login/',
        '/api/v1/core/auth/login/otp/resend/',
        '/api/v1/core/auth/login/legacy/',
        '/api/v1/core/auth/logout/',
        '/api/v1/core/auth/token/refresh/',
        '/api/v1/core/auth/otp/send/',
        '/api/v1/core/auth/otp/verify/',
        '/api/v1/core/auth/passkey/login/',
        # Tenant AI assistant: chat/feedback/dismiss/delete only touch the
        # assistant's own conversation tables, never ISP business data.
        '/api/v1/ai/chat/',
        '/api/v1/ai/feedback/',
        '/api/v1/ai/insights/',
        '/api/v1/ai/conversations/',
    )

    def process_request(self, request):
        if request.method in self.SAFE_METHODS:
            return None

        if not self._is_demo_request(request):
            return None

        if any(request.path.startswith(p) for p in self.ALLOWED_WRITE_PATH_PREFIXES):
            return None

        logger.info(
            "Blocked demo mode write request method=%s path=%s host=%s",
            request.method,
            request.path,
            request.get_host(),
        )
        return JsonResponse({
            'error': 'demo_mode_read_only',
            'code': 'DEMO_MODE_READ_ONLY',
            'message': 'You are in demo mode. Changes are disabled for this workspace.',
            'detail': 'You are in demo mode. Changes are disabled for this workspace.',
            'demo_mode': True,
        }, status=403)

    def _is_demo_request(self, request):
        host = request.get_host().split(':')[0].lower()
        demo_hosts = {
            str(value).strip().lower()
            for value in getattr(settings, 'DEMO_MODE_HOSTS', self.DEFAULT_DEMO_HOSTS)
            if str(value).strip()
        }
        if host in demo_hosts or host.startswith('demo.'):
            return True

        tenant = getattr(request, 'tenant', None)
        tenant_identifiers = {
            str(getattr(tenant, 'schema_name', '') or '').lower(),
            str(getattr(tenant, 'subdomain', '') or '').lower(),
        }
        demo_tenants = {
            str(value).strip().lower()
            for value in getattr(settings, 'DEMO_MODE_TENANTS', self.DEFAULT_DEMO_TENANTS)
            if str(value).strip()
        }
        return bool(tenant_identifiers & demo_tenants)


class CompanyContextMiddleware(MiddlewareMixin):
    """
    Attaches request.company and request.tenant for authenticated users.
    For superadmin users on a tenant subdomain, temporarily sets
    request.user.company so tenant views that filter by user.company work.
    """
    def process_request(self, request):
        # If tenant is already set by TenantMainMiddleware, use it
        if hasattr(request, 'tenant') and request.tenant:
            # Company is already set by TenantMainMiddleware.
            # Patch authenticated tenant users with the resolved company context
            # when their FK fields are intentionally left null inside tenant schemas.
            if hasattr(request, 'user') and request.user.is_authenticated:
                tenant_company = getattr(request.tenant, 'company', None)
                if tenant_company:
                    if not getattr(request.user, 'company', None):
                        request.user._original_company = None
                        request.user.company = tenant_company
                    if not getattr(request.user, 'tenant', None):
                        request.user._original_tenant = None
                        request.user.tenant = request.tenant
            return None
        
        # For authenticated users, get their company/tenant
        if hasattr(request, 'user') and request.user.is_authenticated:
            request.company = getattr(request.user, 'company', None)
            request.tenant = getattr(request.user, 'tenant', None)
        
        return None


_SENSITIVE = {'password', 'new_password', 'current_password', 'api_key', 'secret',
              'client_secret', 'token', 'pin', 'current_pin', 'otp_code'}

def _redact(obj):
    if isinstance(obj, dict):
        return {k: ('***' if str(k).lower() in _SENSITIVE else _redact(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redact(i) for i in obj]
    return obj


class AuditLogMiddleware(MiddlewareMixin):
    """
    Middleware to log authenticated user actions.
    Skips machine endpoints (routers, heartbeats, etc.)
    """

    def process_request(self, request):
        if any(request.path.startswith(path) for path in PUBLIC_ROUTER_PATHS):
            return None

        request.audit_log_info = {
            'ip_address': self.get_client_ip(request),
            'user_agent': request.META.get('HTTP_USER_AGENT', ''),
        }
        return None

    def process_response(self, request, response):
        if any(request.path.startswith(path) for path in PUBLIC_ROUTER_PATHS):
            return response

        # Don't audit-log housekeeping calls that just mark own notifications read
        if request.path.endswith('/mark_all_read/') or request.path.endswith('/mark_as_read/'):
            return response

        # The AI assistant writes its own metadata-only audit rows; the generic
        # logger would store the request body (the user's chat text).
        if request.path.startswith('/api/v1/ai/'):
            return response

        if (
            hasattr(request, 'audit_log_info')
            and hasattr(request, 'user')
            and request.user.is_authenticated
            and request.method in ['POST', 'PUT', 'PATCH', 'DELETE']
        ):
            self.log_action(request, response)

        return response

    def get_client_ip(self, request):
        x_forwarded_for = request.META.get('HTTP_X_FORWARDED_FOR')
        if x_forwarded_for:
            return x_forwarded_for.split(',')[0].strip()
        return request.META.get('REMOTE_ADDR')

    def log_action(self, request, response):
        try:
            path = request.path
            model_name = self.extract_model_name(path)
            object_id = self.extract_object_id(path)
            action = self.get_action_type(request.method)

            changes = None
            if request.method in ['POST', 'PUT', 'PATCH']:
                try:
                    body = request.body.decode('utf-8')
                    if body:
                        changes = _redact(json.loads(body))
                except Exception:
                    changes = {'data': 'Unable to parse'}

            tenant = getattr(request, 'tenant', None)

            AuditLog.log_action(
                user=request.user,
                action=action,
                model_name=model_name,
                object_id=object_id,
                object_repr=str(object_id) if object_id else '',
                changes=changes,
                ip_address=request.audit_log_info.get('ip_address'),
                user_agent=request.audit_log_info.get('user_agent'),
                tenant=tenant,
            )
        except Exception:
            # Never break the request due to logging failure
            pass

    def extract_model_name(self, path):
        match = re.search(r'/api/v\d+/(.+)', path)
        if not match:
            return 'unknown'

        segments = [
            segment for segment in match.group(1).strip('/').split('/')
            if segment and segment not in {'admin'}
        ]
        if not segments:
            return 'unknown'

        key = '/'.join(segments[:2])
        resource = segments[1] if len(segments) > 1 and segments[0] in {'core', 'billing', 'network', 'hotspot'} else segments[0]
        labels = {
            'core/users': 'User',
            'core/role-access': 'Staff Access Policy',
            'core/leads': 'Lead',
            'core/settings': 'Settings',
            'core/dashboard': 'Dashboard',
            'billing/payments': 'Payment',
            'billing/invoices': 'Invoice',
            'billing/receipts': 'Receipt',
            'billing/vouchers': 'Voucher',
            'billing/payment-methods': 'Payment Method',
            'billing/billing-cycles': 'Billing Cycle',
            'network/routers': 'Router',
            'network/ip-bindings': 'IP Binding',
            'hotspot/plans': 'Hotspot Plan',
            'hotspot/ads': 'Hotspot Ad',
            'support/tickets': 'Ticket',
            'staff/dispatch': 'Dispatch Job',
            'messaging/sms': 'SMS',
            'messaging/templates': 'SMS Template',
            'messaging/campaigns': 'SMS Campaign',
            'messaging/gateway': 'SMS Gateway',
            'messaging/wallet': 'SMS Wallet',
            'notifications': 'Notification',
            'inventory': 'Inventory',
            'radius': 'RADIUS',
        }
        return labels.get(key) or labels.get(segments[0]) or resource.replace('-', ' ').title()

    def extract_object_id(self, path):
        match = re.search(r'/api/v\d+/(.+)', path)
        if not match:
            return None
        for segment in match.group(1).strip('/').split('/'):
            if re.fullmatch(r'\d+|[0-9a-fA-F-]{32,36}', segment):
                return segment
        return None

    def get_action_type(self, method):
        return {
            'POST': 'create',
            'PUT': 'update',
            'PATCH': 'update',
            'DELETE': 'delete',
        }.get(method, 'view')


# ─────────────────────────────────────────────────────────────
# FIX 3: SUBSCRIPTION ENFORCEMENT MIDDLEWARE (P1)
# ─────────────────────────────────────────────────────────────
# This middleware enforces a hard lockout when an ISP's subscription
# is past_due or trial has expired. It blocks all API requests
# except those needed to settle the invoice (billing, subscriptions, auth).
# This ensures ISPs cannot continue using the platform without paying.
# ─────────────────────────────────────────────────────────────

class SubscriptionEnforcementMiddleware(MiddlewareMixin):
    """
    Enforces a hard lockout if the tenant's subscription is past_due or expired.
    Allows access to billing/payment endpoints so they can settle the invoice.
    
    Returns HTTP 402 Payment Required for blocked requests.
    """
    
    def process_request(self, request):
        # 1. Skip public machine endpoints (routers must keep tracking usage)
        if any(request.path.startswith(p) for p in PUBLIC_ROUTER_PATHS):
            return None
        
        # 2. Only block API endpoints
        if not request.path.startswith('/api/'):
            return None
        
        # 3. Restrict allowlist to EXACTLY what is needed to pay the bill
        #    This ensures ISPs cannot access ANY platform functionality until payment is made.
        #    Only the minimal endpoints for viewing lockout status, making payment,
        #    and checking payment status are allowed.
        ALLOWED_PATHS = [
            '/api/v1/subscriptions/current/',  # View their locked status
            '/api/v1/subscriptions/usage/',    # Load billing-cycle usage breakdown for the payment wall
            '/api/v1/subscriptions/billing-cycles/breakdowns/', # Load previous Netily billing cycles while locked
            '/api/v1/subscriptions/pay/',      # Initiate M-Pesa payment
            '/api/v1/subscriptions/payments/', # Poll payment status
            '/api/v1/subscriptions/plans/',    # View available plans (to select & pay)
            '/api/v1/billing/invoices/',       # Load the NET-BILL invoice and line items for payment
            '/api/v1/core/auth/',              # Login/Logout/OTP/Token refresh
            '/api/v1/core/users/me/',          # Identity check (needed after login for auth context)
        ]
        
        # Check if the request path starts with any allowed path
        if any(request.path.startswith(p) for p in ALLOWED_PATHS):
            return None
        
        # 4. Superadmin users bypass subscription enforcement entirely
        if hasattr(request, 'user') and hasattr(request.user, 'is_superuser') and request.user.is_superuser:
            return None

        # 5. Hard block manually suspended tenants for all non-payment API work.
        tenant = getattr(request, 'tenant', None)
        if tenant and getattr(tenant, 'status', None) == 'suspended':
            company_name = getattr(getattr(request, 'company', None), 'name', None) or getattr(tenant, 'subdomain', 'tenant')
            logger.warning("Blocked suspended tenant API request for %s: %s", company_name, request.path)
            return JsonResponse({
                'error': 'tenant_suspended',
                'message': 'This ISP workspace is currently suspended. Please contact Netily Support to restore access.',
                'code': 'TENANT_SUSPENDED',
                'status': 'suspended',
            }, status=403)

        # 5b. Perpetual tenants (demo workspace) are never locked for billing.
        from apps.subscriptions.perpetual import is_perpetual_tenant
        if tenant and is_perpetual_tenant(tenant):
            return None

        # 6. Check subscription state

        # Only enforce if we have a tenant and company
        if tenant and hasattr(request, 'company') and request.company:
            # Use public schema to access subscription models
            from django_tenants.utils import schema_context
            
            with schema_context('public'):
                from apps.subscriptions.models import CompanySubscription, BillingCycle
                
                try:
                    sub = CompanySubscription.objects.select_related('plan').get(company=request.company)
                    
                    # Check if subscription is locked (past_due or overdue billing only)
                    # NOTE: trial_expired is NOT enforced here — the frontend TrialGuard
                    # dialog handles expired trials/periods with an uncloseable payment wall,
                    # allowing dashboard data to load behind it for a better UX.
                    is_locked = False
                    lock_reason = None
                    
                    if sub.status == 'past_due':
                        has_outstanding_net_bill = True
                        try:
                            with schema_context(tenant.schema_name):
                                from apps.billing.models import Invoice

                                has_outstanding_net_bill = (
                                    Invoice.objects.filter(invoice_number__startswith='NET-BILL')
                                    .exclude(status__in=['PAID', 'VOIDED', 'CANCELLED', 'WRITTEN_OFF'])
                                    .filter(balance__gt=0)
                                    .exists()
                                )
                        except Exception as exc:
                            logger.warning(
                                "Could not verify outstanding NET-BILL invoices for %s: %s",
                                request.company.name,
                                exc,
                            )
                        if not has_outstanding_net_bill and sub.current_period_end and sub.current_period_end > timezone.now():
                            sub.status = 'active'
                            if sub.is_trial:
                                sub.is_trial = False
                                sub.converted_from_trial_at = sub.converted_from_trial_at or timezone.now()
                                sub.save(update_fields=['status', 'is_trial', 'converted_from_trial_at'])
                            else:
                                sub.save(update_fields=['status'])
                        else:
                            is_locked = True
                            lock_reason = 'Your subscription payment is past due. Please settle your invoice to restore access.'
                    elif sub.status == 'active':
                        # ── Fallback: catch overdue billing cycles the beat task missed ──
                        from django.utils import timezone as tz
                        overdue_cycles = BillingCycle.objects.filter(
                            tenant=tenant,
                            subscription=sub,
                            status='invoiced',
                            grace_ends_at__lt=tz.now(),
                        )
                        has_unpaid_overdue_cycle = False
                        for cycle in overdue_cycles:
                            invoice_is_settled = False
                            if cycle.invoice_reference:
                                try:
                                    with schema_context(tenant.schema_name):
                                        from apps.billing.models import Invoice

                                        invoice = Invoice.objects.filter(pk=cycle.invoice_reference).first()
                                        if invoice:
                                            invoice_status = str(invoice.status or '').upper()
                                            balance = invoice.balance if invoice.balance is not None else invoice.total_amount
                                            invoice_is_settled = invoice_status == 'PAID' and balance <= 0
                                except Exception as exc:
                                    logger.warning(
                                        "Could not verify overdue subscription invoice %s for %s: %s",
                                        cycle.invoice_reference,
                                        request.company.name,
                                        exc,
                                    )
                            else:
                                try:
                                    with schema_context(tenant.schema_name):
                                        from apps.billing.models import Invoice

                                        invoice = (
                                            Invoice.objects.filter(
                                                invoice_number__startswith='NET-BILL',
                                                service_period_start=cycle.start_date.date(),
                                                service_period_end=cycle.end_date.date(),
                                            )
                                            .exclude(status__in=['VOIDED', 'CANCELLED', 'WRITTEN_OFF'])
                                            .order_by('-created_at', '-id')
                                            .first()
                                        )
                                        if invoice:
                                            invoice_status = str(invoice.status or '').upper()
                                            balance = invoice.balance if invoice.balance is not None else invoice.total_amount
                                            invoice_is_settled = invoice_status == 'PAID' and balance <= 0
                                            if invoice_is_settled:
                                                BillingCycle.objects.filter(pk=cycle.pk).update(invoice_reference=str(invoice.id))
                                except Exception as exc:
                                    logger.warning(
                                        "Could not resolve overdue subscription invoice for cycle %s (%s): %s",
                                        cycle.id,
                                        request.company.name,
                                        exc,
                                    )
                            if invoice_is_settled:
                                BillingCycle.objects.filter(pk=cycle.pk).update(status='paid')
                                continue
                            has_unpaid_overdue_cycle = True
                            break
                        if has_unpaid_overdue_cycle:
                            sub.status = 'past_due'
                            sub.save(update_fields=['status'])
                            is_locked = True
                            lock_reason = 'Your subscription payment is past due. Please settle your invoice to restore access.'
                    
                    if is_locked:
                        logger.warning(
                            f"Blocked API request for {request.company.name}: {request.path} - "
                            f"Reason: {lock_reason}"
                        )
                        
                        return JsonResponse({
                            'error': 'payment_required',
                            'message': lock_reason,
                            'code': 'SUBSCRIPTION_EXPIRED',
                            'status': sub.status,
                            'trial_expired': sub.trial_expired,
                            'allowed_endpoints': [
                                '/api/v1/subscriptions/current/',
                                '/api/v1/subscriptions/usage/',
                                '/api/v1/subscriptions/pay/',
                                '/api/v1/subscriptions/payments/',
                                '/api/v1/subscriptions/plans/',
                                '/api/v1/billing/invoices/',
                                '/api/v1/core/auth/',
                                '/api/v1/core/users/me/',
                            ]
                        }, status=402)  # HTTP 402 Payment Required
                        
                except CompanySubscription.DoesNotExist:
                    # No subscription found - this is a new company still in setup
                    # Allow access but log for monitoring
                    logger.debug(f"No subscription found for {request.company.name}")
                    pass
                except Exception as e:
                    # Log error but don't block - better to let through than lock out due to error
                    logger.error(f"Error checking subscription status for {request.company.name}: {e}")
        
        return None