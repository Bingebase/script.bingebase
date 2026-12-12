import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import kodi_stubs

kodi_stubs.install()

from resources.lib import player as player_module  # noqa: E402


class InlineThread:
    """Runs the target at once, so a test sees what was sent."""

    def __init__(self, target, args=(), daemon=None):
        self.target, self.args = target, args

    def start(self):
        self.target(*self.args)


class FakeTag:
    def __init__(self, media_type='movie', title='Heat', ids=None, year=1995, db_id=0):
        self.media_type, self.title, self.ids = media_type, title, {'tmdb': '949'} if ids is None else ids
        self.year, self.db_id = year, db_id

    def getMediaType(self):
        return self.media_type

    def getTitle(self):
        return self.title

    def getYear(self):
        return self.year

    def getUniqueID(self, key):
        return self.ids.get(key, '')

    def getTVShowTitle(self):
        return 'Show'

    def getSeason(self):
        return 1

    def getEpisode(self):
        return 2

    def getDbId(self):
        return self.db_id


class FakeAPI:
    def __init__(self):
        self.events = []

    def playback_event(self, payload):
        self.events.append(payload)


class FakeQueue:
    def __init__(self):
        self.plays = []

    def add(self, payload, title=None, finished_at=None):
        self.plays.append(payload)

    def kick(self):
        pass


class Player(player_module.BingebasePlayer):
    """The add-on's player with Kodi's own player calls answered by the test."""

    tag = FakeTag()
    total = 6000
    position = 0
    file = '/films/heat.mkv'

    def getVideoInfoTag(self):
        return self.tag

    def getPlayingFile(self):
        return self.file

    def getTotalTime(self):
        return self.total

    def getTime(self):
        return self.position


class PlayerTestCase(unittest.TestCase):
    def setUp(self):
        kodi_stubs.SETTINGS.clear()
        kodi_stubs.SETTINGS.update({
            'scrobble_enabled': 'true', 'scrobble_movies': 'true', 'scrobble_episodes': 'true',
            'now_playing': 'true', 'scrobble_threshold': '80', 'device_id': 'd1',
        })
        self._thread = player_module.threading.Thread
        player_module.threading.Thread = InlineThread
        self._detect_late = player_module.sources.detect_late
        self.api, self.queue = FakeAPI(), FakeQueue()
        self.player = Player(self.api, self.queue)
        self.player.tag, self.player.total, self.player.position = FakeTag(), 6000, 0
        self.player.file = '/films/heat.mkv'

    def tearDown(self):
        player_module.threading.Thread = self._thread

    def events(self):
        return [event['event'] for event in self.api.events]

    def at(self, seconds):
        self.player.position = seconds
        self.player.update_time()


class LiveEvents(PlayerTestCase):
    def test_start_pause_resume_and_a_stop_below_the_threshold(self):
        self.player.onAVStarted()
        self.at(600)
        self.player.onPlayBackPaused()
        self.player.onPlayBackResumed()
        self.player.onPlayBackStopped()

        self.assertEqual(self.events(), ['start', 'pause', 'resume', 'stop'])
        self.assertEqual([event['paused'] for event in self.api.events], [False, True, False, False])
        self.assertEqual(self.api.events[-1]['progress'], {'time': 600, 'percent': 10.0})
        self.assertEqual(self.queue.plays, [])

    def test_a_seek_is_sent_once_the_skipping_stops(self):
        self.player.onAVStarted()
        self.player.onPlayBackSeek(900000, 0)
        self.at(900)
        self.assertEqual(self.events(), ['start'])

        self.player._seek_pending_at -= player_module.SEEK_DEBOUNCE_SECONDS
        self.at(905)
        self.assertEqual(self.events(), ['start', 'seek'])
        self.assertEqual(self.api.events[-1]['progress']['time'], 905)

    def test_a_position_heartbeat_every_five_minutes(self):
        self.player.onAVStarted()
        self.at(60)
        self.assertEqual(self.events(), ['start'])

        self.player._last_heartbeat -= player_module.HEARTBEAT_SECONDS
        self.at(360)
        self.assertEqual(self.events(), ['start', 'progress'])

    def test_a_stop_past_the_threshold_and_a_play_to_the_end_are_plays_not_live_events(self):
        self.player.onAVStarted()
        self.at(5400)
        self.player.onPlayBackStopped()
        self.player.onAVStarted()
        self.player.onPlayBackEnded()

        self.assertEqual(self.events(), ['start', 'start'])
        self.assertEqual([play['event'] for play in self.queue.plays], ['stop', 'end'])

    def test_an_add_on_stream_with_a_title_and_no_ids_sends_the_same_events(self):
        self.player.tag = FakeTag(ids={})
        self.player.onAVStarted()
        self.player.onPlayBackPaused()
        self.player.onPlayBackStopped()
        self.assertEqual(self.events(), ['start', 'pause', 'stop'])

    def test_nothing_is_sent_for_a_file_kodi_knows_nothing_about_or_with_now_playing_off(self):
        self.player.tag = FakeTag(title='', ids={})
        self.player.onAVStarted()
        self.player.onPlayBackStopped()
        self.player.tag = FakeTag(media_type='')
        self.player.onAVStarted()
        self.player.onPlayBackStopped()
        kodi_stubs.SETTINGS['now_playing'] = 'false'
        self.player.tag = FakeTag()
        self.player.onAVStarted()
        self.player.onPlayBackStopped()
        self.assertEqual(self.events(), [])


class PlaysThatEndWithoutAStop(PlayerTestCase):
    def test_a_play_without_a_duration_sends_its_stop(self):
        self.player.total = 0
        self.player.onAVStarted()
        self.at(1200)
        self.player.onPlayBackStopped()

        self.assertEqual(self.events(), ['start', 'stop'])
        self.assertEqual(self.api.events[-1]['duration'], 0)
        self.assertEqual(self.queue.plays, [])

    def test_a_play_without_a_duration_that_runs_out_sends_its_stop_too(self):
        self.player.total = 0
        self.player.onAVStarted()
        self.player.onPlayBackEnded()
        self.assertEqual(self.events(), ['start', 'stop'])
        self.assertEqual(self.queue.plays, [])

    def test_a_playback_error_is_a_stop_at_the_last_position(self):
        self.player.onAVStarted()
        self.at(600)
        self.player.onPlayBackError()

        self.assertEqual(self.events(), ['start', 'stop'])
        self.assertEqual(self.api.events[-1]['progress']['time'], 600)
        self.player.onPlayBackError()
        self.assertEqual(self.events(), ['start', 'stop'])

    def test_a_video_replaced_by_another_is_closed_first(self):
        self.player.onAVStarted()
        self.at(600)
        self.player.tag = FakeTag(title='Ronin', ids={'tmdb': '8195'})
        self.player.position = 0
        self.player.onAVStarted()

        self.assertEqual(self.events(), ['start', 'stop', 'start'])
        self.assertEqual([event['title'] for event in self.api.events], ['Heat', 'Heat', 'Ronin'])
        self.assertEqual(self.api.events[1]['progress']['time'], 600)

    def test_a_video_replaced_past_the_threshold_is_saved_as_a_play(self):
        self.player.onAVStarted()
        self.at(5400)
        self.player.tag = FakeTag(title='Ronin', ids={'tmdb': '8195'})
        self.player.onAVStarted()

        self.assertEqual([play['title'] for play in self.queue.plays], ['Heat'])
        self.assertEqual(self.events(), ['start', 'start'])

    def test_a_video_replaced_by_something_that_is_not_tracked_is_closed_as_well(self):
        self.player.onAVStarted()
        self.at(600)
        self.player.tag = FakeTag(media_type='musicvideo')
        self.player.onAVStarted()
        self.assertEqual(self.events(), ['start', 'stop'])

    def test_a_second_start_callback_for_the_same_video_closes_nothing(self):
        self.player.onAVStarted()
        self.at(600)
        self.player.onAVStarted()
        self.assertEqual(self.events(), ['start', 'start'])
        self.assertEqual(self.queue.plays, [])


class AVideoStartedOverAnother(PlayerTestCase):
    """Kodi 21's callbacks when Player.Open starts a video over a playing one
    (seen in a real Kodi 21.3, 2026-12-12): no stop for the first, then a
    resume and a start that already read the new video (its file, its tag,
    its time 0), then its AV start."""

    def start_ronin_over_heat(self):
        self.player.tag = FakeTag(title='Ronin', ids={'tmdb': '8195'})
        self.player.file = '/films/ronin.mkv'
        self.player.position = 0
        self.player.update_time()      # a service tick while Ronin loads
        self.player.onPlayBackResumed()
        self.player.onPlayBackStarted()
        self.player.onAVStarted()

    def test_the_first_is_closed_at_its_own_position_and_gets_no_resume(self):
        self.player.onAVStarted()
        self.at(600)
        self.start_ronin_over_heat()

        self.assertEqual(self.events(), ['start', 'stop', 'start'])
        self.assertEqual([event['title'] for event in self.api.events], ['Heat', 'Heat', 'Ronin'])
        self.assertEqual(self.api.events[1]['progress']['time'], 600)

    def test_the_first_past_the_threshold_is_saved_as_a_play(self):
        self.player.onAVStarted()
        self.at(5400)
        self.start_ronin_over_heat()

        self.assertEqual([(play['title'], play['event'], play['progress']['time'])
                          for play in self.queue.plays], [('Heat', 'stop', 5400)])
        self.assertEqual(self.events(), ['start', 'start'])

    def test_a_pause_of_the_new_video_is_not_sent_for_the_first(self):
        self.player.onAVStarted()
        self.at(600)
        self.player.tag, self.player.file, self.player.position = FakeTag(title='Ronin', ids={'tmdb': '8195'}), '/films/ronin.mkv', 0
        self.player.onPlayBackPaused()
        self.player.onPlayBackStarted()
        self.assertEqual(self.events(), ['start', 'stop'])
        self.assertEqual(self.api.events[1]['progress']['time'], 600)

    def test_a_switch_seen_half_way_is_the_new_video(self):
        # Kodi changes the file and the tag at different moments.
        self.player.onAVStarted()
        self.at(600)
        self.player.file, self.player.position = '/films/ronin.mkv', 0
        self.player.update_time()
        self.player.onPlayBackResumed()
        self.player.tag = FakeTag(title='Ronin', ids={'tmdb': '8195'})
        self.player.onPlayBackStarted()
        self.player.onAVStarted()
        self.assertEqual(self.events(), ['start', 'stop', 'start'])
        self.assertEqual(self.api.events[1]['progress']['time'], 600)

    def test_a_resume_keeps_the_position_of_the_pause(self):
        # The resume before the new video's start may still read the first
        # video's file and tag, but already the new time.
        self.player.onAVStarted()
        self.at(600)
        self.player.onPlayBackPaused()
        self.player.position = 0
        self.player.onPlayBackResumed()
        self.player.onPlayBackStarted()
        self.assertEqual(self.events(), ['start', 'pause', 'resume', 'stop'])
        self.assertEqual([event['progress']['time'] for event in self.api.events], [0, 600, 600, 600])

    def test_the_same_video_opened_again_is_closed_and_started_again(self):
        self.player.onAVStarted()
        self.at(600)
        self.player.position = 0
        self.player.onPlayBackStarted()
        self.player.onAVStarted()
        self.assertEqual(self.events(), ['start', 'stop', 'start'])
        self.assertEqual(self.api.events[1]['progress']['time'], 600)

    def test_a_negative_start_time_is_sent_as_zero(self):
        self.player.position = -0.1
        self.player.onAVStarted()
        self.assertEqual(self.api.events[0]['progress'], {'time': 0, 'percent': 0.0})


class AddOnStreams(PlayerTestCase):
    """Plays a video add-on resolves with a title and no library entry
    (seen in a real Kodi 21.3, 2026-12-12: year 0, database id -1)."""

    def setUp(self):
        super().setUp()
        self.library_calls = []
        self._show_ids = player_module.get_show_uniqueids
        player_module.get_show_uniqueids = lambda db_id: self.library_calls.append(db_id) or {'tmdb': '1396'}

    def tearDown(self):
        player_module.get_show_uniqueids = self._show_ids
        super().tearDown()

    def test_no_year_is_sent_as_zero(self):
        self.player.tag = FakeTag(media_type='episode', ids={}, year=0, db_id=-1)
        self.player.onAVStarted()
        self.assertEqual(self.api.events[0]['year'], 0)

    def test_an_episode_outside_the_library_asks_the_library_nothing(self):
        self.player.tag = FakeTag(media_type='episode', ids={}, year=0, db_id=-1)
        self.player.onAVStarted()
        self.assertEqual(self.library_calls, [])
        self.assertEqual(self.api.events[0]['showUniqueIds'], {'tmdb': '', 'tvdb': '', 'imdb': ''})

    def test_a_library_episode_still_sends_its_shows_ids(self):
        self.player.tag = FakeTag(media_type='episode', db_id=7)
        self.player.onAVStarted()
        self.assertEqual(self.library_calls, [7])
        self.assertEqual(self.api.events[0]['showUniqueIds']['tmdb'], '1396')
        self.assertEqual(self.api.events[0]['year'], 1995)


if __name__ == '__main__':
    unittest.main()
