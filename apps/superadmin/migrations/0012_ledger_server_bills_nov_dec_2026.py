"""
Corrections to the 0011 ledger entries, applied on deploy.

* The KSh 7,191 server payment of 23 Dec 2026 is December's part 1, not November's.
* November 2026 server bill part 1 (KSh 6,915.78, Account 1) was missing.
* Titles and transfer notes now say which bill each movement was for.

Same safety rules as 0011: public schema only, fixed references, a look-alike
row (same account, amount, date within 3 days) is left alone, one savepoint per
row. Reversing restores the 0011 wording and deletes the added row.
"""
import logging
from datetime import date, timedelta
from decimal import Decimal as D

from django.db import connection, migrations, transaction

logger = logging.getLogger(__name__)

A1 = "primary"
NOTE = "Owner's ledger list, Dec 2026 (migration superadmin 0012)."

# (old reference, new reference) for the 7,191 payment.
RENAME = ("EXP-A1-20261223-SERVER-NOV2026-PART1", "EXP-A1-20261223-SERVER-DEC2026-PART1")

NEW_EXPENSES = [  # (reference, account, entry_type, category, title, amount, date)
    ("EXP-A1-20261122-SERVER-NOV2026-PART1", A1, "operating_expense", "infrastructure",
     "November 2026 server bill part 1 (DigitalOcean)", "6915.78", "2026-11-22"),
]

EXPENSE_TITLES = {  # reference -> (new title); old titles in OLD_EXPENSE_TITLES
    RENAME[1]: "December 2026 server bill part 1 (DigitalOcean)",
    "EXP-A1-20261202-SERVER-NOV2026-PART2": "November 2026 server bill part 2 (DigitalOcean)",
    "EXP-A1-20261104-SMS": "SMS costs, early November 2026",
    "EXP-A1-20261125-SMS": "SMS costs, late November 2026",
    "EXP-A2-20261114-ANNIVERSARY-2026": "Anniversary 2026 budget",
}
OLD_EXPENSE_TITLES = {
    RENAME[0]: "November server bill part 1 (DigitalOcean)",
    "EXP-A1-20261202-SERVER-NOV2026-PART2": "November server bill part 2 (DigitalOcean)",
    "EXP-A1-20261104-SMS": "SMS costs",
    "EXP-A1-20261125-SMS": "SMS costs",
    "EXP-A2-20261114-ANNIVERSARY-2026": "Anniversary budget 2026",
}

TRANSFER_NOTES = {
    "XFER-A2-A1-20261122-6491": "From Account 2 for the November 2026 server bill part 1",
    "XFER-A2-A1-20261123-6000": "From Account 2 for the December 2026 server bill part 1",
    "XFER-A1-A2-20261201-12820": "Tenant payment received 1 Dec 2026, forwarded to Account 2",
    "XFER-A1-A2-20261203-10500": "Account 1 to Account 2",
}
OLD_TRANSFER_NOTES = {
    "XFER-A2-A1-20261122-6491": "To pay November server bill part 1",
    "XFER-A2-A1-20261123-6000": "For server cost part 1",
    "XFER-A1-A2-20261201-12820": "Tenant credit forwarded to Account 2",
    "XFER-A1-A2-20261203-10500": "Account 1 to Account 2",
}


def _report(msg):
    logger.warning("superadmin 0012: %s", msg)
    print(f"  superadmin 0012: {msg}")


def apply(apps, schema_editor):
    if connection.schema_name != "public":
        return
    PE = apps.get_model("superadmin", "PlatformExpenditure")
    BT = apps.get_model("superadmin", "BusinessAccountTransfer")
    changed = skipped = 0

    old, new = RENAME
    if PE.objects.filter(reference__iexact=old).exists() and not PE.objects.filter(reference__iexact=new).exists():
        changed += PE.objects.filter(reference__iexact=old).update(reference=new)

    for ref, title in EXPENSE_TITLES.items():
        changed += PE.objects.filter(reference__iexact=ref).exclude(title=title).update(title=title)
    for ref, note in TRANSFER_NOTES.items():
        changed += BT.objects.filter(reference__iexact=ref).exclude(notes=note).update(notes=note)

    for ref, acct, etype, cat, title, amount, on in NEW_EXPENSES:
        d, amount = date.fromisoformat(on), D(amount)
        if PE.objects.filter(reference__iexact=ref).exists():
            continue
        dup = PE.objects.filter(ledger=acct, amount=amount, incurred_on__gte=d - timedelta(days=3),
                                incurred_on__lte=d + timedelta(days=3)).first()
        if dup:
            skipped += 1
            _report(f"{ref}: skipped, looks entered already as '{dup.title}' on {dup.incurred_on}")
            continue
        try:
            with transaction.atomic():
                PE.objects.create(ledger=acct, entry_type=etype, category=cat, title=title, amount=amount,
                                  currency="KES", incurred_on=d, reference=ref, notes=NOTE)
            changed += 1
        except Exception as exc:
            skipped += 1
            _report(f"{ref}: not written ({type(exc).__name__}: {exc})")

    _report(f"{changed} rows written or updated, {skipped} skipped")


def unapply(apps, schema_editor):
    if connection.schema_name != "public":
        return
    PE = apps.get_model("superadmin", "PlatformExpenditure")
    BT = apps.get_model("superadmin", "BusinessAccountTransfer")
    PE.objects.filter(reference__in=[e[0] for e in NEW_EXPENSES]).delete()
    PE.objects.filter(reference__iexact=RENAME[1]).update(reference=RENAME[0])
    for ref, title in OLD_EXPENSE_TITLES.items():
        PE.objects.filter(reference__iexact=ref).update(title=title)
    for ref, note in OLD_TRANSFER_NOTES.items():
        BT.objects.filter(reference__iexact=ref).update(notes=note)


class Migration(migrations.Migration):
    dependencies = [("superadmin", "0011_ledger_entries_nov_dec_2026")]
    operations = [migrations.RunPython(apply, unapply)]
