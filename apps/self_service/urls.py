from django.urls import path
from .views import (
    # Customer Self-Registration & Login (Public)
    CustomerSelfRegisterView,
    CustomerLoginView,
    VerifyPhoneView,
    ResendOTPView,
    AvailablePlansView,
    
    # Customer Dashboard & Profile (Authenticated)
    CustomerDashboardView,
    CustomerProfileView,
    UsageView,                  # <--- ADDED THIS LINE
    PaymentView,
    PaymentStatusView,
    PaymentRefreshStatusView,
    CustomerPaymentsListView,
    CustomerInvoicesView,
    CustomerInvoiceDetailView,
    CustomerInvoicePDFView,
    CustomerNotificationsView,
    CustomerNotificationsReadView,
    
    # Service Requests
    ServiceRequestListCreateView,
    ServiceRequestDetailView,
    ServiceRequestTypesView,
    
    # Alerts
    CustomerAlertsView,
    MarkAlertReadView,
    MarkAllAlertsReadView,
    
    # Support Tickets
    CustomerTicketListView,
    CustomerTicketDetailView,
    CustomerTicketReplyView,
)

# Import the online status view
from .views.online_status_view import CustomerOnlineStatusView

urlpatterns = [
    # ==========================================================================
    # PUBLIC ENDPOINTS (No Authentication Required)
    # ==========================================================================
    
    # Customer self-registration and login
    path('register/', CustomerSelfRegisterView.as_view(), name='customer-register'),
    path('login/', CustomerLoginView.as_view(), name='customer-login'),
    path('verify-phone/', VerifyPhoneView.as_view(), name='verify-phone'),
    path('resend-otp/', ResendOTPView.as_view(), name='resend-otp'),
    
    # Available plans (for registration page)
    path('plans/', AvailablePlansView.as_view(), name='available-plans'),
    
    # ==========================================================================
    # AUTHENTICATED ENDPOINTS (Customer Login Required)
    # ==========================================================================
    
    # Dashboard & Profile & Usage
    path('dashboard/', CustomerDashboardView.as_view(), name='customer-dashboard'),
    path('profile/', CustomerProfileView.as_view(), name='customer-profile'),
    path('usage/', UsageView.as_view(), name='customer-usage'),  # <--- ADDED THIS
    
    # Online Status - Check if customer is online/connected
    path('online-status/', CustomerOnlineStatusView.as_view(), name='customer-online-status'),
    
    # Invoices
    path('invoices/', CustomerInvoicesView.as_view(), name='customer-invoices'),
    path('invoices/<int:pk>/', CustomerInvoiceDetailView.as_view(), name='customer-invoice-detail'),
    path('invoices/<int:pk>/pdf/', CustomerInvoicePDFView.as_view(), name='customer-invoice-pdf'),

    # Portal notifications (invoice issued / reminders / paid)
    path('notifications/', CustomerNotificationsView.as_view(), name='customer-notifications'),
    path('notifications/read/', CustomerNotificationsReadView.as_view(), name='customer-notifications-read'),
    
    # Payments
    path('payments/', CustomerPaymentsListView.as_view(), name='customer-payments-list'),
    path('payments/initiate/', PaymentView.as_view(), name='customer-payment-initiate'),
    path('payments/<uuid:payment_id>/status/', PaymentStatusView.as_view(), name='payment-status'),
    path('payments/<uuid:payment_id>/refresh/', PaymentRefreshStatusView.as_view(), name='payment-refresh'),
    
    # Service Requests
    path('service-requests/', ServiceRequestListCreateView.as_view(), name='service-requests'),
    path('service-requests/<int:pk>/', ServiceRequestDetailView.as_view(), name='service-request-detail'),
    path('service-request-types/', ServiceRequestTypesView.as_view(), name='service-request-types'),
    
    # Alerts
    path('alerts/', CustomerAlertsView.as_view(), name='customer-alerts'),
    path('alerts/<int:pk>/read/', MarkAlertReadView.as_view(), name='mark-alert-read'),
    path('alerts/mark-all-read/', MarkAllAlertsReadView.as_view(), name='mark-all-alerts-read'),
    
    # Support Tickets
    path('tickets/', CustomerTicketListView.as_view(), name='customer-tickets-list'),
    path('tickets/<int:pk>/', CustomerTicketDetailView.as_view(), name='customer-ticket-detail'),
    path('tickets/<int:pk>/reply/', CustomerTicketReplyView.as_view(), name='customer-ticket-reply'),
]