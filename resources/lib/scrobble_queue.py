"""Scrobbles that could not be delivered yet, kept on disk until Bingebase takes them.

Every finished play is written here first and then sent, so a play survives a
network outage, a server error or Kodi being switched off right after the end
credits. Each entry keeps the time the play finished (UTC), which goes to the
server as `watchedAt` so the play is recorded when it happened, not when it
was delivered.

Outcomes of one delivery:
- 2xx: delivered, the entry goes.
- network error, timeout, 5xx, 403, 408, 425, 429: kept, retried later with
  backoff (also at service start and right after any successful call).
- 401: the webhook token is no longer valid (connection removed or replaced).
  The queue stops and keeps every entry until the add-on is paired again.
- any other 4xx: the server rejects this entry itself; it is dropped.

Only the background service uses the queue (one process), so a lock in memory
is enough. The file is replaced atomically (temp file, fsync, rename): a crash
mid-write leaves the previous file as it was.

Live "Now Playing" events never come here: they are stale by nature.
"""
import hashlib
import json
import os
import socket
import threading
import time
import uuid
from http.client import HTTPException
from urllib.error import HTTPError, URLError

FILE_NAME = 'scrobble_queue.json'
MAX_ENTRIES = 200
MAX_AGE_SECONDS = 30 * 24 * 3600
# Seconds to wait after the 1st, 2nd, ... failed try; the last one repeats.
BACKOFF_SECONDS = (120, 300, 600, 900, 1800, 3600)
# A clock before this is a box that has not synced its time yet (no RTC).
MIN_SANE_EPOCH = 1735689600  # 2025-01-01T00:00:00Z

OK = 'ok'
RETRY = 'retry'
DROP = 'drop'
AUTH = 'auth'

# 4xx codes that are not about the entry itself: a proxy or firewall in the
# way (403), a timeout (408), too early / too many requests (425, 429).
RETRY_4XX = (403, 408, 425, 429)


def classify(error):
    """What to do with an entry after a delivery attempt raised `error`
    (None means the call succeeded)."""
    if error is None:
        return OK
    if isinstance(error, HTTPError):
        code = error.code
        if code == 401:
            return AUTH
        if code >= 500 or code in RETRY_4XX:
            return RETRY
        if 400 <= code < 500:
            return DROP
        return RETRY
    if isinstance(error, (URLError, socket.timeout, OSError, HTTPException)):
        return RETRY
    # Anything unexpected: keep the play rather than lose it.
    return RETRY


def utc_iso(epoch):
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(epoch))


def token_key(webhook_url):
    """A short fingerprint of the webhook URL (it holds the token), so the
    file never stores the token and a re-pair is noticed."""
    if not webhook_url:
        return ''
    return hashlib.sha256(webhook_url.encode('utf-8')).hexdigest()[:16]


def backoff_seconds(attempts):
    index = max(0, min(attempts, len(BACKOFF_SECONDS)) - 1)
    return BACKOFF_SECONDS[index]


class ScrobbleQueue:
    def __init__(self, folder, api=None, clock=time.time, log=None, notify=None):
        self.path = os.path.join(folder, FILE_NAME)
        self.api = api
        self.clock = clock
        self._log = log or (lambda message, error=False: None)
        # notify(kind, entry): kind is 'sent', 'saved' or 'auth'.
        self._notify = notify or (lambda kind, entry: None)
        self._lock = threading.RLock()
        self._flush_lock = threading.Lock()
        self._again = False
        self._again_force = False
        self._state = self._load()

    # -- storage ---------------------------------------------------------

    def _empty(self):
        return {'version': 1, 'authPausedFor': '', 'entries': []}

    def _load(self):
        try:
            with open(self.path, 'r', encoding='utf-8') as handle:
                state = json.load(handle)
            if not isinstance(state, dict) or not isinstance(state.get('entries'), list):
                raise ValueError('unexpected structure')
            state.setdefault('version', 1)
            state.setdefault('authPausedFor', '')
            return state
        except FileNotFoundError:
            return self._empty()
        except (OSError, ValueError) as e:
            # Keep the unreadable file for diagnosis, start again empty.
            self._log('Scrobble queue unreadable ({}), starting empty'.format(e), True)
            try:
                os.replace(self.path, self.path + '.corrupt')
            except OSError:
                pass
            return self._empty()

    def _save(self):
        folder = os.path.dirname(self.path)
        if folder and not os.path.isdir(folder):
            os.makedirs(folder, exist_ok=True)
        temp = self.path + '.tmp'
        with open(temp, 'w', encoding='utf-8') as handle:
            json.dump(self._state, handle, separators=(',', ':'))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, self.path)

    def _save_quietly(self):
        try:
            self._save()
        except OSError as e:
            self._log('Could not save the scrobble queue: {}'.format(e), True)

    # -- entries ---------------------------------------------------------

    def entries(self):
        with self._lock:
            return [dict(entry) for entry in self._state['entries']]

    def pending(self):
        with self._lock:
            return len(self._state['entries'])

    def is_paused(self):
        with self._lock:
            paused = self._state.get('authPausedFor') or ''
        if not paused:
            return False
        url = getattr(self.api, 'webhook_url', '') if self.api else ''
        return paused == token_key(url)

    def next_due(self):
        """Epoch of the earliest retry, or None when nothing waits."""
        with self._lock:
            entries = self._state['entries']
            if not entries:
                return None
            return min(entry.get('nextAttempt', 0) for entry in entries)

    def add(self, payload, title='', finished_at=None):
        """Store one finished play. `finished_at` is the epoch the play ended
        (default: now). Returns the stored entry."""
        now = self.clock()
        finished = now if finished_at is None else finished_at
        payload = dict(payload)
        if finished >= MIN_SANE_EPOCH:
            payload['watchedAt'] = utc_iso(finished)
            watched_epoch = finished
        else:
            # The box's clock is not set yet: no play time to send, the
            # server falls back to the delivery time.
            payload.pop('watchedAt', None)
            watched_epoch = None
        entry = {
            'id': uuid.uuid4().hex,
            'title': title,
            'payload': payload,
            'watchedEpoch': watched_epoch,
            'attempts': 0,
            'nextAttempt': 0,
        }
        with self._lock:
            self._state['entries'].append(entry)
            self._prune(now)
            self._save_quietly()
        return dict(entry)

    def _prune(self, now):
        """Drop entries past the age limit and the oldest beyond the cap.
        Returns how many went."""
        entries = self._state['entries']
        before = len(entries)
        kept = []
        for entry in entries:
            watched = entry.get('watchedEpoch')
            if watched is None and now >= MIN_SANE_EPOCH:
                # Added while the clock was unset: age it from now on.
                entry['watchedEpoch'] = watched = now
            if watched is not None and now >= MIN_SANE_EPOCH and now - watched > MAX_AGE_SECONDS:
                self._log('Dropping a saved play older than 30 days: {}'.format(entry.get('title', '')))
                continue
            kept.append(entry)
        if len(kept) > MAX_ENTRIES:
            kept.sort(key=lambda e: e.get('watchedEpoch') or 0)
            dropped = len(kept) - MAX_ENTRIES
            self._log('Scrobble queue full, dropping the {} oldest'.format(dropped))
            kept = kept[dropped:]
        self._state['entries'] = kept
        return before - len(kept)

    def _remove(self, entry_id):
        self._state['entries'] = [e for e in self._state['entries'] if e['id'] != entry_id]

    def _find(self, entry_id):
        for entry in self._state['entries']:
            if entry['id'] == entry_id:
                return entry
        return None

    # -- delivery --------------------------------------------------------

    def kick(self, force=False):
        """Flush in a background thread (never on the player's thread)."""
        thread = threading.Thread(target=self.flush, kwargs={'force': force}, daemon=True)
        thread.start()
        return thread

    def flush(self, force=False):
        """Send what is due (everything when `force`). Returns a dict of counts,
        or None when another flush was running (it runs again afterwards)."""
        if not self._flush_lock.acquire(blocking=False):
            with self._lock:
                self._again = True
                self._again_force = self._again_force or force
            return None
        try:
            totals = {OK: 0, RETRY: 0, DROP: 0, AUTH: 0}
            while True:
                result = self._flush_once(force)
                for key in totals:
                    totals[key] += result.get(key, 0)
                with self._lock:
                    if not self._again:
                        return totals
                    force = self._again_force
                    self._again = False
                    self._again_force = False
        finally:
            self._flush_lock.release()

    def _flush_once(self, force):
        counts = {OK: 0, RETRY: 0, DROP: 0, AUTH: 0}
        now = self.clock()
        with self._lock:
            if self._prune(now):
                self._save_quietly()
            api = self.api
            url = getattr(api, 'webhook_url', '') if api else ''
            if not url or not self._state['entries']:
                return counts
            key = token_key(url)
            paused = self._state.get('authPausedFor') or ''
            if paused == key:
                return counts
            if paused:
                # Paired again since the 401: send everything now.
                self._state['authPausedFor'] = ''
                self._save_quietly()
                force = True
            order = sorted(self._state['entries'], key=lambda e: e.get('watchedEpoch') or 0)
            pending_ids = [e['id'] for e in order]

        while pending_ids:
            forced_from_start = force
            skipped = []
            for entry_id in pending_ids:
                with self._lock:
                    entry = self._find(entry_id)
                    if entry is None:
                        continue
                    if not force and entry.get('nextAttempt', 0) > now:
                        skipped.append(entry_id)
                        continue
                    payload = dict(entry['payload'])
                try:
                    api.deliver_scrobble(payload)
                    error = None
                except Exception as e:  # classified below, never raised
                    error = e
                outcome = classify(error)
                counts[outcome] += 1
                with self._lock:
                    entry = self._find(entry_id)
                    if entry is None:
                        continue
                    if outcome == OK:
                        self._sent(entry)
                        # The server is reachable: everything left is due now.
                        force = True
                    elif outcome == DROP:
                        self._remove(entry_id)
                        self._save_quietly()
                        self._log('Bingebase rejected a play ({}), dropping it: {}'.format(
                            getattr(error, 'code', error), entry.get('title', '')), True)
                    elif outcome == AUTH:
                        self._paused_by_401(entry, key)
                        return counts
                    else:
                        self._failed(entry, error)
                        # The server or the network is down: stop for now.
                        return counts
            # A success made everything due: go back for what this pass
            # skipped as not yet due.
            pending_ids = skipped if (force and not forced_from_start) else []
        return counts

    def _sent(self, entry):
        self._remove(entry['id'])
        self._save_quietly()
        late = ' (sent late, attempt {})'.format(entry['attempts'] + 1) if entry['attempts'] else ''
        self._log('Scrobbled: {}{}'.format(entry.get('title', ''), late))
        self._notify('sent', entry)

    def _paused_by_401(self, entry, key):
        self._state['authPausedFor'] = key
        self._save_quietly()
        self._log('Bingebase no longer accepts this connection (401); keeping {} saved plays '
                  'until the add-on is paired again'.format(len(self._state['entries'])), True)
        self._notify('auth', entry)

    def _failed(self, entry, error):
        first = entry['attempts'] == 0
        entry['attempts'] += 1
        retry_at = self.clock() + backoff_seconds(entry['attempts'])
        # The others were not tried this round: none is due before this one.
        for other in self._state['entries']:
            if other.get('nextAttempt', 0) < retry_at:
                other['nextAttempt'] = retry_at
        self._save_quietly()
        self._log('Could not send a play ({}), saved for later: {}'.format(error, entry.get('title', '')), True)
        if first:
            self._notify('saved', entry)
