from django.conf import settings
from django.db import models


class ChaseItem(models.Model):
    STATUS_CHOICES = [(s, s.title()) for s in ('todo', 'contacted', 'promised', 'won', 'lost')]
    customer = models.ForeignKey('customers.Customer', on_delete=models.CASCADE, related_name='retention_chases')
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default='todo', db_index=True)
    goal = models.CharField(max_length=80, blank=True)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    due = models.DateField(null=True, blank=True, db_index=True)
    note = models.TextField(blank=True)
    value = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    last_touch_at = models.DateTimeField(null=True, blank=True)
    log = models.JSONField(default=list, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [models.Index(fields=['status', 'due']), models.Index(fields=['customer', 'status'])]
        constraints = [models.UniqueConstraint(fields=['customer'], condition=models.Q(status__in=['todo', 'contacted', 'promised']), name='uniq_open_retention_chase')]


class RetentionActivity(models.Model):
    KINDS = [(s, s.title()) for s in ('gift', 'sms', 'email', 'chase', 'note', 'campaign')]
    customer = models.ForeignKey('customers.Customer', on_delete=models.CASCADE, related_name='retention_activity')
    kind = models.CharField(max_length=12, choices=KINDS, db_index=True)
    text = models.CharField(max_length=500)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [models.Index(fields=['customer', '-created_at'])]


class RetentionCampaign(models.Model):
    STATUS_CHOICES = [('running', 'Running'), ('completed', 'Completed'), ('scheduled', 'Scheduled')]
    CHANNEL_CHOICES = [('sms', 'SMS'), ('email', 'Email'), ('sms+email', 'SMS and email')]
    name = models.CharField(max_length=160)
    segment_id = models.CharField(max_length=40)
    channel = models.CharField(max_length=12, choices=CHANNEL_CHOICES)
    offer = models.CharField(max_length=160, blank=True)
    body = models.TextField(blank=True)
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default='running', db_index=True)
    scheduled_at = models.DateTimeField(null=True, blank=True, db_index=True)
    audience = models.PositiveIntegerField(default=0)
    sent = models.PositiveIntegerField(default=0)
    responded = models.PositiveIntegerField(default=0)
    renewed = models.PositiveIntegerField(default=0)
    recovered = models.PositiveIntegerField(default=0)
    cost = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)


class RetentionPlaybook(models.Model):
    key = models.CharField(max_length=48, unique=True)
    enabled = models.BooleanField(default=True)
    last_run_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)
