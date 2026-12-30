"""Opened from Program add-ons: shows the version. Other add-ons use lib/simplecache.py."""
import xbmcaddon
import xbmcgui

addon = xbmcaddon.Addon('script.module.simplecache')
xbmcgui.Dialog().ok(
    addon.getAddonInfo('name'),
    'Version %s[CR]Other add-ons use this cache. There is nothing to set up.' % addon.getAddonInfo('version'))
