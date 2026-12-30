"""DB-free tests for holiday theme scheduling (hotspot + PPPoE portals)."""
from datetime import date
from unittest import mock

from django.test import SimpleTestCase

from apps.core import seasonal


class HolidayWindowTests(SimpleTestCase):
    def test_active_window_inclusive(self):
        s, e = date(2026, 12, 1), date(2027, 1, 6)
        self.assertFalse(seasonal.holiday_active(s, e, date(2026, 11, 30)))
        self.assertTrue(seasonal.holiday_active(s, e, date(2026, 12, 1)))
        self.assertTrue(seasonal.holiday_active(s, e, date(2027, 1, 6)))
        self.assertFalse(seasonal.holiday_active(s, e, date(2027, 1, 7)))

    def test_open_ended_and_strings(self):
        self.assertTrue(seasonal.holiday_active('2026-12-01', None, date(2027, 3, 1)))
        self.assertFalse(seasonal.holiday_active(None, None, date(2027, 3, 1)))

    def test_resolve_theme(self):
        r = lambda d: seasonal.resolve_theme('classic', 'yuletide', date(2026, 12, 20), date(2026, 12, 27), d)
        self.assertEqual(r(date(2026, 12, 19)), 'classic')
        self.assertEqual(r(date(2026, 12, 25)), 'yuletide')
        self.assertEqual(seasonal.resolve_theme('classic', '', date(2026, 12, 1), None, date(2026, 12, 2)), 'classic')

    def test_validate_window(self):
        self.assertIsNotNone(seasonal.validate_window(None, None))
        self.assertIsNotNone(seasonal.validate_window(date(2026, 12, 5), date(2026, 12, 1)))
        self.assertIsNone(seasonal.validate_window(date(2026, 12, 1), None))


class CaptivePayloadTests(SimpleTestCase):
    def _payload(self):
        return {
            'plans': [],
            'portal_config': {
                'template_id': 201,
                'holiday': seasonal.holiday_payload(224, date(2026, 12, 1), date(2027, 1, 6)),
            },
        }

    def test_swaps_in_holiday_theme_inside_window(self):
        from apps.billing.views.hotspot_views import _with_schedule_applied
        with mock.patch('django.utils.timezone.localdate', return_value=date(2026, 12, 24)):
            out = _with_schedule_applied(self._payload())
        self.assertEqual(out['portal_config']['template_id'], 224)
        self.assertNotIn('holiday', out['portal_config'])

    def test_keeps_regular_theme_outside_window(self):
        from apps.billing.views.hotspot_views import _with_schedule_applied
        payload = self._payload()
        with mock.patch('django.utils.timezone.localdate', return_value=date(2027, 2, 1)):
            out = _with_schedule_applied(payload)
        self.assertEqual(out['portal_config']['template_id'], 201)
        self.assertNotIn('holiday', out['portal_config'])
        # the cached payload itself is never mutated
        self.assertIn('holiday', payload['portal_config'])


class NewYearThemeTests(SimpleTestCase):
    """The New Year themes book and resolve exactly like the Christmas ones."""

    def test_new_year_ids_are_holiday_themes(self):
        self.assertTrue({25, 26} <= seasonal.HOTSPOT_HOLIDAY_TEMPLATES)
        self.assertTrue({'midnight-gala', 'new-dawn'} <= seasonal.PPPOE_HOLIDAY_THEMES)
        self.assertTrue({'new-year-week', 'new-years-eve', 'first-week'} <= seasonal.HOLIDAY_PRESETS)

    def test_new_year_week_resolves_over_midnight(self):
        r = lambda d: seasonal.resolve_theme('classic', 'midnight-gala', date(2026, 12, 29), date(2027, 1, 4), d)
        self.assertEqual(r(date(2026, 12, 28)), 'classic')
        self.assertEqual(r(date(2026, 12, 31)), 'midnight-gala')
        self.assertEqual(r(date(2027, 1, 1)), 'midnight-gala')
        self.assertEqual(r(date(2027, 1, 5)), 'classic')

    def test_portal_serializer_accepts_new_year_themes(self):
        from apps.core.serializers import GlobalSystemSettingsSerializer as S
        s = S()
        self.assertEqual(s.validate_customer_portal_theme('New-Dawn'), 'new-dawn')
        self.assertEqual(s.validate_customer_portal_holiday_theme('midnight-gala'), 'midnight-gala')
