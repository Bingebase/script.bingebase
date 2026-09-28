import threading
import time
import uuid

import xbmc

from resources.lib.utils import (
    get_setting, get_setting_bool, get_setting_int, get_show_uniqueids,
    log, log_error, notify, set_setting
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
    def __init__(self, api):
        super().__init__()
        self.api = api
        self._playing = False
        self._paused = False
        self._media_info = None
        self._total_time = 0
        self._last_time = 0
        self._last_heartbeat = 0
        self._seek_pending_at = None

    def onAVStarted(self):
        if not get_setting_bool('scrobble_enabled'):
            return

        try:
            info_tag = self.getVideoInfoTag()
            media_type = info_tag.getMediaType()

            if media_type not in ('movie', 'episode'):
                return

            if media_type == 'movie' and not get_setting_bool('scrobble_movies'):
                return
            if media_type == 'episode' and not get_setting_bool('scrobble_episodes'):
                return

            self._total_time = self.getTotalTime()
            self._last_time = self.getTime()
            self._media_info = self._build_media_info(info_tag, media_type)
            self._playing = True
            self._paused = False
            self._send_live('start')
        except RuntimeError:
            log_error('Failed to get video info on playback start')
            self._playing = False

    def onPlayBackStopped(self):
        if not self._playing or self._media_info is None:
            return

        self._handle_scrobble('stop', self._last_time)
        self._reset()

    def onPlayBackEnded(self):
        if not self._playing or self._media_info is None:
            return

        self._handle_scrobble('end', self._total_time)
        self._reset()

    def onPlayBackPaused(self):
        self._update_time()
        if self._playing:
            self._paused = True
            self._send_live('pause')

    def onPlayBackResumed(self):
        self._update_time()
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
        now = time.time()
        if self._seek_pending_at and now - self._seek_pending_at >= SEEK_DEBOUNCE_SECONDS:
            self._seek_pending_at = None
            self._send_live('seek')
        elif now - self._last_heartbeat >= HEARTBEAT_SECONDS:
            self._send_live('progress')

    def _update_time(self):
        try:
            self._last_time = self.getTime()
        except RuntimeError:
            pass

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
        if not self._now_playing_enabled() or self._media_info is None:
            return
        self._last_heartbeat = time.time()
        payload = self._payload(event, self._last_time)
        threading.Thread(target=self.api.playback_event, args=(payload,), daemon=True).start()

    def _handle_scrobble(self, event, current_time):
        if self._total_time <= 0:
            return

        percent = (current_time / self._total_time) * 100
        threshold = get_setting_int('scrobble_threshold')

        if event == 'stop' and percent < threshold:
            # Below the threshold: no watch, but the position is kept.
            self._send_live('stop')
            return

        payload = self._payload(event, current_time)

        try:
            self.api.scrobble(payload)
            title = self._media_info.get('title', 'Unknown')
            log('Scrobbled: {}'.format(title))

            if get_setting_bool('scrobble_notify'):
                notify('Scrobbled: {}'.format(title))
        except Exception:
            log_error('Failed to scrobble')

    def _build_media_info(self, info_tag, media_type):
        info = {
            'mediaType': media_type,
            'title': info_tag.getTitle(),
            'year': info_tag.getYear(),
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

            # Get show-level IDs from parent TV show
            show_uids = get_show_uniqueids(info_tag.getDbId())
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
