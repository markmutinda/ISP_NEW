"""
Main URL configuration for ISP Management System
"""
from django.contrib import admin
from django.urls import path, include
from django.conf import settings
from django.conf.urls.static import static
from rest_framework import permissions
from drf_yasg.views import get_schema_view
from drf_yasg import openapi
from apps.core.admin import admin_site

# Schema view for API documentation
schema_view = get_schema_view(
    openapi.Info(
        title="ISP Management System API",
        default_version='v1',
        description="API documentation for ISP Management System",
        terms_of_service="https://www.example.com/terms/",
        contact=openapi.Contact(email="support@ispmanagement.com"),
        license=openapi.License(name="Proprietary"),
    ),
    public=True,
    permission_classes=(permissions.AllowAny,),
)

# Import Tuma URL patterns
from apps.billing.urls_tuma import tuma_admin_urlpatterns, tuma_public_urlpatterns

# 🚨 NEW: TR-069 / GenieACS public webhook views
from apps.core.views_tr069_webhook import tr069_credentials_lookup, tr069_inform_webhook

# API URL Patterns
api_urlpatterns = [
    # Core app (Authentication, Users, System)
    path('core/', include('apps.core.urls')),
    
    # Customers app (Phase 2 - Customer Management)
    path('customers/', include('apps.customers.urls')),
    path('retention/', include('apps.retention.urls')),
    
    # Network app (Phase 3 - Network Management)
    path('network/', include('apps.network.urls')),
    path('network-map/', include('apps.fiber_map.urls')),   # ← ADDED THIS LINE
    
    # Bandwidth app (Phase 4 - Bandwidth Management)
    path('api/bandwidth/', include('apps.bandwidth.urls')),  
    
    # Billing app (Phase 5 - Billing & Finance)
    path('billing/', include('apps.billing.urls')),
    
    # Support app (Phase 6 - Support Ticketing)
    path('support/', include('apps.support.urls')),
    
    # Analytics app (Phase 7 - Reports & Analytics)
    path('analytics/', include('apps.analytics.urls')),  
    
    # Staff app (Phase 8 - Staff Management)
    path('staff/', include('apps.staff.urls')),
    
    # Self-Service app (Phase 9 - Customer Portal & Self-Registration)
    path('self-service/', include('apps.self_service.urls')),
    
    # Inventory app (Phase 10 - Inventory Management)
    path('inventory/', include('apps.inventory.urls')),
    
    # Notifications app (Phase 11 - Alerts & Notifications)
    path('notifications/', include('apps.notifications.urls')),

    # Messaging app (Phase 12 - SMS/Email Messaging) 
    path('messaging/', include('apps.messaging.urls')),
    
    # VPN app (Phase 13 - VPN & OpenVPN Management)
    path('vpn/', include('apps.vpn.urls')),
    
    # RADIUS app (Phase 14 - RADIUS/FreeRADIUS Integration)
    path('radius/', include('apps.radius.urls')),
    
    # ─────────────────────────────────────────────────────────────
    # TR-069 / CPE remote management (Phase 15 - GenieACS Integration)
    # ─────────────────────────────────────────────────────────────
    path('tr069/', include('apps.tr069.urls')),

    # ─────────────────────────────────────────────────────────────
    # Subscriptions app (Netily Platform Subscriptions)
    # ─────────────────────────────────────────────────────────────
    path('subscriptions/', include('apps.subscriptions.urls')),
    path('shop/', include('apps.shop.urls')),

    # Tenant AI assistant (Gemini, read-only tools; Phase 0-2)
    path('ai/', include('apps.ai_assistant.urls')),
    
    # ISP Payout Configuration (under core/)
    # These use urls from subscriptions.urls.payout_urlpatterns

    # Superadmin (platform-owner) endpoints — PUBLIC schema only
    path('superadmin/', include('apps.superadmin.urls')),

    # Platform support console endpoints (customer support executives)
    path('support-console/', include('apps.superadmin.support_urls')),

    # Affiliate program (public attribution, affiliate auth, superadmin controls)
    path('affiliate/', include('apps.affiliate.urls')),
    
    # FUP (Fair Usage Policy) app
    path('fup/', include('apps.fup.urls')),

    # Loyalty Program (Phase 15 - Points & Rewards)
    path('loyalty/', include('apps.loyalty.urls')),
    
    # ==========================
    # TUMA ADMIN ENDPOINTS (Protected - requires authentication)
    # This makes it /api/v1/billing/tuma/...
    # It will inherit the IsAuthenticated default from your REST_FRAMEWORK settings
    # ==========================
    path('billing/tuma/', include(tuma_admin_urlpatterns)),
]

# Hotspot URLs (PUBLIC - no auth required for captive portal)
from apps.billing.urls import hotspot_urlpatterns, hotspot_admin_urlpatterns

hotspot_api_urlpatterns = [
    path('hotspot/', include((hotspot_urlpatterns, 'hotspot'))),
]

# Hotspot Admin URLs (AUTHENTICATED - for admin management)
hotspot_admin_api_urlpatterns = [
    path('hotspot/', include((hotspot_admin_urlpatterns, 'hotspot-admin'))),
]

# ==========================
# PAYHERO WEBHOOKS - REMOVED (Phase 5 - Migration to Tuma)
# PayHero is being phased out. All payment processing now uses Tuma.
# ==========================
# webhook_api_urlpatterns = []  # REMOVED - PayHero webhooks no longer needed

# ==========================
# TUMA WEBHOOK (PUBLIC - only the callback)
# This is called by Tuma's servers
# ==========================
from apps.superadmin.views import SubscriptionStkCallbackView
from apps.subscriptions.views import BillingCalculatorView
from apps.billing.views.netily_system_payment_views import (
    NetilySystemPaymentCallbackView,
    NetilySystemPaymentInitiateView,
    NetilySystemPaymentStatusView,
    netily_system_payment_lab,
)
# 🚨 NEW: Import Netily Paybill webhook view
from apps.billing.views.netily_paybill_webhook_views import NetilyPaybillWebhookView
# 🚨 NEW: Import Subscription Paybill Callback view
from apps.subscriptions.webhook_views import SubscriptionPaybillCallbackView

tuma_webhook_api_urlpatterns = [
    path('webhooks/tuma/', include(tuma_public_urlpatterns)),
    path('webhooks/tuma/subscription-callback/', SubscriptionStkCallbackView.as_view(), name='tuma-subscription-callback'),
    # 🚨 NEW: Netily's own paybill webhook URL
    path('webhooks/netily-paybill/callback/', NetilyPaybillWebhookView.as_view(), name='netily-paybill-callback'),
    # 🚨 NEW: Netily subscription paybill callback (replaces Tuma subscription callback)
    path('webhooks/netily-paybill/subscription-callback', SubscriptionPaybillCallbackView.as_view(), name='subscription-paybill-callback-no-slash'),
    path('webhooks/netily-paybill/subscription-callback/', SubscriptionPaybillCallbackView.as_view(), name='subscription-paybill-callback'),
]

# 🚨 NEW: TR-069 / GenieACS public webhook URLs
# These MUST be reachable from inside the Docker network (called by
# the GenieACS container itself), and they bypass tenant resolution
# via PUBLIC_ROUTER_PATHS in apps.core.middleware.
tr069_webhook_urlpatterns = [
    path('tr069/webhook/credentials/', tr069_credentials_lookup, name='tr069-credentials-lookup'),
    path('tr069/webhook/inform/', tr069_inform_webhook, name='tr069-inform-webhook'),
]

# Main URL Patterns
urlpatterns = [
    # Admin URLs (using custom admin site)
    path('admin/', admin_site.urls),

    # Public calculator aliases for frontend/proxy compatibility
    path('api/billing-calculator', BillingCalculatorView.as_view(), name='billing-calculator-compat-no-slash'),
    path('api/billing-calculator/', BillingCalculatorView.as_view(), name='billing-calculator-compat'),
    path('billing-estimator', BillingCalculatorView.as_view(), name='billing-estimator-compat-no-slash'),
    path('billing-estimator/', BillingCalculatorView.as_view(), name='billing-estimator-compat'),
    path('netilysystempayment', netily_system_payment_lab, name='netily-system-payment-lab-no-slash'),
    path('netilysystempayment/', netily_system_payment_lab, name='netily-system-payment-lab'),
    path('api/netilysystempayment', netily_system_payment_lab, name='netily-system-payment-lab-api-no-slash'),
    path('api/netilysystempayment/', netily_system_payment_lab, name='netily-system-payment-lab-api'),
    path('api/netily-system-payment/initiate', NetilySystemPaymentInitiateView.as_view(), name='netily-system-payment-initiate-compat-no-slash'),
    path('api/netily-system-payment/initiate/', NetilySystemPaymentInitiateView.as_view(), name='netily-system-payment-initiate-compat'),
    path('api/netily-system-payment/status/<str:checkout_request_id>', NetilySystemPaymentStatusView.as_view(), name='netily-system-payment-status-compat-no-slash'),
    path('api/netily-system-payment/status/<str:checkout_request_id>/', NetilySystemPaymentStatusView.as_view(), name='netily-system-payment-status-compat'),
    path('api/netily-system-payment/callback', NetilySystemPaymentCallbackView.as_view(), name='netily-system-payment-callback-compat-no-slash'),
    path('api/netily-system-payment/callback/', NetilySystemPaymentCallbackView.as_view(), name='netily-system-payment-callback-compat'),
    
    # API URLs (versioned)
    path('api/v1/', include(api_urlpatterns)),
    
    # Hotspot API (PUBLIC - for captive portal)
    path('api/v1/', include(hotspot_api_urlpatterns)),
    
    # Hotspot Admin API (AUTHENTICATED - for admin management)
    path('api/v1/', include(hotspot_admin_api_urlpatterns)),
    
    # ==========================
    # PAYHERO WEBHOOKS - REMOVED FROM MAIN URLPATTERNS
    # These endpoints are no longer available. Use Tuma instead.
    # ==========================
    # path('api/v1/', include(webhook_api_urlpatterns)),  # REMOVED
    
    # TUMA Webhook (PUBLIC - callback only)
    path('api/v1/', include(tuma_webhook_api_urlpatterns)),

    # 🚨 NEW: TR-069 / GenieACS public webhooks
    # Reachable as /api/v1/tr069/webhook/credentials/ and /api/v1/tr069/webhook/inform/
    path('api/v1/', include(tr069_webhook_urlpatterns)),
    
    # Health check
    path('health/', include('health_check.urls')),
]

# Serve static and media files in development
if settings.DEBUG:
    urlpatterns += [
        path('swagger/', schema_view.with_ui('swagger', cache_timeout=0), name='schema-swagger-ui'),
        path('redoc/', schema_view.with_ui('redoc', cache_timeout=0), name='schema-redoc'),
        path('swagger.json/', schema_view.without_ui(cache_timeout=0), name='schema-json'),
        path('api-auth/', include('rest_framework.urls')),
    ]
    urlpatterns += static(settings.STATIC_URL, document_root=settings.STATIC_ROOT)
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
    
    # Debug toolbar
    try:
        import debug_toolbar
        urlpatterns = [
            path('__debug__/', include(debug_toolbar.urls)),
        ] + urlpatterns
    except ImportError:
        pass
