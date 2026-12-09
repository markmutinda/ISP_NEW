# Repair paid periods that came out shorter than one billing cycle (Dec 2026:
# periods ending at Nairobi midnight were renewed by one day instead of a month).
#
#   Preview (default): docker exec -i netily_backend python manage.py shell < scripts/repair_short_periods.py
#   Apply:             docker exec -i -e APPLY=1 netily_backend python manage.py shell < scripts/repair_short_periods.py
#
# Finds non-trial subscriptions whose current period is under 27 days and that
# ended no more than 14 days ago, then sets the end to one full period after the
# start (same calendar day, Nairobi time). Also fixes the matching active billing
# cycle, the payment window and the tenant's expiry mirror. Writes a JSON backup.
import calendar, json, os
from datetime import timedelta
from django.db import transaction
from django.utils import timezone
from apps.subscriptions.models import CompanySubscription as CS, BillingCycle, SubscriptionPayment

APPLY = os.environ.get("APPLY") == "1"
now = timezone.now()
f = lambda v: timezone.localtime(v).strftime("%Y-%m-%d %H:%M") if v else "-"


def one_period_after(start, yearly):
    local = timezone.localtime(start)
    idx = local.month - 1 + (12 if yearly else 1)
    year, month = local.year + idx // 12, idx % 12 + 1
    return local.replace(year=year, month=month, day=min(local.day, calendar.monthrange(year, month)[1]))


rows = []
for sub in CS.objects.select_related("company").filter(is_trial=False).exclude(status="trialing"):
    start, end = sub.current_period_start, sub.current_period_end
    if not start or not end or end < now - timedelta(days=14):
        continue
    if end - start >= timedelta(days=27):
        continue
    rows.append((sub, start, end, one_period_after(start, sub.billing_period == "yearly")))

print(f"{'APPLYING' if APPLY else 'PREVIEW (nothing will change)'} at {f(now)}: {len(rows)} short period(s)\n")
for sub, start, end, new_end in rows:
    print(f"{sub.company.name:<30} {sub.status:<9} {f(start)} -> {f(end)} ({(end - start).days}d)  =>  new end {f(new_end)}")

if APPLY and rows:
    backup = {"created_at": now.isoformat(), "records": []}
    with transaction.atomic():
        for sub, start, end, new_end in rows:
            sub = CS.objects.select_for_update().get(pk=sub.pk)
            rec = {"subscription": str(sub.pk), "company": sub.company.name, "status": sub.status,
                   "old_end": end.isoformat(), "new_end": new_end.isoformat(),
                   "anchor_day": sub.billing_anchor_day, "cycles": [], "payments": []}
            sub.current_period_end = new_end
            sub.billing_anchor_day = timezone.localtime(start).day
            if new_end > now and sub.status in ("expired", "past_due"):
                sub.status = "active"
            sub.save(update_fields=["current_period_end", "billing_anchor_day", "status", "updated_at"])

            for c in BillingCycle.objects.filter(subscription=sub, start_date=start, end_date=end):
                rec["cycles"].append({"id": str(c.pk), "end_date": c.end_date.isoformat()})
                c.end_date = new_end
                c.save(update_fields=["end_date"])
            for p in SubscriptionPayment.objects.filter(subscription=sub, period_start=start, period_end=end):
                rec["payments"].append({"id": str(p.pk), "period_end": p.period_end.isoformat()})
                p.period_end = new_end
                p.save(update_fields=["period_end"])

            tenant = getattr(sub.company, "tenant", None)
            if tenant is not None:
                rec["tenant_expiry"] = tenant.subscription_expiry.isoformat() if tenant.subscription_expiry else None
                tenant.subscription_expiry = new_end.date()
                tenant.save(update_fields=["subscription_expiry"])
            backup["records"].append(rec)

    path = f"/tmp/short_period_backup_{timezone.localtime(now):%Y%m%d_%H%M%S}.json"
    with open(path, "w") as fh:
        json.dump(backup, fh, indent=2, default=str)
    print(f"\nDone. Backup: {path}")
    print(json.dumps(backup, indent=2, default=str))
elif rows:
    print("\nRerun with -e APPLY=1 to fix these.")
