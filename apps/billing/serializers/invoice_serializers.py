# apps/billing/serializers/invoice_serializers.py
from rest_framework import serializers
from django.utils import timezone
from decimal import Decimal
from ..models.billing_models import Plan, BillingCycle, Invoice, InvoiceItem
from apps.customers.models import Customer
from apps.core.models import Company, User  # if needed
from customers.serializers import CustomerSerializer


class PlanSerializer(serializers.ModelSerializer):
    price = serializers.DecimalField(source='base_price', max_digits=10, decimal_places=2, read_only=True)
    validity_days = serializers.IntegerField(source='duration_days', read_only=True)
    subscriber_count = serializers.IntegerField(read_only=True)
    subscribers_count = serializers.IntegerField(source='subscriber_count', read_only=True)
    active_subscriptions_count = serializers.IntegerField(source='subscriber_count', read_only=True)
    subscriptions_count = serializers.IntegerField(source='subscriber_count', read_only=True)
    created_by_name = serializers.CharField(source='created_by.get_full_name', read_only=True)
    # IP Pool info
    ip_pool_name = serializers.CharField(source='ip_pool.name', read_only=True, allow_null=True, default=None)
    ip_pool_range = serializers.CharField(source='ip_pool.ip_range', read_only=True, allow_null=True, default=None)
    # Computed display properties
    validity_display = serializers.CharField(read_only=True)
    speed_display = serializers.CharField(read_only=True)
    total_validity_minutes = serializers.IntegerField(read_only=True)
    
    class Meta:
        model = Plan
        fields = [
            'id', 'name', 'code', 'plan_type', 'description',
            'base_price', 'price', 'setup_fee',
            # Speed & Data
            'download_speed', 'upload_speed', 'speed_unit', 'data_limit',
            # Validity - flexible time-based
            'validity_type', 'duration_days', 'validity_days',
            'validity_hours', 'validity_minutes', 'validity_months',
            'validity_display', 'speed_display', 'total_validity_minutes',
            # Session/Connection limits
            'max_sessions', 'session_timeout',
            # MikroTik QoS
            'priority',
            # Burst Speed (MikroTik)
            'burst_enabled', 'burst_download', 'burst_upload', 'burst_threshold', 'burst_time',
            # IP Pool linkage
            'ip_pool', 'ip_pool_name', 'ip_pool_range',
            # Fair Usage Policy
            'fup_limit', 'fup_speed',
            # Status & Visibility
            'is_active', 'is_public', 'is_popular',
            'features', 'subscriber_count', 'subscribers_count',
            'active_subscriptions_count', 'subscriptions_count',
            'created_by', 'created_by_name',
            'created_at', 'updated_at'
        ]
        read_only_fields = [
            'id', 'code', 'subscriber_count', 'created_by',
            'created_at', 'updated_at',
            'validity_display', 'speed_display', 'total_validity_minutes',
        ]
    
    def validate_base_price(self, value):
        """Validate base price is positive"""
        if value <= 0:
            raise serializers.ValidationError("Base price must be greater than zero")
        return value


class PlanCreateSerializer(serializers.ModelSerializer):
    """
    Serializer for creating/updating plans.
    
    Supports all validity types for any plan_type (PPPoE, Hotspot, Static, etc.):
    - MINUTES: Short-term plans (e.g., 30min hotspot, 1hr PPPoE)
    - HOURS:   Hourly plans (e.g., 3hr, 6hr, 12hr, 24hr)
    - DAYS:    Daily/weekly/monthly plans (e.g., 1 day, 7 days, 30 days)
    - UNLIMITED: No expiration
    """
    
    class Meta:
        model = Plan
        fields = [
            'name', 'plan_type', 'description',
            'base_price', 'setup_fee',
            # Speed & Data
            'download_speed', 'upload_speed', 'speed_unit', 'data_limit',
            # Validity - flexible time-based
            'validity_type', 'duration_days', 'validity_hours', 'validity_minutes',
            'validity_months',
            # Session/Connection limits
            'max_sessions', 'session_timeout',
            # MikroTik QoS
            'priority',
            # Burst Speed (MikroTik)
            'burst_enabled', 'burst_download', 'burst_upload', 'burst_threshold', 'burst_time',
            # IP Pool linkage
            'ip_pool',
            # Fair Usage Policy
            'fup_limit', 'fup_speed',
            # Status & Visibility
            'is_active', 'is_public', 'is_popular',
            'features',
        ]
    
    def validate(self, data):
        """Validate plan data with cross-field validity checks."""
        speed_unit = data.get('speed_unit', 'MBPS')
        
        # Validate download/upload speeds with unit awareness
        if data.get('download_speed'):
            if data['download_speed'] <= 0:
                raise serializers.ValidationError(
                    {"download_speed": "Download speed must be greater than zero"}
                )
            # Optional: Add unit-specific validation if needed
            # For example, enforce reasonable limits based on unit
            if speed_unit == 'MBPS' and data['download_speed'] > 10000:
                # Warn but don't block - some ISPs offer 10Gbps+
                pass
            elif speed_unit == 'KBPS' and data['download_speed'] > 10000000:
                pass
        
        if data.get('upload_speed'):
            if data['upload_speed'] <= 0:
                raise serializers.ValidationError(
                    {"upload_speed": "Upload speed must be greater than zero"}
                )
            # Optional: Unit-specific upload validation
            if speed_unit == 'MBPS' and data['upload_speed'] > 10000:
                pass
            elif speed_unit == 'KBPS' and data['upload_speed'] > 10000000:
                pass
        
        # Validate data limit if provided
        if data.get('data_limit') and data['data_limit'] <= 0:
            raise serializers.ValidationError({"data_limit": "Data limit must be greater than zero"})
        
        # Validate FUP values if provided
        if data.get('fup_limit') and data['fup_limit'] <= 0:
            raise serializers.ValidationError({"fup_limit": "FUP limit must be greater than zero"})
        
        if data.get('fup_speed') and data['fup_speed'] <= 0:
            raise serializers.ValidationError({"fup_speed": "FUP speed must be greater than zero"})
        
        # Cross-validate validity_type with corresponding duration field
        validity_type = data.get('validity_type', self.instance.validity_type if self.instance else 'DAYS')
        
        if validity_type == 'MINUTES':
            minutes = data.get('validity_minutes')
            if minutes is not None and minutes <= 0:
                raise serializers.ValidationError(
                    {"validity_minutes": "Duration in minutes must be greater than zero"}
                )
        elif validity_type == 'HOURS':
            hours = data.get('validity_hours')
            if hours is not None and hours <= 0:
                raise serializers.ValidationError(
                    {"validity_hours": "Duration in hours must be greater than zero"}
                )
        elif validity_type == 'DAYS':
            days = data.get('duration_days')
            if days is not None and days <= 0:
                raise serializers.ValidationError(
                    {"duration_days": "Duration in days must be greater than zero"}
                )
        # UNLIMITED needs no duration validation
        
        # ── Burst validation (units: speeds in speed_unit, threshold in Kbps) ──
        def _g(key):
            if key in data:
                return data[key]
            return getattr(self.instance, key, None) if self.instance else None

        if _g('burst_enabled'):
            mult = {'KBPS': 1, 'GBPS': 1_000_000}.get((_g('speed_unit') or 'MBPS').upper(), 1000)
            dl, ul = _g('download_speed'), _g('upload_speed')
            bdl, bul = _g('burst_download'), _g('burst_upload')
            thr, btime = _g('burst_threshold'), _g('burst_time')

            if not bdl or not bul:
                raise serializers.ValidationError(
                    {"burst_download": "Burst download and upload speeds are required when burst is enabled."}
                )
            if dl and bdl * mult <= dl * mult and ul and bul * mult <= ul * mult:
                raise serializers.ValidationError(
                    {"burst_download": "Burst speed must be higher than the normal speed."}
                )
            if thr and thr > min(bdl, bul) * mult:
                raise serializers.ValidationError(
                    {"burst_threshold": "Burst threshold (Kbps) cannot exceed the burst speed."}
                )
            if btime is not None and btime <= 0:
                raise serializers.ValidationError(
                    {"burst_time": "Burst time must be greater than zero."}
                )
        
        return data


class BillingCycleSerializer(serializers.ModelSerializer):
    """Serializer for BillingCycle model"""
    company_name = serializers.CharField(source='company.name', read_only=True)
    created_by_name = serializers.CharField(source='created_by.get_full_name', read_only=True)
    closed_by_name = serializers.CharField(source='closed_by.get_full_name', read_only=True)
    
    class Meta:
        model = BillingCycle
        fields = [
            'id', 'company', 'company_name', 'name', 'cycle_code', 'start_date', 'end_date',
            'due_date', 'status', 'is_locked', 'total_invoices', 'total_amount',
            'total_paid', 'total_outstanding', 'closed_by', 'closed_by_name',
            'closed_at', 'notes', 'created_by', 'created_by_name', 'created_at', 'updated_at'
        ]
        read_only_fields = [
            'cycle_code', 'total_invoices', 'total_amount', 'total_paid',
            'total_outstanding', 'closed_by', 'closed_at', 'created_by',
            'created_at', 'updated_at'
        ]


# ============================================================
# FIX 2: InvoiceItemSerializer - invoice field must NOT be required
# ============================================================
class InvoiceItemSerializer(serializers.ModelSerializer):
    """Serializer for InvoiceItem model"""
    
    class Meta:
        model = InvoiceItem
        fields = [
            'id', 'invoice', 'description', 'quantity', 'unit_price', 'tax_rate',
            'tax_amount', 'total', 'service_type', 'service_period_start',
            'service_period_end', 'created_at', 'updated_at'
        ]
        read_only_fields = ['tax_amount', 'total', 'created_at', 'updated_at']
        extra_kwargs = {
            'invoice': {'required': False, 'allow_null': True},
            'service_period_start': {'required': False, 'allow_null': True},
            'service_period_end': {'required': False, 'allow_null': True},
            'service_type': {'required': False, 'allow_blank': True, 'allow_null': True},
        }


class InvoiceSerializer(serializers.ModelSerializer):
    """Serializer for Invoice model"""
    customer_name = serializers.CharField(source='customer.full_name', read_only=True)
    customer_code = serializers.CharField(source='customer.customer_code', read_only=True)
    company_name = serializers.CharField(source='company.name', read_only=True)
    billing_cycle_code = serializers.CharField(source='billing_cycle.cycle_code', read_only=True)
    created_by_name = serializers.CharField(source='created_by.get_full_name', read_only=True)
    issued_by_name = serializers.CharField(source='issued_by.get_full_name', read_only=True)
    paid_by_name = serializers.CharField(source='paid_by.get_full_name', read_only=True)
    items = InvoiceItemSerializer(many=True, read_only=True)
    customer_phone = serializers.CharField(source='customer.user.phone_number', read_only=True, default='')
    customer_email = serializers.CharField(source='customer.user.email', read_only=True, default='')
    plan_name = serializers.CharField(source='plan.name', read_only=True, default='')

    class Meta:
        model = Invoice
        fields = [
            'id', 'invoice_number', 'company_name', 'customer', 'customer_name',
            'customer_code', 'customer_phone', 'customer_email', 'plan_name',
            'last_notified_at', 'viewed_at',
            'billing_cycle', 'billing_cycle_code', 'billing_date',
            'due_date', 'payment_terms', 'service_period_start', 'service_period_end',
            'subtotal', 'tax_amount', 'discount_amount', 'total_amount', 'amount_paid',
            'balance', 'status', 'is_overdue', 'overdue_days', 'paid_at', 'paid_by',
            'paid_by_name', 'service_connection', 'plan', 'notes', 'internal_notes',
            'created_by', 'created_by_name', 'issued_by', 'issued_by_name', 'issued_at',
            'created_at', 'updated_at', 'items'
        ]
        read_only_fields = [
            'invoice_number', 'subtotal', 'tax_amount', 'total_amount', 'balance',
            'is_overdue', 'overdue_days', 'paid_at', 'issued_by', 'issued_at',
            'created_by', 'created_at', 'updated_at'
        ]


# ============================================================
# FIX 1: InvoiceCreateSerializer - Replaced with Claude's version
# ============================================================
class InvoiceCreateSerializer(serializers.ModelSerializer):
    """Serializer for creating invoices"""
    items = InvoiceItemSerializer(many=True, required=False)
    
    class Meta:
        model = Invoice
        fields = [
            'customer', 'billing_cycle', 'billing_date', 'due_date', 'payment_terms',
            'service_period_start', 'service_period_end', 'discount_amount',
            'service_connection', 'plan', 'notes', 'internal_notes', 'items', 'status'
        ]
        extra_kwargs = {
            'service_period_start': {'required': False, 'allow_null': True},
            'service_period_end': {'required': False, 'allow_null': True},
            'billing_cycle': {'required': False, 'allow_null': True},
            'billing_date': {'required': False, 'allow_null': True},
            'payment_terms': {'required': False, 'allow_null': True},
            'discount_amount': {'required': False, 'allow_null': True},
            'service_connection': {'required': False, 'allow_null': True},
            'plan': {'required': False, 'allow_null': True},
            'notes': {'required': False, 'allow_blank': True},
            'internal_notes': {'required': False, 'allow_blank': True},
            'status': {'required': False},
        }
    
    def create(self, validated_data):
        # Atomic: an invoice created as ISSUED is announced to the customer on commit,
        # i.e. after its items and totals below are saved (never "KES 0").
        from django.db import transaction
        with transaction.atomic():
            return self._create(validated_data)

    def _create(self, validated_data):
        items_data = validated_data.pop('items', [])

        # Auto-set billing_date if not provided
        from django.utils import timezone
        if not validated_data.get('billing_date'):
            validated_data['billing_date'] = timezone.now().date()

        invoice = Invoice.objects.create(**validated_data)
        
        subtotal = 0
        for item_data in items_data:
            # Remove 'invoice' key if frontend accidentally sent it
            item_data.pop('invoice', None)
            quantity = item_data.get('quantity', 1)
            unit_price = item_data.get('unit_price', 0)
            tax_rate = item_data.get('tax_rate', 0)
            
            from decimal import Decimal
            total = Decimal(str(quantity)) * Decimal(str(unit_price))
            tax_amount = total * Decimal(str(tax_rate)) / 100
            
            item_data['total'] = total + tax_amount
            item_data['tax_amount'] = tax_amount
            
            InvoiceItem.objects.create(invoice=invoice, **item_data)
            subtotal += float(total)
        
        # Calculate totals
        from decimal import Decimal
        discount = Decimal(str(validated_data.get('discount_amount', 0) or 0))
        invoice.subtotal = Decimal(str(subtotal))
        invoice.tax_amount = sum(
            item.tax_amount for item in invoice.items.all()
        )
        invoice.total_amount = invoice.subtotal + invoice.tax_amount - discount
        invoice.balance = invoice.total_amount
        invoice.save()
        
        return invoice


class InvoiceDetailSerializer(InvoiceSerializer):
    """Detailed serializer for Invoice model"""
    customer_details = CustomerSerializer(source='customer', read_only=True)
    items = InvoiceItemSerializer(many=True, read_only=True)
    
    class Meta(InvoiceSerializer.Meta):
        fields = InvoiceSerializer.Meta.fields + ['customer_details']