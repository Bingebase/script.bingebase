"""Is the video playing now coming from a Plex, Jellyfin or Emby add-on?

Used only when "Skip plays from Plex, Jellyfin and Emby add-ons" is on (off by
default): people who also connect that server to Bingebase get the play from
the server, so this add-on leaves it alone.

What can be told apart (sources read 2026-12-11):
- Add-on mode library items: the Kodi library stores a plugin:// path
  (PlexKodiConnect, Jellyfin for Kodi, Emby for Kodi) or the local proxy of
  Emby for Kodi Next Gen (127.0.0.1:57342) / old Emby for Kodi (127.0.0.1:57578).
- Streams from the server: a Plex URL carries X-Plex-Token, a Jellyfin or Emby
  URL is /Videos/<id>/stream (or an HLS playlist) with its token or session.
- Plays started inside JellyCon, EmbyCon, Composite or PlexMod: the item path
  is their plugin:// URL (Kodi 20 and later), or the stream is a server URL.
- Jellyfin for Kodi (both modes), JellyCon and EmbyCon set a Home window
  property while they play.
- Native ("direct paths") mode of PlexKodiConnect and Emby: the library holds
  the real file path, nothing in Kodi says where it came from. Their own
  databases do (plex.db, emby_<server>.db, emby.db, jellyfin.db): the item is
  looked up there read-only, and only while that add-on is enabled (a
  database left behind by a removed add-on must not cause a skip).

What cannot: a server's file played as a plain local or network file without
the add-on (Composite or PlexMod playing a direct path, a library built by
Kodi's own scanner from the same share). Those count as ordinary Kodi plays.
"""
import glob
import os
import re
import sqlite3
from urllib.parse import urlsplit

# Add-on id -> name shown in the log.
ADDONS = {
    'plugin.video.plexkodiconnect': 'PlexKodiConnect',
    'plugin.video.jellyfin': 'Jellyfin for Kodi',
    'plugin.video.emby': 'Emby for Kodi',
    'plugin.service.emby-next-gen': 'Emby for Kodi Next Gen',
    'plugin.video.emby-next-gen': 'Emby for Kodi Next Gen',
    'plugin.video.embycon': 'EmbyCon',
    'plugin.video.jellycon': 'JellyCon',
    'plugin.video.composite_for_plex': 'Composite',
    'plugin.video.plexmod': 'PlexMod',
    'script.plexmod': 'PlexMod',
}
# Sub add-ons whose ids extend a main one (plugin.video.plexkodiconnect.movies).
SUB_ADDON_PREFIXES = ('plugin.video.plexkodiconnect.', 'plugin.video.emby.')

# Local proxies Emby add-ons write into the library in add-on mode.
EMBY_NEXT_GEN_PORT = 57342
EMBY_LEGACY_PORT = 57578

# Home window properties set while an add-on plays one of its items.
WINDOW_PROPERTIES = {
    'jellyfin_playing_id': 'Jellyfin for Kodi',
    'plugin.video.jellycon-now_playing': 'JellyCon',
    'plugin.video.embycon-currently_playing_id': 'EmbyCon',
}

JELLYFIN_EMBY_STREAM = re.compile(
    r'/(?:emby/)?videos/[0-9a-z-]+/(?:stream|master\.m3u8|main\.m3u8|live\.m3u8)', re.IGNORECASE)
JELLYFIN_EMBY_MARKERS = ('api_key=', 'apikey=', 'x-emby-token=', 'mediasourceid=', 'playsessionid=')


def _plugin_addon(path):
    """The add-on id of a plugin:// path when it is one of ours to skip."""
    if not path or not path.lower().startswith('plugin://'):
        return None
    addon_id = path[len('plugin://'):].split('/', 1)[0].split('?', 1)[0].lower()
    if addon_id in ADDONS:
        return addon_id
    for prefix in SUB_ADDON_PREFIXES:
        if addon_id.startswith(prefix):
            return prefix.rstrip('.')
    return None


def _emby_proxy(path):
    if not path:
        return None
    lowered = path.lower()
    if lowered.startswith('/emby_addon_mode/'):
        return 'Emby for Kodi Next Gen'
    try:
        parts = urlsplit(path.split('|', 1)[0])
        port = parts.port
    except ValueError:
        return None
    if parts.hostname not in ('127.0.0.1', 'localhost'):
        return None
    if port == EMBY_NEXT_GEN_PORT and parts.scheme in ('http', 'https', 'dav', 'davs'):
        return 'Emby for Kodi Next Gen'
    if port == EMBY_LEGACY_PORT and parts.path.lower().startswith('/emby/kodi/'):
        return 'Emby for Kodi'
    return None


def _server_stream(url):
    if not url:
        return None
    lowered = url.lower()
    if not lowered.startswith(('http://', 'https://')):
        return None
    if 'x-plex-product=plexkodiconnect' in lowered:
        return 'PlexKodiConnect'
    if 'x-plex-token=' in lowered:
        return 'a Plex add-on'
    if JELLYFIN_EMBY_STREAM.search(lowered) and any(m in lowered for m in JELLYFIN_EMBY_MARKERS):
        return 'a Jellyfin or Emby add-on'
    return None


def match(library_paths=(), playing_file='', item_path='', window_properties=None):
    """Decide from what Kodi reports. Returns (source name, reason) or
    (None, None). Pure: the table of cases is tested without Kodi."""
    for path in [item_path] + list(library_paths):
        addon_id = _plugin_addon(path)
        if addon_id:
            return ADDONS[addon_id], 'path {}'.format(path.split('?', 1)[0])
    for path in [playing_file] + list(library_paths):
        name = _emby_proxy(path)
        if name:
            return name, 'local proxy path'
    addon_id = _plugin_addon(playing_file)
    if addon_id:
        return ADDONS[addon_id], 'playing path'
    name = _server_stream(playing_file)
    if name:
        return name, 'server stream URL'
    for key, name in WINDOW_PROPERTIES.items():
        if (window_properties or {}).get(key):
            return name, 'window property {}'.format(key)
    return None, None


# -- Native mode: the add-ons' own databases -----------------------------

def _query(path, sql, args):
    if not os.path.isfile(path):
        return False
    uri = 'file:{}?mode=ro'.format(path.replace('?', '%3f').replace('#', '%23'))
    try:
        connection = sqlite3.connect(uri, uri=True, timeout=1)
        try:
            return connection.execute(sql, args).fetchone() is not None
        finally:
            connection.close()
    except sqlite3.Error:
        # Locked, another schema, not a database: no skip.
        return False


def database_match(database_folder, media_type, kodi_id, enabled):
    """The add-on whose database maps this Kodi library item, if any.
    `enabled(addon_id)` says whether an add-on is installed and enabled."""
    if media_type not in ('movie', 'episode') or not kodi_id or kodi_id < 0:
        return None
    table = media_type
    if enabled('plugin.video.plexkodiconnect'):
        if _query(os.path.join(database_folder, 'plex.db'),
                  'SELECT 1 FROM {} WHERE kodi_id = ? LIMIT 1'.format(table), (kodi_id,)):
            return 'PlexKodiConnect'
    if enabled('plugin.video.jellyfin'):
        if _query(os.path.join(database_folder, 'jellyfin.db'),
                  'SELECT 1 FROM jellyfin WHERE kodi_id = ? AND lower(media_type) = ? LIMIT 1',
                  (kodi_id, media_type)):
            return 'Jellyfin for Kodi'
    if enabled('plugin.service.emby-next-gen') or enabled('plugin.video.emby-next-gen'):
        for path in sorted(glob.glob(os.path.join(database_folder, 'emby_*.db'))):
            if _query(path, 'SELECT 1 FROM {} WHERE KodiId = ? LIMIT 1'.format(table.capitalize()), (kodi_id,)):
                return 'Emby for Kodi Next Gen'
    if enabled('plugin.video.emby'):
        if _query(os.path.join(database_folder, 'emby.db'),
                  'SELECT 1 FROM emby WHERE kodi_id = ? AND lower(media_type) = ? LIMIT 1',
                  (kodi_id, media_type)):
            return 'Emby for Kodi'
    return None


def any_enabled(enabled):
    return any(enabled(addon_id) for addon_id in ADDONS)


# -- Reading Kodi ----------------------------------------------------------

def _window_properties():
    import xbmc
    return {key: xbmc.getInfoLabel('Window(Home).Property({})'.format(key)) for key in WINDOW_PROPERTIES}


def _enabled(addon_id):
    import xbmc
    return bool(xbmc.getCondVisibility('System.AddonIsEnabled({})'.format(addon_id)))


def _library_file(media_type, dbid):
    from resources.lib.utils import jsonrpc
    if not dbid or dbid < 0:
        return ''
    if media_type == 'movie':
        result = jsonrpc('VideoLibrary.GetMovieDetails', {'movieid': dbid, 'properties': ['file']})
        return ((result or {}).get('moviedetails') or {}).get('file', '')
    if media_type == 'episode':
        result = jsonrpc('VideoLibrary.GetEpisodeDetails', {'episodeid': dbid, 'properties': ['file']})
        return ((result or {}).get('episodedetails') or {}).get('file', '')
    return ''


def detect(player, info_tag, media_type):
    """(source name, reason) for the item `player` plays now, or (None, None).
    Never raises: anything Kodi cannot answer counts as no match."""
    import xbmcvfs
    if not any_enabled(_enabled):
        # None of these add-ons is installed: nothing can come from them.
        return None, None
    library_paths = []
    playing_file = item_path = ''
    dbid = -1
    try:
        dbid = info_tag.getDbId()
    except (RuntimeError, AttributeError):
        pass
    for getter in (lambda: info_tag.getFilenameAndPath(), lambda: _library_file(media_type, dbid)):
        try:
            value = getter()
            if value:
                library_paths.append(value)
        except (RuntimeError, AttributeError, ValueError, TypeError):
            pass
    try:
        playing_file = player.getPlayingFile()
    except RuntimeError:
        pass
    try:
        item_path = player.getPlayingItem().getPath()  # Kodi 20 and later
    except (RuntimeError, AttributeError):
        pass
    name, reason = match(library_paths, playing_file, item_path, _window_properties())
    if name:
        return name, reason
    database = xbmcvfs.translatePath('special://database/')
    hit = database_match(database, media_type, dbid, _enabled)
    if hit:
        return hit, 'item is in its database'
    return None, None


def detect_late():
    """Window properties only, for the checks while playing: the add-ons set
    them in their own playback callbacks, which may run after ours."""
    if not any_enabled(_enabled):
        return None, None
    return match(window_properties=_window_properties())
