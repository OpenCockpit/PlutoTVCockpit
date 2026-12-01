# Copyright (C) 2018-2026 by xcentaurix
# License: GNU General Public License v3.0


import os
from Components.config import ConfigDirectory
from Screens.LocationBox import LocationBox
from .__init__ import _
from .Debug import logger


DEFAULT_DIR = "/media"
# the directories of the system: not offered where media files are moved or kept
SYSTEM_DIRS = ["/bin", "/boot", "/dev", "/etc", "/home", "/lib", "/proc", "/run", "/sbin", "/sys", "/usr", "/var"]


def openDirectoryBrowser(session, callback, title, text=None, current=None, bookmarks=None, inhibitDirs=None):
    """Opens the directory browser (LocationBox): *callback* gets the chosen directory, or None. It starts in *current*, or
    in /media if that is no directory; *bookmarks* (a ConfigLocations) are offered in it, *inhibitDirs* are not shown."""
    logger.debug("title: %s, current: %s", title, current)
    session.openWithCallback(
        callback,
        LocationBox,
        windowTitle=title,
        text=text or _("Select directory"),
        currDir=current if current and os.path.isdir(current) else DEFAULT_DIR,
        bookmarks=bookmarks,
        autoAdd=False,
        editDir=True,
        inhibitDirs=inhibitDirs,
        minFree=None,
    )


class DirectorySetup():
    """A mixin for a Setup screen (class SetupScreen(DirectorySetup, Setup)): OK on a directory setting (a ConfigDirectory)
    opens the directory browser (openDirectoryBrowser) instead of the text field, with the setting's name as its title and its
    description as its text. A screen offers the bookmarks of its plugin in it by overriding directoryBookmarks()."""

    def directoryBookmarks(self):
        """The bookmarks offered in the directory browser (a ConfigLocations), None for none."""
        return None

    def keySelect(self):
        item = self.getCurrentItem()
        if isinstance(item, ConfigDirectory):
            openDirectoryBrowser(self.session, self.selectDirectoryCallback, self.getCurrentEntry(),
                                 text=self.getCurrentDescription(), current=item.value, bookmarks=self.directoryBookmarks())
        else:
            super().keySelect()

    def selectDirectoryCallback(self, path):
        logger.debug("path: %s", path)
        if path:
            # set like a typed text (ConfigListScreen): the current setting, its row redrawn, entryChanged if it changed;
            # without the slash at the end, like the defaults (/media/hdd/movie)
            self.keyTextCallback(os.path.normpath(path))
