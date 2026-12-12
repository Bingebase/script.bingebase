import json
import os

import xbmc
import xbmcaddon
import xbmcgui
import xbmcvfs

ADDON = xbmcaddon.Addon()
ADDON_ID = ADDON.getAddonInfo('id')
ADDON_NAME = ADDON.getAddonInfo('name')

DEFAULT_BASE_URL = 'https://bingebase.com'


def _base_url():
    """The Bingebase server. Developer option: BINGEBASE_BASE_URL in Kodi's
    environment (e.g. http://127.0.0.1:3005 for a local server) replaces it,
    read only when set and only an http(s) address. Users never see it."""
    value = (os.environ.get('BINGEBASE_BASE_URL') or '').strip().rstrip('/')
    if value.startswith(('http://', 'https://')):
        return value
    return DEFAULT_BASE_URL


BASE_URL = _base_url()


def user_agent():
    """Sent on every call to Bingebase: the add-on's version and Kodi's, so a
    report can be traced to a version. It still starts with
    "Kodi/script.bingebase", the whole value before 1.2.0."""
    version = ADDON.getAddonInfo('version') or '0'
    kodi = (xbmc.getInfoLabel('System.BuildVersion') or '').split(' ')[0]
    if kodi:
        return 'Kodi/script.bingebase {} (Kodi {})'.format(version, kodi)
    return 'Kodi/script.bingebase {}'.format(version)


def get_setting(setting_id):
    return ADDON.getSetting(setting_id)


def get_setting_bool(setting_id):
    return ADDON.getSetting(setting_id).lower() == 'true'


def get_setting_int(setting_id):
    try:
        return int(ADDON.getSetting(setting_id))
    except (ValueError, TypeError):
        return 0


def localize(string_id):
    return ADDON.getLocalizedString(string_id)


def profile_folder():
    """The add-on's own data folder (special://profile/addon_data/...), as
    a real path."""
    return xbmcvfs.translatePath(ADDON.getAddonInfo('profile'))


def set_setting(setting_id, value):
    ADDON.setSetting(setting_id, str(value))


def log(message, level=xbmc.LOGINFO):
    xbmc.log('[{}] {}'.format(ADDON_ID, message), level=level)


def log_error(message):
    log(message, level=xbmc.LOGERROR)


def notify(message, icon=xbmcgui.NOTIFICATION_INFO, time=3000):
    xbmcgui.Dialog().notification(ADDON_NAME, message, icon, time)


def reload_addon():
    global ADDON
    ADDON = xbmcaddon.Addon()


# Sync interval: the stored value -> hours. Since 1.1.1 the menu stores
# "off", "6h", "12h" or "24h". Before, the menu showed raw label ids and stored
# "3" (the default) or "32030" to "32033", and every one of them ran as 24 hours
# (nobody could read the menu), so those keep meaning 24 hours: only a choice
# made in the fixed menu changes the interval.
SYNC_INTERVALS = {
    'off': 0,
    '6h': 6,
    '12h': 12,
    '24h': 24,
}


def get_sync_interval_hours():
    value = (get_setting('sync_interval') or '').strip()
    return SYNC_INTERVALS.get(value, 24)


def jsonrpc(method, params=None):
    request = {'jsonrpc': '2.0', 'method': method, 'id': 1}
    if params:
        request['params'] = params
    response = json.loads(xbmc.executeJSONRPC(json.dumps(request)))
    if 'error' in response:
        log_error('JSON-RPC error: {} {}'.format(method, response['error'].get('message', '')))
        return None
    return response.get('result')


def get_show_uniqueids_by_tvshowid(tvshowid):
    """Get a TV show's uniqueids by its tvshowid."""
    result = jsonrpc('VideoLibrary.GetTVShowDetails', {
        'tvshowid': tvshowid,
        'properties': ['uniqueid'],
    })
    if result and 'tvshowdetails' in result:
        return result['tvshowdetails'].get('uniqueid', {})
    return {}


def get_show_uniqueids(episode_db_id):
    """Get the parent TV show's uniqueids for an episode."""
    result = jsonrpc('VideoLibrary.GetEpisodeDetails', {
        'episodeid': episode_db_id,
        'properties': ['tvshowid'],
    })
    if not result or 'episodedetails' not in result:
        return {}

    tvshowid = result['episodedetails'].get('tvshowid')
    if not tvshowid:
        return {}

    return get_show_uniqueids_by_tvshowid(tvshowid)
