import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import kodi_stubs

kodi_stubs.install()

from resources.lib import sync, utils  # noqa: E402


class FakeAPI:
    def __init__(self, answers=None, statuses=None):
        self.answers = list(answers or [])
        self.statuses = {key: list(value) for key, value in (statuses or {}).items()}
        self.asked = []
        self.imports = []
        self.export_since = []

    def import_status(self, batch_id):
        self.asked.append(batch_id)
        answers = self.statuses.get(batch_id) or [None]
        return answers.pop(0) if len(answers) > 1 else answers[0]

    def import_history(self, movies, episodes):
        self.imports.append((len(movies), len(episodes)))
        return self.answers.pop(0) if self.answers else None

    def export_history(self, since=None):
        self.export_since.append(since)
        return {'movies': [], 'episodes': []}


class SyncTestCase(unittest.TestCase):
    def setUp(self):
        kodi_stubs.SETTINGS.clear()
        kodi_stubs.SETTINGS.update(sync_kodi_to_bingebase='true', sync_bingebase_to_kodi='true',
                                   last_sync_timestamp='2026-12-01T00:00:00Z')
        del kodi_stubs.NOTIFICATIONS[:]
        self.since_seen = []
        self.movies = [{'title': 'Movie {}'.format(i), 'playcount': 1} for i in range(3)]
        self.episodes = []
        sync.get_watched_movies = lambda since=None: self.since_seen.append(since) or self.movies
        sync.get_watched_episodes = lambda since=None: self.episodes
        sync.get_all_movies = lambda: []
        sync.get_all_episodes = lambda: []


class CountUnmatchedTest(unittest.TestCase):
    def test_counts_the_unmatched_items_of_an_answer(self):
        self.assertEqual(sync.count_unmatched({'unmatched': {'movies': 2, 'episodes': 3}, 'errors': ['a'] * 5}), 5)

    def test_counts_items_that_failed_too(self):
        self.assertEqual(sync.count_unmatched({'unmatched': {'movies': 1, 'episodes': 0}, 'errors': ['a', 'b']}), 2)

    def test_an_answer_without_counts_is_none(self):
        for answer in (None, '', [], {}, {'imported': {'movies': 4}}, {'unmatched': None, 'errors': None},
                       {'unmatched': {'movies': 'x', 'episodes': True}}):
            self.assertEqual(sync.count_unmatched(answer), 0)


class DoSyncTest(SyncTestCase):
    def test_a_normal_sync_sends_what_changed_since_the_last_one(self):
        api = FakeAPI()
        summary = sync.do_sync(api)
        self.assertEqual(self.since_seen, ['2026-12-01T00:00:00Z'])
        self.assertEqual(api.export_since, ['2026-12-01T00:00:00Z'])
        self.assertEqual(summary, {'movies': 3, 'episodes': 0, 'unmatched': 0, 'pending': False, 'marked': 0})
        self.assertFalse([n for n in kodi_stubs.NOTIFICATIONS if 'not matched' in n])

    def test_a_full_sync_ignores_the_last_sync_time_and_keeps_the_connection(self):
        kodi_stubs.SETTINGS['access_token'] = 'kept'
        api = FakeAPI()
        sync.do_sync(api, full=True)
        self.assertEqual(self.since_seen, [None])
        self.assertEqual(api.export_since, [None])
        self.assertEqual(kodi_stubs.SETTINGS['access_token'], 'kept')
        self.assertNotEqual(kodi_stubs.SETTINGS['last_sync_timestamp'], '2026-12-01T00:00:00Z')

    def test_a_full_sync_respects_the_direction_settings(self):
        kodi_stubs.SETTINGS['sync_bingebase_to_kodi'] = 'false'
        api = FakeAPI()
        sync.do_sync(api, full=True)
        self.assertEqual(api.export_since, [])
        self.assertEqual(api.imports, [(3, 0)])

    def test_the_unmatched_count_is_summed_over_batches_and_shown(self):
        self.movies = [{'title': 'm', 'playcount': 1}] * (sync.IMPORT_CHUNK_SIZE + 1)
        self.episodes = [{'title': 'e', 'playcount': 1, 'tvshowid': 0}]
        sync._format_episode_for_import = lambda episode, cache: {'title': 'e'}
        api = FakeAPI([{'unmatched': {'movies': 2, 'episodes': 0}, 'errors': ['a', 'b']},
                       {'unmatched': {'movies': 0, 'episodes': 0}, 'errors': []},
                       {'unmatched': {'movies': 0, 'episodes': 1}, 'errors': ['c']}])
        seen = []
        summary = sync.do_sync(api, progress=lambda sent, total: seen.append((sent, total)))
        self.assertEqual(api.imports, [(500, 0), (1, 0), (0, 1)])
        self.assertEqual(summary['unmatched'], 3)
        self.assertIn('3 not matched on Bingebase. See bingebase.com/integrations/kodi', kodi_stubs.NOTIFICATIONS)
        self.assertEqual(seen, [(500, 502), (501, 502), (502, 502)])

    def test_a_failed_sync_returns_none_and_keeps_the_last_sync_time(self):
        class Broken(FakeAPI):
            def import_history(self, movies, episodes):
                raise OSError('down')
        self.assertIsNone(sync.do_sync(Broken()))
        self.assertEqual(kodi_stubs.SETTINGS['last_sync_timestamp'], '2026-12-01T00:00:00Z')

    def test_the_closing_lines_of_a_full_sync(self):
        self.assertEqual(sync.full_summary_lines({'movies': 4, 'episodes': 9, 'unmatched': 0, 'marked': 0}),
                         ['Sent to Bingebase. Movies: 4, episodes: 9'])
        self.assertEqual(sync.full_summary_lines({'movies': 4, 'episodes': 9, 'unmatched': 2, 'marked': 7}),
                         ['Sent to Bingebase. Movies: 4, episodes: 9',
                          '2 not matched on Bingebase. See bingebase.com/integrations/kodi',
                          'Marked watched in Kodi: 7'])


def queued(batch_id):
    return {'imported': {'movies': 0, 'episodes': 0}, 'skipped': {'movies': 0, 'episodes': 0},
            'unmatched': {'movies': 0, 'episodes': 0}, 'errors': [], 'queued': True, 'batch_id': batch_id}


def status(state, unmatched=0, error_count=0):
    return {'batch_id': 'b', 'state': state, 'terminal': state not in ('queued', 'running'),
            'imported': {'movies': 1, 'episodes': 0}, 'skipped': {'movies': 0, 'episodes': 0},
            'unmatched': {'movies': unmatched, 'episodes': 0}, 'error_count': error_count}


class QueuedSyncTest(SyncTestCase):
    """A server that takes the import at once and works through it in the
    background: the answer carries a batch_id, the status call the counts."""

    def setUp(self):
        super().setUp()
        kodi_stubs.SETTINGS['sync_bingebase_to_kodi'] = 'false'
        self.waits = []
        self._wait, self._clock = sync._wait, sync._clock
        sync._wait = lambda seconds: self.waits.append(seconds) or False
        sync._clock = lambda: sum(self.waits)

    def tearDown(self):
        sync._wait, sync._clock = self._wait, self._clock

    def pending_notices(self):
        return [n for n in kodi_stubs.NOTIFICATIONS if n.startswith('Sync sent.')]

    def test_shows_the_real_count_when_the_batch_is_done_in_time(self):
        api = FakeAPI([queued('b1')], {'b1': [status('running'), status('done', unmatched=1, error_count=2)]})
        summary = sync.do_sync(api)
        self.assertEqual(api.asked, ['b1', 'b1'])
        self.assertEqual(self.waits, [2, 3])
        self.assertEqual(summary['unmatched'], 2)
        self.assertFalse(summary['pending'])
        self.assertIn('2 not matched on Bingebase. See bingebase.com/integrations/kodi', kodi_stubs.NOTIFICATIONS)
        self.assertEqual(self.pending_notices(), [])

    def test_points_to_the_page_when_the_batch_is_not_done_in_time(self):
        api = FakeAPI([queued('b1')], {'b1': [status('running')]})
        summary = sync.do_sync(api)
        self.assertTrue(summary['pending'])
        self.assertLessEqual(sum(self.waits), sync.STATUS_MAX_SECONDS)
        self.assertEqual(len(api.asked), len(self.waits))
        self.assertEqual(self.pending_notices(), ['Sync sent. Results appear on the Bingebase Kodi page'])
        self.assertFalse([n for n in kodi_stubs.NOTIFICATIONS if 'not matched' in n])
        self.assertEqual(sync.full_summary_lines(summary),
                         ['Sent to Bingebase. Movies: 3, episodes: 0', 'Sync sent. Results appear on the Bingebase Kodi page'])
        # The sync itself went through: its time is saved.
        self.assertNotEqual(kodi_stubs.SETTINGS['last_sync_timestamp'], '2026-12-01T00:00:00Z')

    def test_an_older_server_answer_is_counted_as_before_and_nothing_is_asked(self):
        api = FakeAPI([{'unmatched': {'movies': 1, 'episodes': 0}, 'errors': ['a']}])
        summary = sync.do_sync(api)
        self.assertEqual(api.asked, [])
        self.assertEqual(self.waits, [])
        self.assertEqual(summary['unmatched'], 1)
        self.assertIn('1 not matched on Bingebase. See bingebase.com/integrations/kodi', kodi_stubs.NOTIFICATIONS)

    def test_a_failed_batch_points_to_the_page_and_is_not_asked_again(self):
        api = FakeAPI([queued('b1')], {'b1': [status('failed', unmatched=3)]})
        summary = sync.do_sync(api)
        self.assertEqual(api.asked, ['b1'])
        self.assertTrue(summary['pending'])
        self.assertEqual(self.pending_notices(), ['Sync sent. Results appear on the Bingebase Kodi page'])

    def test_a_status_call_that_fails_points_to_the_page(self):
        api = FakeAPI([queued('b1')], {'b1': [None]})
        self.assertTrue(sync.do_sync(api)['pending'])
        self.assertEqual(api.asked, ['b1'])

    def test_the_counts_of_several_batches_are_summed_into_one_notice(self):
        self.movies = [{'title': 'm', 'playcount': 1}] * (sync.IMPORT_CHUNK_SIZE + 1)
        self.episodes = [{'title': 'e', 'playcount': 1, 'tvshowid': 0}]
        sync._format_episode_for_import = lambda episode, cache: {'title': 'e'}
        api = FakeAPI([queued('b1'), queued('b2'), queued('b3')],
                      {'b1': [status('done', unmatched=1)],
                       'b2': [status('running'), status('done', error_count=3)],
                       'b3': [status('done')]})
        summary = sync.do_sync(api)
        self.assertEqual(api.imports, [(500, 0), (1, 0), (0, 1)])
        self.assertEqual(api.asked, ['b1', 'b2', 'b3', 'b2'])
        self.assertEqual(summary['unmatched'], 4)
        self.assertFalse(summary['pending'])
        self.assertEqual([n for n in kodi_stubs.NOTIFICATIONS if 'not matched' in n],
                         ['4 not matched on Bingebase. See bingebase.com/integrations/kodi'])

    def test_stops_waiting_when_kodi_closes(self):
        sync._wait = lambda seconds: True
        api = FakeAPI([queued('b1')], {'b1': [status('done')]})
        self.assertTrue(sync.do_sync(api)['pending'])
        self.assertEqual(api.asked, [])

    def test_counts_error_lines_given_as_a_number(self):
        self.assertEqual(sync.count_unmatched(status('done', unmatched=1, error_count=4)), 4)
        self.assertEqual(sync.count_unmatched({'error_count': True}), 0)


class UserAgentTest(unittest.TestCase):
    def test_names_the_add_on_version_and_kodi(self):
        self.assertEqual(utils.user_agent(), 'Kodi/script.bingebase 1.2.0 (Kodi 21.2)')

    def test_without_a_kodi_version(self):
        kodi_stubs.BUILD_VERSION[0] = ''
        try:
            self.assertEqual(utils.user_agent(), 'Kodi/script.bingebase 1.2.0')
        finally:
            kodi_stubs.BUILD_VERSION[0] = '21.2 (21.2.0) Git:20250115-abc'

    def test_every_request_carries_it(self):
        from resources.lib import api
        self.assertEqual(api.HEADERS['User-Agent'], 'Kodi/script.bingebase 1.2.0 (Kodi 21.2)')


if __name__ == '__main__':
    unittest.main()
