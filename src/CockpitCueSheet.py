# Copyright (C) 2018-2027 by xcentaurix
# License: GNU General Public License v3.0


from Screens.InfoBarGenerics import InfoBarCueSheetSupport
from .Debug import logger
from .CutList import CutList
from .CutListUtils import removeFirstMarks


class CockpitCueSheet(InfoBarCueSheetSupport, CutList):

    def __init__(self, service):
        self.service = service
        self.first_marks = []               # the marks that removeFirstMarks hides: they stay in the file
        self.updating_service = False
        InfoBarCueSheetSupport.__init__(self)
        CutList.__init__(self)
        self.cut_list = []

    def getCutList(self):
        logger.info("cut_list: %s", self.cut_list)
        return self.cut_list

    def downloadCuesheet(self):
        if self.updating_service:           # evCuesheetChanged of our own setCutList
            return
        path = self.service.getPath() if self.service else None
        cut_list = self.readCutList(path)
        self.cut_list = removeFirstMarks(cut_list[:])
        self.first_marks = [mark for mark in cut_list if mark not in self.cut_list]
        logger.debug("path: %s, cut_list: %s", path, self.cut_list)

    def uploadCuesheet(self):
        path = self.service.getPath() if self.service else None
        logger.debug("path: %s, cut_list: %s", path, self.cut_list)
        self.writeCutList(path, sorted(set(self.first_marks + self.cut_list)))

    def writeCutList(self, path, cut_list):
        # The service has read the .cuts file when it was started and writes its own list back when it is stopped: it
        # has to know every change (marks and last position), or it overwrites the file with the old list.
        CutList.writeCutList(self, path, cut_list)
        if not path or "://" in path or not self.service or path != self.service.getPath():
            return
        service = self.session.nav.getCurrentService()
        cue_sheet = service and service.cueSheet()
        if cue_sheet:
            self.updating_service = True
            try:
                cue_sheet.setCutList(cut_list)
            finally:
                self.updating_service = False
