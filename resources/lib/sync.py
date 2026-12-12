import calendar
import time
import traceback

# Cap items per import POST. Large first-syncs were timing out as a single
# request — chunking keeps individual requests inside urlopen's 120s budget.
IMPORT_CHUNK_SIZE = 500

from resources.lib.utils import (
    get_setting, get_setting_bool, set_setting, jsonrpc,
    get_show_uniqueids_by_tvshowid, localize, log, log_error, notify
)

# Where Bingebase lists the titles it could not match, by name.
UNMATCHED_PAGE = 'bingebase.com/integrations/kodi'

# Bingebase takes an import at once and works through it in the background; its
# answer then carries a batch_id. The waits (seconds) between asking how the
# batches of a sync stand, and a bound on the whole wait including the asking.
STATUS_WAITS = (2, 3, 5, 5, 5, 5)
STATUS_MAX_SECONDS = 30
# A batch Bingebase is still working on.
IN_FLIGHT = ('queued', 'running')


def _wait(seconds):
    """Waits in the sync's own thread (the service loop or a settings
    button's script, never Kodi's UI thread) without holding up Kodi's
    shutdown. True when Kodi is closing."""
    import xbmc
    return xbmc.Monitor().waitForAbort(seconds)


_clock = time.monotonic


def _to_kodi_datetime(iso_string):
    """Convert ISO 8601 (e.g. '2025-08-08T18:53:08Z') to Kodi format in
    LOCAL time (e.g. '2025-08-08 20:53:08' for UTC+2). Kodi stores
    lastplayed in local time with no timezone marker, so feeding it a
    raw UTC string causes lastplayed comparisons and exports to drift
    by the user's UTC offset."""
    try:
        t = time.strptime(iso_string, '%Y-%m-%dT%H:%M:%SZ')
        epoch = calendar.timegm(t)
    except ValueError:
        # Already naive/local — assume local epoch.
        t = time.strptime(iso_string, '%Y-%m-%dT%H:%M:%S')
        epoch = time.mktime(t)
    return time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(epoch))


def _kodi_datetime_to_utc(kodi_string):
    """Convert Kodi's lastplayed (local wall time with no zone, e.g.
    '2026-12-06 10:49:00') to UTC ISO 8601 with a 'Z' (e.g.
    '2026-12-06T03:49:00Z' for UTC+7), so Bingebase never has to guess the
    zone. Up to 1.1.0 the raw local value was sent and the server read it as
    UTC, which put synced watches off by the user's UTC offset. strptime
    leaves tm_isdst at -1, so mktime applies the offset (DST included) that
    the local zone had on that date, not today's. Anything else is sent as
    it came (an empty value stays empty)."""
    if not kodi_string:
        return kodi_string
    try:
        t = time.strptime(kodi_string, '%Y-%m-%d %H:%M:%S')
        epoch = time.mktime(t)
    except (ValueError, OverflowError):
        return kodi_string
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(epoch))


def _watched_filter(since_iso=None):
    """Build VideoLibrary filter. Optionally narrow to items played after since_iso
    (ISO 8601, e.g. '2026-05-09T18:46:43Z'). When since_iso is None, returns the
    full 'playcount > 0' filter (initial sync)."""
    played = {'field': 'playcount', 'operator': 'greaterthan', 'value': '0'}
    if not since_iso:
        return played
    return {
        'and': [
            played,
            {
                'field': 'lastplayed',
                'operator': 'greaterthan',
                'value': _to_kodi_datetime(since_iso),
            },
        ]
    }


def get_watched_movies(since_iso=None):
    result = jsonrpc('VideoLibrary.GetMovies', {
        'filter': _watched_filter(since_iso),
        'properties': ['title', 'year', 'playcount', 'lastplayed', 'uniqueid'],
    })
    if result and 'movies' in result:
        return result['movies']
    return []


def get_watched_episodes(since_iso=None):
    result = jsonrpc('VideoLibrary.GetEpisodes', {
        'filter': _watched_filter(since_iso),
        'properties': ['title', 'showtitle', 'season', 'episode', 'playcount', 'lastplayed', 'uniqueid', 'tvshowid'],
    })
    if result and 'episodes' in result:
        return result['episodes']
    return []


def get_all_movies():
    result = jsonrpc('VideoLibrary.GetMovies', {
        'properties': ['title', 'year', 'playcount', 'uniqueid'],
    })
    if result and 'movies' in result:
        return result['movies']
    return []


def get_all_episodes():
    result = jsonrpc('VideoLibrary.GetEpisodes', {
        'properties': ['title', 'showtitle', 'season', 'episode', 'playcount', 'uniqueid'],
    })
    if result and 'episodes' in result:
        return result['episodes']
    return []


def _format_movie_for_import(movie):
    return {
        'title': movie.get('title', ''),
        'year': movie.get('year', 0),
        'playcount': movie.get('playcount', 1),
        'lastplayed': _kodi_datetime_to_utc(movie.get('lastplayed', '')),
        'uniqueIds': movie.get('uniqueid', {}),
    }


def _format_episode_for_import(episode, show_uids_cache):
    # Look up show-level IDs, using cache to avoid repeated JSON-RPC calls
    tvshowid = episode.get('tvshowid')
    if tvshowid and tvshowid not in show_uids_cache:
        show_uids_cache[tvshowid] = get_show_uniqueids_by_tvshowid(tvshowid)
    show_uids = show_uids_cache.get(tvshowid, {})

    return {
        'title': episode.get('title', ''),
        'tvShowTitle': episode.get('showtitle', ''),
        'season': episode.get('season', 0),
        'episode': episode.get('episode', 0),
        'playcount': episode.get('playcount', 1),
        'lastplayed': _kodi_datetime_to_utc(episode.get('lastplayed', '')),
        'uniqueIds': episode.get('uniqueid', {}),
        'showUniqueIds': {
            'tmdb': show_uids.get('tmdb', ''),
            'tvdb': show_uids.get('tvdb', ''),
            'imdb': show_uids.get('imdb', ''),
        },
    }


def _chunk(items, size):
    for i in range(0, len(items), size):
        yield items[i:i + size]


def count_unmatched(answer):
    """How many items of one import request Bingebase found no title for.
    The answer carries unmatched: {movies, episodes} (items without a title)
    and errors, one line per item that was not taken: those and the ones that
    failed. The larger of the two is the count the Kodi page lists. An answer
    without either (an older server, an empty body) counts as none."""
    if not isinstance(answer, dict):
        return 0
    counted = 0
    unmatched = answer.get('unmatched')
    if isinstance(unmatched, dict):
        for kind in ('movies', 'episodes'):
            value = unmatched.get(kind)
            if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                counted += value
    errors = answer.get('errors')
    listed = len(errors) if isinstance(errors, list) else 0
    # The status call gives the number of those lines, without their titles.
    error_count = answer.get('error_count')
    if isinstance(error_count, int) and not isinstance(error_count, bool) and error_count > listed:
        listed = error_count
    return max(counted, listed)


def _batch_id(answer):
    """The batch an import answer was taken as, or None (an older server
    that did the work in the request and answered with the counts)."""
    if isinstance(answer, dict) and answer.get('queued') is True:
        batch_id = answer.get('batch_id')
        if isinstance(batch_id, str) and batch_id:
            return batch_id
    return None


def wait_for_batches(api, batch_ids, waits=STATUS_WAITS):
    """Asks Bingebase how the batches of one sync stand, with short waits,
    until all are done or the waits run out. Returns (not matched in the done
    batches, whether all of them are done). A batch that failed, was
    cancelled, or could not be asked about is not done."""
    pending = list(dict.fromkeys(batch_ids))
    unmatched = 0
    complete = True
    started = _clock()
    for seconds in waits:
        if not pending or _clock() - started + seconds > STATUS_MAX_SECONDS:
            break
        if _wait(seconds):
            break
        still = []
        for batch_id in pending:
            status = api.import_status(batch_id)
            state = status.get('state') if isinstance(status, dict) else None
            if state == 'done':
                unmatched += count_unmatched(status)
            elif state in IN_FLIGHT:
                still.append(batch_id)
            else:
                log('Sync: a batch ended {} on Bingebase'.format(state or 'unknown'))
                complete = False
        pending = still
    return unmatched, complete and not pending


def import_kodi_to_bingebase(api, since=None, progress=None):
    """Sends Kodi's watched movies and episodes (all of them without since).
    Returns (movies sent, episodes sent, not matched on Bingebase, whether
    Bingebase was still working on some of them when the add-on stopped
    waiting). The not-matched count is summed over every batch of the sync:
    from the answers of an older server, from the status call when the answer
    carries a batch_id."""
    movies = get_watched_movies(since)
    episodes = get_watched_episodes(since)

    formatted_movies = [_format_movie_for_import(m) for m in movies]
    show_uids_cache = {}
    formatted_episodes = [_format_episode_for_import(e, show_uids_cache) for e in episodes]

    if not formatted_movies and not formatted_episodes:
        return 0, 0, 0, False

    total = len(formatted_movies) + len(formatted_episodes)
    sent = 0
    unmatched = 0
    batch_ids = []

    def take(answer):
        batch_id = _batch_id(answer)
        if batch_id:
            batch_ids.append(batch_id)
            return 0
        return count_unmatched(answer)

    for batch in _chunk(formatted_movies, IMPORT_CHUNK_SIZE):
        unmatched += take(api.import_history(batch, []))
        sent += len(batch)
        if progress:
            progress(sent, total)
    for batch in _chunk(formatted_episodes, IMPORT_CHUNK_SIZE):
        unmatched += take(api.import_history([], batch))
        sent += len(batch)
        if progress:
            progress(sent, total)

    pending = False
    if batch_ids:
        counted, complete = wait_for_batches(api, batch_ids)
        unmatched += counted
        pending = not complete

    return len(formatted_movies), len(formatted_episodes), unmatched, pending


def _extract_uniqueids(item):
    """Extract unique IDs from a Bingebase item, handling both formats:
    - Nested: {"uniqueIds": {"tmdb": "123"}}
    - Flat: {"tmdb_id": "123"}
    """
    uids = item.get('uniqueIds', {})
    if uids:
        return uids
    # Flat format from API
    result = {}
    for key_suffix, id_type in [('tmdb_id', 'tmdb'), ('tvdb_id', 'tvdb'), ('imdb_id', 'imdb')]:
        val = item.get(key_suffix, '')
        if val:
            result[id_type] = str(val)
    return result


def _find_kodi_item(kodi_items, uniqueids):
    for item in kodi_items:
        kodi_uids = item.get('uniqueid', {})
        for id_type in ('tmdb', 'tvdb', 'imdb'):
            bingebase_id = str(uniqueids.get(id_type, ''))
            kodi_id = str(kodi_uids.get(id_type, ''))
            if bingebase_id and kodi_id and bingebase_id == kodi_id:
                return item
    return None


def export_bingebase_to_kodi(api, since=None):
    data = api.export_history(since=since)

    if not data:
        return 0

    bb_movies = data.get('movies', [])
    bb_episodes = data.get('episodes', [])
    kodi_movies = get_all_movies()
    kodi_episodes = get_all_episodes()
    marked_count = 0

    for movie in bb_movies:
        uids = _extract_uniqueids(movie)
        match = _find_kodi_item(kodi_movies, uids)
        if match and match.get('playcount', 0) == 0:
            params = {
                'movieid': match['movieid'],
                'playcount': 1,
            }
            watched_at = movie.get('watched_at', '')
            if watched_at:
                params['lastplayed'] = _to_kodi_datetime(watched_at)
            jsonrpc('VideoLibrary.SetMovieDetails', params)
            marked_count += 1

    for episode in bb_episodes:
        uids = _extract_uniqueids(episode)
        match = _find_kodi_item(kodi_episodes, uids)
        if match and match.get('playcount', 0) == 0:
            params = {
                'episodeid': match['episodeid'],
                'playcount': 1,
            }
            watched_at = episode.get('watched_at', '')
            if watched_at:
                params['lastplayed'] = _to_kodi_datetime(watched_at)
            jsonrpc('VideoLibrary.SetEpisodeDetails', params)
            marked_count += 1

    return marked_count


def do_sync(api, full=False, progress=None):
    """One sync in the directions the settings allow. full=True ignores the
    time of the last sync: every watched item in Kodi is sent again and every
    Bingebase watch is read again, without pairing again. Bingebase keeps one
    watch per item for a sync, so a full run adds no duplicates.

    Returns a summary dict (movies, episodes, unmatched, pending, marked), or
    None when the sync failed. pending: Bingebase was still working on what
    was sent when the add-on stopped waiting."""
    try:
        # Snapshot last-sync BEFORE either direction runs so import and export
        # see the same cutoff. Saved only on full success below.
        last_sync = None if full else _get_last_sync_timestamp()
        summary = {'movies': 0, 'episodes': 0, 'unmatched': 0, 'pending': False, 'marked': 0}

        if get_setting_bool('sync_kodi_to_bingebase'):
            movies, episodes, unmatched, pending = import_kodi_to_bingebase(api, since=last_sync, progress=progress)
            summary.update(movies=movies, episodes=episodes, unmatched=unmatched, pending=pending)
            if movies or episodes:
                notify('Kodi -> Bingebase: {} movies, {} episodes'.format(movies, episodes))
            if pending:
                log('Sync: Bingebase is still working on the items sent')
                notify(localize(32058), time=8000)
            elif unmatched:
                # Counts only: titles never go to the log.
                log('Sync: {} items not matched on Bingebase'.format(unmatched))
                notify(localize(32051).format(unmatched, UNMATCHED_PAGE), time=8000)

        if get_setting_bool('sync_bingebase_to_kodi'):
            marked = export_bingebase_to_kodi(api, since=last_sync)
            summary['marked'] = marked
            if marked:
                notify('Bingebase -> Kodi: marked {}'.format(marked))

        _save_last_sync_timestamp()
        return summary

    except Exception as e:
        log_error('Sync failed: {}: {}'.format(type(e).__name__, e))
        log_error(traceback.format_exc())
        import xbmcgui
        notify('Sync failed', icon=xbmcgui.NOTIFICATION_ERROR)
        return None


def full_summary_lines(summary):
    """The lines of the dialog that ends "Send everything again"."""
    lines = [localize(32056).format(summary['movies'], summary['episodes'])]
    if summary.get('pending'):
        lines.append(localize(32058))
    elif summary['unmatched']:
        lines.append(localize(32051).format(summary['unmatched'], UNMATCHED_PAGE))
    if summary['marked']:
        lines.append(localize(32057).format(summary['marked']))
    return lines


def _get_last_sync_timestamp():
    ts = get_setting('last_sync_timestamp')
    return ts if ts else None


def _save_last_sync_timestamp():
    ts = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
    set_setting('last_sync_timestamp', ts)
