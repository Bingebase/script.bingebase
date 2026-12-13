"""Stand-ins for Kodi's Python modules, so the add-on's logic runs under plain
python3 (python3 -m unittest discover tests). Only what the tests touch."""
import sys
import types

SETTINGS = {}
NOTIFICATIONS = []
STRINGS = {
    32051: '{0} not matched on Bingebase. See {1}',
    32056: 'Sent to Bingebase. Movies: {0}, episodes: {1}',
    32057: 'Marked watched in Kodi: {0}',
    32058: 'Sync sent. Results appear on the Bingebase Kodi page',
}
INFO = {'version': '1.2.0', 'id': 'script.bingebase', 'name': 'Bingebase', 'profile': '/tmp/none'}
BUILD_VERSION = ['21.2 (21.2.0) Git:20250115-abc']


class _Addon:
    def getAddonInfo(self, key):
        return INFO.get(key, '')

    def getSetting(self, key):
        return SETTINGS.get(key, '')

    def setSetting(self, key, value):
        SETTINGS[key] = value

    def getLocalizedString(self, string_id):
        return STRINGS.get(string_id, '')


class _Dialog:
    def notification(self, heading, message, icon=None, time=0):
        NOTIFICATIONS.append(message)


class _Monitor:
    def waitForAbort(self, timeout=None):
        return False


class _Player:
    """xbmc.Player's callbacks do nothing until a subclass overrides them."""

    def onPlayBackStarted(self):
        pass

    def onAVStarted(self):
        pass


def install():
    xbmc = types.ModuleType('xbmc')
    xbmc.LOGINFO, xbmc.LOGERROR = 1, 4
    xbmc.log = lambda message, level=1: None
    xbmc.getInfoLabel = lambda label: BUILD_VERSION[0]
    xbmc.executeJSONRPC = lambda request: '{"result": {}}'
    xbmc.Player = _Player
    xbmc.Monitor = _Monitor
    xbmcaddon = types.ModuleType('xbmcaddon')
    xbmcaddon.Addon = _Addon
    xbmcgui = types.ModuleType('xbmcgui')
    xbmcgui.NOTIFICATION_INFO, xbmcgui.NOTIFICATION_ERROR = 'info', 'error'
    xbmcgui.Dialog = _Dialog
    xbmcvfs = types.ModuleType('xbmcvfs')
    xbmcvfs.translatePath = lambda path: path
    for module in (xbmc, xbmcaddon, xbmcgui, xbmcvfs):
        sys.modules[module.__name__] = module
