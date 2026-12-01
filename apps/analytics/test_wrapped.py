"""DB-free tests for Netily Wrapped pure logic (dates, thresholds, archetypes, summary, platform sums)."""
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest import mock

from django.test import SimpleTestCase
from django.utils import timezone

from apps.analytics import tasks, wrapped as w


class YearAndWindowTests(SimpleTestCase):
    def test_wrapped_year(self):
        self.assertEqual(w.wrapped_year(date(2026, 12, 2)), 2026)
        self.assertEqual(w.wrapped_year(date(2027, 1, 31)), 2026)
        self.assertEqual(w.wrapped_year(date(2027, 2, 1)), 2027)
        self.assertEqual(w.wrapped_year(date(2026, 6, 15)), 2026)

    def test_live_window_inclusive_edges(self):
        self.assertFalse(w.in_live_window(date(2026, 11, 30), 2026))
        self.assertTrue(w.in_live_window(date(2026, 12, 1), 2026))
        self.assertTrue(w.in_live_window(date(2027, 1, 31), 2026))
        self.assertFalse(w.in_live_window(date(2027, 2, 1), 2026))
        self.assertFalse(w.in_live_window(date(2026, 12, 5), 2025))

    def test_period_partial_until_year_end(self):
        self.assertEqual(w.period_bounds(2026, date(2026, 12, 2)), (date(2026, 1, 1), date(2026, 12, 2), True))
        self.assertEqual(w.period_bounds(2026, date(2027, 1, 1)), (date(2026, 1, 1), date(2026, 12, 31), False))
        self.assertTrue(w.period_bounds(2026, date(2026, 12, 31))[2])

    def test_month_windows_cover_period_without_gaps(self):
        wins = w.month_windows(date(2026, 1, 1), date(2026, 12, 31))
        self.assertEqual(len(wins), 12)
        self.assertEqual(wins[0], (date(2026, 1, 1), date(2026, 2, 1)))
        self.assertEqual(wins[-1], (date(2026, 12, 1), date(2027, 1, 1)))
        part = w.month_windows(date(2026, 1, 1), date(2026, 3, 10))
        self.assertEqual(part[-1], (date(2026, 3, 1), date(2026, 3, 11)))

    def test_task_target_year(self):
        self.assertEqual(tasks.target_year(date(2026, 12, 14)), 2026)
        self.assertEqual(tasks.target_year(date(2027, 1, 1)), 2026)
        self.assertIsNone(tasks.target_year(date(2027, 1, 2)))
        self.assertIsNone(tasks.target_year(date(2026, 11, 30)))

    def test_task_noops_outside_window(self):
        with mock.patch.object(tasks.timezone, 'localdate', return_value=date(2026, 6, 1)), \
                mock.patch.object(tasks, 'schema_context') as sc:
            tasks.compute_wrapped_all()
            sc.assert_not_called()


class OwnerTests(SimpleTestCase):
    def test_superuser(self):
        self.assertTrue(w.decide_owner(True, 'staff', 5, 1, None, None))

    def test_earliest_admin(self):
        self.assertTrue(w.decide_owner(False, 'admin', 1, 1, 'a@x.com', 'o@x.com'))
        self.assertFalse(w.decide_owner(False, 'admin', 2, 1, 'a@x.com', 'o@x.com'))

    def test_company_email_match_case_insensitive(self):
        self.assertTrue(w.decide_owner(False, 'admin', 2, 1, 'Boss@X.com ', 'boss@x.com'))

    def test_non_admin_never_owner(self):
        self.assertFalse(w.decide_owner(False, 'staff', 1, 1, 'boss@x.com', 'boss@x.com'))
        self.assertFalse(w.decide_owner(False, 'customer', 1, 1, None, None))

    def test_unauthenticated(self):
        self.assertFalse(w.is_wrapped_owner(SimpleNamespace(is_authenticated=False), None))


class TranslationTests(SimpleTestCase):
    def test_data_translations_match_contract_example(self):
        d = w.data_translations(48_200_000_000_000)
        self.assertEqual(d['matches'], 16067)
        self.assertEqual(d['youtube_hours'], 48200)
        self.assertEqual(d['voice_notes_millions'], 482.0)

    def test_matatus(self):
        self.assertEqual(w.matatus_for(318), 23)
        self.assertEqual(w.matatus_for(14), 1)
        self.assertEqual(w.matatus_for(15), 2)
        self.assertIsNone(w.matatus_for(500))
        self.assertIsNone(w.matatus_for(0))

    def test_growth(self):
        self.assertEqual(w.growth_ratio(540, 225), 2.4)
        self.assertIsNone(w.growth_ratio(540, 4))
        self.assertIsNone(w.growth_ratio(105, 100))

    def test_every_minutes(self):
        self.assertEqual(w.every_minutes(525600, 31207), 17)
        self.assertEqual(w.every_minutes(10, 1000), 1)
        self.assertIsNone(w.every_minutes(10, 0))


class ThresholdTests(SimpleTestCase):
    def test_peak_month(self):
        self.assertEqual(w.pick_peak_month({'2026-01': 5, '2026-03': 61}, 66), ('2026-03', 61))
        self.assertEqual(w.pick_peak_month({'2026-01': 2}, 2), (None, None))

    def test_median_minutes(self):
        self.assertEqual(w.median_minutes([10, 20, 300]), 20)
        self.assertIsNone(w.median_minutes([2000, 3000]))
        self.assertIsNone(w.median_minutes([]))
        self.assertIsNone(w.median_minutes([None]))

    def test_router_share(self):
        self.assertEqual(w.top_router_share({'A': 38, 'B': 62}), ('B', 62))
        self.assertIsNone(w.top_router_share({'A': 100}))
        self.assertIsNone(w.top_router_share({'A': 100, 'B': 0}))
        self.assertIsNone(w.top_router_share({k: 10 for k in 'ABCDEFGHIJKL'}))

    def test_loyalty_eligibility(self):
        self.assertTrue(w.loyalty_eligible(61, 25, None, 2026))
        self.assertFalse(w.loyalty_eligible(61, 19, None, 2026))
        self.assertFalse(w.loyalty_eligible(29, 100, None, 2026))
        self.assertTrue(w.loyalty_eligible(None, 0, 2023, 2026))
        self.assertFalse(w.loyalty_eligible(None, 0, None, 2026))

    def test_welcome_edition(self):
        self.assertTrue(w.is_welcome(59))
        self.assertFalse(w.is_welcome(60))


class ArchetypeTests(SimpleTestCase):
    def test_fallback(self):
        self.assertEqual(w.select_archetype({}), 'steady_hand')

    def test_night_owl_hours(self):
        for h in (21, 23, 0, 1):
            self.assertEqual(w.select_archetype({'peak_hour': h}), 'night_owl')
        self.assertEqual(w.select_archetype({'peak_hour': 20}), 'steady_hand')
        self.assertEqual(w.select_archetype({'peak_hour': 2}), 'steady_hand')

    def test_hotspot_hustler_over_70pct(self):
        self.assertEqual(w.select_archetype({'hotspot_sessions': 71, 'radius_sessions': 100}), 'hotspot_hustler')
        self.assertEqual(w.select_archetype({'hotspot_sessions': 70, 'radius_sessions': 100}), 'steady_hand')

    def test_fibre_builder(self):
        self.assertEqual(w.select_archetype({'pppoe_at_start': 10, 'pppoe_created': 5}), 'fibre_builder')
        self.assertEqual(w.select_archetype({'pppoe_at_start': 4, 'pppoe_created': 40}), 'steady_hand')

    def test_community_pillar_and_rocket(self):
        self.assertEqual(w.select_archetype({'repeat_rate': 60, 'client_count': 30}), 'community_pillar')
        self.assertEqual(w.select_archetype({'tenant_age_days': 200, 'total_customers': 100}), 'rocket')
        self.assertEqual(w.select_archetype({'tenant_age_days': 400, 'total_customers': 100}), 'steady_hand')

    def test_priority_order(self):
        stats = {'peak_hour': 22, 'hotspot_sessions': 90, 'radius_sessions': 100}
        self.assertEqual(w.select_archetype(stats), 'night_owl')

    def test_payload_has_title_and_line(self):
        a = w.archetype_payload('steady_hand')
        self.assertEqual(a['title'], 'The Steady Hand')
        self.assertTrue(a['line'])
        self.assertEqual(set(w.ARCHETYPES), {'night_owl', 'hotspot_hustler', 'fibre_builder',
                                             'community_pillar', 'rocket', 'steady_hand'})


class CardsAndSummaryTests(SimpleTestCase):
    def test_highlights_priority_and_limit(self):
        cards = [
            {'id': 'intro'},
            {'id': 'support', 'resolved': 30},
            {'id': 'hours', 'hours': 500},
            {'id': 'hotspot', 'sessions': 90},
            {'id': 'payments', 'count': 100, 'revenue': 9999},
            {'id': 'data', 'bytes': 5_000_000_000},
            {'id': 'customers', 'new_customers': 7},
        ]
        h = w.build_highlights(cards)
        self.assertEqual([x['key'] for x in h], ['customers', 'data', 'payments', 'hotspot'])
        self.assertEqual(h[1]['unit'], 'bytes')
        self.assertEqual(h[2]['value'], 100)  # count, never revenue

    def test_assemble_full_orders_and_skips_missing(self):
        parts = {'tenure': {'id': 'tenure'}, 'customers': None, 'payments': {'id': 'payments', 'count': 12},
                 'archetype': {'id': 'archetype'}}
        ids = [c['id'] for c in w.assemble_cards(parts, welcome=False)]
        self.assertEqual(ids, ['intro', 'tenure', 'payments', 'archetype', 'thanks', 'summary'])

    def test_assemble_welcome_ignores_heavy_cards(self):
        parts = {'tenure': {'id': 'tenure'}, 'customers': {'id': 'customers', 'new_customers': 2},
                 'data': {'id': 'data', 'bytes': 1}, 'archetype': {'id': 'archetype'}}
        ids = [c['id'] for c in w.assemble_cards(parts, welcome=True)]
        self.assertEqual(ids, ['intro', 'tenure', 'customers', 'thanks', 'summary'])


class FreshnessTests(SimpleTestCase):
    def _at(self, y, m, d, h=12):
        return timezone.make_aware(datetime(y, m, d, h))

    def test_fresh_window(self):
        now = self._at(2026, 12, 10)
        self.assertTrue(w.is_fresh(now - timedelta(hours=11), 2026, now))
        self.assertFalse(w.is_fresh(now - timedelta(hours=13), 2026, now))
        self.assertFalse(w.is_fresh(None, 2026, now))

    def test_final_freeze_after_year_end(self):
        now = self._at(2027, 1, 20)
        self.assertTrue(w.is_fresh(self._at(2027, 1, 1, 3), 2026, now))


class PlatformTests(SimpleTestCase):
    def _entry(self, name, city, created_year, cards):
        return {'name': name, 'city': city, 'created_year': created_year, 'payload': {'cards': cards}}

    def test_aggregate(self):
        entries = [
            self._entry('A', 'nairobi', 2026, [
                {'id': 'customers', 'new_customers': 100, 'total_active': 300, 'growth': 2.0},
                {'id': 'data', 'bytes': 2_000_000_000},
                {'id': 'payments', 'count': 50, 'revenue': 1000},
                {'id': 'peak', 'concurrent': 40, 'at': 'x'},
                {'id': 'support', 'resolved': 25}]),
            self._entry('B', 'Nairobi', 2024, [
                {'id': 'customers', 'new_customers': 10, 'total_active': 50, 'growth': None},
                {'id': 'hotspot', 'sessions': 60, 'unique_people': 30},
                {'id': 'peak', 'concurrent': 90, 'at': 'y'}]),
            self._entry('C', 'Kisumu', 2025, []),
        ]
        out = w.aggregate_platform(entries, 2026, {}, 'now')
        by = {c['id']: c for c in out['cards']}
        self.assertEqual(by['isps'], {'id': 'isps', 'total': 3, 'new_this_year': 1})
        self.assertEqual(by['people']['new_customers'], 110)
        self.assertEqual(by['people']['total_customers'], 350)
        self.assertEqual(by['data']['bytes'], 2_000_000_000)
        self.assertEqual(by['payments']['revenue'], 1000)
        self.assertEqual(by['hotspot']['sessions'], 60)
        self.assertEqual(by['peak'], {'id': 'peak', 'concurrent': 90, 'at': 'y', 'isp_name': 'B'})
        self.assertEqual(by['towns']['towns'][0], {'name': 'Nairobi', 'isps': 2})
        self.assertEqual([i['name'] for i in by['fastest_growing']['isps']], ['A', 'B'])
        self.assertEqual(by['support']['resolved'], 25)
        self.assertEqual(out['cards'][0], {'id': 'intro'})
        self.assertEqual(out['cards'][-1], {'id': 'thanks'})

    def test_zero_cards_omitted(self):
        out = w.aggregate_platform([], 2026, {}, 'now')
        self.assertEqual([c['id'] for c in out['cards']], ['intro', 'thanks'])


class SafetyTests(SimpleTestCase):
    def test_safe_drops_failures(self):
        def boom():
            raise RuntimeError('missing table')
        with self.assertLogs('apps.analytics.wrapped', level='ERROR'):
            self.assertIsNone(w._safe('x', boom))
        self.assertEqual(w._safe('x', lambda: 3), 3)

    def test_absolutize_logo(self):
        req = SimpleNamespace(build_absolute_uri=lambda p: 'https://t.example' + p)
        p = {'isp': {'logo_url': '/media/l.png'}}
        self.assertEqual(w.absolutize_logo(p, req)['isp']['logo_url'], 'https://t.example/media/l.png')
        self.assertEqual(p['isp']['logo_url'], '/media/l.png')
        self.assertEqual(w.absolutize_logo({'isp': {'logo_url': 'https://c/x.png'}}, req)['isp']['logo_url'], 'https://c/x.png')
        self.assertEqual(w.absolutize_logo({'isp': {'logo_url': None}}, req)['isp']['logo_url'], None)
