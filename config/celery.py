"""
Celery Configuration for Netily ISP Management System

This module configures Celery for background task processing including:
- Sending notifications (SMS, Email, Push)
- RADIUS user session management
- Disconnecting expired users
- Billing and settlement tasks
"""

import os
from celery import Celery
from celery.schedules import crontab

# Set default Django settings module
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings.local')

# Create Celery app
app = Celery('netily')

# Using a string here means the worker doesn't have to serialize
# the configuration object to child processes.
app.config_from_object('django.conf:settings', namespace='CELERY')

# Auto-discover tasks in all installed apps
app.autodiscover_tasks()

# ════════════════════════════════════════════════════════════════════════════
# CELERY BEAT SCHEDULE - Periodic Tasks
# ════════════════════════════════════════════════════════════════════════════

app.conf.beat_schedule = {
    "assistant-usage-rollup-hourly": {
        "task": "apps.superadmin.tasks.refresh_assistant_usage",
        "schedule": crontab(minute=12),
        "options": {"queue": "default"},
    },
    # ────────────────────────────────────────────────────────────────
    # Router Status Management - Runs every 5 minutes
    # Prevents frontend locking by caching API responses
    # ────────────────────────────────────────────────────────────────
    'refresh-router-statuses-every-5-min': {
        'task': 'apps.network.tasks.refresh_router_statuses',
        'schedule': crontab(minute='*/5'),
        'options': {'queue': 'default'}
    },
    
    # ────────────────────────────────────────────────────────────────
    # Watchdog Router Status - Runs every 90 seconds
    # Fast, frequent status sweep for WireGuard-provisioned routers.
    # Fetches WG peer table once per sweep - no per-router network calls.
    # ────────────────────────────────────────────────────────────────
    'watchdog-router-status-every-90s': {
        'task': 'apps.network.tasks.watchdog_router_status',
        'schedule': 90,  # Every 90 seconds
        'options': {'queue': 'default'}
    },
    
    # ────────────────────────────────────────────────────────────────
    # Watchdog OpenVPN Status - Runs every 90 seconds
    # Fast, frequent status sweep for OpenVPN-provisioned routers.
    # Reads /tmp/ovpn-status.log from the netily-ovpn container via
    # one docker exec per sweep - no per-router network calls.
    # ────────────────────────────────────────────────────────────────
    'watchdog-openvpn-status-every-90s': {
        'task': 'apps.network.tasks.watchdog_openvpn_status',
        'schedule': 90,
        'options': {'queue': 'default'}
    },
    
    # ────────────────────────────────────────────────────────────────
    # Router Uptime Recalculation - Runs hourly at minute 20
    # Recalculates uptime percentages based on RouterEvent history.
    # This ensures the list/grid displays accurate uptime percentages
    # instead of showing sla_target (99%) as a fallback.
    # ────────────────────────────────────────────────────────────────
    'recompute-router-uptime-hourly': {
        'task': 'apps.network.tasks.recompute_router_uptime_percentages',
        'schedule': crontab(minute=20),  # Every hour at :20
        'options': {'queue': 'default'}
    },
    
    # ────────────────────────────────────────────────────────────────
    # Router Uptime Daily Deep Recalculation - Runs daily at 2 AM
    # Performs a more comprehensive 30-day recalculation.
    # This catches any issues that might have been missed by the
    # hourly recalculation and ensures SLA reporting is accurate.
    # ────────────────────────────────────────────────────────────────
    'recompute-router-uptime-daily': {
        'task': 'apps.network.tasks.recompute_router_uptime_percentages',
        'schedule': crontab(hour=2, minute=0),  # Daily at 2:00 AM
        'args': (30,),  # 30-day calculation
        'options': {'queue': 'default'}
    },
    
    # ────────────────────────────────────────────────────────────────
    # IP Binding Cleanup - Runs every 5 minutes
    # Revokes expired IP bindings + queues from MikroTik routers
    # ────────────────────────────────────────────────────────────────
    'cleanup-expired-ip-bindings-every-5-min': {
        'task': 'apps.network.tasks.cleanup_expired_ip_bindings',
        'schedule': crontab(minute='*/5'),
        'options': {'queue': 'default'}
    },
    
    # ────────────────────────────────────────────────────────────────
    # RADIUS Session Management - Runs every 5 minutes
    # Disconnects users whose Expiration attribute has passed
    # ────────────────────────────────────────────────────────────────
    'disconnect-expired-users-every-5-min': {
        'task': 'apps.radius.tasks.disconnect_expired_users',
        'schedule': crontab(minute='*/5'),  # Every 5 minutes
        'options': {'queue': 'radius'}
    },
    
    # ────────────────────────────────────────────────────────────────
    # Process Expired Subscriptions - Every 15 minutes
    # Backup check: Disables RADIUS credentials based on expiration_date
    # ────────────────────────────────────────────────────────────────
    'process-expired-subscriptions-every-15-min': {
        'task': 'apps.radius.tasks.process_expired_subscriptions',
        'schedule': crontab(minute='*/15'),  # Every 15 minutes
        'options': {'queue': 'radius'}
    },
    
    # ════════════════════════════════════════════════════════════════
    # DISABLED — Spams every hour at :30, no proper dedup
    # The window logic is wrong. Instead of checking "is remaining time
    # within THIS interval's window", we need to check "which single
    # interval bucket does this user fall into right now"
    # ════════════════════════════════════════════════════════════════
    # 'notify-expiring-soon-hourly': {
    #     'task': 'apps.radius.tasks.notify_expiring_soon',
    #     'schedule': crontab(minute=30),  # Every hour at :30
    #     'args': (24,),  # 24 hours before expiry
    #     'options': {'queue': 'notifications'}
    # },
    
    # ────────────────────────────────────────────────────────────────
    # Cleanup stale RADIUS sessions - Runs every 5 minutes
    # Sweeps all tenant radacct tables for ghost sessions
    # ────────────────────────────────────────────────────────────────
    'cleanup-stale-sessions-every-5-min': {
        'task': 'apps.radius.tasks.cleanup_stale_sessions',
        'schedule': crontab(minute='*/5'),  # Every 5 minutes
        'options': {'queue': 'radius'}
    },
    
    # ────────────────────────────────────────────────────────────────
    # Close duplicate open sessions - Every 15 minutes
    # Safety net: Closes stale duplicate open radacct rows per username,
    # keeping only the most-recently-active row open.
    # Protects against ghost sessions from NAS reboots/tunnel blips.
    # ────────────────────────────────────────────────────────────────
    'close-duplicate-open-sessions-every-15-min': {
        'task': 'apps.radius.tasks.close_duplicate_open_sessions',
        'schedule': crontab(minute='*/15'),
        'options': {'queue': 'radius'}
    },
    
    # ────────────────────────────────────────────────────────────────
    # Process Alert Rules - Every 15 minutes
    # ────────────────────────────────────────────────────────────────
    'process-alert-rules-every-15-min': {
        'task': 'apps.notifications.tasks.process_alert_rules_task',
        'schedule': crontab(minute='*/15'),
        'options': {'queue': 'notifications'}
    },
    'retry-failed-notifications-every-30-min': {
        'task': 'apps.notifications.tasks.retry_failed_notifications_task',
        'schedule': crontab(minute='*/30'),
        'options': {'queue': 'notifications'}
    },
    
    # ────────────────────────────────────────────────────────────────
    # Sync RADIUS with MikroTik - Every hour
    # ────────────────────────────────────────────────────────────────
    'sync-radius-users-hourly': {
        'task': 'apps.radius.tasks.sync_all_radius_users',
        'schedule': crontab(minute=0),  # Every hour at :00
        'options': {'queue': 'radius'}
    },

    # ────────────────────────────────────────────────────────────────
    # TR-069 offline reconciler - Every 5 minutes
    # Flips devices that have gone quiet into 'not_answering'.
    # ────────────────────────────────────────────────────────────────
    'tr069-reconcile-devices-every-5-min': {
        'task': 'apps.tr069.tasks.reconcile_all_tenants',
        'schedule': crontab(minute='*/5'),
        'options': {'queue': 'default'}
    },

    # ════════════════════════════════════════════════════════════════
    # CLOUD CONTROLLER — Hotspot RADIUS Cleanup
    # ════════════════════════════════════════════════════════════════
    'cleanup-expired-hotspot-sessions-every-5-min': {
        'task': 'apps.billing.tasks.cleanup_expired_hotspot_sessions',
        'schedule': crontab(minute='*/5'),
        'options': {'queue': 'billing'}
    },
    'expire-stale-pending-payments-every-10-min': {
        'task': 'apps.billing.tasks.expire_stale_pending_payments',
        'schedule': crontab(minute='*/10'),
        'options': {'queue': 'billing'}
    },

    # ════════════════════════════════════════════════════════════════
    # PPPOE SMS NOTIFICATIONS (Expiry reminders - EVERY HOUR)
    # Replaces old daily task to provide hour-based reminders
    # ════════════════════════════════════════════════════════════════
    'pppoe-expiry-reminders-hourly': {
        'task': 'apps.radius.tasks.send_pppoe_expiry_reminders',
        'schedule': crontab(minute=0),  # Every hour at :00
        'options': {'queue': 'radius'},
    },
    # REMOVED: Old daily task that ran at 9am
    # 'pppoe-expiry-reminders-daily': {
    #     'task': 'apps.radius.tasks.send_pppoe_expiry_reminders',
    #     'schedule': crontab(hour=9, minute=0),
    #     'options': {'queue': 'radius'},
    # },

    # ════════════════════════════════════════════════════════════════
    # PPPOE AUTO-INVOICE GENERATION — Runs daily at 6:30 AM
    # Replaces old generate-pppoe-expiry-invoices-daily task
    # Uses billing.tasks.auto_generate_pppoe_invoices which respects
    # per-tenant InvoiceSettings.auto_generate_enabled toggle
    # ════════════════════════════════════════════════════════════════
    'auto-generate-pppoe-invoices-daily': {
        'task': 'apps.billing.tasks.auto_generate_pppoe_invoices',
        'schedule': crontab(hour=6, minute=30),  # Daily at 6:30 AM
        'options': {'queue': 'billing'}
    },

    # ════════════════════════════════════════════════════════════════
    # HOTSPOT CLIENT PRUNING — Daily at 3:30 AM
    # Removes stale hotspot clients based on per-tenant settings
    # ════════════════════════════════════════════════════════════════
    'prune-stale-hotspot-clients-daily': {
        'task': 'apps.billing.tasks.prune_stale_hotspot_clients',
        'schedule': crontab(hour=3, minute=30),  # Daily at 3:30 AM
        'options': {'queue': 'billing'}
    },

    # ════════════════════════════════════════════════════════════════
    # CLOUD CONTROLLER — VPN Tunnel Monitoring
    # ════════════════════════════════════════════════════════════════
    'monitor-vpn-tunnels-every-2-min': {
        'task': 'apps.vpn.tasks.monitor_vpn_tunnels',
        'schedule': crontab(minute='*/2'),
        'options': {'queue': 'default'}
    },
    'check-vpn-health-every-minute': {
        'task': 'apps.vpn.tasks.check_vpn_health',
        'schedule': crontab(minute='*/1'),
        'options': {'queue': 'default'}
    },
    'cleanup-orphaned-ccd-daily': {
        'task': 'apps.vpn.tasks.cleanup_orphaned_ccd',
        'schedule': crontab(hour=4, minute=0),  # Daily at 4 AM
        'options': {'queue': 'default'}
    },

    # ════════════════════════════════════════════════════════════════
    # PLATFORM BILLING — The Engine (Phase 5 Autopilot)
    # ════════════════════════════════════════════════════════════════
    'generate-metered-invoices-daily': {
        'task': 'apps.subscriptions.tasks.generate_metered_invoices',
        'schedule': crontab(hour=0, minute=5),  # Daily at 12:05 AM
        'options': {'queue': 'billing'}
    },
    'sweep-pppoe-ghost-records-daily': {
        'task': 'apps.subscriptions.tasks.sweep_pppoe_ghost_records',
        'schedule': crontab(hour=0, minute=10),  # Daily at 12:10 AM
        'options': {'queue': 'billing'}
    },
    'check-trial-lifecycle-daily': {
        'task': 'apps.subscriptions.tasks.check_trial_lifecycle',
        'schedule': crontab(hour=8, minute=0),  # Daily at 8:00 AM
        'options': {'queue': 'billing'}
    },
    'enforce-billing-grace-period-daily': {
        'task': 'apps.subscriptions.tasks.enforce_billing_grace_period',
        'schedule': crontab(hour=0, minute=15),  # Daily at 12:15 AM
        'options': {'queue': 'billing'}
    },
    'send-subscription-invoice-reminders-daily': {
        'task': 'apps.subscriptions.tasks.send_subscription_invoice_reminders',
        'schedule': crontab(hour=9, minute=30),  # Daily at 9:30 AM
        'options': {'queue': 'billing'}
    },
    'reconcile-pending-subscription-stk-payments-every-2-min': {
        'task': 'apps.subscriptions.tasks.reconcile_pending_subscription_stk_payments',
        'schedule': crontab(minute='*/2'),
        'options': {'queue': 'billing'}
    },
    # Safety net: no payment may buy more than one billing period (see
    # apps/subscriptions/period_audit.py). Read-only; alerts via logs and ADMINS email.
    'audit-subscription-periods-daily': {
        'task': 'apps.subscriptions.tasks.audit_subscription_periods_daily',
        'schedule': crontab(hour=6, minute=30),
        'options': {'queue': 'billing'}
    },
    'reconcile-hotspot-accumulators': {
        'task': 'apps.subscriptions.tasks.reconcile_hotspot_accumulators',
        'schedule': crontab(hour='8,14,20', minute=0),  # Same cadence as metered billing estimates
        'options': {'queue': 'billing'}
    },

    # ────────────────────────────────────────────────────────────────
    # Metered Billing Estimate Cache — 3× / day
    # Pre-computes and caches billing estimates for metered plan tenants
    # so the admin Usage tab loads instantly from Redis.
    # ────────────────────────────────────────────────────────────────
    'refresh-metered-billing-estimates-3x-daily': {
        'task': 'apps.subscriptions.tasks.refresh_metered_billing_estimates',
        'schedule': crontab(hour='8,14,20', minute=0),  # 8 AM, 2 PM, 8 PM
        'options': {'queue': 'billing'}
    },

    # ════════════════════════════════════════════════════════════════
    # FUP Automation — Revamp
    # ════════════════════════════════════════════════════════════════
    # One light periodic sweep every 5 minutes. The dispatcher only
    # enqueues tenant tasks for tenants that actually have an active
    # FUP policy, so tenants without one cost nothing.
    # Release is event-based (renewal's sync_to_radius already rebuilds
    # RADIUS and kicks the session); this sweep only tidies the DB
    # record and picks up newly-crossed limits.
    'fup-enforce-every-5-min': {
        'task': 'apps.fup.tasks.fup_enforce_all',
        'schedule': crontab(minute='*/5'),
        'options': {'queue': 'radius'},
    },

    # ════════════════════════════════════════════════════════════════
    # LOYALTY — Monthly tenure bonus & auto-enrollment catch-all
    # ════════════════════════════════════════════════════════════════
    'loyalty-monthly-tenure-bonus-daily': {
        'task': 'apps.loyalty.tasks.award_monthly_tenure_bonus',
        'schedule': crontab(hour=9, minute=0),  # Daily at 9:00 AM
        'options': {'queue': 'default'}
    },
    'loyalty-enroll-missing-customers-hourly': {
        'task': 'apps.loyalty.tasks.enroll_missing_customers',
        'schedule': crontab(minute=45),  # Every hour at :45
        'options': {'queue': 'default'}
    },
    'loyalty-purge-orphan-members-daily': {
        'task': 'apps.loyalty.tasks.purge_orphan_loyalty_members',
        'schedule': crontab(hour=4, minute=15),
        'options': {'queue': 'default'}
    },

    # ════════════════════════════════════════════════════════════════
    # BILLING EMAIL REMINDERS — Daily at 10 AM
    # ════════════════════════════════════════════════════════════════
    'send-billing-reminder-emails-daily': {
        'task': 'apps.billing.tasks.send_billing_reminder_emails',
        'schedule': crontab(hour=10, minute=0),  # Daily at 10:00 AM
        'options': {'queue': 'billing'}
    },

    # ════════════════════════════════════════════════════════════════
    # SMS HISTORY CLEANUP — Daily at 3 AM
    # Deletes old SMS messages older than 90 days to prevent table bloat
    # ════════════════════════════════════════════════════════════════
    'cleanup-old-sms-history-daily': {
        'task': 'apps.messaging.tasks.cleanup_old_sms_history',
        'schedule': crontab(hour=3, minute=0),  # Daily at 3 AM
        'options': {'queue': 'default'}
    },

    # ════════════════════════════════════════════════════════════════
    # SMS DEDUPLICATION LOG CLEANUP — Weekly on Monday at 2 AM
    # Removes old entries from SMSDeduplicationLog table
    # ════════════════════════════════════════════════════════════════
    'cleanup-sms-dedup-log-weekly': {
        'task': 'apps.messaging.tasks.cleanup_sms_dedup_log',
        'schedule': crontab(day_of_week='monday', hour=2, minute=0),
        'options': {'queue': 'default'}
    },

    # REMOVED: 'subscription-expiry-sms-reminders-daily' (8:15 AM). Its task is an
    # alias of send_subscription_invoice_reminders, which already runs at 9:30 AM
    # (see 'send-subscription-invoice-reminders-daily'), so tenants were swept twice.

    'reconcile-pending-iotec-payments-every-2-min': {
        'task': 'apps.billing.tasks.reconcile_pending_iotec_payments',
        'schedule': crontab(minute='*/2'),
        'options': {'queue': 'billing'}
    },

    # ────────────────────────────────────────────────────────────────
    # SHOP — M-Pesa reconciliation + stale order expiry
    # ────────────────────────────────────────────────────────────────
    'shop-reconcile-mpesa-every-2-min': {
        'task': 'apps.shop.tasks.reconcile_pending_mpesa_orders',
        'schedule': crontab(minute='*/2'),
        'options': {'queue': 'default'},
    },
    'shop-expire-stale-orders-every-15-min': {
        'task': 'apps.shop.tasks.expire_stale_orders',
        'schedule': crontab(minute='*/15'),
        'options': {'queue': 'default'},
    },

    # ════════════════════════════════════════════════════════════════
    # RADIUS — Renewal kick safety net (every 3 minutes)
    # Catches renewals that missed their router kick: a PPPoE customer
    # whose open session started BEFORE subscription_activated_at is
    # still on the walled (512k) session. Idempotent — once the
    # customer redials, the new session starts after the renewal and
    # drops out of the query.
    # ════════════════════════════════════════════════════════════════
    'recover-unkicked-renewals-every-3-min': {
        'task': 'apps.radius.tasks.recover_unkicked_renewals',
        'schedule': crontab(minute='*/3'),
        'options': {'queue': 'radius'}
    },

    # Netily Wrapped: nightly refresh in December plus the 1 Jan final freeze (the task no-ops otherwise)
    'compute-netily-wrapped-daily': {
        'task': 'apps.analytics.tasks.compute_wrapped_all',
        'schedule': crontab(hour=2, minute=30),
        'options': {'queue': 'default'}
    },
}

# ════════════════════════════════════════════════════════════════════════════
# QUEUE ROUTING
# ════════════════════════════════════════════════════════════════════════════
# FIX: Route messaging tasks to 'default' queue instead of non-existent 'messaging'
# This ensures SMS campaign tasks are picked up by the celery-worker container
# which listens to 'default' queue by default.
app.conf.task_routes = {
    'apps.radius.tasks.*': {'queue': 'radius'},
    'apps.notifications.tasks.*': {'queue': 'notifications'},
    'apps.billing.tasks.*': {'queue': 'billing'},
    'apps.subscriptions.tasks.*': {'queue': 'billing'},  # Added subscription routing
    'apps.messaging.tasks.*': {'queue': 'default'},      # ← Changed from 'messaging' to 'default'
    'apps.vpn.tasks.*': {'queue': 'default'},
    'apps.fup.tasks.*': {'queue': 'radius'},  # FUP tasks use radius queue
    'apps.network.tasks.*': {'queue': 'default'},  # Network tasks (router status, IP binding cleanup)
    'apps.shop.tasks.*': {'queue': 'default'},
}

# ════════════════════════════════════════════════════════════════════════════
# TASK CONFIGURATION
# ════════════════════════════════════════════════════════════════════════════

app.conf.update(
    task_serializer='json',
    accept_content=['json'],
    result_serializer='json',
    timezone='Africa/Nairobi',
    enable_utc=True,
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    task_ignore_result=True,
    result_expires=3600,
    worker_max_tasks_per_child=1000,
    worker_max_memory_per_child=400_000,   # KB
)


@app.task(bind=True, ignore_result=True)
def debug_task(self):
    """Debug task for testing Celery setup."""
    print(f'Request: {self.request!r}')
