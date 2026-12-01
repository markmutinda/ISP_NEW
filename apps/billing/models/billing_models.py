# apps/billing/models/billing_models.py
from django.db import models
from django.core.validators import MinValueValidator
from django.utils import timezone
from django.db.models import Sum, Q
from decimal import Decimal
import uuid
from django.utils.text import slugify
from django.db.models.signals import pre_delete
from django.dispatch import receiver
from rest_framework.exceptions import ValidationError  # CHANGED: Using DRF ValidationError
from apps.core.models import Company

from utils.constants import KENYAN_COUNTIES, TAX_RATES, TAX_TYPES

class Plan(models.Model):
    PLAN_TYPE_CHOICES = [
        ('INTERNET', 'Internet'),
        ('ADDON', 'Add-on'),
        ('BUNDLE', 'Bundle'),
        ('TOPUP', 'Top-up'),
        ('PPPOE', 'PPPoE'),
        ('HOTSPOT', 'Hotspot'),
        ('STATIC', 'Static IP'),
    ]
    
    # Validity Type Choices
    VALIDITY_TYPE_CHOICES = [
        ('DAYS', 'Days'),
        ('HOURS', 'Hours'),
        ('MINUTES', 'Minutes'),
        ('MONTHS', 'Months'),
        ('CALENDAR_MONTH', 'Same Day Monthly'),   # NEW
        ('UNLIMITED', 'Unlimited'),
    ]
    
    # Speed Unit Choices
    SPEED_UNIT_CHOICES = [
        ('MBPS', 'Mbps'),
        ('KBPS', 'Kbps'),
        ('GBPS', 'Gbps'),
    ]
    
    # Basic Information
    name = models.CharField(max_length=255)
    code = models.CharField(max_length=50, unique=True, blank=True)
    plan_type = models.CharField(max_length=20, choices=PLAN_TYPE_CHOICES, default='PPPOE')
    description = models.TextField(blank=True, null=True)
    
    # Pricing
    base_price = models.DecimalField(max_digits=10, decimal_places=2)  # In KES
    setup_fee = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    
    # Speed & Data
    download_speed = models.IntegerField(null=True, blank=True)  # Speed value
    upload_speed = models.IntegerField(null=True, blank=True)    # Speed value
    speed_unit = models.CharField(max_length=10, choices=SPEED_UNIT_CHOICES, default='MBPS')
    data_limit = models.IntegerField(null=True, blank=True)       # GB, null = unlimited
    
    # Validity - Flexible time-based options
    validity_type = models.CharField(max_length=20, choices=VALIDITY_TYPE_CHOICES, default='DAYS')
    duration_days = models.IntegerField(default=30)  # Plan validity in days
    validity_hours = models.IntegerField(null=True, blank=True)  # For hourly plans
    validity_minutes = models.IntegerField(null=True, blank=True)  # For minute-based plans (hotspot)
    
    # Session/Connection limits (for hotspot)
    max_sessions = models.IntegerField(default=1)  # Concurrent devices allowed
    session_timeout = models.IntegerField(null=True, blank=True)  # Idle timeout in minutes
    
    # Validity in months (for monthly plans — LipaNet parity)
    validity_months = models.IntegerField(
        null=True, blank=True,
        help_text='Duration in months (for MONTHS validity type)'
    )
    
    # MikroTik Queue Priority (1=highest, 8=lowest)
    priority = models.IntegerField(
        default=8,
        help_text='Queue priority (1=highest bandwidth priority, 8=lowest)'
    )
    
    # Burst Speed (for MikroTik)
    burst_enabled = models.BooleanField(default=False, help_text='Enable burst speed')
    burst_download = models.IntegerField(null=True, blank=True)  # Burst download speed
    burst_upload = models.IntegerField(null=True, blank=True)  # Burst upload speed
    burst_threshold = models.IntegerField(null=True, blank=True)  # Burst threshold in KB
    burst_time = models.IntegerField(null=True, blank=True)  # Burst time in seconds
    
    # IP Pool linkage (optional — ties plan to a specific router pool)
    ip_pool = models.ForeignKey(
        'network.IPPool',
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='plans',  # This creates the reverse relation 'plans' on IPPool
        help_text='Default IP pool for customers on this plan (Framed-Pool)'
    )
    
    # Fair Usage Policy
    fup_limit = models.IntegerField(null=True, blank=True)  # GB before throttle
    fup_speed = models.IntegerField(null=True, blank=True)  # Reduced speed in Mbps
    
    # Tenant schema field - FIXED: Removed unique=True
    schema_name = models.SlugField(
        max_length=63,
        editable=False,
        default="default_schema"
    )
    
    # Visibility & Status
    is_active = models.BooleanField(default=True)
    is_public = models.BooleanField(default=True)  # Visible in customer portal
    is_popular = models.BooleanField(default=False)  # Featured plan
    
    # Features (stored as JSON array of strings)
    features = models.JSONField(default=list, blank=True)
    
    # Metadata
    created_by = models.ForeignKey('core.User', on_delete=models.SET_NULL, null=True, related_name='created_plans')
    updated_by = models.ForeignKey('core.User', on_delete=models.SET_NULL, null=True, related_name='updated_plans')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['code']),
            models.Index(fields=['plan_type']),
            models.Index(fields=['is_active']),
            models.Index(fields=['is_public']),
            models.Index(fields=['is_popular']),
        ]
        verbose_name = 'Plan'
        verbose_name_plural = 'Plans'

    def __str__(self):
        return f"{self.name} ({self.code})"

    def save(self, *args, **kwargs):
        if not self.code:
            # Auto-generate code from name
            self.code = slugify(self.name).upper().replace('-', '_')
        super().save(*args, **kwargs)

    @property
    def price(self):
        """Alias for base_price for frontend compatibility"""
        return self.base_price

    @property
    def validity_days(self):
        """Alias for duration_days for frontend compatibility"""
        return self.duration_days

    @property
    def subscriber_count(self):
        service_connection_count = 0
        if hasattr(self, 'service_connections'):
            service_connection_count = self.service_connections.filter(status='ACTIVE').count()

        subscription_count = 0
        if hasattr(self, 'subscriptions'):
            subscription_count = self.subscriptions.filter(status='ACTIVE').count()

        return max(service_connection_count, subscription_count)

    @property
    def subscribers_count(self):
        """Alias for subscriber_count for frontend compatibility"""
        return self.subscriber_count
    
    @property
    def validity_display(self):
        """Human-readable validity string"""
        if self.validity_type == 'UNLIMITED':
            return 'Unlimited'
        elif self.validity_type == 'CALENDAR_MONTH':
            return 'Monthly (same date)'
        elif self.validity_type == 'MINUTES' and self.validity_minutes:
            if self.validity_minutes < 60:
                return f'{self.validity_minutes} min'
            hours = self.validity_minutes // 60
            mins = self.validity_minutes % 60
            if mins > 0:
                return f'{hours}h {mins}m'
            return f'{hours} hour{"s" if hours > 1 else ""}'
        elif self.validity_type == 'HOURS' and self.validity_hours:
            if self.validity_hours < 24:
                return f'{self.validity_hours} hour{"s" if self.validity_hours > 1 else ""}'
            days = self.validity_hours // 24
            hours = self.validity_hours % 24
            if hours > 0:
                return f'{days}d {hours}h'
            return f'{days} day{"s" if days > 1 else ""}'
        elif self.validity_type == 'MONTHS' and self.validity_months:
            return f'{self.validity_months} month{"s" if self.validity_months > 1 else ""}'
        else:
            return f'{self.duration_days} day{"s" if self.duration_days > 1 else ""}'
    
    @property
    def speed_display(self):
        """Human-readable speed string"""
        unit = self.speed_unit or 'MBPS'
        unit_map = {'MBPS': 'Mbps', 'KBPS': 'Kbps', 'GBPS': 'Gbps'}
        unit_str = unit_map.get(unit, 'Mbps')
        
        if self.download_speed and self.upload_speed:
            if self.download_speed == self.upload_speed:
                return f'{self.download_speed} {unit_str}'
            return f'{self.download_speed}/{self.upload_speed} {unit_str}'
        elif self.download_speed:
            return f'{self.download_speed} {unit_str}'
        return 'Unlimited'
    
    @property
    def total_validity_minutes(self):
        """Get total validity in minutes for RADIUS timeout"""
        if self.validity_type == 'UNLIMITED':
            return None
        elif self.validity_type == 'CALENDAR_MONTH':
            # Calendar month is roughly 30.44 days in minutes
            # We use 30 days as an approximation for RADIUS timeout
            return 30 * 24 * 60
        elif self.validity_type == 'MINUTES':
            return self.validity_minutes
        elif self.validity_type == 'HOURS':
            return (self.validity_hours or 0) * 60
        elif self.validity_type == 'MONTHS':
            return (self.validity_months or 1) * 30 * 24 * 60
        else:  # DAYS
            return (self.duration_days or 30) * 24 * 60

    def calculate_expiration(self, start_time=None, anchor_day=None):
        """
        Calculate expiration datetime based on this plan's validity settings.
        
        Args:
            start_time: Optional start time (defaults to now)
            anchor_day: Day of month to anchor CALENDAR_MONTH plans
            
        Returns:
            datetime: Expiration datetime, or None for unlimited plans
            
        Example:
            >>> plan = Plan.objects.get(code='HOTSPOT_1HR')
            >>> plan.calculate_expiration()
            datetime.datetime(2026, 2, 5, 15, 30, 0, tzinfo=<UTC>)
        """
        from datetime import timedelta
        from django.utils import timezone as tz
        from utils.billing_dates import calendar_month_expiration

        now = start_time or tz.now()
        validity_type = (self.validity_type or 'DAYS').upper()
        
        if validity_type == 'UNLIMITED':
            return None
        elif validity_type == 'CALENDAR_MONTH':
            return calendar_month_expiration(now, anchor_day=anchor_day)
        elif validity_type == 'MINUTES' and self.validity_minutes:
            return now + timedelta(minutes=self.validity_minutes)
        elif validity_type == 'HOURS' and self.validity_hours:
            return now + timedelta(hours=self.validity_hours)
        elif validity_type == 'MONTHS' and self.validity_months:
            return now + timedelta(days=self.validity_months * 30)
        elif validity_type == 'DAYS':
            days = self.duration_days or 30
            return now + timedelta(days=days)
        else:
            # Default to 30 days
            return now + timedelta(days=30)
    
    def get_validity_timedelta(self):
        """
        Get the validity duration as a timedelta object.
        
        Returns:
            timedelta: Duration of the plan, or None for unlimited or calendar-month plans
            
        Example:
            >>> plan = Plan.objects.get(validity_type='HOURS', validity_hours=2)
            >>> plan.get_validity_timedelta()
            timedelta(hours=2)
        """
        from datetime import timedelta
        
        validity_type = (self.validity_type or 'DAYS').upper()
        
        if validity_type == 'UNLIMITED':
            return None
        elif validity_type == 'CALENDAR_MONTH':
            # CALENDAR_MONTH is not a fixed delta - returns None intentionally
            # Callers must use calculate_expiration() or calendar_month_expiration()
            return None
        elif validity_type == 'MINUTES' and self.validity_minutes:
            return timedelta(minutes=self.validity_minutes)
        elif validity_type == 'HOURS' and self.validity_hours:
            return timedelta(hours=self.validity_hours)
        elif validity_type == 'MONTHS' and self.validity_months:
            return timedelta(days=self.validity_months * 30)
        elif validity_type == 'DAYS':
            days = self.duration_days or 30
            return timedelta(days=days)
        else:
            return timedelta(days=30)


class BillingCycle(models.Model):
    CYCLE_STATUS = [
        ('OPEN', 'Open'),
        ('CLOSED', 'Closed'),
        ('PROCESSING', 'Processing'),
        ('VOIDED', 'Voided'),
    ]

    name = models.CharField(max_length=100)
    cycle_code = models.CharField(max_length=50, unique=True)
    start_date = models.DateField()
    end_date = models.DateField()
    due_date = models.DateField()
    status = models.CharField(max_length=20, choices=CYCLE_STATUS, default='OPEN')
    is_locked = models.BooleanField(default=False)
    
    # Tenant schema field - FIXED: Removed unique=True
    schema_name = models.SlugField(
        max_length=63,
        editable=False,
        default="default_schema"
    )
    
    # Totals
    total_invoices = models.PositiveIntegerField(default=0)
    total_amount = models.DecimalField(max_digits=15, decimal_places=2, default=0)
    total_paid = models.DecimalField(max_digits=15, decimal_places=2, default=0)
    total_outstanding = models.DecimalField(max_digits=15, decimal_places=2, default=0)
    
    # Metadata
    closed_by = models.ForeignKey('core.User', on_delete=models.SET_NULL, null=True, blank=True, related_name='closed_cycles')
    closed_at = models.DateTimeField(null=True, blank=True)
    notes = models.TextField(blank=True)
    created_by = models.ForeignKey('core.User', on_delete=models.SET_NULL, null=True, related_name='created_cycles')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-start_date']
        indexes = [
            models.Index(fields=['cycle_code']),
            models.Index(fields=['status']),
            models.Index(fields=['start_date', 'end_date']),
        ]

    def __str__(self):
        return f"{self.name} ({self.start_date} to {self.end_date})"

    def save(self, *args, **kwargs):
        if not self.cycle_code:
            year = self.start_date.year
            month = self.start_date.month
            self.cycle_code = f"BC-{year}-{month:02d}"
        super().save(*args, **kwargs)

    def calculate_totals(self):
        # Imported inside method to avoid circular import issues
        from .payment_models import Invoice
        # Note: Ensure Invoice model is available; Invoice is defined in this file below, 
        # but if imported from payment_models it might be different. 
        # Assuming Invoice is the one defined below in this file:
        invoices = Invoice.objects.filter(billing_cycle=self)
        
        self.total_invoices = invoices.count()
        self.total_amount = invoices.aggregate(Sum('total_amount'))['total_amount__sum'] or 0
        self.total_paid = invoices.aggregate(Sum('amount_paid'))['amount_paid__sum'] or 0
        self.total_outstanding = invoices.aggregate(Sum('balance'))['balance__sum'] or 0
        
        self.save(update_fields=['total_invoices', 'total_amount', 'total_paid', 'total_outstanding'])

    def close_cycle(self, user):
        if not self.is_locked:
            self.status = 'CLOSED'
            self.is_locked = True
            self.closed_by = user
            self.closed_at = timezone.now()
            self.save()
            return True
        return False


class Invoice(models.Model):
    INVOICE_STATUS = [
        ('DRAFT', 'Draft'),
        ('ISSUED', 'Issued'),
        ('SENT', 'Sent'),
        ('PARTIAL', 'Partially Paid'),
        ('PAID', 'Paid'),
        ('OVERDUE', 'Overdue'),
        ('VOIDED', 'Voided'),
        ('WRITTEN_OFF', 'Written Off'),
    ]

    PAYMENT_TERMS = [
        ('IMMEDIATE', 'Immediate'),
        ('NET_7', 'Net 7 Days'),
        ('NET_15', 'Net 15 Days'),
        ('NET_30', 'Net 30 Days'),
        ('DUE_ON_RECEIPT', 'Due on Receipt'),
    ]

    # Basic Information
    invoice_number = models.CharField(max_length=50, unique=True)
    customer = models.ForeignKey('customers.Customer', on_delete=models.CASCADE, related_name='invoices')
    
    # Billing Period
    billing_cycle = models.ForeignKey(BillingCycle, on_delete=models.SET_NULL, null=True, blank=True, related_name='invoices')
    billing_date = models.DateField(default=timezone.now)
    due_date = models.DateField()
    payment_terms = models.CharField(max_length=20, choices=PAYMENT_TERMS, default='NET_15')
    
    # Service Period
    service_period_start = models.DateField()
    service_period_end = models.DateField()
    
    # Tenant schema field - FIXED: Removed unique=True
    schema_name = models.SlugField(
        max_length=63,
        editable=False,
        default="default_schema"
    )
    
    # Amounts
    subtotal = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    tax_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    discount_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    total_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    amount_paid = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    balance = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    
    # Status
    status = models.CharField(max_length=20, choices=INVOICE_STATUS, default='DRAFT')
    is_overdue = models.BooleanField(default=False)
    overdue_days = models.PositiveIntegerField(default=0)
    
    # Payment tracking
    paid_at = models.DateTimeField(null=True, blank=True)
    paid_by = models.ForeignKey('core.User', on_delete=models.SET_NULL, null=True, blank=True, related_name='paid_invoices')
    
    # References
    service_connection = models.ForeignKey('customers.ServiceConnection', on_delete=models.SET_NULL, null=True, blank=True, related_name='invoices')
    plan = models.ForeignKey('billing.Plan', on_delete=models.SET_NULL, null=True, blank=True, related_name='invoices')
    
    # Notes
    notes = models.TextField(blank=True)
    internal_notes = models.TextField(blank=True)

    # Customer delivery tracking
    last_notified_at = models.DateTimeField(null=True, blank=True)
    viewed_at = models.DateTimeField(null=True, blank=True, help_text="First time the customer opened it in their portal")
    
    # Metadata
    created_by = models.ForeignKey('core.User', on_delete=models.SET_NULL, null=True, related_name='created_invoices')
    issued_by = models.ForeignKey('core.User', on_delete=models.SET_NULL, null=True, blank=True, related_name='issued_invoices')
    issued_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-billing_date', '-created_at']
        indexes = [
            models.Index(fields=['invoice_number']),
            models.Index(fields=['customer', 'status']),
            models.Index(fields=['billing_date']),
            models.Index(fields=['due_date']),
            models.Index(fields=['status', 'is_overdue']),
        ]

    def __str__(self):
        return f"Invoice #{self.invoice_number} - {self.customer.customer_code}"

    def save(self, *args, **kwargs):
        if not self.invoice_number:
            # Generate invoice number: INV-YYYYMM-XXXXX
            year_month = timezone.now().strftime('%Y%m')
            last_invoice = Invoice.objects.filter(
                invoice_number__startswith=f'INV-{year_month}'
            ).order_by('-invoice_number').first()
            
            if last_invoice:
                try:
                    last_num = int(last_invoice.invoice_number.split('-')[-1])
                    new_num = last_num + 1
                except ValueError:
                    new_num = 1
            else:
                new_num = 1
            
            self.invoice_number = f"INV-{year_month}-{new_num:05d}"
        
        # Calculate balance
        self.balance = Decimal(self.total_amount) - Decimal(self.amount_paid)
        
        # Check if overdue
        if self.status in ['ISSUED', 'SENT', 'PARTIAL']:
            if self.due_date and timezone.now().date() > self.due_date:
                self.is_overdue = True
                self.overdue_days = (timezone.now().date() - self.due_date).days
                if self.status != 'OVERDUE':
                    self.status = 'OVERDUE'
            else:
                self.is_overdue = False
                self.overdue_days = 0
        
        super().save(*args, **kwargs)

    def calculate_totals(self):
        items = self.items.all()
        self.subtotal = sum(item.total for item in items)
        self.total_amount = self.subtotal + self.tax_amount - self.discount_amount
        self.balance = self.total_amount - self.amount_paid
        self.save()

    def issue_invoice(self, user):
        if self.status == 'DRAFT':
            self.status = 'ISSUED'
            self.issued_by = user
            self.issued_at = timezone.now()
            self.save()
            return True
        return False

    def mark_as_sent(self):
        if self.status in ['ISSUED', 'DRAFT']:
            self.status = 'SENT'
            self.save()
            return True
        return False

    def add_payment(self, amount, payment_method):
        from .payment_models import Payment
        payment = Payment.objects.create(
            invoice=self,
            customer=self.customer,
            amount=amount,
            payment_method=payment_method,
            created_by=self.created_by
        )
        
        self.amount_paid += Decimal(amount)
        self.balance = self.total_amount - self.amount_paid
        
        if self.balance <= 0:
            self.status = 'PAID'
            self.paid_at = timezone.now()
        elif self.amount_paid > 0:
            self.status = 'PARTIAL'
        
        self.save()
        return payment


class InvoiceItem(models.Model):
    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name='items')
    description = models.CharField(max_length=200)
    quantity = models.DecimalField(max_digits=10, decimal_places=2, default=1)
    unit_price = models.DecimalField(max_digits=10, decimal_places=2)
    tax_rate = models.DecimalField(max_digits=5, decimal_places=2, default=16.0)
    tax_amount = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    total = models.DecimalField(max_digits=10, decimal_places=2)
    
    # Tenant schema field - FIXED: Removed unique=True
    schema_name = models.SlugField(
        max_length=63,
        editable=False,
        default="default_schema"
    )
    
    # Reference to service/plan
    service_type = models.CharField(max_length=50, blank=True)
    service_period_start = models.DateField(null=True, blank=True)
    service_period_end = models.DateField(null=True, blank=True)
    
    # Metadata
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['created_at']

    def __str__(self):
        return f"{self.description} - {self.invoice.invoice_number}"

    def save(self, *args, **kwargs):
        # Calculate total
        self.total = Decimal(self.quantity) * Decimal(self.unit_price)
        self.tax_amount = (self.total * Decimal(self.tax_rate)) / 100
        super().save(*args, **kwargs)
        
        # Update invoice totals
        self.invoice.calculate_totals()


# ========== INVOICE ACTIVITY (delivery + lifecycle timeline) ==========

class InvoiceActivity(models.Model):
    """One line of an invoice's timeline: issued, sent by SMS/email/portal, viewed, paid..."""
    EVENTS = [
        ('issued', 'Issued'),
        ('sent', 'Sent'),
        ('reminder', 'Reminder'),
        ('viewed', 'Viewed'),
        ('payment', 'Payment'),
        ('paid', 'Paid'),
        ('voided', 'Voided'),
    ]
    CHANNELS = [
        ('sms', 'SMS'),
        ('email', 'Email'),
        ('portal', 'Customer portal'),
        ('system', 'System'),
    ]
    STATUSES = [('success', 'Success'), ('failed', 'Failed'), ('skipped', 'Skipped')]

    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name='activities')
    event = models.CharField(max_length=20, choices=EVENTS)
    channel = models.CharField(max_length=10, choices=CHANNELS, default='system')
    status = models.CharField(max_length=10, choices=STATUSES, default='success')
    detail = models.CharField(max_length=255, blank=True)
    actor = models.ForeignKey('core.User', on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        app_label = 'billing'
        ordering = ['-created_at', '-id']
        indexes = [models.Index(fields=['invoice', 'event', 'created_at'])]

    def __str__(self):
        return f"{self.invoice_id} {self.event}/{self.channel} {self.status}"


def default_overdue_reminder_days():
    return [3, 7]


# ========== INVOICE SETTINGS MODEL (NEW) ==========

class InvoiceSettings(models.Model):
    """Per-tenant invoice generation settings"""
    schema_name = models.SlugField(max_length=63, unique=True)
    auto_generate_enabled = models.BooleanField(
        default=False,
        help_text="When enabled, automatically generates invoices for PPPoE subscribers"
    )
    days_before_expiry = models.IntegerField(
        default=5,
        help_text="Generate invoice N days before subscription expires"
    )

    # Where customers hear about a new invoice (portal is on by default)
    notify_sms = models.BooleanField(default=True)
    notify_email = models.BooleanField(default=True)
    notify_portal = models.BooleanField(default=True)
    attach_pdf = models.BooleanField(default=True, help_text="Attach the invoice PDF to emails")

    # Reminder schedule for unpaid invoices
    reminders_enabled = models.BooleanField(default=True)
    reminder_sms = models.BooleanField(
        default=False,
        help_text="Also text reminders (off by default: expiry reminders already text PPPoE customers)",
    )
    reminder_days_before_due = models.PositiveSmallIntegerField(default=2)
    overdue_reminder_days = models.JSONField(default=default_overdue_reminder_days, blank=True)

    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = 'billing'
        verbose_name = 'Invoice Setting'
        verbose_name_plural = 'Invoice Settings'

    def __str__(self):
        return f"Invoice Settings for {self.schema_name}"

    @classmethod
    def get_settings(cls, schema_name=None):
        from django.db import connection
        schema = schema_name or connection.schema_name
        settings, _ = cls.objects.get_or_create(schema_name=schema)
        return settings


# ========== SIGNAL HANDLERS ==========

@receiver(pre_delete, sender=Plan)
def protect_active_plans(sender, instance, **kwargs):
    """
    Prevent deletion of a Plan if it is assigned to any active ServiceConnection.
    """
    # Check for linked services using the 'related_name' from ServiceConnection model
    # Ensure checking against 'active' statuses (or whatever your logic requires)
    active_users = instance.service_connections.exclude(status='TERMINATED').count()
    
    if active_users > 0:
        # This will now return HTTP 400 with the message payload
        raise ValidationError(
            f"Cannot delete Plan '{instance.name}'. It is currently assigned to {active_users} active customer(s). "
            "Please migrate these customers to a different plan first."
        )