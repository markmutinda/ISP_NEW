# Read-only: explain why a tenant's payment did or did not extend their period.
#
#   docker exec -i -e TENANT=<name> netily_backend python manage.py shell < scripts/diagnose_subscription_payment.py
#
# Pass the tenant with -e TENANT=<schema or company name>.
# Nothing is written.
import os
from django.db.models import Q
from django.utils import timezone
from django_tenants.utils import schema_context
from apps.core.models import Tenant
from apps.subscriptions.models import CompanySubscription, SubscriptionPayment, BillingCycle

needle = os.environ.get("TENANT", "").strip()
now = timezone.now()
f = lambda v: timezone.localtime(v).strftime("%Y-%m-%d %H:%M") if v else "-"

matches = [] if not needle else list(Tenant.objects.filter(schema_name=needle)) or list(
    Tenant.objects.filter(Q(schema_name__icontains=needle) | Q(company__name__icontains=needle))
    .select_related("company")
)
tenant = matches[0] if len(matches) == 1 else None
if len(matches) > 1:
    print(f"'{needle}' matches several tenants; rerun with -e TENANT=<schema>:")
    for t in matches:
        print(f"  {t.schema_name}  ({t.company.name})")
elif not tenant:
    print(f"No tenant matches '{needle}'. Rerun with -e TENANT=<schema or company name>.")
else:
    schema = tenant.schema_name
    sub = CompanySubscription.objects.filter(company=tenant.company).select_related("plan").first()
    print(f"== {tenant.company.name} ({schema}) at {f(now)}")
    print(f"status={sub.status} is_trial={sub.is_trial} plan={getattr(sub.plan, 'name', '-')} anchor_day={sub.billing_anchor_day}")
    print(f"period {f(sub.current_period_start)} -> {f(sub.current_period_end)}  ({sub.days_remaining} days left)")

    print("\n-- Last 6 payments")
    for p in SubscriptionPayment.objects.filter(subscription=sub).order_by("-created_at")[:6]:
        print(f"{f(p.created_at)}  {p.payment_method:<13} KES {p.amount:>9}  status={p.status:<10} "
              f"receipt={p.mpesa_receipt or '-'}  window {f(p.period_start)} -> {f(p.period_end)}  "
              f"applied={f(p.activation_applied_at)}")

    print("\n-- Last 4 billing cycles")
    for c in BillingCycle.objects.filter(tenant=tenant, subscription=sub).order_by("-start_date")[:4]:
        print(f"{f(c.start_date)} -> {f(c.end_date)}  status={c.status:<9} invoice={c.invoice_reference or '-'}")

    print("\n-- Open or recent NET-BILL invoices")
    with schema_context(schema):
        from apps.billing.models import Invoice
        for inv in Invoice.objects.filter(invoice_number__startswith="NET-BILL").order_by("-created_at")[:5]:
            print(f"{inv.invoice_number}  total={inv.total_amount}  paid={inv.amount_paid}  "
                  f"balance={inv.balance}  status={inv.status}  created={f(inv.created_at)}")

    last = SubscriptionPayment.objects.filter(subscription=sub, status="completed").order_by("-completed_at").first()
    print("\n-- Verdict")
    if not last:
        print("No completed payment. The STK may still be pending or failed.")
    elif last.activation_applied_at:
        print("Latest payment was applied. If days left still look short, check the window above.")
    else:
        print("Latest completed payment was NOT applied to the period.")
        print("Usual cause: the matched invoice still has a balance (status PARTIAL), so the period")
        print("waits for full settlement. Compare the payment amount with the invoice balance above.")
