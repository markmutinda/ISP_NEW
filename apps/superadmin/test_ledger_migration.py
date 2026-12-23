"""The Dec 2026 ledger migrations find tenants by hashed name words, never by stored names."""
import hashlib
import importlib
import re
from datetime import date
from decimal import Decimal

from django.test import SimpleTestCase

mig = importlib.import_module("apps.superadmin.migrations.0011_ledger_entries_nov_dec_2026")
fix = importlib.import_module("apps.superadmin.migrations.0012_ledger_server_bills_nov_dec_2026")


def _sha(word):
    return hashlib.sha256(word.encode()).hexdigest()


class LedgerMigrationTests(SimpleTestCase):
    def test_name_words_match_their_hashes_only(self):
        # Word-level match, any casing or punctuation; the squashed name also counts.
        group = (_sha("acme"), _sha("acmenet"))
        for name in ("ACME Networks Ltd", "acme-net", "Acme Net", "AcmeNet"):
            self.assertTrue(mig._hashes(name) & set(group), name)
        for name in ("Acmes Net", "Skyline", ""):
            self.assertFalse(mig._hashes(name) & set(group), name)

    def test_entries_are_complete_and_unique(self):
        refs = mig._all_references()
        self.assertEqual(len(refs), len(mig.INCOME) + len(mig.EXPENSES) + 2 * len(mig.TRANSFERS))
        self.assertTrue(all(r == r.upper() for r in refs))
        self.assertEqual({t[6] for t in mig.TRANSFERS}, {"52.80", "60.00"})

    def test_no_tenant_names_in_the_files(self):
        hashes = set(mig.TENANT_A + mig.TENANT_B + mig.TENANT_C)
        for module in (mig, fix, importlib.import_module(__name__)):
            source = open(module.__file__, encoding="utf-8").read().lower()
            words = set(re.split(r"[^a-z0-9]+", source))
            self.assertFalse({_sha(w) for w in words if w} & hashes, module.__name__)


class ServerBillFixTests(SimpleTestCase):
    def test_server_bills_add_up(self):
        bills = {ref: (Decimal(amount), date.fromisoformat(on)) for ref, *_, amount, on in fix.NEW_EXPENSES}
        nov_part1 = bills["EXP-A1-20261122-SERVER-NOV2026-PART1"]
        self.assertEqual(nov_part1, (Decimal("6915.78"), date(2026, 11, 22)))
        old, new = fix.RENAME
        self.assertNotEqual(old, new)
        self.assertIn("DEC2026", new)

    def test_texts_name_the_right_month(self):
        for ref, title in fix.EXPENSE_TITLES.items():
            month = "December" if "DEC2026" in ref or ref.startswith("EXP-A1-20261223") else None
            if month:
                self.assertIn(month, title)
        self.assertIn("November", fix.TRANSFER_NOTES["XFER-A2-A1-20261122-6491"])
        self.assertIn("December", fix.TRANSFER_NOTES["XFER-A2-A1-20261123-6000"])
