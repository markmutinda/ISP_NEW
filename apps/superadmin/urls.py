"""
Superadmin URL Configuration
─────────────────────────────
All endpoints live under /api/v1/superadmin/
"""

from django.urls import path

from apps.core.views import (
    PlatformCompanyRegistrationStatusView,
    PlatformCompanyRegisterView,
)
from apps.core.registration_activation_views import (
    TenantActivationFinishView,
    TenantActivationStartView,
    TenantActivationStatusView,
)

from . import views
from .financial_csv import FinancialCSVView
from . import support_views
from . import wrapped_views
from .tenant_insights import TenantInsightsView
from .assistant_views import AssistantAnalyticsView, AssistantTenantControlsView, AssistantTenantListView
from .tenant_staff import TenantStaffView, TenantStaffPasswordResetView
from apps.core.views_support import SuperadminSupportChatConversationDetailView, SuperadminSupportChatConversationListView

app_name = "superadmin"

urlpatterns = [
    path("assistant/overview/", AssistantAnalyticsView.as_view(), name="assistant-overview"),
    path("assistant/quality/", AssistantAnalyticsView.as_view(section="quality"), name="assistant-quality"),
    path("assistant/tenants/", AssistantTenantListView.as_view(), name="assistant-tenants"),
    path("assistant/tenants/<uuid:tenant_id>/", AssistantAnalyticsView.as_view(), name="assistant-tenant"),
    path("assistant/tenants/<uuid:tenant_id>/controls/", AssistantTenantControlsView.as_view(), name="assistant-tenant-controls"),
    path("financial-csv/<str:kind>/", FinancialCSVView.as_view(), name="financial-csv"),

    # Lightweight auth ping (used by frontend auth context so a page load
    # doesn't trigger the heavy dashboard aggregation on every request)
    path("ping/", views.SuperadminPingView.as_view(), name="ping"),

    # Dashboard KPIs
    path("dashboard/", views.DashboardView.as_view(), name="dashboard"),

    # Server Stats (Container + Host Resource Monitoring)
    path("server-stats/", views.ServerStatsView.as_view(), name="server-stats"),

    # Tenant CRUD
    path("tenants/", views.TenantListView.as_view(), name="tenant-list"),
    path("tenants/register/", PlatformCompanyRegisterView.as_view(), name="tenant-register"),
    path("tenants/register/activation/", TenantActivationStartView.as_view(), name="tenant-activation-start"),
    path("tenants/register/activation/<uuid:payment_id>/", TenantActivationStatusView.as_view(), name="tenant-activation-status"),
    path("tenants/register/activation/<uuid:payment_id>/finish/", TenantActivationFinishView.as_view(), name="tenant-activation-finish"),
    path(
        "tenants/register/status/",
        PlatformCompanyRegistrationStatusView.as_view(),
        name="tenant-register-status",
    ),
    path("tenants/create/", views.TenantCreateView.as_view(), name="tenant-create"),
    path("tenants/role-access/normalize/", views.TenantRoleAccessNormalizeView.as_view(), name="tenant-role-access-normalize"),
    path("tenants/<uuid:pk>/", views.TenantDetailView.as_view(), name="tenant-detail"),
    path("tenants/<uuid:pk>/delete-request/", views.TenantDeletionRequestView.as_view(), name="tenant-delete-request"),
    path("tenants/<uuid:pk>/hard-delete/", views.HardDeleteTenantView.as_view(), name="tenant-hard-delete"),
    path("tenants/<uuid:pk>/suspend/", views.TenantSuspendView.as_view(), name="tenant-suspend"),
    path("tenants/<uuid:pk>/activate/", views.TenantActivateView.as_view(), name="tenant-activate"),
    path("tenants/<uuid:pk>/support-email/", views.TenantSupportEmailView.as_view(), name="tenant-support-email"),
    path("tenants/<uuid:pk>/company/", views.CompanyUpdateView.as_view(), name="company-update"),
    path("tenants/<uuid:pk>/stats/", views.TenantStatsView.as_view(), name="tenant-stats"),
    path("tenants/<uuid:pk>/insights/", TenantInsightsView.as_view(), name="tenant-insights"),
    path("tenants/<uuid:pk>/audit-log/", views.TenantAuditLogView.as_view(), name="tenant-audit-log"),
    path("tenants/<uuid:pk>/routers/", views.TenantRoutersView.as_view(), name="tenant-routers"),
    path("tenants/<uuid:pk>/notification-contacts/", views.TenantNotificationContactsView.as_view(), name="tenant-notification-contacts"),
    path("tenants/<uuid:pk>/pppoe-users/", views.TenantPPPoEUsersView.as_view(), name="tenant-pppoe"),
    path("tenants/<uuid:pk>/hotspot-users/", views.TenantHotspotUsersView.as_view(), name="tenant-hotspot"),
    path("tenants/<uuid:pk>/inventory/", views.TenantInventoryView.as_view(), name="tenant-inventory"),
    path("tenants/<uuid:pk>/impersonate/", views.TenantImpersonateView.as_view(), name="tenant-impersonate"),
    path("tenants/<uuid:pk>/staff/", TenantStaffView.as_view(), name="tenant-staff"),
    path("tenants/<uuid:pk>/staff/<int:user_id>/reset-password/",
         TenantStaffPasswordResetView.as_view(), name="tenant-staff-reset-password"),

    # Plans
    path("plans/", views.PlanListView.as_view(), name="plan-list"),
    path("plans/<int:pk>/", views.PlanDetailView.as_view(), name="plan-detail"),

    # User management
    path("users/", views.UserListView.as_view(), name="user-list"),
    path("users/<int:pk>/", views.UserDetailView.as_view(), name="user-detail"),
    path("users/<int:pk>/deactivate/", views.UserDeactivateView.as_view(), name="user-deactivate"),
    path("users/<int:pk>/activate/", views.UserActivateView.as_view(), name="user-activate"),

    # Payments & Revenue
    path("payments/", views.PaymentListView.as_view(), name="payment-list"),
    path("payments/summary/", views.PaymentSummaryView.as_view(), name="payment-summary"),

    # Analytics
    path("analytics/revenue-trend/", views.RevenueTrendView.as_view(), name="analytics-revenue"),
    path("analytics/tenant-growth/", views.TenantGrowthView.as_view(), name="analytics-growth"),
    path("analytics/churn/", views.ChurnView.as_view(), name="analytics-churn"),
    path("analytics/plan-distribution/", views.PlanDistributionView.as_view(), name="analytics-plans"),
    path("analytics/top-tenants/", views.TopTenantsView.as_view(), name="analytics-top"),

    # Audit log
    path("audit-log/", views.AuditLogView.as_view(), name="audit-log"),

    # Activity feed
    path("activity/", views.ActivityView.as_view(), name="activity"),

    # Settings
    path("settings/", views.SettingsView.as_view(), name="settings"),

    # Export
    path("export/tenants/", views.ExportTenantsView.as_view(), name="export-tenants"),
    path("export/users/", views.ExportUsersView.as_view(), name="export-users"),
    path("export/payments/", views.ExportPaymentsView.as_view(), name="export-payments"),

    # Changelog Management
    path("changelogs/", views.SuperadminChangelogListView.as_view(), name="superadmin-changelog-list"),
    path("changelogs/<int:pk>/", views.SuperadminChangelogDetailView.as_view(), name="superadmin-changelog-detail"),

    # Feature Request Management
    path("feature-requests/", views.SuperadminFeatureListView.as_view(), name="superadmin-feature-list"),
    path("feature-requests/<int:pk>/", views.SuperadminFeatureDetailView.as_view(), name="superadmin-feature-detail"),

    # Billing Cycles
    path("billing-cycles/", views.BillingCycleListView.as_view(), name="billing-cycle-list"),
    path("subscription-invoices/", views.SubscriptionInvoiceListView.as_view(), name="subscription-invoice-list"),
    path("subscription-invoices/reminder-settings/", views.SubscriptionInvoiceReminderSettingsView.as_view(), name="subscription-invoice-reminder-settings"),
    path("subscription-invoices/<uuid:pk>/", views.SubscriptionInvoiceDetailView.as_view(), name="subscription-invoice-detail"),
    path("subscription-invoices/<uuid:pk>/hold/", views.SubscriptionInvoiceHoldView.as_view(), name="subscription-invoice-hold"),
    path("subscription-invoices/<uuid:pk>/reconcile/", views.SubscriptionInvoiceReconcileView.as_view(), name="subscription-invoice-reconcile"),
    path("subscription-invoices/<uuid:pk>/send/", views.SubscriptionInvoiceSendView.as_view(), name="subscription-invoice-send"),

    # Tenant User Ledger (Immutable Audit Trail)
    path("user-ledger/", views.TenantUserLedgerListView.as_view(), name="user-ledger-list"),

    # Subscription Payments (Tuma STK Push)
    path("subscriptions/pay/", views.SubscriptionStkPushView.as_view(), name="subscription-stk-push"),

    # Subscription Payment History (platform billing records)
    path("subscription-payments/", views.SubscriptionPaymentListView.as_view(), name="subscription-payment-list"),
    path("subscription-payments/<uuid:pk>/", views.SubscriptionPaymentDetailView.as_view(), name="subscription-payment-detail"),

    # Hidden company expenditure workspace
    path("expenditure/", views.PlatformExpenditureView.as_view(), name="platform-expenditure"),
    path("expenditure/<uuid:pk>/", views.PlatformExpenditureDetailView.as_view(), name="platform-expenditure-detail"),
    path(
        "expenditure-2/",
        views.PlatformExpenditureView.as_view(ledger_key="new_business"),
        name="platform-expenditure-new-business",
    ),
    path(
        "expenditure-2/<uuid:pk>/",
        views.PlatformExpenditureDetailView.as_view(ledger_key="new_business"),
        name="platform-expenditure-new-business-detail",
    ),
    path("financial-reports/", views.PlatformFinancialReportView.as_view(), name="platform-financial-reports"),
    path("financial-reports/allocations/", views.PlatformFinancialAllocationView.as_view(), name="platform-financial-allocations"),
    path("financial-reports/backup/", views.PlatformFinancialBackupView.as_view(), name="platform-financial-backup"),

    # Leads
    path("leads/", views.LeadListView.as_view(), name="lead-list"),
    path("leads/stats/", views.LeadStatsView.as_view(), name="lead-stats"),
    path("leads/<int:pk>/", views.LeadDetailView.as_view(), name="lead-detail"),
    path("tenant-deletion-jobs/<uuid:job_id>/", views.TenantDeletionJobDetailView.as_view(), name="tenant-deletion-job-detail"),

    # Platform support executives
    path("support-executives/", support_views.SuperadminSupportExecutiveListCreateView.as_view(), name="support-executive-list"),
    path("support-executives/<int:user_id>/", support_views.SuperadminSupportExecutiveDetailView.as_view(), name="support-executive-detail"),
    path("support-activity/", support_views.SuperadminSupportActivityListView.as_view(), name="support-activity-list"),
    path("support-chat/conversations/", SuperadminSupportChatConversationListView.as_view(), name="support-chat-conversation-list"),
    path("support-chat/conversations/<uuid:conversation_id>/", SuperadminSupportChatConversationDetailView.as_view(), name="support-chat-conversation-detail"),

    # Hidden superadmin credential management
    path("superadmins/", support_views.SuperadminAccountListCreateView.as_view(), name="superadmin-account-list"),
    path("superadmins/<int:user_id>/", support_views.SuperadminAccountDetailView.as_view(), name="superadmin-account-detail"),
    path("superadmin-activity/", support_views.SuperadminActivityListCreateView.as_view(), name="superadmin-activity-list"),

    # SMS Overview (Superadmin)
    path("sms/overview/", views.SuperadminSMSOverviewView.as_view(), name="sms-overview"),

    # ────────────────────────────────────────────────────────────────
    # SUBSCRIPTION REMINDERS (Superadmin)
    # ────────────────────────────────────────────────────────────────
    path("subscription-reminders/template/", views.SubscriptionReminderTemplateView.as_view(), name="subscription-reminder-template"),
    path("subscription-reminders/balance/", views.SubscriptionReminderBalanceView.as_view(), name="subscription-reminder-balance"),
    path("subscription-reminders/recipients/", views.SubscriptionReminderRecipientListView.as_view(), name="subscription-reminder-recipients"),
    path("subscription-reminders/logs/", views.SubscriptionReminderLogListView.as_view(), name="subscription-reminder-logs"),
    path("subscription-reminders/send-now/", views.SubscriptionReminderTestSendView.as_view(), name="subscription-reminder-send-now"),
    path("subscription-reminders/send-manual/", views.SubscriptionReminderManualSendView.as_view(), name="subscription-reminder-send-manual"),

    # Netily Wrapped
    path("wrapped/settings/", wrapped_views.SuperadminWrappedSettingsView.as_view(), name="wrapped-settings"),
    path("wrapped/<int:year>/platform/", wrapped_views.SuperadminWrappedPlatformView.as_view(), name="wrapped-platform"),
    path("wrapped/<int:year>/tenants/<uuid:tenant_id>/", wrapped_views.SuperadminWrappedTenantView.as_view(), name="wrapped-tenant"),
]
