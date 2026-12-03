import asyncio
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

from tyrell.quotas import codex_quota, copilot_quota, quota_label
from tyrell.connections import connection_badges, connections_text
from tyrell.rpc import RpcError
from tyrell.service import Service
from tyrell.ui import Dashboard, cells
from test_presentation import Screen


class Quotas(unittest.TestCase):
    def snapshot_with_quotas(self):
        now = time.time()
        return {'providers': {
            'codex': {'status': 'connected', 'quota': {'checkedAt': now, 'rows': [
                {'label': '7d', 'remaining': 84, 'reset': now + 604800},
                {'label': '5h', 'remaining': 0, 'reset': now + 3600}]}},
            'copilot': {'status': 'connected', 'quota': {'checkedAt': now, 'rows': [
                {'label': 'chat', 'unlimited': True},
                {'label': 'completions', 'unlimited': True},
                {'label': 'premium', 'remaining': 94.4, 'reset': now + 86400}]}},
            'opencode': {'status': 'missing'},
        }}

    def test_header_prioritizes_active_windows_and_keeps_reset_in_details(self):
        data = self.snapshot_with_quotas()
        header = ' '.join(text for text, _ in connection_badges(data, 96))
        self.assertIn('Codex 5h 0% / 7d 84%', header)
        self.assertIn('Copilot 94.4%', header)
        self.assertNotIn('Unlimited', header)
        self.assertNotIn('resets', header)
        self.assertIn('5h 0% left · resets', connections_text(data))
        self.assertIn('premium 94.4% left · resets', connections_text(data))
        data['providers']['codex']['quota']['rows'][1]['reset'] = time.time() - 1
        self.assertIn(('● Codex 7d 84%', 'success'), connection_badges(data, 96))

    def test_narrow_real_header_keeps_both_relevant_percentages(self):
        data = self.snapshot_with_quotas()
        ui = Dashboard('/tmp', data)
        ui.demo = False
        with patch('curses.curs_set'):
            for width in (70, 90, 160):
                with self.subTest(width=width):
                    screen = Screen(24, width)
                    ui.render(screen)
                    header = ' '.join(text for y, _, text, _ in screen.positions if y == 0)
                    self.assertIn('0%', header)
                    self.assertIn('94.4%', header)
                    self.assertLessEqual(ui.hit_connections[-1][1], width)
        for width in (0, 20, 32, 42):
            self.assertLessEqual(sum(cells(text) + 2 for text, _ in connection_badges(data, width)), width)

    def test_unlimited_only_and_missing_or_invalid_quota_keep_provider_status(self):
        data = self.snapshot_with_quotas()
        copilot = data['providers']['copilot']
        copilot['quota']['rows'].pop()
        data['providers']['codex']['quota'] = {'checkedAt': None, 'rows': [{'label': '5h'}]}
        badges = connection_badges(data, 96)
        self.assertIn(('● Copilot', 'success'), badges)
        self.assertIn(('● Codex', 'success'), badges)
        self.assertNotIn('∞', ' '.join(text for text, _ in badges))
        self.assertEqual(quota_label(data['providers']['codex']), 'Quota unavailable')

    def test_codex_windows_and_buckets_do_not_double_count_legacy(self):
        window = {'usedPercent': 75, 'windowDurationMins': 300}
        result = codex_quota({'rateLimits': {'primary': window},
                             'rateLimitsByLimitId': {'codex': {'primary': window,
                             'secondary': {'usedPercent': 100, 'windowDurationMins': 10080}}}})
        self.assertEqual(quota_label({'quota': result}), '5h 25% left / 7d 0% left')
        self.assertEqual(codex_quota({'rateLimits': {'primary': {'usedPercent': float('nan')}}})['rows'], [])

    def test_copilot_unlimited_and_overage_are_distinct_from_remaining(self):
        quota = copilot_quota({'quotaSnapshots': {
            'premium_interactions': {'remainingPercentage': 0, 'usageAllowedWithExhaustedQuota': True},
            'chat': {'entitlementRequests': -1}}})
        self.assertIn('premium 0% left', quota_label({'quota': quota}))
        self.assertIn('chat Unlimited', quota_label({'quota': quota}, detail=True))
        self.assertIn('additional usage allowed', quota_label({'quota': quota}, detail=True))

    def test_missing_stale_expired_and_narrow_terminal(self):
        self.assertEqual(quota_label({}), 'Quota unavailable')
        info = {'status': 'connected', 'quota': {'checkedAt': time.time()-200,
                'rows': [{'label': '5h', 'remaining': 0, 'reset': time.time()-1}]}}
        self.assertEqual(quota_label(info), 'Stale · 5h 0% left (reset due)')
        data = {'providers': {'codex': info}}
        self.assertIn('reset due', connections_text(data))
        self.assertIn(('● Codex 5h ~0%', 'success'), connection_badges(data, 500))
        self.assertNotIn('reset due', ' '.join(x[0] for x in connection_badges(data, 500)))
        self.assertLessEqual(sum(len(x[0])+2 for x in connection_badges(data, 60)), 60)
        self.assertNotIn('reset due', ' '.join(x[0] for x in connection_badges(data, 500, demo=True)))


class QuotaMonitor(unittest.IsolatedAsyncioTestCase):
    async def test_optional_rpc_failure_keeps_connection_alive(self):
        with tempfile.TemporaryDirectory() as directory:
            service = Service(directory, [])
            service.stop = asyncio.Event()
            service.state.connected = True
            async def failed(*args, **kwargs):
                service.stop.set()
                raise RpcError('unsupported')
            service.rpc = type('Fake', (), {'call': AsyncMock(side_effect=failed)})()
            await service.monitor_quotas()
            self.assertTrue(service.state.connected)
            self.assertEqual(service.codex_quota, {})

    async def test_account_change_clears_quota_and_notification_requests_refresh(self):
        with tempfile.TemporaryDirectory() as directory:
            service = Service(directory, [])
            service.codex_quota = {'rows': [{'remaining': 1}]}
            service.quota_due = time.monotonic()+60
            service.codex_event('account/updated', {})
            self.assertEqual(service.codex_quota, {})
            self.assertEqual(service.quota_due, 0)
