# apps/billing/views/InvoiceViews.py
from rest_framework import viewsets, status, filters
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.permissions import IsAuthenticated
from django_filters.rest_framework import DjangoFilterBackend
from django.utils import timezone
from django.db.models import Q, Sum, Count
from rest_framework import serializers
from decimal import Decimal
import json

# Use your existing permissions
from apps.core.permissions import HasRoleAccessPolicy, IsCompanyAdmin, IsCompanyStaff, IsCompanyMember
from apps.core.models import AuditLog, Company
from ..models.billing_models import Plan, BillingCycle, Invoice, InvoiceItem
from ..serializers import (
    PlanSerializer, PlanCreateSerializer,
    BillingCycleSerializer, InvoiceSerializer, InvoiceItemSerializer, 
    InvoiceCreateSerializer, InvoiceDetailSerializer
)

from ..calculators.invoice_calculator import InvoiceCalculator


class PlanViewSet(viewsets.ModelViewSet):
    """
    ViewSet for managing internet plans
    """
    queryset = Plan.objects.all()
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_fields = ['plan_type', 'is_active', 'is_public', 'is_popular']
    search_fields = ['name', 'code', 'description']
    ordering_fields = ['name', 'base_price', 'created_at', 'subscriber_count']
    ordering = ['-created_at']
    required_rbac_path = "/admin/plans"
    
    def get_serializer_class(self):
        """Return appropriate serializer based on action"""
        if self.action in ['create', 'update', 'partial_update']:
            return PlanCreateSerializer
        return PlanSerializer
    
    def get_permissions(self):
        """Set permissions based on action"""
        if self.action in ['public']:
            return [AllowAny()]
        elif self.action in ['create', 'update', 'partial_update', 'destroy', 'toggle_active']:
            return [IsAuthenticated(), IsCompanyAdmin(), HasRoleAccessPolicy()]
        else:
            return [IsAuthenticated(), IsCompanyStaff(), HasRoleAccessPolicy()]
    
    def perform_create(self, serializer):
        """Save plan with creator info and handle duplicate names politely."""
        from django.db import IntegrityError
        user = self.request.user
        
        try:
            plan = serializer.save(created_by=user)
            AuditLog.log_action(
                user=user,
                action="create",
                model_name="Plan",
                object_id=str(plan.id),
                object_repr=plan.name,
                changes={
                    "name": plan.name,
                    "plan_type": plan.plan_type,
                    "base_price": str(plan.base_price),
                    "is_active": plan.is_active,
                },
                ip_address=self.request.META.get("REMOTE_ADDR"),
                user_agent=self.request.META.get("HTTP_USER_AGENT", ""),
                tenant=getattr(self.request, "tenant", None),
            )
        except IntegrityError as e:
            # Intercept the database unique constraint violation smoothly
            if "billing_plan_code_key" in str(e):
                raise serializers.ValidationError({
                    "name": "A billing plan with this name or configuration already exists."
                })
            # Re-raise any unrelated database integrity issues
            raise e

    def perform_update(self, serializer):
        before = {
            "name": serializer.instance.name,
            "plan_type": serializer.instance.plan_type,
            "base_price": str(serializer.instance.base_price),
            "is_active": serializer.instance.is_active,
        }
        plan = serializer.save(updated_by=self.request.user)
        AuditLog.log_action(
            user=self.request.user,
            action="update",
            model_name="Plan",
            object_id=str(plan.id),
            object_repr=plan.name,
            changes={
                "before": before,
                "after": {
                    "name": plan.name,
                    "plan_type": plan.plan_type,
                    "base_price": str(plan.base_price),
                    "is_active": plan.is_active,
                },
            },
            ip_address=self.request.META.get("REMOTE_ADDR"),
            user_agent=self.request.META.get("HTTP_USER_AGENT", ""),
            tenant=getattr(self.request, "tenant", None),
        )
    
    @action(detail=True, methods=['post'])
    def toggle_active(self, request, pk=None):
        """Toggle plan active status"""
        plan = self.get_object()
        plan.is_active = not plan.is_active
        plan.updated_by = request.user
        plan.save()
        AuditLog.log_action(
            user=request.user,
            action="update",
            model_name="Plan",
            object_id=str(plan.id),
            object_repr=plan.name,
            changes={"is_active": plan.is_active, "event": "toggle_active"},
            ip_address=request.META.get("REMOTE_ADDR"),
            user_agent=request.META.get("HTTP_USER_AGENT", ""),
            tenant=getattr(request, "tenant", None),
        )
        
        return Response({
            'id': plan.id,
            'is_active': plan.is_active,
            'message': f'Plan {"activated" if plan.is_active else "deactivated"} successfully'
        })
    
    @action(detail=False, methods=['get'], permission_classes=[AllowAny])
    def public(self, request):
        """Public endpoint for customer-facing plan listing"""
        plans = self.get_queryset()
        page = self.paginate_queryset(plans)
        
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        
        serializer = self.get_serializer(plans, many=True)
        return Response(serializer.data)
    
    @action(detail=False, methods=['get'])
    def dashboard_stats(self, request):
        """Get plans dashboard statistics"""
        queryset = self.get_queryset()
        
        from apps.billing.models.hotspot_models import HotspotPlan

        total_plans = queryset.count()
        active_plans = queryset.filter(is_active=True).count()
        inactive_plans = queryset.filter(is_active=False).count()
        
        # Count by plan type (Plan model only)
        hotspot_plans_in_plan_model = queryset.filter(plan_type='HOTSPOT').count()
        pppoe_plans = queryset.filter(plan_type='PPPOE').count()
        static_plans = queryset.filter(plan_type='STATIC').count()
        internet_plans = queryset.filter(plan_type='INTERNET').count()
        addon_plans = queryset.filter(plan_type='ADDON').count()
        bundle_plans = queryset.filter(plan_type='BUNDLE').count()
        topup_plans = queryset.filter(plan_type='TOPUP').count()
        
        # ADD: Also count HotspotPlan model records (these are the real hotspot plans)
        hotspot_plans_count = HotspotPlan.objects.filter(is_active=True).count()
        # Combine both sources for the hotspot count
        total_hotspot = hotspot_plans_in_plan_model + hotspot_plans_count
        
        # Calculate total subscribers
        total_subscribers = sum(plan.subscriber_count for plan in queryset)
        
        # Count popular plans
        popular_plans = queryset.filter(is_popular=True).count()
        
        stats = {
            'total_plans': total_plans + hotspot_plans_count,
            'active_plans': active_plans + hotspot_plans_count,
            'inactive_plans': inactive_plans,
            'hotspot_plans': total_hotspot,
            'pppoe_plans': pppoe_plans,
            'static_plans': static_plans,
            'internet_plans': internet_plans,
            'addon_plans': addon_plans,
            'bundle_plans': bundle_plans,
            'topup_plans': topup_plans,
            'total_subscribers': total_subscribers,
            'popular_plans': popular_plans,
        }
        
        return Response(stats)
    
    @action(detail=False, methods=['get'])
    def types(self, request):
        """Get all plan types with counts"""
        queryset = self.get_queryset()
        
        plan_types = []
        for choice in Plan.PLAN_TYPE_CHOICES:
            type_code, type_name = choice
            count = queryset.filter(plan_type=type_code).count()
            active_count = queryset.filter(plan_type=type_code, is_active=True).count()
            
            plan_types.append({
                'type': type_code,
                'name': type_name,
                'count': count,
                'active_count': active_count
            })
        
        return Response(plan_types)
    
    @action(detail=False, methods=['get'])
    def summary(self, request):
        """Get plans summary for dashboard"""
        queryset = self.get_queryset()
        
        # Get revenue potential
        total_revenue_potential = queryset.filter(is_active=True).aggregate(
            Sum('base_price')
        )['base_price__sum'] or Decimal('0')
        
        # Get average price
        avg_price = queryset.filter(is_active=True).aggregate(
            avg_price=Sum('base_price') / Count('id')
        )['avg_price'] or Decimal('0')
        
        # Get speed distribution
        speed_distribution = []
        speed_ranges = [
            (0, 10, '0-10 Mbps'),
            (11, 25, '11-25 Mbps'),
            (26, 50, '26-50 Mbps'),
            (51, 100, '51-100 Mbps'),
            (101, 1000, '100+ Mbps')
        ]
        
        for min_speed, max_speed, label in speed_ranges:
            count = queryset.filter(
                is_active=True,
                download_speed__gte=min_speed,
                download_speed__lte=max_speed
            ).count()
            
            if count > 0:
                speed_distribution.append({
                    'range': label,
                    'count': count
                })
        
        summary = {
            'total_revenue_potential': total_revenue_potential,
            'average_price': avg_price,
            'speed_distribution': speed_distribution,
            'top_plans': PlanSerializer(
                queryset.filter(is_active=True).order_by('-subscriber_count')[:5],
                many=True
            ).data
        }
        
        return Response(summary)

    def get_queryset(self):
        """Filter plans for the current tenant."""
        user = self.request.user

        # Public endpoint: only active public plans
        if self.action == 'public':
            return Plan.objects.filter(is_active=True, is_public=True)

        # django-tenants handles schema isolation via middleware.
        # No company filter needed — all queries are already scoped to the tenant schema.
        if user.is_superuser:
            schema_name = self.request.query_params.get('schema_name')
            if schema_name:
                return Plan.objects.filter(schema_name=schema_name)
            return Plan.objects.all()

        # Non-superusers see all plans in their current tenant schema
        return Plan.objects.all()


class BillingCycleViewSet(viewsets.ModelViewSet):
    """
    ViewSet for managing billing cycles
    """
    queryset = BillingCycle.objects.all()
    serializer_class = BillingCycleSerializer
    permission_classes = [IsAuthenticated, IsCompanyStaff, HasRoleAccessPolicy]
    required_rbac_path = "/admin/invoices"
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_fields = ['status', 'is_locked', 'schema_name']
    search_fields = ['cycle_code', 'name', 'notes']
    ordering_fields = ['start_date', 'end_date', 'created_at']

    def get_queryset(self):
        """
        BillingCycle is tenant-scoped by schema.
        Avoid filtering by nonexistent `company` field.
        """
        qs = BillingCycle.objects.all()
        user = self.request.user

        # Optional filtering only on real model fields
        status_param = self.request.query_params.get('status')
        if status_param:
            qs = qs.filter(status=status_param)

        is_locked_param = self.request.query_params.get('is_locked')
        if is_locked_param is not None:
            if str(is_locked_param).lower() in ('true', '1'):
                qs = qs.filter(is_locked=True)
            elif str(is_locked_param).lower() in ('false', '0'):
                qs = qs.filter(is_locked=False)

        if user.is_superuser:
            schema_name = self.request.query_params.get('schema_name')
            if schema_name:
                qs = qs.filter(schema_name=schema_name)

        return qs

    def perform_create(self, serializer):
        serializer.save(created_by=self.request.user)

    @action(detail=True, methods=['post'])
    def close_cycle(self, request, pk=None):
        """Close billing cycle"""
        billing_cycle = self.get_object()
        if billing_cycle.close_cycle(request.user):
            return Response({'status': 'success', 'message': 'Billing cycle closed'})
        return Response(
            {'status': 'error', 'message': 'Cannot close billing cycle'},
            status=status.HTTP_400_BAD_REQUEST
        )
    
    @action(detail=True, methods=['post'])
    def calculate_totals(self, request, pk=None):
        """Calculate cycle totals"""
        billing_cycle = self.get_object()
        billing_cycle.calculate_totals()
        return Response({'status': 'success', 'message': 'Totals calculated'})
    
    @action(detail=False, methods=['get'])
    def current(self, request):
        """Get current billing cycle"""
        today = timezone.now().date()
        billing_cycle = self.get_queryset().filter(
            start_date__lte=today,
            end_date__gte=today,
            status='OPEN'
        ).first()
        
        if billing_cycle:
            serializer = self.get_serializer(billing_cycle)
            return Response(serializer.data)
        return Response(
            {'status': 'error', 'message': 'No current billing cycle'},
            status=status.HTTP_404_NOT_FOUND
        )
    
    @action(detail=True, methods=['get'])
    def summary(self, request, pk=None):
        """Get billing cycle summary"""
        billing_cycle = self.get_object()
        
        # Calculate summary - removed company reference
        from ..models.payment_models import Payment
        from customers.models import Customer
        
        total_customers = Customer.objects.count()
        active_customers = Customer.objects.filter(status='ACTIVE').count()
        
        total_invoices = billing_cycle.invoices.count()
        paid_invoices = billing_cycle.invoices.filter(status='PAID').count()
        overdue_invoices = billing_cycle.invoices.filter(status='OVERDUE').count()
        
        total_payments = Payment.objects.filter(
            invoice__billing_cycle=billing_cycle,
            status='COMPLETED'
        ).count()
        
        summary = {
            'cycle': billing_cycle.cycle_code,
            'total_customers': total_customers,
            'active_customers': active_customers,
            'total_invoices': total_invoices,
            'paid_invoices': paid_invoices,
            'overdue_invoices': overdue_invoices,
            'collection_rate': (paid_invoices / total_invoices * 100) if total_invoices > 0 else 0,
            'total_payments': total_payments,
            'total_amount': billing_cycle.total_amount,
            'total_paid': billing_cycle.total_paid,
            'total_outstanding': billing_cycle.total_outstanding,
        }
        
        return Response(summary)


# ============================================================
# FIXED: InvoiceViewSet - All 7 fixes applied
# ============================================================
class InvoiceViewSet(viewsets.ModelViewSet):
    """
    ViewSet for managing invoices
    """
    queryset = Invoice.objects.all()
    permission_classes = [IsAuthenticated, IsCompanyStaff, HasRoleAccessPolicy]
    required_rbac_path = "/admin/invoices"
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_fields = ['status', 'is_overdue', 'customer', 'billing_cycle']
    search_fields = ['invoice_number', 'customer__customer_code', 'customer__user__first_name', 'customer__user__last_name']
    ordering_fields = ['billing_date', 'due_date', 'total_amount', 'created_at']
    
    def get_serializer_class(self):
        """Return appropriate serializer based on action"""
        if self.action == 'create':
            return InvoiceCreateSerializer
        elif self.action == 'retrieve':
            return InvoiceDetailSerializer
        return InvoiceSerializer
    
    # ============================================================
    # FIX 2 & 3: Single get_queryset (removed duplicate), tenant-scoped
    # ============================================================
    def get_queryset(self):
        """Filter invoices by user role - tenant-scoped automatically via django-tenants"""
        user = self.request.user
        
        # Superusers can see everything
        if user.is_superuser:
            return Invoice.objects.all()
        
        # django-tenants scopes automatically, no company filter needed
        queryset = Invoice.objects.select_related('customer__user', 'plan').order_by('-created_at')
        group = (self.request.query_params.get('status_group') or '').lower()
        if group == 'unpaid':
            queryset = queryset.filter(status__in=['ISSUED', 'SENT', 'PARTIAL'])
        
        # Customers can only see their own invoices
        if hasattr(user, 'customer_profile'):
            return queryset.filter(customer=user.customer_profile)
        
        return queryset

    # ============================================================
    # FIX 1: Corrected perform_create for Invoice creation
    # ============================================================
    def perform_create(self, serializer):
        serializer.save(created_by=self.request.user)
    
    # ------------------------------------------------------------
    # Customer delivery: send / resend, timeline, void
    # ------------------------------------------------------------
    @action(detail=True, methods=['post'])
    def send(self, request, pk=None):
        """
        Send (or resend) the invoice to the customer now.
        Body: {"channels": ["sms", "email", "portal"]}  (or legacy {"method": "sms"|"email"|"both"}).
        Issues a draft first. Returns per-channel results.
        """
        from ..services.invoice_notifications import CHANNELS, _log, notify_invoice

        invoice = self.get_object()
        if invoice.status in ('VOIDED', 'WRITTEN_OFF'):
            return Response({'status': 'error', 'message': f'Cannot send a {invoice.get_status_display().lower()} invoice'},
                            status=status.HTTP_400_BAD_REQUEST)
        if (invoice.total_amount or 0) <= 0:
            return Response({'status': 'error', 'message': 'Add at least one line item before sending'},
                            status=status.HTTP_400_BAD_REQUEST)

        channels = request.data.get('channels')
        if channels is None:
            legacy = request.data.get('method')
            channels = {'sms': ['sms'], 'email': ['email'], 'both': ['sms', 'email']}.get(legacy)
        if channels is not None:
            channels = [c for c in channels if c in CHANNELS]
            if not channels:
                return Response({'status': 'error', 'message': 'Choose at least one channel'},
                                status=status.HTTP_400_BAD_REQUEST)

        if invoice.status == 'DRAFT':
            invoice._skip_notify = True
            invoice.issue_invoice(request.user)
            _log(invoice, 'issued', 'system', 'success', actor=request.user)

        event = 'issued' if invoice.status in ('ISSUED', 'SENT', 'PARTIAL', 'OVERDUE') else 'paid'
        results = notify_invoice(invoice, event, channels, actor=request.user, force=True, request=request)
        if not results:
            return Response({'status': 'error', 'message': 'No channels are switched on in invoice settings'},
                            status=status.HTTP_400_BAD_REQUEST)
        ok = [c for c, r in results.items() if r['ok']]
        invoice.refresh_from_db()
        return Response({
            'status': 'success' if ok else 'error',
            'message': (f"Sent via {', '.join(ok)}" if ok else 'Nothing could be sent'),
            'results': results,
            'invoice_status': invoice.status,
        }, status=status.HTTP_200_OK if ok else status.HTTP_502_BAD_GATEWAY)

    @action(detail=True, methods=['get'])
    def activity(self, request, pk=None):
        """Invoice timeline: issued, delivered per channel, viewed, payments, reminders."""
        invoice = self.get_object()
        rows = invoice.activities.select_related('actor').all()[:100]
        return Response([{
            'id': a.id,
            'event': a.event,
            'channel': a.channel,
            'status': a.status,
            'detail': a.detail,
            'actor': (a.actor.get_full_name() or a.actor.email) if a.actor else None,
            'stage': (a.metadata or {}).get('stage'),
            'created_at': a.created_at,
        } for a in rows])

    @action(detail=True, methods=['post'])
    def void(self, request, pk=None):
        """Cancel an invoice that has no payments against it."""
        from ..services.invoice_notifications import _log
        invoice = self.get_object()
        if invoice.status in ('PAID', 'VOIDED'):
            return Response({'status': 'error', 'message': f'Invoice is already {invoice.status.lower()}'},
                            status=status.HTTP_400_BAD_REQUEST)
        if (invoice.amount_paid or 0) > 0:
            return Response({'status': 'error', 'message': 'This invoice has payments; apply a discount instead'},
                            status=status.HTTP_400_BAD_REQUEST)
        reason = (request.data.get('reason') or '').strip()
        Invoice.objects.filter(pk=invoice.pk).update(status='VOIDED', is_overdue=False, overdue_days=0, balance=0)
        _log(invoice, 'voided', 'system', 'success', reason, actor=request.user)
        return Response({'status': 'success', 'message': 'Invoice voided'})

    @action(detail=True, methods=['post'])
    def issue(self, request, pk=None):
        """Issue an invoice"""
        invoice = self.get_object()
        if invoice.issue_invoice(request.user):
            return Response({'status': 'success', 'message': 'Invoice issued'})
        return Response(
            {'status': 'error', 'message': 'Cannot issue invoice'},
            status=status.HTTP_400_BAD_REQUEST
        )
    
    @action(detail=True, methods=['post'])
    def mark_as_sent(self, request, pk=None):
        """Mark invoice as sent"""
        invoice = self.get_object()
        if invoice.mark_as_sent():
            return Response({'status': 'success', 'message': 'Invoice marked as sent'})
        return Response(
            {'status': 'error', 'message': 'Cannot mark invoice as sent'},
            status=status.HTTP_400_BAD_REQUEST
        )
    
    # ============================================================
    # FIX 4: add_payment uses InvoiceItemPayment (not PaymentMethod)
    # ============================================================
    @action(detail=True, methods=['post'])
    def add_payment(self, request, pk=None):
        """
        Record a manual payment against this invoice.
        Body: {"amount", "payment_method": "MPESA"|"BANK"|"CASH"|<method id>, "reference"}
        Creates a COMPLETED Payment linked to the invoice; the payment signal then
        recalculates amount paid / balance / status and logs it on the timeline.
        """
        from django.db import connection
        from ..models.payment_models import InvoiceItemPayment, Payment
        from ..services.renewal_service import _resolve_payment_method

        invoice = self.get_object()
        try:
            amount = Decimal(str(request.data.get('amount') or 0))
        except Exception:
            amount = Decimal('0')
        if amount <= 0:
            return Response({'status': 'error', 'message': 'Enter an amount greater than 0'},
                            status=status.HTTP_400_BAD_REQUEST)
        if invoice.status in ('VOIDED', 'WRITTEN_OFF', 'DRAFT'):
            return Response({'status': 'error', 'message': 'Issue the invoice before recording payments'},
                            status=status.HTTP_400_BAD_REQUEST)
        balance = invoice.balance if invoice.balance is not None else invoice.total_amount
        if amount > balance:
            return Response({'status': 'error', 'message': f'Amount is more than the balance due ({balance:,.2f})'},
                            status=status.HTTP_400_BAD_REQUEST)

        schema = connection.schema_name
        raw = request.data.get('payment_method_id') or request.data.get('payment_method') or ''
        types = {'MPESA': ['MPESA_PAYBILL', 'MPESA_TILL', 'MPESA_STK'], 'BANK': ['BANK_TRANSFER'],
                 'CASH': ['CASH'], 'CHEQUE': ['CHEQUE']}.get(str(raw).upper())
        method = None
        if str(raw).isdigit():
            method = InvoiceItemPayment.objects.filter(pk=int(raw), schema_name=schema).first()
        elif types:
            method = (InvoiceItemPayment.objects.filter(schema_name=schema, method_type__in=types)
                      .order_by('-is_active', '-is_default', 'id').first())
        if method is None:
            method = _resolve_payment_method(schema, None)

        reference = (request.data.get('reference') or '').strip()
        now = timezone.now()
        customer = invoice.customer
        payment = Payment.objects.create(
            customer=customer, invoice=invoice, amount=amount, payment_method=method,
            status='COMPLETED', payment_reference=reference or 'MANUAL',
            mpesa_receipt=reference if str(raw).upper() == 'MPESA' else '',
            payment_date=now, processed_at=now, processed_by=request.user,
            is_reconciled=True, reconciled_at=now,
            payer_name=getattr(customer, 'full_name', '') or '',
            payer_phone=getattr(getattr(customer, 'user', None), 'phone_number', '') or '',
            notes=f"Recorded against invoice {invoice.invoice_number}",
            created_by=request.user, schema_name=schema, service_type='PPPOE',
        )
        invoice.refresh_from_db()
        return Response({
            'status': 'success',
            'message': 'Payment recorded',
            'payment_id': str(payment.pk),
            'new_balance': invoice.balance,
            'invoice_status': invoice.status,
        })
    
    @action(detail=True, methods=['post'])
    def apply_discount(self, request, pk=None):
        """Apply discount to invoice"""
        invoice = self.get_object()
        # Accept {discount_amount, discount_reason} or the page's {discount_type, discount_value, reason}
        try:
            if 'discount_value' in request.data:
                value = Decimal(str(request.data.get('discount_value') or 0))
                base = (invoice.subtotal or Decimal('0')) + (invoice.tax_amount or Decimal('0'))
                if str(request.data.get('discount_type', '')).upper() == 'PERCENTAGE':
                    discount_amount = (base * value / 100).quantize(Decimal('0.01'))
                else:
                    discount_amount = value
            else:
                discount_amount = Decimal(str(request.data.get('discount_amount') or 0))
        except Exception:
            return Response({'status': 'error', 'message': 'Invalid discount'}, status=status.HTTP_400_BAD_REQUEST)
        if discount_amount < 0:
            return Response({'status': 'error', 'message': 'Discount cannot be negative'}, status=status.HTTP_400_BAD_REQUEST)
        discount_reason = request.data.get('reason') or request.data.get('discount_reason', '')
        
        try:
            invoice = InvoiceCalculator.apply_discount(invoice, discount_amount, discount_reason)
            return Response({
                'status': 'success',
                'message': 'Discount applied',
                'new_total': invoice.total_amount
            })
        except ValueError as e:
            return Response(
                {'status': 'error', 'message': str(e)},
                status=status.HTTP_400_BAD_REQUEST
            )
    
    @action(detail=True, methods=['get'])
    def items(self, request, pk=None):
        """Get invoice items"""
        invoice = self.get_object()
        items = invoice.items.all()
        serializer = InvoiceItemSerializer(items, many=True)
        return Response(serializer.data)
    
    @action(detail=True, methods=['get'])
    def payments(self, request, pk=None):
        """Get invoice payments"""
        invoice = self.get_object()
        payments = invoice.payments.all()
        from ..serializers import PaymentSerializer
        serializer = PaymentSerializer(payments, many=True)
        return Response(serializer.data)
    
    @action(detail=False, methods=['post'])
    def bulk_generate(self, request):
        """Bulk generate invoices for active services"""
        billing_cycle_id = request.data.get('billing_cycle_id')
        
        try:
            billing_cycle = BillingCycle.objects.get(id=billing_cycle_id)
        except BillingCycle.DoesNotExist:
            return Response(
                {'status': 'error', 'message': 'Invalid billing cycle'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        invoices = InvoiceCalculator.generate_bulk_invoices(
            request.user.company,
            billing_cycle
        )
        
        return Response({
            'status': 'success',
            'message': f'Generated {len(invoices)} invoices',
            'invoice_count': len(invoices)
        })
    
    @action(detail=False, methods=['get'])
    def overdue(self, request):
        """Get overdue invoices"""
        overdue_invoices = self.get_queryset().filter(
            status='OVERDUE',
            balance__gt=0
        )
        serializer = self.get_serializer(overdue_invoices, many=True)
        return Response(serializer.data)
    
    @action(detail=False, methods=['get'])
    def dashboard_stats(self, request):
        """Get invoice dashboard statistics"""
        queryset = self.get_queryset()
        
        total_invoices = queryset.count()
        total_amount = queryset.aggregate(Sum('total_amount'))['total_amount__sum'] or Decimal('0')
        total_paid = queryset.aggregate(Sum('amount_paid'))['amount_paid__sum'] or Decimal('0')
        total_outstanding = queryset.aggregate(Sum('balance'))['balance__sum'] or Decimal('0')
        
        status_counts = {
            'DRAFT': queryset.filter(status='DRAFT').count(),
            'ISSUED': queryset.filter(status='ISSUED').count(),
            'SENT': queryset.filter(status='SENT').count(),
            'PARTIAL': queryset.filter(status='PARTIAL').count(),
            'PAID': queryset.filter(status='PAID').count(),
            'OVERDUE': queryset.filter(status='OVERDUE').count(),
            'VOIDED': queryset.filter(status='VOIDED').count(),
        }
        # Money figures leave out drafts and cancelled invoices
        queryset = queryset.exclude(status__in=['VOIDED', 'WRITTEN_OFF', 'DRAFT'])
        total_amount = queryset.aggregate(Sum('total_amount'))['total_amount__sum'] or Decimal('0')
        total_paid = queryset.aggregate(Sum('amount_paid'))['amount_paid__sum'] or Decimal('0')
        total_outstanding = queryset.aggregate(Sum('balance'))['balance__sum'] or Decimal('0')
        
        overdue_amount = queryset.filter(status='OVERDUE').aggregate(
            Sum('balance')
        )['balance__sum'] or Decimal('0')
        
        collection_rate = (total_paid / total_amount * 100) if total_amount > 0 else 0
        
        stats = {
            'total_invoices': total_invoices,
            'total_amount': total_amount,
            'total_paid': total_paid,
            'total_outstanding': total_outstanding,
            'overdue_amount': overdue_amount,
            'collection_rate': collection_rate,
            'status_counts': status_counts,
        }
        
        return Response(stats)
    
    @action(detail=False, methods=['get'])
    def customer_outstanding(self, request):
        """Get customer outstanding balances"""
        from apps.customers.models import Customer
        from django.db.models import Sum
        
        customers = Customer.objects.filter(company=request.user.company)
        
        outstanding_data = []
        for customer in customers:
            outstanding = InvoiceCalculator.calculate_outstanding_balance(customer)
            if outstanding > 0:
                outstanding_data.append({
                    'customer_id': customer.id,
                    'customer_code': customer.customer_code,
                    'customer_name': customer.full_name,
                    'phone': customer.user.phone_number,
                    'outstanding_balance': outstanding,
                    'invoice_count': customer.invoices.filter(
                        status__in=['ISSUED', 'SENT', 'PARTIAL', 'OVERDUE'],
                        balance__gt=0
                    ).count()
                })
        
        # Sort by outstanding balance (highest first)
        outstanding_data.sort(key=lambda x: x['outstanding_balance'], reverse=True)
        
        return Response(outstanding_data)


# ============================================================
# FIXED: InvoiceItemViewSet - Fixes 6 & 7 applied
# ============================================================
class InvoiceItemViewSet(viewsets.ModelViewSet):
    """
    ViewSet for managing invoice items
    """
    queryset = InvoiceItem.objects.all()
    serializer_class = InvoiceItemSerializer
    permission_classes = [IsAuthenticated, IsCompanyStaff, HasRoleAccessPolicy]
    required_rbac_path = "/admin/invoices"
    filter_backends = [DjangoFilterBackend]
    filterset_fields = ['invoice']
    
    # ============================================================
    # FIX 7: Single get_queryset, tenant-scoped
    # ============================================================
    def get_queryset(self):
        """Filter invoice items - tenant-scoped automatically via django-tenants"""
        user = self.request.user
        if user.is_superuser:
            return InvoiceItem.objects.all()
        # tenant-scoped automatically via django-tenants
        return InvoiceItem.objects.all()
    
    # ============================================================
    # FIX 6: Corrected perform_create with proper error handling
    # ============================================================
    def perform_create(self, serializer):
        invoice_id = self.request.data.get('invoice')
        if not invoice_id:
            raise serializers.ValidationError("invoice is required")
        try:
            invoice = Invoice.objects.get(id=invoice_id)
            serializer.save(invoice=invoice)
        except Invoice.DoesNotExist:
            raise serializers.ValidationError("Invoice not found")
