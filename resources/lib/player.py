import threading
import time
import uuid

import xbmc

from resources.lib import sources
from resources.lib.utils import (
    get_setting, get_setting_bool, get_setting_int, get_show_uniqueids,
    log, log_error, set_setting
)

# Live playback ("Now Playing"): a heartbeat every 5 minutes and seeks sent
# once the user stops skipping for 3 seconds.
HEARTBEAT_SECONDS = 300
SEEK_DEBOUNCE_SECONDS = 3


def device_id():
    value = get_setting('device_id')
    if not value:
        value = uuid.uuid4().hex
        set_setting('device_id', value)
    return value


class BingebasePlayer(xbmc.Player):
    def __init__(self, api, queue=None):
        super().__init__()
        self.api = api
        self.queue = queue
        self._playing = False
        self._paused = False
        self._media_info = None
        self._total_time = 0
        self._last_time = 0
        self._last_heartbeat = 0
        self._seek_pending_at = None
        # Set when "Skip plays from Plex, Jellyfin and Emby add-ons" is on
        # and this play comes from one of them: nothing is sent for it.
        self._skipped_source = None
        # The tracked play's file and tag, to tell its callbacks from those
        # of a video started over it.
        self._file = None
        self._tag_key = None

    def onPlayBackStarted(self):
        # Kodi starts another video while the tracked one plays (Player.Open,
        # a list): it sends no stop for the first. Kodi 21 sends this start
        # (and a resume just before it) once the new video is loading, so the
        # first is closed here, at the position it had reached, before any
        # time of the new video is read as its own.
        if self._playing and self._media_info is not None:
            self._handle_scrobble('stop', self._last_time)
            self._reset()

    def onAVStarted(self):
        if not get_setting_bool('scrobble_enabled'):
            return

        try:
            info_tag = self.getVideoInfoTag()
            media_type = info_tag.getMediaType()
            media_info = None
            if media_type in ('movie', 'episode'):
                media_info = self._build_media_info(info_tag, media_type)

            # Kodi sends no stop for a video that another one replaces (the
            # next file started while the first still plays): the first play
            # is closed here, as a stop at its last known position.
            if self._playing and self._media_info is not None and media_info != self._media_info:
                self._handle_scrobble('stop', self._last_time)
                self._reset()

            if media_info is None:
                return

            if media_type == 'movie' and not get_setting_bool('scrobble_movies'):
                return
            if media_type == 'episode' and not get_setting_bool('scrobble_episodes'):
                return

            if not self._identifiable(media_info):
                # A file Kodi's library knows nothing about: Bingebase could
                # not tell what it is, so nothing is sent for it.
                log('Not tracking this {}: it has no title and no ids'.format(media_type))
                return

            self._total_time = self.getTotalTime()
            self._last_time = max(0, self.getTime())
            self._file, self._tag_key = self._now_playing()
            self._media_info = media_info
            self._playing = True
            self._paused = False
            self._skipped_source = None
            if get_setting_bool('skip_media_server_addons'):
                try:
                    self._note_source(*sources.detect(self, info_tag, media_type))
                except Exception:
                    # Unsure means the play counts.
                    log_error('Could not tell where this play comes from')
            self._send_live('start')
        except RuntimeError:
            log_error('Failed to get video info on playback start')
            self._playing = False

    def onPlayBackStopped(self):
        if not self._playing or self._media_info is None:
            return

        self._handle_scrobble('stop', self._last_time)
        self._reset()

    def onPlayBackError(self):
        # A play that broke off is a stop at the last known position.
        self.onPlayBackStopped()

    def onPlayBackEnded(self):
        if not self._playing or self._media_info is None:
            return

        self._handle_scrobble('end', self._total_time)
        self._reset()

    def onPlayBackPaused(self):
        if self._other_video():
            return
        self._update_time()
        if self._playing:
            self._paused = True
            self._send_live('pause')

    def onPlayBackResumed(self):
        # Kodi 21 starts a video opened over another one with a resume, before
        # its start: that resume is the new video's, not ours. The position is
        # the one kept at the pause (reading it here could read the new video).
        if self._other_video():
            return
        if self._playing:
            self._paused = False
            self._send_live('resume')

    def onPlayBackSeek(self, time_ms, seek_offset_ms):
        self._seek_pending_at = time.time()

    def onPlayBackSpeedChanged(self, speed):
        # Fast-forward / rewind moves the position like a seek.
        self._seek_pending_at = time.time()

    def update_time(self):
        """Call periodically from service loop to track playback position."""
        if not self._playing:
            return
        self._update_time()
        if self._skipped_source is None and get_setting_bool('skip_media_server_addons'):
            # Some add-ons mark their play only after our start callback.
            self._note_source(*sources.detect_late())
        now = time.time()
        if self._seek_pending_at and now - self._seek_pending_at >= SEEK_DEBOUNCE_SECONDS:
            self._seek_pending_at = None
            self._send_live('seek')
        elif now - self._last_heartbeat >= HEARTBEAT_SECONDS:
            self._send_live('progress')

    def _note_source(self, name, reason):
        if name and self._media_info is not None:
            self._skipped_source = name
            log('Skipping {} "{}": it plays from {} ({}); "Skip plays from Plex, Jellyfin '
                'and Emby add-ons" is on'.format(
                    self._media_info.get('mediaType'), self._media_info.get('title'), name, reason))

    def _update_time(self):
        if self._other_video():
            # Another video is loading: its time is not this play's.
            return
        try:
            self._last_time = max(0, self.getTime())
        except RuntimeError:
            pass

    def _now_playing(self):
        """The playing file and a key of its tag (no JSON-RPC); (None, None)
        when Kodi plays nothing."""
        try:
            tag = self.getVideoInfoTag()
            key = (tag.getMediaType(), tag.getDbId(), tag.getTitle(), tag.getTVShowTitle(),
                   tag.getSeason(), tag.getEpisode(), tag.getUniqueID('tmdb'),
                   tag.getUniqueID('imdb'), tag.getUniqueID('tvdb'))
            return self.getPlayingFile(), key
        except RuntimeError:
            return None, None

    def _other_video(self):
        """True when Kodi already reads another video than the tracked play:
        its file or its tag differ (during a switch Kodi does not change both
        at the same moment)."""
        if not self._playing or self._file is None:
            return False
        playing_file, key = self._now_playing()
        if playing_file is None:
            return False
        return playing_file != self._file or key != self._tag_key

    def _now_playing_enabled(self):
        return self.api is not None and get_setting_bool('now_playing')

    def _payload(self, event, current_time):
        payload = dict(self._media_info)
        payload['event'] = event
        # 0 = live TV / PVR: no duration, the server shows no percent.
        payload['duration'] = int(self._total_time) if self._total_time > 0 else 0
        percent = (current_time / self._total_time) * 100 if self._total_time > 0 else 0
        payload['progress'] = {
            'time': int(current_time),
            'percent': round(percent, 1),
        }
        # The server re-checks stops against the user's threshold.
        payload['threshold'] = get_setting_int('scrobble_threshold')
        payload['paused'] = self._paused
        payload['deviceName'] = xbmc.getInfoLabel('System.FriendlyName') or 'Kodi'
        payload['deviceId'] = device_id()
        return payload

    def _send_live(self, event):
        """Live playback event, off the player thread (never stalls playback)."""
        if not self._now_playing_enabled() or self._media_info is None or self._skipped_source:
            return
        self._last_heartbeat = time.time()
        payload = self._payload(event, self._last_time)
        threading.Thread(target=self.api.playback_event, args=(payload,), daemon=True).start()

    def _handle_scrobble(self, event, current_time):
        if self._skipped_source:
            return
        if self._total_time <= 0:
            # No duration (live TV, some streams): never a watch, but the
            # live session on Bingebase is told that the play is over.
            self._send_live('stop')
            return

        percent = (current_time / self._total_time) * 100
        threshold = get_setting_int('scrobble_threshold')

        if event == 'stop' and percent < threshold:
            # Below the threshold: no watch, but the position is kept.
            self._send_live('stop')
            return

        if self.api is None or self.queue is None:
            return

        payload = self._payload(event, current_time)
        title = self._media_info.get('title') or 'Unknown'
        try:
            # Saved first (with the finish time), then sent off this thread:
            # a play survives an outage or Kodi being switched off now.
            self.queue.add(payload, title=title, finished_at=time.time())
            self.queue.kick()
        except Exception:
            log_error('Failed to scrobble {}'.format(title))

    @staticmethod
    def _identifiable(info):
        """True when the play has a title or at least one id to look it up by."""
        title_key = 'tvShowTitle' if info.get('mediaType') == 'episode' else 'title'
        if (info.get(title_key) or '').strip():
            return True
        ids = list((info.get('uniqueIds') or {}).values())
        ids += list((info.get('showUniqueIds') or {}).values())
        return any(str(value or '').strip() for value in ids)

    def _build_media_info(self, info_tag, media_type):
        info = {
            'mediaType': media_type,
            'title': info_tag.getTitle(),
            # 0 is Kodi's "no year" (add-on streams). It is sent as 0, as
            # every earlier version did: Bingebase reads 0 as "year not
            # known" and, for an item without ids, then matches the exact
            # title only. A missing year would allow a looser match.
            'year': info_tag.getYear() or 0,
            'uniqueIds': {
                'tmdb': info_tag.getUniqueID('tmdb'),
                'tvdb': info_tag.getUniqueID('tvdb'),
                'imdb': info_tag.getUniqueID('imdb'),
            },
        }

        if media_type == 'episode':
            info['tvShowTitle'] = info_tag.getTVShowTitle()
            info['season'] = info_tag.getSeason()
            info['episode'] = info_tag.getEpisode()

            # Get show-level IDs from parent TV show (only a library episode
            # has one: an add-on stream's id is -1).
            db_id = info_tag.getDbId()
            show_uids = get_show_uniqueids(db_id) if db_id and db_id > 0 else {}
            info['showUniqueIds'] = {
                'tmdb': show_uids.get('tmdb', ''),
                'tvdb': show_uids.get('tvdb', ''),
                'imdb': show_uids.get('imdb', ''),
            }

        return info

    def _reset(self):
        self._playing = False
        self._paused = False
        self._media_info = None
        self._total_time = 0
        self._last_time = 0
        self._last_heartbeat = 0
        self._seek_pending_at = None
        self._skipped_source = None
        self._file = None
        self._tag_key = None
