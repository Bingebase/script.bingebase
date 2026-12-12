import json
import time
from http.client import HTTPException
from urllib.request import Request, urlopen
from urllib.parse import quote, urlencode
from urllib.error import URLError, HTTPError

from resources.lib.utils import get_setting, log, log_error, user_agent, BASE_URL

# Retry transient failures (network, 5xx). Import endpoint is idempotent
# server-side via total_watch_count dedup, so partial-progress retries
# don't double-write. Backoff keeps a thundering-herd impact low if
# the server is briefly overloaded mid-first-sync.
MAX_ATTEMPTS = 3
BACKOFF_SECONDS = (2, 5, 10)
# Not retried at once: Cloudflare's 524 means it stopped waiting for Bingebase,
# which may still be working on the request (a library sync it then finishes).
# A resend 2 seconds later would run beside the first copy. The call fails, and
# a sync is sent again at the next sync.
NO_RETRY_CODES = (524,)
# One scrobble try; a failed one waits in the scrobble queue instead.
SCROBBLE_TIMEOUT = 20
# One try at an import batch's status; a sync asks a few times at most.
STATUS_TIMEOUT = 10
HEADERS = {
    'Content-Type': 'application/json',
    'User-Agent': user_agent(),
}

# Called after any call Bingebase answered with success: proof the server is
# reachable, so the service sends what waits in the scrobble queue.
_success_listeners = []


def add_success_listener(callback):
    if callback not in _success_listeners:
        _success_listeners.append(callback)


def _succeeded():
    for callback in list(_success_listeners):
        try:
            callback()
        except Exception:
            log_error('Success listener failed')


class BingebaseAPI:
    def __init__(self):
        self.token = get_setting('access_token')
        self.webhook_url = get_setting('webhook_url')

    def _request(self, url, data=None, method=None, auth=True):
        headers = dict(HEADERS)
        if auth and self.token:
            headers['Authorization'] = 'Bearer {}'.format(self.token)

        body = json.dumps(data).encode('utf-8') if data is not None else None
        last_exc = None

        for attempt in range(MAX_ATTEMPTS):
            req = Request(url, data=body, headers=headers, method=method)
            try:
                response = urlopen(req, timeout=120)
                response_body = response.read().decode('utf-8')
                _succeeded()
                if response_body:
                    return json.loads(response_body)
                return None
            except HTTPError as e:
                last_exc = e
                # 4xx is a permanent error — don't retry.
                if 400 <= e.code < 500:
                    log_error('HTTP error {} (not retrying)'.format(e.code))
                    raise
                if e.code in NO_RETRY_CODES:
                    log_error('HTTP error {} (not retrying: the server may still be working on it)'.format(e.code))
                    raise
                log_error('HTTP error {} on attempt {}/{}'.format(e.code, attempt + 1, MAX_ATTEMPTS))
            except URLError as e:
                last_exc = e
                log_error('URL error on attempt {}/{}: {}'.format(attempt + 1, MAX_ATTEMPTS, e.reason))

            if attempt < MAX_ATTEMPTS - 1:
                delay = BACKOFF_SECONDS[attempt]
                log('Retrying in {}s'.format(delay))
                time.sleep(delay)

        raise last_exc

    def is_connected(self):
        return bool(self.token)

    def deliver_scrobble(self, payload):
        """One try at sending a finished play. Raises on any failure (the
        scrobble queue decides: retry later, drop, or wait for a re-pair).
        The webhook URL holds the token, so no Authorization header."""
        if not self.webhook_url:
            raise URLError('not connected')
        body = json.dumps(payload).encode('utf-8')
        req = Request(self.webhook_url, data=body, headers=dict(HEADERS))
        urlopen(req, timeout=SCROBBLE_TIMEOUT).read()

    def playback_event(self, payload):
        """Now Playing event (start/pause/resume/seek/progress/stop below the
        threshold). One short attempt: a lost live event is corrected by the
        next one, and a slow server must never stall the player."""
        if not self.webhook_url:
            return None
        body = json.dumps(payload).encode('utf-8')
        req = Request(self.webhook_url, data=body, headers=dict(HEADERS))
        try:
            urlopen(req, timeout=10).read()
        except (HTTPError, URLError, OSError, HTTPException) as e:
            log_error('Playback event failed: {}'.format(e))
            return None
        _succeeded()
        return None

    def import_history(self, movies, episodes):
        url = '{}/api/v1/kodi/import'.format(BASE_URL)
        payload = {'movies': movies, 'episodes': episodes}
        return self._request(url, data=payload)

    def import_status(self, batch_id):
        """How an import batch Bingebase took stands (GET
        /api/v1/kodi/import/<batch_id>): state and counts, no titles. One try;
        None on any failure, and the sync then points to the Bingebase Kodi
        page instead of waiting."""
        url = '{}/api/v1/kodi/import/{}'.format(BASE_URL, quote(str(batch_id), safe=''))
        headers = dict(HEADERS)
        if self.token:
            headers['Authorization'] = 'Bearer {}'.format(self.token)
        try:
            response = urlopen(Request(url, headers=headers), timeout=STATUS_TIMEOUT)
            body = response.read().decode('utf-8')
            return json.loads(body) if body else None
        except (HTTPError, URLError, OSError, HTTPException, ValueError) as e:
            log_error('Import status failed: {}'.format(e))
            return None

    def export_history(self, since=None):
        url = '{}/api/v1/kodi/export'.format(BASE_URL)
        if since:
            url += '?{}'.format(urlencode({'since': since}))
        return self._request(url)
