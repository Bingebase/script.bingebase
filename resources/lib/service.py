import sys
import time

import xbmc
import xbmcgui

from resources.lib.utils import (
    BASE_URL, DEFAULT_BASE_URL, get_setting, get_setting_bool, get_sync_interval_hours,
    localize, log, log_error, notify, profile_folder, reload_addon
)

POLL_INTERVAL = 300  # 5 minutes
# Kodi auto-scans the video library on startup. With sync_on_library_update
# enabled, that scan's onScanFinished would fire a second sync immediately
# after the sync_on_startup sync. Ignore library-scan triggers until the
# service has been alive for this many seconds — after which onScanFinished
# means a real user-initiated scan (added new media, etc.).
LIBRARY_SCAN_TRIGGER_GRACE = 90


class BingebaseMonitor(xbmc.Monitor):
    def __init__(self, service):
        super().__init__()
        self.service = service

    def onSettingsChanged(self):
        log('Settings changed, reloading')
        reload_addon()
        self.service.reload_api()
        self.service.check_token_changed()
        self.service.log_sync_interval()

    def onScanFinished(self, library):
        if library != 'video' or not get_setting_bool('sync_on_library_update'):
            return
        if self.service.in_startup_grace():
            log('Library scan finished during startup grace; skipping (startup sync covers this)')
            return
        log('Library scan finished, triggering sync')
        self.service.trigger_sync()


class BingebaseService:
    def __init__(self):
        self.api = None
        self.player = None
        self.monitor = None
        self.last_sync_time = 0
        self._sync_requested = False
        self._last_known_token = ''
        self._start_time = 0
        self.queue = None
        self._logged_interval = None

    def _make_queue(self):
        from resources.lib import api as api_module
        from resources.lib.scrobble_queue import ScrobbleQueue

        def queue_log(message, error=False):
            (log_error if error else log)(message)

        self.queue = ScrobbleQueue(profile_folder(), api=self.api, log=queue_log, notify=_queue_notify)
        api_module.add_success_listener(self._on_api_success)
        if self.queue.pending():
            log('{} saved plays waiting to be sent'.format(self.queue.pending()))

    def _on_api_success(self):
        # Bingebase answered: send what waits, whatever its backoff says.
        if self.queue and self.queue.pending() and not self.queue.is_paused():
            self.queue.kick(force=True)

    def _tick_queue(self):
        if not self.queue or not self.api or self.queue.is_paused():
            return
        due = self.queue.next_due()
        if due is not None and due <= time.time():
            self.queue.kick()

    def log_sync_interval(self, always=False):
        value = get_setting('sync_interval')
        if always or value != self._logged_interval:
            self._logged_interval = value
            hours = get_sync_interval_hours()
            log('Scheduled sync: {} (sync_interval="{}")'.format(
                'every {} hours'.format(hours) if hours else 'off', value))

    def in_startup_grace(self):
        return self._start_time > 0 and (time.time() - self._start_time) < LIBRARY_SCAN_TRIGGER_GRACE

    def reload_api(self):
        from resources.lib.api import BingebaseAPI
        token = get_setting('access_token')
        if token:
            self.api = BingebaseAPI()
            if self.player:
                self.player.api = self.api
        else:
            self.api = None
        if self.queue:
            self.queue.api = self.api

    def check_token_changed(self):
        token = get_setting('access_token')
        if token and token != self._last_known_token:
            log('Token changed, triggering sync')
            self._last_known_token = token
            self.trigger_sync()
            # Paired again: plays held back by a 401 go out now.
            if self.queue and self.queue.pending():
                self.queue.kick(force=True)

    def trigger_sync(self):
        self._sync_requested = True

    def _do_sync(self):
        if not self.api:
            return
        try:
            from resources.lib.sync import do_sync
            do_sync(self.api)
            self.last_sync_time = time.time()
        except Exception:
            log_error('Sync error')

    def _should_scheduled_sync(self):
        interval_hours = get_sync_interval_hours()
        if interval_hours == 0:
            return False

        elapsed = time.time() - self.last_sync_time
        return elapsed >= (interval_hours * 3600)

    def run(self):
        from resources.lib.player import BingebasePlayer
        from resources.lib.auth import is_connected, start_authorization

        log('Bingebase service starting')
        if BASE_URL != DEFAULT_BASE_URL:
            log('Using the server {} (BINGEBASE_BASE_URL)'.format(BASE_URL))
        self.log_sync_interval(always=True)

        self._start_time = time.time()
        # Capture token BEFORE the monitor exists. Kodi fires onSettingsChanged
        # during startup as addon settings load; if `_last_known_token` is still
        # the '' init value when that callback runs, check_token_changed thinks
        # the token just changed and triggers a duplicate startup sync.
        self._last_known_token = get_setting('access_token')
        self.monitor = BingebaseMonitor(self)
        self.reload_api()
        self._make_queue()

        if not is_connected():
            log('Not connected — showing authorization dialog')
            start_authorization()
            reload_addon()
            self._last_known_token = get_setting('access_token')
            self.reload_api()

        if self.api:
            self.player = BingebasePlayer(self.api, self.queue)
        else:
            self.player = BingebasePlayer(api=None, queue=self.queue)
            log('Not connected — scrobbling disabled')

        # Plays saved while Bingebase was out of reach: try them all now.
        if self.api and self.queue.pending():
            self.queue.kick(force=True)

        if get_setting_bool('sync_on_startup') and self.api:
            self._do_sync()

        sync_check = 0
        while not self.monitor.abortRequested():
            self.player.update_time()
            self._tick_queue()

            if self._sync_requested:
                self._sync_requested = False
                self._do_sync()

            sync_check += 5
            if sync_check >= POLL_INTERVAL:
                sync_check = 0
                if self._should_scheduled_sync():
                    self._do_sync()

            if self.monitor.waitForAbort(5):
                break

        log('Bingebase service stopped')


def _queue_notify(kind, entry):
    if kind == 'auth':
        # Always shown: without it, plays would wait silently.
        notify(localize(32050), icon=xbmcgui.NOTIFICATION_WARNING, time=6000)
        return
    if not get_setting_bool('scrobble_notify'):
        return
    title = entry.get('title') or ''
    if kind == 'sent' and not entry.get('attempts'):
        notify(localize(32040).format(title))
    elif kind == 'saved':
        notify(localize(32049).format(title))


def run_action(action):
    """A settings button (Authorize, Disconnect, Sync now, Send everything
    again). Returns False for
    an unknown action."""
    if action == 'authorize':
        from resources.lib.auth import start_authorization
        start_authorization()
        return True

    if action == 'disconnect':
        from resources.lib.auth import disconnect
        disconnect()
        return True

    if action == 'sync_now':
        from resources.lib.auth import is_connected
        if is_connected():
            from resources.lib.api import BingebaseAPI
            from resources.lib.sync import do_sync
            do_sync(BingebaseAPI())
        else:
            notify('Not connected to Bingebase')
        return True

    if action == 'full_resync':
        full_resync()
        return True

    return False


def full_resync():
    """Settings button "Send everything again": one full sync on the
    connection the add-on already has. Asks first, shows progress in the
    corner, ends with the counts."""
    import xbmcgui
    from resources.lib.auth import is_connected
    if not is_connected():
        notify('Not connected to Bingebase')
        return
    dialog = xbmcgui.Dialog()
    if not dialog.yesno(localize(32052), localize(32053)):
        return

    from resources.lib.api import BingebaseAPI
    from resources.lib.sync import do_sync, full_summary_lines
    bar = xbmcgui.DialogProgressBG()
    bar.create(localize(32052), localize(32054))

    def progress(sent, total):
        bar.update(int(sent * 100 / total) if total else 100, localize(32052),
                   localize(32055).format(sent, total))

    try:
        summary = do_sync(BingebaseAPI(), full=True, progress=progress)
    finally:
        bar.close()
    if summary is not None:
        dialog.ok(localize(32052), '[CR]'.join(full_summary_lines(summary)))


def script_main():
    """The script entry (default.py): settings.xml's RunScript(script.bingebase,
    <action>) lands here. Started without an action (Program add-ons), it
    opens the settings."""
    if len(sys.argv) > 1 and run_action(sys.argv[1]):
        return
    import xbmcaddon
    xbmcaddon.Addon().openSettings()


def main():
    # The service entry (service.py). Before 1.1.1 the settings buttons ran
    # this file too, with an action; that still works.
    if len(sys.argv) > 1 and run_action(sys.argv[1]):
        return

    service = BingebaseService()
    service.run()
