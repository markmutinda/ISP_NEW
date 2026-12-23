"""The Dec 2026 ledger migration finds tenants by hashed name words, never by stored names."""
import importlib

from django.test import SimpleTestCase

mig = importlib.import_module("apps.superadmin.migrations.0011_ledger_entries_nov_dec_2026")


class LedgerMigrationTests(SimpleTestCase):
    def matches(self, name, group):
        return bool(mig._hashes(name) & set(group))

    def test_name_words_match_their_hashes_only(self):
        # Word-level match, any casing or punctuation; the squashed name also counts.
        self.assertTrue(self.matches("SHENACHA Networks Ltd", mig.TENANT_A))
        self.assertTrue(self.matches("Bentrex Technologies", mig.TENANT_B))
        self.assertTrue(self.matches("Mumbuini Net", mig.TENANT_C))
        self.assertTrue(self.matches("MumbuiniNet", mig.TENANT_C))
        for other in ("Skyline Net", "Shenachanet Extra", "Bentrexx", ""):
            self.assertFalse(self.matches(other, mig.TENANT_A + mig.TENANT_B), other)

    def test_entries_are_complete_and_unique(self):
        refs = mig._all_references()
        self.assertEqual(len(refs), len(mig.INCOME) + len(mig.EXPENSES) + 2 * len(mig.TRANSFERS))
        self.assertTrue(all(r == r.upper() for r in refs))
        self.assertEqual({t[6] for t in mig.TRANSFERS}, {"52.80", "60.00"})

    def test_no_tenant_names_in_the_file(self):
        source = open(mig.__file__, encoding="utf-8").read().lower()
        for name in ("shenacha", "bentrex", "mumbuini"):
            self.assertNotIn(name, source)
