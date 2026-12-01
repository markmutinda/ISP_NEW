"""
Customer invoice history (PPPoE portal).

GET  /api/v1/self-service/invoices/               history + summary (outstanding, next due)
GET  /api/v1/self-service/invoices/<id>/          one invoice with items and payments (marks it viewed)
GET  /api/v1/self-service/invoices/<id>/pdf/      branded PDF
GET  /api/v1/self-service/notifications/          portal notifications (invoice issued / reminders / paid)
POST /api/v1/self-service/notifications/read/     mark some ({"ids": [...]}) or all ({"all": true}) as read

Customers never see drafts. Amounts are strings with 2 decimals.
"""
import logging

from django.core.paginator import Paginator
from django.db.models import Sum
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.billing.models import Invoice
from apps.customers.models import Customer

from ..permissions import CustomerOnlyPermission

logger = logging.getLogger(__name__)

OPEN = ('ISSUED', 'SENT', 'PARTIAL', 'OVERDUE')
STATUS_GROUPS = {
    'open': OPEN,
    'paid': ('PAID',),
    'overdue': ('OVERDUE',),
}


def _m(value):
    try:
        return f"{float(value or 0):.2f}"
    except Exception:
        return '0.00'


def _customer(request):
    return Customer.objects.select_related('user').filter(user=request.user).first()


def _invoice_row(inv):
    balance = inv.balance if inv.balance is not None else (inv.total_amount or 0) - (inv.amount_paid or 0)
    return {
        'id': inv.id,
        'invoice_number': inv.invoice_number,
        'status': inv.status,
        'billing_date': inv.billing_date,
        'due_date': inv.due_date,
        'service_period_start': inv.service_period_start,
        'service_period_end': inv.service_period_end,
        'plan_name': inv.plan.name if inv.plan_id and inv.plan else '',
        'total_amount': _m(inv.total_amount),
        'amount_paid': _m(inv.amount_paid),
        'balance': _m(max(balance or 0, 0)),
        'is_overdue': inv.status == 'OVERDUE',
        'overdue_days': inv.overdue_days or 0,
        'paid_at': inv.paid_at,
        'is_new': inv.viewed_at is None and inv.status in OPEN,
        'is_payable': inv.status in OPEN and (balance or 0) > 0,
    }


class CustomerInvoicesView(APIView):
    """Invoice history with a summary of what is owed."""
    permission_classes = [IsAuthenticated, CustomerOnlyPermission]

    def get(self, request):
        customer = _customer(request)
        if not customer:
            return Response({'error': 'Customer profile not found'}, status=status.HTTP_404_NOT_FOUND)

        try:
            page = max(1, int(request.query_params.get('page', 1)))
            page_size = min(max(1, int(request.query_params.get('page_size', 20))), 50)
        except (TypeError, ValueError):
            page, page_size = 1, 20

        base = Invoice.objects.filter(customer=customer).exclude(status='DRAFT')
        qs = base.select_related('plan').order_by('-billing_date', '-id')
        group = (request.query_params.get('status') or '').lower()
        if group in STATUS_GROUPS:
            qs = qs.filter(status__in=STATUS_GROUPS[group])

        paginator = Paginator(qs, page_size)
        page_obj = paginator.get_page(page)

        open_qs = base.filter(status__in=OPEN, balance__gt=0)
        next_due = open_qs.order_by('due_date', 'id').first()
        paid_total = base.filter(status='PAID').aggregate(s=Sum('total_amount'))['s'] or 0

        return Response({
            'count': paginator.count,
            'total_pages': paginator.num_pages,
            'current_page': page_obj.number,
            'results': [_invoice_row(inv) for inv in page_obj],
            'summary': {
                'outstanding': _m(open_qs.aggregate(s=Sum('balance'))['s']),
                'open_count': open_qs.count(),
                'overdue_count': open_qs.filter(status='OVERDUE').count(),
                'paid_total': _m(paid_total),
                'next_due': ({
                    'id': next_due.id,
                    'invoice_number': next_due.invoice_number,
                    'due_date': next_due.due_date,
                    'balance': _m(next_due.balance),
                    'status': next_due.status,
                } if next_due else None),
            },
        })


class CustomerInvoiceDetailView(APIView):
    """One invoice with its lines and payments. Opening it marks it viewed."""
    permission_classes = [IsAuthenticated, CustomerOnlyPermission]

    def get(self, request, pk):
        customer = _customer(request)
        invoice = (Invoice.objects.select_related('plan')
                   .prefetch_related('items')
                   .filter(pk=pk, customer=customer).exclude(status='DRAFT').first()) if customer else None
        if not invoice:
            return Response({'error': 'Invoice not found'}, status=status.HTTP_404_NOT_FOUND)

        if invoice.viewed_at is None:
            now = timezone.now()
            Invoice.objects.filter(pk=invoice.pk).update(viewed_at=now)
            invoice.viewed_at = now
            try:
                from apps.billing.services.invoice_notifications import _log
                _log(invoice, 'viewed', 'portal', 'success', 'Opened in the customer portal')
            except Exception:
                pass
        _mark_invoice_notifications_read(request.user, invoice.pk)

        payments = []
        try:
            for p in invoice.payments.filter(status='COMPLETED').select_related('payment_method').order_by('-payment_date'):
                payments.append({
                    'amount': _m(p.amount),
                    'date': p.payment_date or p.created_at,
                    'reference': p.mpesa_receipt or p.payment_reference or p.transaction_id or '',
                    'method': getattr(p.payment_method, 'name', '') or '',
                })
        except Exception:
            logger.warning('Invoice payments lookup failed', exc_info=True)

        data = _invoice_row(invoice)
        data.update({
            'subtotal': _m(invoice.subtotal),
            'tax_amount': _m(invoice.tax_amount),
            'discount_amount': _m(invoice.discount_amount),
            'notes': invoice.notes or '',
            'items': [{
                'description': it.description,
                'quantity': float(it.quantity or 0),
                'unit_price': _m(it.unit_price),
                'total': _m(it.total),
                'service_period_start': it.service_period_start,
                'service_period_end': it.service_period_end,
            } for it in invoice.items.all()],
            'payments': payments,
            'pay_instructions': _pay_lines(invoice),
        })
        return Response(data)


def _pay_lines(invoice):
    try:
        from apps.billing.services.billing_pdfs import _payment_lines
        return [{'label': k, 'value': v} for k, v in _payment_lines(invoice)]
    except Exception:
        return []


class CustomerInvoicePDFView(APIView):
    permission_classes = [IsAuthenticated, CustomerOnlyPermission]

    def get(self, request, pk):
        from apps.billing.services.billing_pdfs import build_invoice_pdf
        from apps.core.pdf_reports import pdf_response, safe_filename, tenant_portal_url

        customer = _customer(request)
        invoice = (Invoice.objects.select_related('customer__user', 'plan', 'service_connection')
                   .prefetch_related('items')
                   .filter(pk=pk, customer=customer).exclude(status='DRAFT').first()) if customer else None
        if not invoice:
            return Response({'error': 'Invoice not found'}, status=status.HTTP_404_NOT_FOUND)
        try:
            pdf = build_invoice_pdf(invoice, request, portal_url=tenant_portal_url(request=request))
        except Exception:
            logger.exception('Customer invoice PDF failed for %s', pk)
            return Response({'error': 'Could not create the PDF right now'}, status=500)
        return pdf_response(pdf, f"invoice-{safe_filename(invoice.invoice_number or invoice.pk)}.pdf")


# ── Portal notifications ──────────────────────────────────────────────

def _portal_notifications(user):
    from apps.notifications.models import Notification
    return Notification.objects.filter(user=user, notification_type='in_app')


def _mark_invoice_notifications_read(user, invoice_id):
    try:
        from django.contrib.contenttypes.models import ContentType
        ct = ContentType.objects.get_for_model(Invoice)
        _portal_notifications(user).filter(content_type=ct, object_id=invoice_id, read_at__isnull=True) \
            .update(read_at=timezone.now(), status='read')
    except Exception:
        logger.warning('Could not mark invoice notifications read', exc_info=True)


class CustomerNotificationsView(APIView):
    permission_classes = [IsAuthenticated, CustomerOnlyPermission]

    def get(self, request):
        qs = _portal_notifications(request.user).order_by('-created_at')
        items = list(qs[:30])
        return Response({
            'unread_count': qs.filter(read_at__isnull=True).count(),
            'results': [{
                'id': n.id,
                'title': n.subject or '',
                'message': n.message,
                'kind': (n.metadata or {}).get('kind', ''),
                'tone': (n.metadata or {}).get('tone', 'info'),
                'url': (n.metadata or {}).get('url', ''),
                'invoice_id': (n.metadata or {}).get('invoice_id'),
                'is_read': n.read_at is not None,
                'created_at': n.created_at,
            } for n in items],
        })


class CustomerNotificationsReadView(APIView):
    permission_classes = [IsAuthenticated, CustomerOnlyPermission]

    def post(self, request):
        qs = _portal_notifications(request.user).filter(read_at__isnull=True)
        if not request.data.get('all'):
            ids = [i for i in (request.data.get('ids') or []) if str(i).isdigit()]
            qs = qs.filter(id__in=ids)
        updated = qs.update(read_at=timezone.now(), status='read')
        return Response({'updated': updated})
