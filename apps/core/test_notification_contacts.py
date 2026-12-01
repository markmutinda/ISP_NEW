"""DB-free tests for tenant notification contact helpers."""
import unittest

from apps.core.notification_contacts import (
    MAX_PER_KIND, dedupe_values, merge_extra_recipients, normalize_email,
    normalize_phone, validate_contact,
)


class PhoneNormalisationTests(unittest.TestCase):
    def test_accepted_formats(self):
        for raw in ['0712345678', '0712 345 678', '+254712345678', '254712345678',
                    '712345678', '+254 (712) 345-678']:
            self.assertEqual(normalize_phone(raw), '254712345678', raw)
        self.assertEqual(normalize_phone('0112345678'), '254112345678')

    def test_rejected(self):
        for raw in ['', None, 'abc', '0212345678', '07123', '+256772123456', '0712345678x', '25471234567']:
            self.assertIsNone(normalize_phone(raw), raw)


class EmailNormalisationTests(unittest.TestCase):
    def test_lowercases_and_trims(self):
        self.assertEqual(normalize_email('  Accounts@IspCo.KE '), 'accounts@ispco.ke')

    def test_rejects_invalid(self):
        for raw in ['', None, 'nope', 'a@', '@b.com', 'a b@c.com']:
            self.assertIsNone(normalize_email(raw), raw)


class ValidateContactTests(unittest.TestCase):
    def test_valid_phone_and_email(self):
        self.assertEqual(validate_contact('phone', '0712345678'), ('254712345678', None))
        self.assertEqual(validate_contact('email', 'A@B.co'), ('a@b.co', None))

    def test_invalid_has_friendly_message(self):
        value, err = validate_contact('phone', '12')
        self.assertIsNone(value)
        self.assertIn('Kenyan mobile', err)
        self.assertIn('valid email', validate_contact('email', 'x')[1])
        self.assertIn('phone', validate_contact('fax', 'x')[1])

    def test_duplicate_detected_after_normalisation(self):
        _, err = validate_contact('phone', '+254712345678', ['254712345678'])
        self.assertIn('already', err)

    def test_cap(self):
        existing = [f'25471234567{i}' for i in range(MAX_PER_KIND)]
        _, err = validate_contact('phone', '0722000000', existing)
        self.assertIn('up to 5', err)

    def test_editing_own_value_not_duplicate_or_capped(self):
        existing = [f'25471234567{i}' for i in range(MAX_PER_KIND)]
        value, err = validate_contact('phone', '0712345670', existing, exclude_value='254712345670')
        self.assertEqual((value, err), ('254712345670', None))


class DedupeAndMergeTests(unittest.TestCase):
    def test_dedupe_preserves_order_and_drops_invalid(self):
        self.assertEqual(dedupe_values('phone', ['0712345678', '+254712345678', 'bad', '0722000000']),
                         ['254712345678', '254722000000'])

    def test_merge_adds_extras_after_owner_without_duplicates(self):
        owner = [{'id': 7, 'email': 'Owner@isp.ke', 'phone_number': '+254712345678', 'first_name': 'Jo'}]
        out = merge_extra_recipients(owner, [
            ('phone', '254712345678'),   # same as owner
            ('phone', '254722000000'),
            ('phone', '0722000000'),     # duplicate of previous
            ('email', 'owner@isp.ke'),   # same as owner
            ('email', 'Billing@isp.ke'),
        ])
        self.assertEqual(out[0], owner[0])
        self.assertEqual([(r['phone_number'], r['email']) for r in out[1:]],
                         [('+254722000000', ''), (None, 'billing@isp.ke')])
        self.assertTrue(all(r['id'] is None for r in out[1:]))

    def test_merge_with_no_owner_still_returns_extras(self):
        out = merge_extra_recipients([], [('phone', '0712345678')])
        self.assertEqual(out[0]['phone_number'], '+254712345678')

    def test_no_extras_keeps_owner_unchanged(self):
        owner = [{'id': 1, 'phone_number': None, 'email': ''}]
        self.assertEqual(merge_extra_recipients(owner, []), owner)


if __name__ == '__main__':
    unittest.main()
