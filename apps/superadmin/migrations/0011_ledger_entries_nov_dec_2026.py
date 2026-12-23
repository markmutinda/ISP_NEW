"""
Owner's list of November-December 2026 ledger entries, applied on deploy.

Account 1 = "primary" (Equity), Account 2 = "new_business" (I&M).

Safe to run more than once and on any database:
* every row has a fixed reference; a reference that already exists is skipped;
* a row that looks already entered by hand (same account, amount and a date
  within 3 days) is skipped rather than doubled;
* tenants are found by SHA-256 hashes of a word in their company name, so no
  tenant name is stored in the repository; no match, or more than one, skips the
  payment;
* each row is written in its own savepoint, so one bad row cannot block the rest.
Money-in rows are completed subscription payments only: they do not extend a
subscription, mark invoices or send emails.

Transfer charges are the banks' published PesaLink tariffs plus 20% excise duty:
Equity KES 1,001-100,000 = 50 + 10 = 60.00; I&M KES 1,001-10,000 = 44 + 8.80 = 52.80.
Reversing the migration deletes exactly the rows it created (by reference).
"""
import hashlib
import logging
import re
from datetime import date, datetime, time, timedelta
from decimal import Decimal as D

from django.db import connection, migrations, transaction
from django.utils import timezone

logger = logging.getLogger(__name__)

A1, A2 = "primary", "new_business"

# sha256 of one lowercase word (or the squashed name) of the tenant's company name.
TENANT_A = ("09b1ef86db15867077988df34fcdbd21e0ff60cdf4a964c35022d4cda905d94f",)
TENANT_B = ("ac76e2c304ddafec1442cf20102ba3459dd287e2ead9fd4aa2d5b3f8d6bb2698",)
TENANT_C = (
    "74d4b62bcbaadb3b8ebfb1f250c8c1fcb1ffff2d7c9e2976d44cd5b3c24ba4fb",
    "3405af09778b570010bcba60cb92f156466bdc4a8441c2b2097658261b45ac92",
)

INCOME = [  # (reference, tenant hashes in order of preference, amount, date, account)
    ("BANK-T1-20261204-6550", (TENANT_A,), "6550", "2026-12-04", A2),
    ("BANK-T2-20261201-12820", (TENANT_B,), "12820", "2026-12-01", A1),
    ("BANK-T2-20261222-500", (TENANT_C, TENANT_B), "500", "2026-12-22", A1),
]
EXPENSES = [  # (account, entry_type, category, title, amount, date, reference)
    (A2, "owner_draw", "payroll", "December 2026 team payout", "30000", "2026-12-17", "EXP-A2-20261217-TEAM-PAYOUT-DEC"),
    (A2, "operating_expense", "marketing", "Anniversary budget 2026", "35650", "2026-11-14", "EXP-A2-20261114-ANNIVERSARY-2026"),
    (A2, "operating_expense", "operations", "Capture card", "2500", "2026-12-11", "EXP-A2-20261211-CAPTURE-CARD"),
    (A2, "owner_draw", "payroll", "November 2026 team payout", "2500", "2026-11-28", "EXP-A2-20261128-TEAM-PAYOUT-NOV"),
    (A1, "operating_expense", "infrastructure", "November server bill part 1 (DigitalOcean)", "7191", "2026-12-23", "EXP-A1-20261223-SERVER-NOV2026-PART1"),
    (A1, "operating_expense", "infrastructure", "November server bill part 2 (DigitalOcean)", "2317.62", "2026-12-02", "EXP-A1-20261202-SERVER-NOV2026-PART2"),
    (A1, "operating_expense", "sms", "SMS costs", "1000", "2026-11-04", "EXP-A1-20261104-SMS"),
    (A1, "operating_expense", "sms", "SMS costs", "1000", "2026-11-25", "EXP-A1-20261125-SMS"),
]
TRANSFERS = [  # (from, to, amount, date, reference, note, fee charged to the sender)
    (A2, A1, "6491", "2026-11-22", "XFER-A2-A1-20261122-6491", "To pay November server bill part 1", "52.80"),
    (A2, A1, "6000", "2026-11-23", "XFER-A2-A1-20261123-6000", "For server cost part 1", "52.80"),
    (A1, A2, "12820", "2026-12-01", "XFER-A1-A2-20261201-12820", "Tenant credit forwarded to Account 2", "60.00"),
    (A1, A2, "10500", "2026-12-03", "XFER-A1-A2-20261203-10500", "Account 1 to Account 2", "60.00"),
]
NOTE = "Owner's ledger list, Dec 2026 (migration superadmin 0011)."


def _hashes(name: str) -> set:
    words = [w for w in re.split(r"[^a-z0-9]+", (name or "").lower()) if w]
    tokens = set(words) | {"".join(words)}
    return {hashlib.sha256(t.encode()).hexdigest() for t in tokens}


def _at(d: date, hh: int = 12):
    return timezone.make_aware(datetime.combine(d, time(hh, 0)))


def _report(msg: str):
    logger.warning("superadmin 0011: %s", msg)
    print(f"  superadmin 0011: {msg}")


def _all_references():
    refs = {r for r, *_ in INCOME}
    refs |= {e[6] for e in EXPENSES}
    refs |= {t[4] for t in TRANSFERS} | {f"FEE-{t[4]}" for t in TRANSFERS}
    return refs


def apply(apps, schema_editor):
    if connection.schema_name != "public":
        return
    PE = apps.get_model("superadmin", "PlatformExpenditure")
    BT = apps.get_model("superadmin", "BusinessAccountTransfer")
    SP = apps.get_model("subscriptions", "SubscriptionPayment")
    CS = apps.get_model("subscriptions", "CompanySubscription")

    subs = list(CS.objects.select_related("company").all())
    by_hash = {}
    for sub in subs:
        for h in _hashes(getattr(sub.company, "name", "")):
            by_hash.setdefault(h, []).append(sub)

    def find(groups):
        for group in groups:
            found = {s.pk: s for h in group for s in by_hash.get(h, [])}
            if len(found) == 1:
                return next(iter(found.values())), None
            if len(found) > 1:
                return None, "more than one tenant matches"
        return None, "tenant not found"

    written = skipped = 0

    def write(label, fn):
        nonlocal written, skipped
        try:
            with transaction.atomic():
                fn()
            written += 1
        except Exception as exc:  # isolated by the savepoint
            skipped += 1
            _report(f"{label}: not written ({type(exc).__name__}: {exc})")

    for ref, groups, amount, on, account in INCOME:
        d, amount = date.fromisoformat(on), D(amount)
        if SP.objects.filter(bank_reference__iexact=ref).exists():
            continue
        sub, why = find(groups)
        if sub is None:
            skipped += 1
            _report(f"{ref}: skipped, {why}")
            continue
        dup = SP.objects.filter(subscription=sub, status="completed", amount=amount,
                                completed_at__date__gte=d - timedelta(days=3),
                                completed_at__date__lte=d + timedelta(days=3)).first()
        if dup:
            skipped += 1
            _report(f"{ref}: skipped, a completed payment of the same amount exists on {dup.completed_at:%Y-%m-%d}")
            continue
        write(ref, lambda sub=sub, amount=amount, d=d, ref=ref, account=account: SP.objects.create(
            subscription=sub, intended_plan_id=sub.plan_id, intended_billing_period=sub.billing_period or "monthly",
            amount=amount, currency="KES", payment_method="bank_transfer", bank_reference=ref,
            status="completed", completed_at=_at(d), business_account=account,
        ))

    for acct, etype, cat, title, amount, on, ref in EXPENSES:
        d, amount = date.fromisoformat(on), D(amount)
        if PE.objects.filter(ledger=acct, reference__iexact=ref).exists():
            continue
        dup = PE.objects.filter(ledger=acct, amount=amount, incurred_on__gte=d - timedelta(days=3),
                                incurred_on__lte=d + timedelta(days=3)).first()
        if dup:
            skipped += 1
            _report(f"{ref}: skipped, looks entered already as '{dup.title}' on {dup.incurred_on}")
            continue
        write(ref, lambda acct=acct, etype=etype, cat=cat, title=title, amount=amount, d=d, ref=ref: PE.objects.create(
            ledger=acct, entry_type=etype, category=cat, title=title, amount=amount, currency="KES",
            incurred_on=d, reference=ref, notes=NOTE,
        ))

    for frm, to, amount, on, ref, note, fee in TRANSFERS:
        d, amount = date.fromisoformat(on), D(amount)
        transfer_done = BT.objects.filter(reference__iexact=ref).exists()
        if not transfer_done:
            dup = BT.objects.filter(from_ledger=frm, to_ledger=to, amount=amount,
                                    effective_at__date__gte=d - timedelta(days=3),
                                    effective_at__date__lte=d + timedelta(days=3)).first()
            if dup:
                skipped += 1
                _report(f"{ref}: skipped, looks entered already as {dup.reference}")
                continue
            write(ref, lambda frm=frm, to=to, amount=amount, d=d, ref=ref, note=note: BT.objects.create(
                reference=ref, from_ledger=frm, to_ledger=to, amount=amount, effective_at=_at(d, 14), notes=note,
            ))
        fee_ref = f"FEE-{ref}"
        if not PE.objects.filter(ledger=frm, reference__iexact=fee_ref).exists():
            write(fee_ref, lambda frm=frm, d=d, fee=fee, fee_ref=fee_ref, ref=ref: PE.objects.create(
                ledger=frm, entry_type="bank_fee", category="operations", title=f"Transfer charge ({ref})",
                amount=D(fee), currency="KES", incurred_on=d, reference=fee_ref,
                notes="PesaLink charge plus 20% excise duty. " + NOTE,
            ))

    _report(f"{written} rows written, {skipped} skipped")


def unapply(apps, schema_editor):
    if connection.schema_name != "public":
        return
    refs = _all_references()
    apps.get_model("superadmin", "PlatformExpenditure").objects.filter(reference__in=refs).delete()
    apps.get_model("superadmin", "BusinessAccountTransfer").objects.filter(reference__in=refs).delete()
    apps.get_model("subscriptions", "SubscriptionPayment").objects.filter(bank_reference__in=refs).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("superadmin", "0010_aiusagedaily"),
        ("subscriptions", "0021_short_single_sms_reminder_template"),
    ]
    operations = [migrations.RunPython(apply, unapply)]
