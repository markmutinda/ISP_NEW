"""
Hotspot Admin Views for Managing Hotspot Plans, Sessions, and Branding

These are AUTHENTICATED endpoints for ISP staff to manage hotspot configuration.
"""

import logging
from rest_framework import viewsets, status, filters, generics
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated, AllowAny
from rest_framework.views import APIView
from django_filters.rest_framework import DjangoFilterBackend
from django.shortcuts import get_object_or_404
from django.db.models import Sum, Count, Q, Max, Case, When, Value, F, IntegerField, DateTimeField
from django.utils import timezone
from datetime import timedelta

from apps.billing.models.hotspot_models import HotspotPlan, HotspotSession, HotspotBranding, HotspotClient
from apps.billing.serializers.hotspot_serializers import (
    HotspotPlanSerializer,
    HotspotSessionSerializer,
    HotspotBrandingSerializer,
    HotspotClientSerializer,
)
from apps.network.models.router_models import Router
from apps.core.models import AuditLog
from apps.core.permissions import HasRoleAccessPolicy, IsAdminOrStaff
from apps.billing.services.hotspot_credentials import device_password
from utils.pagination import StandardResultsSetPagination

logger = logging.getLogger(__name__)


class HotspotPlanViewSet(viewsets.ModelViewSet):
    """
    ViewSet for managing hotspot plans (admin only).
    
    Plans are scoped to routers.
    
    Endpoints:
    - GET    /api/v1/hotspot/admin/routers/{router_id}/plans/
    - POST   /api/v1/hotspot/admin/routers/{router_id}/plans/
    - GET    /api/v1/hotspot/admin/routers/{router_id}/plans/{id}/
    - PATCH  /api/v1/hotspot/admin/routers/{router_id}/plans/{id}/
    - DELETE /api/v1/hotspot/admin/routers/{router_id}/plans/{id}/
    """
    
    serializer_class = HotspotPlanSerializer
    permission_classes = [IsAuthenticated, IsAdminOrStaff, HasRoleAccessPolicy]
    required_rbac_path = "/admin/plans"
    pagination_class = None  # Plans are few per router, return flat array
    filter_backends = [DjangoFilterBackend, filters.OrderingFilter]
    ordering_fields = ['sort_order', 'price', 'name', 'created_at']
    ordering = ['sort_order', 'price']
    
    def get_queryset(self):
        router_id = self.kwargs.get('router_id')
        return HotspotPlan.objects.filter(router_id=router_id)
    
    def get_router(self):
        router_id = self.kwargs.get('router_id')
        return get_object_or_404(Router, id=router_id)

    def _plan_audit_changes(self, plan, extra=None):
        changes = {
            "name": plan.name,
            "router": getattr(plan.router, "name", None) or str(plan.router_id),
            "price": str(plan.price),
            "currency": plan.currency,
            "validity": f"{plan.validity_value} {plan.validity_type}",
            "speed": f"{plan.download_speed}/{plan.upload_speed} {plan.speed_unit}",
            "is_active": plan.is_active,
            "is_free_trial": plan.is_free_trial,
            "is_global_template": plan.is_global_template,
        }
        if extra:
            changes.update(extra)
        return changes

    def _log_plan_action(self, plan, action, extra=None):
        AuditLog.log_action(
            user=self.request.user,
            action=action,
            model_name="Hotspot Plan",
            object_id=str(plan.id),
            object_repr=plan.name,
            changes=self._plan_audit_changes(plan, extra),
            ip_address=self.request.META.get("REMOTE_ADDR"),
            user_agent=self.request.META.get("HTTP_USER_AGENT", ""),
            tenant=getattr(self.request, "tenant", None),
        )
    
    def perform_create(self, serializer):
        """
        Save hotspot plan with router context and handle validation errors politely.
        
        Catches:
        - ValidationError from model's save() method (e.g., duplicate free trial)
        - IntegrityError from database unique constraint (duplicate router+name)
        """
        from django.db import IntegrityError
        from django.core.exceptions import ValidationError
        from rest_framework import serializers
        
        router = self.get_router()
        
        try:
            plan = serializer.save(
                router=router,
                created_by=self.request.user
            )
            self._log_plan_action(plan, "create")
        except ValidationError as e:
            # Catch validation errors from model.save() - primarily free trial duplicate
            # Extract the error message from ValidationError
            error_messages = {}
            if hasattr(e, 'message'):
                # If it's a single message
                error_messages["is_free_trial"] = str(e.message)
            elif hasattr(e, 'messages'):
                # If it's a dict of field errors
                error_messages = e.messages
            else:
                # Fallback
                error_messages["non_field_errors"] = str(e)
            
            raise serializers.ValidationError(error_messages)
        except IntegrityError as e:
            # Catch the unique_together constraint violation for router + name
            error_str = str(e).lower()
            if "router" in error_str and "name" in error_str:
                raise serializers.ValidationError({
                    "name": "A hotspot plan with this name already exists for this specific router."
                })
            # Re-raise any unrelated database integrity issues
            raise e

    def perform_update(self, serializer):
        before = {
            "name": serializer.instance.name,
            "price": str(serializer.instance.price),
            "validity": f"{serializer.instance.validity_value} {serializer.instance.validity_type}",
            "is_active": serializer.instance.is_active,
            "is_free_trial": serializer.instance.is_free_trial,
        }
        plan = serializer.save()
        self._log_plan_action(plan, "update", {"before": before})

    def perform_destroy(self, instance):
        object_id = str(instance.id)
        object_repr = instance.name
        changes = self._plan_audit_changes(instance)
        instance.delete()
        AuditLog.log_action(
            user=self.request.user,
            action="delete",
            model_name="Hotspot Plan",
            object_id=object_id,
            object_repr=object_repr,
            changes=changes,
            ip_address=self.request.META.get("REMOTE_ADDR"),
            user_agent=self.request.META.get("HTTP_USER_AGENT", ""),
            tenant=getattr(self.request, "tenant", None),
        )
    
    @action(detail=False, methods=['post'])
    def reorder(self, request, router_id=None):
        """
        Reorder plans.
        
        POST /api/v1/hotspot/routers/{router_id}/plans/reorder/
        {
            "order": [{"id": "uuid1", "sort_order": 0}, {"id": "uuid2", "sort_order": 1}]
        }
        """
        order_data = request.data.get('order', [])
        
        for item in order_data:
            plan_id = item.get('id')
            sort_order = item.get('sort_order')
            
            if plan_id and sort_order is not None:
                HotspotPlan.objects.filter(
                    id=plan_id, 
                    router_id=router_id
                ).update(sort_order=sort_order)
        AuditLog.log_action(
            user=request.user,
            action="update",
            model_name="Hotspot Plan",
            object_id=str(router_id),
            object_repr="Plan order",
            changes={"event": "reordered", "items": order_data},
            ip_address=request.META.get("REMOTE_ADDR"),
            user_agent=request.META.get("HTTP_USER_AGENT", ""),
            tenant=getattr(request, "tenant", None),
        )
        
        return Response({'status': 'Plans reordered'})
    
    @action(detail=True, methods=['post'])
    def toggle_active(self, request, router_id=None, pk=None):
        """Toggle plan active status"""
        plan = self.get_object()
        plan.is_active = not plan.is_active
        plan.save()
        self._log_plan_action(plan, "update", {"event": "toggle_active"})
        
        return Response({
            'id': str(plan.id),
            'is_active': plan.is_active
        })


class HotspotSessionViewSet(viewsets.ReadOnlyModelViewSet):
    """
    ViewSet for viewing and managing hotspot sessions (admin only).
    
    Sessions are scoped to routers.
    
    Endpoints:
    - GET /api/v1/hotspot/routers/{router_id}/sessions/
    - GET /api/v1/hotspot/routers/{router_id}/sessions/{id}/
    """
    
    serializer_class = HotspotSessionSerializer
    permission_classes = [IsAuthenticated, IsAdminOrStaff, HasRoleAccessPolicy]
    required_rbac_path = "/admin/usage"
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_fields = ['status']
    search_fields = ['phone_number', 'mac_address', 'session_id']
    ordering_fields = ['created_at', 'activated_at', 'expires_at', 'amount']
    ordering = ['-created_at']
    pagination_class = StandardResultsSetPagination
    
    def get_queryset(self):
        router_id = self.kwargs.get('router_id')
        return HotspotSession.objects.filter(router_id=router_id).select_related('plan')
    
    @action(detail=True, methods=['post'])
    def disconnect(self, request, router_id=None, pk=None):
        """
        Disconnect/terminate an active session.
        
        POST /api/v1/hotspot/routers/{router_id}/sessions/{id}/disconnect/
        """
        session = self.get_object()
        
        if session.status != 'active':
            return Response(
                {'error': 'Session is not active'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        session.mark_expired()
        
        # TODO: Send disconnect command to MikroTik router
        # This would call the RouterOS API to disconnect the user
        
        return Response({'status': 'Session disconnected'})
    
    @action(detail=False, methods=['get'])
    def stats(self, request, router_id=None):
        """
        Get session statistics for a router.
        
        GET /api/v1/hotspot/routers/{router_id}/sessions/stats/
        """
        now = timezone.now()
        today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        week_start = today_start - timedelta(days=7)
        month_start = today_start - timedelta(days=30)
        
        sessions = HotspotSession.objects.filter(router_id=router_id)
        
        # Active sessions
        active_count = sessions.filter(
            status='active',
            expires_at__gt=now
        ).count()
        
        # Today stats
        today_sessions = sessions.filter(created_at__gte=today_start)
        today_paid = today_sessions.filter(
            status__in=['active', 'paid', 'expired']
        )
        
        # Revenue stats
        today_revenue = today_paid.aggregate(total=Sum('amount'))['total'] or 0
        week_revenue = sessions.filter(
            created_at__gte=week_start,
            status__in=['active', 'paid', 'expired']
        ).aggregate(total=Sum('amount'))['total'] or 0
        month_revenue = sessions.filter(
            created_at__gte=month_start,
            status__in=['active', 'paid', 'expired']
        ).aggregate(total=Sum('amount'))['total'] or 0
        
        # Session counts
        today_count = today_paid.count()
        week_count = sessions.filter(
            created_at__gte=week_start,
            status__in=['active', 'paid', 'expired']
        ).count()
        month_count = sessions.filter(
            created_at__gte=month_start,
            status__in=['active', 'paid', 'expired']
        ).count()
        
        # Popular plans
        popular_plans = sessions.filter(
            created_at__gte=month_start,
            status__in=['active', 'paid', 'expired']
        ).values('plan__name').annotate(
            count=Count('id'),
            revenue=Sum('amount')
        ).order_by('-count')[:5]
        
        return Response({
            'active_sessions': active_count,
            'today': {
                'sessions': today_count,
                'revenue': float(today_revenue),
            },
            'week': {
                'sessions': week_count,
                'revenue': float(week_revenue),
            },
            'month': {
                'sessions': month_count,
                'revenue': float(month_revenue),
            },
            'popular_plans': list(popular_plans),
        })


class HotspotBrandingView(APIView):
    """
    View for managing hotspot branding per router (admin only).
    
    Endpoints:
    - GET   /api/v1/hotspot/routers/{router_id}/branding/
    - PATCH /api/v1/hotspot/routers/{router_id}/branding/
    - PUT   /api/v1/hotspot/routers/{router_id}/branding/
    """
    
    permission_classes = [IsAuthenticated, IsAdminOrStaff, HasRoleAccessPolicy]
    required_rbac_path = "/admin/settings"
    
    def get_object(self, router_id):
        router = get_object_or_404(Router, id=router_id)
        branding, created = HotspotBranding.objects.get_or_create(
            router=router,
            defaults={
                'company_name': router.name,
                'welcome_title': f'Welcome to {router.name}',
            }
        )
        return branding
    
    def get(self, request, router_id):
        branding = self.get_object(router_id)
        serializer = HotspotBrandingSerializer(branding)
        return Response(serializer.data)
    
    def patch(self, request, router_id):
        branding = self.get_object(router_id)
        serializer = HotspotBrandingSerializer(
            branding, 
            data=request.data, 
            partial=True
        )
        
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data)
        
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
    
    def put(self, request, router_id):
        branding = self.get_object(router_id)
        serializer = HotspotBrandingSerializer(
            branding, 
            data=request.data
        )
        
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data)
        
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class HotspotDashboardView(APIView):
    """
    Global hotspot dashboard stats across all routers (admin only).
    
    GET /api/v1/hotspot/dashboard/
    """
    
    permission_classes = [IsAuthenticated, IsAdminOrStaff, HasRoleAccessPolicy]
    required_rbac_path = "/admin/analytics"
    
    def get(self, request):
        now = timezone.now()
        today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        
        # Router stats
        routers = Router.objects.filter(is_active=True)
        routers_with_plans = Router.objects.filter(
            hotspot_plans__isnull=False
        ).distinct().count()
        
        # Session stats
        sessions = HotspotSession.objects.all()
        
        active_sessions = sessions.filter(
            status='active',
            expires_at__gt=now
        ).count()
        
        today_sessions = sessions.filter(created_at__gte=today_start)
        today_paid = today_sessions.filter(
            status__in=['active', 'paid', 'expired']
        )
        
        today_revenue = today_paid.aggregate(total=Sum('amount'))['total'] or 0
        today_count = today_paid.count()
        
        # Total revenue
        total_revenue = sessions.filter(
            status__in=['active', 'paid', 'expired']
        ).aggregate(total=Sum('amount'))['total'] or 0
        
        # Total plans
        total_plans = HotspotPlan.objects.filter(is_active=True).count()
        
        return Response({
            'routers': {
                'total': routers.count(),
                'with_hotspot': routers_with_plans,
            },
            'sessions': {
                'active': active_sessions,
                'today': today_count,
            },
            'revenue': {
                'today': float(today_revenue),
                'total': float(total_revenue),
            },
            'plans': {
                'total': total_plans,
            }
        })


class GlobalHotspotPlanListView(generics.ListAPIView):
    """
    Get all active hotspot plans across all routers for dropdowns (like the Vouchers page).
    GET /api/v1/hotspot/admin/plans/
    """
    serializer_class = HotspotPlanSerializer
    permission_classes = [IsAuthenticated, IsAdminOrStaff, HasRoleAccessPolicy]
    required_rbac_path = "/admin/plans"
    queryset = HotspotPlan.objects.filter(is_active=True).select_related('router')
    pagination_class = None
    filter_backends = [filters.OrderingFilter]
    ordering = ['router__name', 'price']


class HotspotClientViewSet(viewsets.ReadOnlyModelViewSet):
    """
    ViewSet for viewing transient hotspot clients (admin only).
    
    Endpoints:
    - GET /api/v1/hotspot/admin/clients/
    - GET /api/v1/hotspot/admin/clients/{id}/
    """
    
    serializer_class = HotspotClientSerializer
    permission_classes = [IsAuthenticated, IsAdminOrStaff, HasRoleAccessPolicy]
    required_rbac_path = "/admin/users"
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    search_fields = ['canonical_phone', 'email', 'external_client_id', 'canonical_username']
    ordering_fields = ['last_seen_at', 'first_seen_at', 'total_spend', 'total_sessions']
    ordering = ['-last_seen_at']
    pagination_class = StandardResultsSetPagination
    
    def get_queryset(self):
        # Prefetch sessions to optimize the nested serializer query
        return HotspotClient.objects.prefetch_related('sessions__plan').all()


class ActiveSubscriptionsView(APIView):
    """
    Returns all currently-active subscriptions across PPPoE and Hotspot.
    Designed so the frontend Active Subs tab can consume a single endpoint.

    Response shape:
    {
        "pppoe": [ { ...PPPoE customer data... } ],
        "hotspot": [ { ...hotspot session data... } ],
        "total": 42
    }
    
    UPDATED: Hotspot tab now shows ALL clients (not just active) with pagination.
    FIXED: Return ALL hotspot clients — frontend handles pagination.
    FIXED: Use PostgreSQL DISTINCT ON to deduplicate clients at the DB level.
    """
    permission_classes = [IsAuthenticated, IsAdminOrStaff, HasRoleAccessPolicy]
    required_rbac_path = "/admin/users"

    def get(self, request):
        from apps.radius.models import RadAcct
        from apps.billing.models.hotspot_models import HotspotSession
        
        now = timezone.now()

        # ── PPPoE / Static active subscriptions ─────────────────────────────
        from apps.radius.models import CustomerRadiusCredentials

        pppoe_creds = (
            CustomerRadiusCredentials.objects
            .filter(is_enabled=True)
            .select_related('customer__user', 'bandwidth_profile')
        )

        pppoe_results = []
        for cred in pppoe_creds:
            is_expired = (
                cred.expiration_date is not None and cred.expiration_date <= now
            )
            if is_expired:
                continue

            customer = cred.customer
            user = customer.user if customer else None

            expiry_str = (
                cred.expiration_date.isoformat()
                if cred.expiration_date else None
            )
            days_left = None
            if cred.expiration_date:
                days_left = max(
                    0,
                    int((cred.expiration_date - now).total_seconds() / 86400)
                )

            # Best-effort plan info
            service = customer.services.filter(status='ACTIVE').first() if customer else None
            plan_name = service.plan.name if (service and service.plan) else "No Plan"
            plan_price = (
                float(service.plan.base_price)
                if (service and service.plan) else 0
            )

            pppoe_results.append({
                "type": "pppoe",
                "username": cred.username,
                "canonical_username": None,          # PPPoE uses real name
                "display_name": (
                    customer.full_name if customer else cred.username
                ),
                "phone": user.phone_number if user else None,
                "email": user.email if user else None,
                "customer_code": customer.customer_code if customer else None,
                "plan_name": plan_name,
                "plan_price": plan_price,
                "expiry_date": expiry_str,
                "days_left": days_left,
                "is_unlimited": cred.expiration_date is None,
                "connection_type": cred.connection_type,
                "subscribed_at": cred.created_at.isoformat() if cred.created_at else None,
            })

        # ── Hotspot subscriptions — one effective session per client ──
        # A client can have multiple rows for the same access code: paid purchases,
        # loyalty rewards, free trials, and extra-device slots. The newest row is
        # not necessarily the entitlement that currently controls RADIUS access.
        # Prefer a still-valid active/paid session. Within those, prefer a
        # completed/charged purchase over a complimentary grant, then the furthest
        # expiry. If none is valid, fall back to the newest row for history.
        # Keep DISTINCT ON in PostgreSQL so we don't materialize all session rows.
        all_hotspot_sessions = (
            HotspotSession.objects
            .filter(
                status__in=['active', 'paid', 'expired', 'pending'],
                hotspot_client__isnull=False,
            )
            .select_related('plan', 'router', 'hotspot_client')
            .annotate(
                _has_current_access=Case(
                    When(
                        status__in=('active', 'paid'),
                        expires_at__gt=now,
                        then=Value(1),
                    ),
                    default=Value(0),
                    output_field=IntegerField(),
                ),
                _is_paid_access=Case(
                    When(
                        Q(status__in=('active', 'paid'), expires_at__gt=now)
                        & (Q(payment__status='COMPLETED') | Q(amount__gt=0)),
                        then=Value(1),
                    ),
                    default=Value(0),
                    output_field=IntegerField(),
                ),
                _current_access_expiry=Case(
                    When(
                        status__in=('active', 'paid'),
                        expires_at__gt=now,
                        then=F('expires_at'),
                    ),
                    default=Value(None),
                    output_field=DateTimeField(),
                ),
            )
            .order_by(
                'hotspot_client_id',
                '-_has_current_access',
                '-_is_paid_access',
                '-_current_access_expiry',
                '-activated_at',
                '-created_at',
            )
            .distinct('hotspot_client_id')  # PostgreSQL DISTINCT ON
        )

        # We now have one effective session per client.
        # No Python de-dup loop needed!
        total_hotspot = all_hotspot_sessions.count()
        paginated_sessions = all_hotspot_sessions  # Return ALL, frontend handles pagination

        # Build radacct map for enrichment only (not for filtering)
        open_radacct_usernames = set(
            RadAcct.objects.filter(acctstoptime__isnull=True).values_list('username', flat=True)
        )

        # "Never connected" detection: latest radacct start per access code (1 grouped query)
        sessions_list = list(paginated_sessions)
        _codes = [s.access_code for s in sessions_list if s.access_code]
        last_start_by_user = dict(
            RadAcct.objects.filter(username__in=_codes)
            .values('username')
            .annotate(last_start=Max('acctstarttime'))
            .values_list('username', 'last_start')
        ) if _codes else {}

        hotspot_results = []
        for session in sessions_list:
            # Determine online status for display purposes only — don't use it to filter
            has_open_radacct = bool(session.access_code and session.access_code in open_radacct_usernames)
            is_within_startup_grace = (
                session.activated_at
                and session.activated_at >= now - timedelta(minutes=5)
            )
            
            # Show connection status but always include the session if subscription is valid
            if has_open_radacct:
                online_source = "radacct"
            elif is_within_startup_grace:
                online_source = "hotspot_pending_accounting"
            else:
                online_source = "subscription_active"  # valid subscription, radacct may have been swept

            client = session.hotspot_client
            canonical_phone = None
            if client and client.canonical_phone:
                p = client.canonical_phone
                canonical_phone = p if not p.startswith("MAC-") else None

            days_left = max(
                0, int((session.expires_at - now).total_seconds() / 86400)
            ) if session.expires_at else 0
            hours_left = max(
                0, int((session.expires_at - now).total_seconds() / 3600)
            ) if session.expires_at else 0

            # Subscription status
            subscription_status = session.status  # 'active', 'expired', etc.
            is_active_sub = session.status == 'active' and (session.expires_at and session.expires_at > now)

            _last_start = last_start_by_user.get(session.access_code)
            ever_connected = bool(
                has_open_radacct or (
                    _last_start and session.activated_at
                    and _last_start >= session.activated_at - timedelta(minutes=2)
                )
            )

            hotspot_results.append({
                "type": "hotspot",
                "username": session.access_code,           # e.g. "MXA-BKCS"
                "canonical_username": session.access_code, # same thing
                "display_name": session.access_code,       # shown prominently
                "phone": canonical_phone or session.phone_number,
                "email": client.email if client else None,
                "customer_code": None,                     # no formal customer record
                "plan_name": session.plan.name if session.plan else "Unknown",
                "plan_price": float(session.amount),
                "expiry_date": session.expires_at.isoformat() if session.expires_at else None,
                "days_left": days_left,
                "hours_left": hours_left,
                "is_unlimited": False,
                "connection_type": "HOTSPOT",
                "subscribed_at": session.activated_at.isoformat() if session.activated_at else None,
                "router": session.router.name if session.router else None,
                "mac_address": session.mac_address,
                "session_id": session.session_id,
                # FIXED: Use new online_source field
                "online_source": online_source,
                "is_confirmed_online": has_open_radacct,  # frontend can show a dot indicator
                "pending_accounting_start": is_within_startup_grace,
                # Lifetime analytics for this client
                "client_total_sessions": client.total_sessions if client else 1,
                "client_total_spend": float(client.total_spend) if client else float(session.amount),
                # ADDED: Subscription status fields
                "subscription_status": subscription_status,  # 'active', 'expired', etc.
                "is_active_sub": is_active_sub,
                "ever_connected": ever_connected,
                "client_id": session.hotspot_client_id,  # ADD THIS LINE for client detail fetch
            })

        return Response({
            "pppoe": pppoe_results,
            "hotspot": hotspot_results,
            "total": len(pppoe_results) + len(hotspot_results),
            "hotspot_total": total_hotspot,
            "hotspot_page": 1,  # Frontend handles pagination, always return page 1
            "hotspot_page_size": total_hotspot,  # All items returned at once
        })


class HotspotClientDetailView(APIView):
    """
    GET /api/v1/hotspot/admin/clients/{id}/sessions/
    Returns RADIUS sessions for a hotspot client's canonical_username
    
    DELETE /api/v1/hotspot/admin/clients/{id}/
    Deletes a hotspot client and revokes their RADIUS credentials
    """
    permission_classes = [IsAuthenticated, IsAdminOrStaff, HasRoleAccessPolicy]
    required_rbac_path = "/admin/users"

    def get(self, request, id):
        from apps.radius.models import RadAcct
        try:
            client = HotspotClient.objects.get(id=id)
        except HotspotClient.DoesNotExist:
            return Response({'error': 'Client not found'}, status=404)

        username = client.canonical_username
        if not username:
            return Response({'sessions': [], 'count': 0})

        sessions_qs = RadAcct.objects.filter(
            username=username
        ).select_related('router').order_by('-acctstarttime')

        # Pagination
        page = int(request.query_params.get('page', 1))
        page_size = int(request.query_params.get('page_size', 20))
        total = sessions_qs.count()
        start = (page - 1) * page_size
        sessions = sessions_qs[start:start + page_size]

        def fmt_bytes(b):
            if not b: return '0 B'
            b = int(b)
            for unit in ['B', 'KB', 'MB', 'GB']:
                if b < 1024: return f'{b:.2f} {unit}'
                b /= 1024
            return f'{b:.2f} TB'

        data = []
        for s in sessions:
            total_bytes = (s.acctinputoctets or 0) + (s.acctoutputoctets or 0)
            duration_secs = s.acctsessiontime or 0
            if not duration_secs and s.acctstarttime and s.acctstoptime:
                duration_secs = int((s.acctstoptime - s.acctstarttime).total_seconds())
            h, rem = divmod(duration_secs, 3600)
            m, sec = divmod(rem, 60)
            duration_fmt = f'{h:02d}:{m:02d}:{sec:02d}'

            data.append({
                'id': s.radacctid,
                'mac_address': s.callingstationid or '',
                'ip_address': s.framedipaddress or '',
                'router': s.router.name if s.router else (s.nasipaddress or ''),
                'nas_ip': s.nasipaddress or '',
                'start_time': s.acctstarttime.isoformat() if s.acctstarttime else None,
                'stop_time': s.acctstoptime.isoformat() if s.acctstoptime else None,
                'duration': duration_fmt,
                'duration_seconds': duration_secs,
                'data_total': fmt_bytes(total_bytes),
                'data_upload': fmt_bytes(s.acctinputoctets or 0),
                'data_download': fmt_bytes(s.acctoutputoctets or 0),
                'terminate_cause': s.acctterminatecause or '',
                'is_active': s.acctstoptime is None,
            })

        return Response({
            'client': {
                'id': client.id,
                'canonical_username': client.canonical_username,
                'canonical_phone': client.canonical_phone,
                'total_sessions': client.total_sessions,
                'total_spend': float(client.total_spend),
                'first_seen_at': client.first_seen_at.isoformat() if client.first_seen_at else None,
                'last_seen_at': client.last_seen_at.isoformat() if client.last_seen_at else None,
            },
            'sessions': data,
            'count': total,
            'page': page,
            'page_size': page_size,
            'total_pages': (total + page_size - 1) // page_size,
        })

    # ============================================================
    # BUG 3 FIX: DELETE method - revoke + bulk kick, no revenue touch
    # ============================================================
    def delete(self, request, id):
        """
        Delete a hotspot client: revoke credentials for every access code
        they've ever used (including multi-device slot codes like MXA-BKCS-2),
        close open radacct rows, and kick live hotspot sessions on the
        MikroTik(s).

        Revenue is NOT touched: sessions are bulk-marked 'expired' instead of
        calling refund_or_cancel, so BillingCycle.hotspot_revenue_accumulated
        is never debited. Completed Payment rows (service_type='HOTSPOT')
        survive because Payment.hotspot_session is SET_NULL, so revenue is
        preserved and the reconcile tasks have nothing to correct.
        """
        from django.utils import timezone

        try:
            client = HotspotClient.objects.get(id=id)
        except HotspotClient.DoesNotExist:
            return Response({'error': 'Client not found'}, status=404)

        from apps.billing.models.hotspot_models import HotspotSession

        sessions = list(
            HotspotSession.objects.filter(hotspot_client=client).select_related('router')
        )

        access_codes = set()
        routers = {}
        live_session_ids = []
        for session in sessions:
            if session.access_code:
                access_codes.add(session.access_code)
            if session.router_id:
                routers[session.router_id] = session.router
            if session.status in ('active', 'paid'):
                live_session_ids.append(session.pk)

        if client.canonical_username:
            access_codes.add(client.canonical_username)

        # End access WITHOUT touching revenue: no accumulator reversal, no
        # client spend change. Status 'expired' keeps the session counted by the
        # legacy revenue fallback; completed Payment rows are untouched.
        if live_session_ids:
            now = timezone.now()
            HotspotSession.objects.filter(pk__in=live_session_ids).update(
                status='expired',
                expires_at=now,
                failure_reason='Client deleted by admin',
                updated_at=now,
            )

        from apps.billing.services.hotspot_radius_service import HotspotRadiusService
        HotspotRadiusService().revoke_and_kick_many(
            access_codes, routers=list(routers.values())
        )

        client.delete()
        return Response(status=204)


class HotspotClientPaymentsView(APIView):
    """
    GET /api/v1/hotspot/admin/clients/{id}/payments/?page=1&page_size=15&status=COMPLETED
    Full payment history for a hotspot client (via HotspotSession.hotspot_client).
    """
    permission_classes = [IsAuthenticated, IsAdminOrStaff, HasRoleAccessPolicy]
    required_rbac_path = "/admin/users"

    def get(self, request, id):
        from apps.billing.models.payment_models import Payment

        if not HotspotClient.objects.filter(id=id).exists():
            return Response({'error': 'Client not found'}, status=404)

        try:
            page = max(1, int(request.query_params.get('page', 1)))
            page_size = min(max(1, int(request.query_params.get('page_size', 15))), 100)
        except (TypeError, ValueError):
            page, page_size = 1, 15

        base_qs = Payment.objects.filter(hotspot_session__hotspot_client_id=id)

        # One aggregate query for overall summary (unaffected by status filter)
        agg = base_qs.aggregate(
            total=Count('id'),
            completed_count=Count('id', filter=Q(status='COMPLETED')),
            completed_total=Sum('amount', filter=Q(status='COMPLETED')),
        )

        status_filter = (request.query_params.get('status') or '').strip().upper()
        qs = base_qs.filter(status=status_filter) if status_filter else base_qs
        total = qs.count() if status_filter else agg['total']

        start = (page - 1) * page_size
        rows = (
            qs.select_related('payment_method', 'hotspot_session__plan')
            .order_by('-payment_date', '-id')[start:start + page_size]
        )

        results = []
        for p in rows:
            sess = p.hotspot_session
            results.append({
                'id': p.id,
                'payment_number': p.payment_number,
                'amount': float(p.amount),
                'currency': p.currency or 'KES',
                'status': p.status,
                'mpesa_receipt': p.mpesa_receipt or p.transaction_id or '',
                'payer_phone': p.payer_phone or p.mpesa_phone or '',
                'payment_method': p.payment_method.name if p.payment_method else '',
                'plan_name': sess.plan.name if (sess and sess.plan) else '',
                'access_code': sess.access_code if sess else '',
                'failure_reason': p.failure_reason or '',
                'payment_date': p.payment_date.isoformat() if p.payment_date else None,
            })

        return Response({
            'summary': {
                'total_payments': agg['total'] or 0,
                'completed_count': agg['completed_count'] or 0,
                'completed_total': float(agg['completed_total'] or 0),
            },
            'results': results,
            'count': total,
            'page': page,
            'page_size': page_size,
            'total_pages': (total + page_size - 1) // page_size,
        })


class RouterIncomeView(APIView):
    """
    GET /api/v1/hotspot/admin/routers/{router_id}/income/
    Returns total income generated by a specific router (hotspot + PPPoE).
    Scoped to current tenant — never leaks across routers or tenants.
    
    FIXED: Uses Payment table as single source of truth with service_type.
    service_type is written once at creation and never touched by SET_NULL
    cascades from pruning, so accuracy no longer degrades over time regardless
    of prune window.
    """
    permission_classes = [IsAuthenticated, IsAdminOrStaff, HasRoleAccessPolicy]
    required_rbac_path = "/admin/analytics"

    def get(self, request, router_id):
        from apps.billing.models.payment_models import Payment
        from apps.network.models.router_models import PPPoEUser
        from django.db.models import Sum

        # Verify router exists and user has access (tenant-scoped via Router lookup)
        router = get_object_or_404(Router, id=router_id)

        # FIX 5: Durable fix using service_type — written once at creation,
        # never touched by SET_NULL cascades from pruning.
        hotspot_income = (
            Payment.objects
            .filter(status='COMPLETED', service_type='HOTSPOT', hotspot_sessions__router_id=router_id)
            .distinct()
            .aggregate(total=Sum('amount'))['total'] or 0
        )

        # PPPoE income: completed payments for customers whose active service is on this router
        pppoe_customer_ids = (
            PPPoEUser.objects
            .filter(router_id=router_id, service_connection__isnull=False)
            .values_list('service_connection__customer_id', flat=True)
        )

        pppoe_income = (
            Payment.objects
            .filter(status='COMPLETED', service_type='PPPOE', customer_id__in=pppoe_customer_ids)
            .aggregate(total=Sum('amount'))['total'] or 0
        )

        total = float(hotspot_income) + float(pppoe_income)

        return Response({
            'router_id': router_id,
            'router_name': router.name,
            'hotspot_income': float(hotspot_income),
            'pppoe_income': float(pppoe_income),
            'total_income': total,
        })


# ============================================================
# HOTSPOT SESSION EXTENSION VIEW (for admin manual extension)
# ============================================================

class HotspotSessionExtendView(APIView):
    """
    Extend an active hotspot session's expiration time.

    POST /api/v1/hotspot/admin/sessions/{session_id}/extend/

    Request body options:
    {
        "duration_amount": 1,
        "duration_unit": "HOURS",  # MINUTES, HOURS, DAYS
        // OR
        "expiry_date": "2025-12-31T23:59:59",  # ISO format override
        "send_sms": true                       # optional, default false
    }

    Active sessions are extended; expired sessions are re-activated
    (RADIUS credentials are recreated first).

    Permission: Admin or Staff only.
    """
    permission_classes = [IsAuthenticated, IsAdminOrStaff, HasRoleAccessPolicy]
    required_rbac_path = "/admin/usage"

    def post(self, request, session_id):
        from apps.billing.models.hotspot_models import HotspotSession
        from apps.billing.services.hotspot_radius_service import HotspotRadiusService
        from apps.messaging.services.notification_sender import _fmt_phone
        from django.db import connection
        from django.utils.dateparse import parse_datetime

        # Active sessions are extended; expired sessions are re-activated.
        try:
            session = HotspotSession.objects.select_related(
                'plan', 'router', 'hotspot_client'
            ).get(session_id=session_id, status__in=['active', 'expired'])
        except HotspotSession.DoesNotExist:
            return Response(
                {'error': 'Active or expired session not found'},
                status=status.HTTP_404_NOT_FOUND
            )

        now = timezone.now()
        reactivating = session.status == 'expired'
        send_sms = str(request.data.get('send_sms', 'false')).lower() in ('1', 'true', 'yes')

        duration_amount = request.data.get('duration_amount', 1)
        duration_unit = str(request.data.get('duration_unit', 'HOURS')).upper()
        expiry_date_str = request.data.get('expiry_date')

        base_time = session.expires_at if (session.expires_at and session.expires_at > now) else now

        if expiry_date_str:
            new_expiry = parse_datetime(expiry_date_str)
            if not new_expiry:
                return Response(
                    {'error': 'Invalid expiry_date format. Use ISO format e.g., 2025-12-31T23:59:59'},
                    status=status.HTTP_400_BAD_REQUEST
                )
            if timezone.is_naive(new_expiry):
                new_expiry = timezone.make_aware(new_expiry)
            if new_expiry <= now:
                return Response(
                    {'error': 'Expiry date must be in the future'},
                    status=status.HTTP_400_BAD_REQUEST
                )
        else:
            try:
                duration_amount = int(duration_amount)
                if duration_amount <= 0:
                    raise ValueError()
            except (TypeError, ValueError):
                return Response(
                    {'error': 'duration_amount must be a positive integer'},
                    status=status.HTTP_400_BAD_REQUEST
                )
            delta = {
                'MINUTES': timedelta(minutes=duration_amount),
                'HOURS': timedelta(hours=duration_amount),
                'DAYS': timedelta(days=duration_amount),
            }.get(duration_unit)
            if not delta:
                return Response(
                    {'error': 'duration_unit must be MINUTES, HOURS, or DAYS'},
                    status=status.HTTP_400_BAD_REQUEST
                )
            new_expiry = base_time + delta

        old_expiry = session.expires_at

        if reactivating:
            # RADIUS rows were rejected/deleted on expiry -> recreate them first.
            # If this fails nothing has been changed in the DB.
            if not session.access_code:
                return Response({'error': 'Session has no access code'}, status=status.HTTP_400_BAD_REQUEST)
            ok = HotspotRadiusService().create_hotspot_credentials(
                username=session.access_code,
                password=device_password(session.access_code),
                router=session.router,
                plan=session.plan,
                expires_at=new_expiry,
                mac_address=session.mac_address or '',
            )
            if not ok:
                return Response(
                    {'error': 'Failed to restore RADIUS credentials. Please try again.'},
                    status=status.HTTP_500_INTERNAL_SERVER_ERROR
                )
            session.status = 'active'
            session.expires_at = new_expiry
            session.save(update_fields=['status', 'expires_at', 'updated_at'])
            logger.info(
                f"Expired session {session.session_id} re-activated until {new_expiry} "
                f"by {request.user.username}"
            )
        else:
            session.expires_at = new_expiry
            session.save(update_fields=['expires_at', 'updated_at'])
            try:
                added_minutes = int((new_expiry - base_time).total_seconds() / 60)
                HotspotRadiusService().extend_session(
                    username=session.access_code,
                    additional_minutes=added_minutes,
                    new_expires_at=new_expiry,
                )
                logger.info(
                    f"Session {session.session_id} extended from {old_expiry} to {new_expiry} "
                    f"by {request.user.username}"
                )
            except Exception as e:
                logger.warning(
                    f"RADIUS extension failed for session {session.session_id} "
                    f"(session expiry already updated in DB): {e}"
                )

        # ── Optional SMS (async, via the tenant's active gateway) ──
        sms_status = 'disabled'
        if send_sms:
            client = session.hotspot_client
            candidates = []
            if client and client.canonical_phone and not client.canonical_phone.startswith('MAC-'):
                candidates.append(client.canonical_phone)
            candidates.append(session.phone_number)
            phone = next((p for p in (_fmt_phone(c) for c in candidates if c) if p), '')
            if phone:
                from apps.messaging.tasks import send_hotspot_extension_sms
                send_hotspot_extension_sms.delay(session.session_id, connection.schema_name, phone)
                sms_status = 'queued'
            else:
                sms_status = 'no_phone'

        extension_display = ""
        if not expiry_date_str:
            unit_label = {'MINUTES': 'minute(s)', 'HOURS': 'hour(s)', 'DAYS': 'day(s)'}[duration_unit]
            extension_display = f"{duration_amount} {unit_label}"

        return Response({
            'status': 'success',
            'session_id': session_id,
            'reactivated': reactivating,
            'old_expiry': old_expiry.isoformat() if old_expiry else None,
            'new_expiry': new_expiry.isoformat(),
            'extension': extension_display,
            'sms': sms_status,
            'message': (
                f'Session {"re-activated" if reactivating else "extended"} to '
                f'{new_expiry.strftime("%b %d %Y %H:%M")}'
            ),
        })


# ============================================================
# HOTSPOT NETWORK SCAN VIEW (PUBLIC - for TV MAC detection)
# ============================================================

def _guess_device_label(mac: str, hostname: str) -> str:
    """
    Make a friendly guess at device type from MAC OUI or hostname.
    """
    if hostname and hostname.strip():
        return hostname.strip()
    
    # Common TV/streaming device OUI prefixes (first 3 octets)
    tv_ouis = {
        'B8:BC:1B': 'Samsung TV',
        'A4:C0:E1': 'Samsung TV',
        'F0:25:B7': 'LG TV',
        '78:5D:C8': 'LG TV',
        'C8:63:F1': 'Sony TV',
        '00:13:A9': 'Sony TV',
        'BC:9F:EF': 'Roku',
        'D4:E8:80': 'Amazon Fire TV',
        'FC:65:DE': 'Amazon Fire TV',
        '78:8A:20': 'Apple TV',
        'F4:F1:5A': 'Apple TV',
        '88:6B:0F': 'Apple TV',
        '00:23:DF': 'Apple TV',
        '00:1E:52': 'Apple TV',
        '50:03:8B': 'Xiaomi TV',
        '34:42:3C': 'Xiaomi TV',
        'A8:8A:3F': 'Xiaomi TV',
        'CC:7F:52': 'Google TV',
        'D8:5D:4C': 'Google TV',
        '7C:2E:0D': 'Google TV',
        '00:17:88': 'Nvidia Shield',
        '8C:5D:34': 'Nvidia Shield',
        '08:00:27': 'Virtual Device',
        '52:54:00': 'Virtual Device',
    }
    
    # Extract OUI (first 8 characters, e.g., "B8:BC:1B")
    mac_clean = mac.replace(':', '').replace('-', '').upper()
    if len(mac_clean) >= 6:
        oui = ':'.join([mac_clean[i:i+2] for i in range(0, 6, 2)])
        if oui in tv_ouis:
            return tv_ouis[oui]
    
    return 'Unknown device'


class HotspotNetworkScanView(APIView):
    """
    GET /api/v1/hotspot/scan-devices/?router_id=...&tenant=...
    
    PUBLIC — scans router DHCP leases to find devices on same network.
    Used by captive portal to help user identify TV's MAC address.
    
    This endpoint requires no authentication because it's called from
    the public hotspot login page.
    """
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request):
        from django_tenants.utils import schema_context, get_public_schema_name
        from django.db.models import Q

        router_id = request.query_params.get('router_id')
        tenant_subdomain = request.query_params.get('tenant')

        if not router_id or not tenant_subdomain:
            return Response({'devices': []})

        # Find tenant by subdomain or schema_name
        try:
            from apps.core.models import Tenant
            with schema_context(get_public_schema_name()):
                tenant = Tenant.objects.filter(
                    Q(subdomain=tenant_subdomain) | Q(schema_name=tenant_subdomain),
                    is_active=True
                ).first()
            
            if not tenant:
                logger.warning(f"HotspotNetworkScanView: Tenant not found for {tenant_subdomain}")
                return Response({'devices': []})
        except Exception as e:
            logger.warning(f"HotspotNetworkScanView: Tenant lookup error: {e}")
            return Response({'devices': []})

        # Switch to tenant schema
        with schema_context(tenant.schema_name):
            try:
                router = Router.objects.get(id=router_id, is_active=True)
            except (Router.DoesNotExist, ValueError) as e:
                logger.warning(f"HotspotNetworkScanView: Router {router_id} not found: {e}")
                return Response({'devices': []})

            devices = []
            try:
                # Import MikroTik API integration
                from apps.network.integrations.mikrotik_api import MikrotikAPI
                
                # Create API client and fetch DHCP leases
                api = MikrotikAPI(router)
                leases = api.get_dhcp_leases()  # returns list of dicts with 'mac-address', 'address', 'host-name'
                
                for lease in leases:
                    mac = lease.get('mac-address', '')
                    ip = lease.get('address', '')
                    hostname = lease.get('host-name', '') or lease.get('comment', '')
                    
                    if not mac or not ip:
                        continue
                    
                    # Build a human-readable label
                    label = _guess_device_label(mac, hostname)
                    
                    # MASK last 4 characters of MAC address for privacy
                    # Example: AA:BB:CC:DD:EE:FF -> AA:BB:CC:DD:EE:****
                    mac_upper = mac.upper()
                    mac_masked = mac_upper[:-4] + '****' if len(mac_upper) >= 4 else mac_upper
                    
                    devices.append({
                        'mac': mac_upper,
                        'ip': ip,
                        'label': label,
                        'mac_masked': mac_masked,  # Masked version for display
                    })
                    
            except Exception as e:
                logger.warning(f"HotspotNetworkScanView: DHCP scan failed for router {router_id}: {e}")
                # Return empty list gracefully — frontend handles this
            
            # Cap at 30 devices to avoid overwhelming the frontend
            return Response({'devices': devices[:30]})
