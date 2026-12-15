"""Offline Synthetic quota contracts, using synthetic data only."""
import importlib
from pathlib import Path
import sys
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


class SyntheticTests(unittest.TestCase):
    def module(self):
        import quota_providers
        self.assertIn('synthetic', quota_providers.PROVIDER_FETCHERS)
        return importlib.import_module('quota_providers.synthetic')

    def payload(self):
        return {
            'subscription': {'limit': 500, 'requests': 0, 'renewsAt': '2026-12-15T19:25:42.069Z'},
            'search': {'hourly': {'limit': 250, 'requests': 25, 'renewsAt': '2026-12-15T15:25:42.069Z'}},
            'planWeeklyLimit': {
                'nextRegenAt': '2026-12-15T15:20:03.000Z',
                'percentRemaining': 92.43,
                'nextRegenPercent': 2,
            },
        }

    def fetch(self, payload):
        mod = self.module()
        with mock.patch.object(mod, 'resolve_api_key', return_value='SYNTHETIC_SECRET'), \
                mock.patch.object(mod, 'get_json', return_value=(payload, None)) as get:
            result = mod.fetch_synthetic_quota()
        self.assertEqual(get.call_args.args, ('https://api.synthetic.new/v2/quotas', 'SYNTHETIC_SECRET'))
        self.assertNotIn('SYNTHETIC_SECRET', repr(result))
        return result

    def test_registered_under_own_slot(self):
        self.module()
        from quota_providers import PROVIDER_FETCHERS
        self.assertEqual(PROVIDER_FETCHERS['synthetic'].__module__, 'quota_providers.synthetic')

    def test_weekly_credits_and_search_hourly(self):
        result = self.fetch(self.payload())
        self.assertIsNone(result.unavailable_reason)
        self.assertEqual([w.label for w in result.windows], ['Weekly credits', 'Search hourly'])
        weekly, search = result.windows
        self.assertAlmostEqual(weekly.used_percent, 7.57, places=6)
        self.assertIsNone(weekly.reset_at)  # nextRegenAt is a partial regen, not a reset
        self.assertAlmostEqual(search.used_percent, 10.0, places=6)
        self.assertEqual(search.reset_at, '2026-12-15T15:25:42.069Z')
        self.assertIn('Next weekly credit regen: +2% at 2026-12-15 15:20 UTC', result.details)

    def test_legacy_subscription_fallback_without_weekly_lane(self):
        result = self.fetch({'subscription': {'limit': 500, 'requests': 125, 'renewsAt': '2026-12-15T19:25:42.069Z'}})
        self.assertEqual([w.label for w in result.windows], ['Requests'])
        self.assertAlmostEqual(result.windows[0].used_percent, 25.0, places=6)
        self.assertEqual(result.windows[0].reset_at, '2026-12-15T19:25:42.069Z')

    def test_missing_credentials_is_truthful(self):
        mod = self.module()
        with mock.patch.object(mod, 'resolve_api_key', return_value=None):
            result = mod.fetch_synthetic_quota()
        self.assertEqual(result.unavailable_reason, 'no-credentials')

    def test_unparseable_payload_is_not_fake_zero(self):
        result = self.fetch({'planWeeklyLimit': {'percentRemaining': 'lots'}})
        self.assertEqual(result.unavailable_reason, 'parse-pending')
        self.assertEqual(result.windows, [])

    def test_http_error_reason_passes_through(self):
        mod = self.module()
        with mock.patch.object(mod, 'resolve_api_key', return_value='SYNTHETIC_SECRET'), \
                mock.patch.object(mod, 'get_json', return_value=(None, 'auth-failed')):
            result = mod.fetch_synthetic_quota()
        self.assertEqual(result.unavailable_reason, 'auth-failed')


if __name__ == '__main__':
    unittest.main()
