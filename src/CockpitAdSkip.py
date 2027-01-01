# Copyright (C) 2018-2027 by xcentaurix
# License: GNU General Public License v3.0


import os
from threading import Thread
from time import monotonic
from twisted.internet import reactor
from Components.ActionMap import HelpableActionMap
from Screens.MessageBox import MessageBox
from .__init__ import _
from .Debug import logger
from .CockpitPVRState import ScreenPVRState, setStatePic
from .CutListUtils import ptsToSeconds
from .DelayTimer import DelayTimer
from .LogoScanner import LogoScanner, FOUND, NO_LOGO, NO_BREAK, NO_END, CANCELLED


LOGO_DIR = "/etc/enigma2/ad_skip_logos"     # the logos of the channels, shared by all players
UNDO_TIME = 10          # seconds after a skip in which the key goes back
LEARN_DELAY = 10000     # milliseconds after the player was opened
LEARN_RETRY = 120000    # milliseconds: again later if the recording is too short (a new timeshift), also for saving the logo
MAX_DRIFT = 15          # seconds: the position has been changed during the scan if it is further away than this


class CockpitAdSkip():
    """The green key of the players: skips the ad break that is playing. The recording is scanned ahead for the logo of the channel
    (or for the end of the ads in another way, see LogoScanner) while the playback goes on, then the player seeks to the end
    of the break. The key again within a few seconds goes back, the key during the scan stops it. The logo is learned in the
    background when the player has been open for a moment; in a recording that is too short for that the saved logos of the channel are used."""

    def __init__(self):
        self.ad_skip_scanner = None
        self.ad_skip_timer = None
        self.ad_skip_running = False
        self.ad_skip_dialog = None
        self.ad_skip_undo = None    # (position before the skip, time of the skip)
        path = self.service.getPath()
        if os.path.splitext(path)[1].lower() == ".ts" and os.path.isfile(path):
            # self is the player (a Screen): pylint can't see that from this class alone
            self["AdSkipActions"] = HelpableActionMap(  # pylint: disable=unsupported-assignment-operation
                self,
                "CockpitActions",
                {
                    "GREEN": (self.skipAds, _("Skip ad break")),
                },
                prio=-3
            )
            self.ad_skip_scanner = LogoScanner(path, LOGO_DIR)
            self.ad_skip_timer = DelayTimer(LEARN_DELAY, self.learnAdSkipLogo)
            self.ad_skip_dialog = self.session.instantiateDialog(ScreenPVRState)
            self.onClose.append(self.closeAdSkip)

    def closeAdSkip(self):
        self.ad_skip_running = False
        self.ad_skip_timer.stop()
        self.ad_skip_scanner.cancel()
        self.session.deleteDialog(self.ad_skip_dialog)
        self.ad_skip_dialog = None

    def learnAdSkipLogo(self):
        if not self.ad_skip_running:            # a scan learns it itself
            Thread(target=self.runLearnLogo, args=(self.ad_skip_scanner, self.getSeekPosition()), name="adSkipLogo", daemon=True).start()

    def runLearnLogo(self, scanner, position):              # in the thread that learns the logo
        if not scanner.prepare(position):
            reactor.callFromThread(self.learnLogoLater, scanner)

    def learnLogoLater(self, scanner):
        if self.ad_skip_dialog and scanner is self.ad_skip_scanner:     # the player is still open
            self.ad_skip_timer = DelayTimer(LEARN_RETRY, self.learnAdSkipLogo)

    def stopAdSkip(self):
        if self.ad_skip_running:
            self.ad_skip_running = False
            self.ad_skip_scanner.cancel()
            self.ad_skip_scanner = self.ad_skip_scanner.renew()     # the thread of the old one may still run for a moment
            self.hideAdSkip()

    def hideAdSkip(self):
        self.ad_skip_dialog.hide()
        self.showPVRStatePic(True)

    def skipAds(self):
        if self.ad_skip_running:
            logger.info("stopped by the user")
            self.stopAdSkip()
            return
        if self.ad_skip_undo:
            position, skip_time = self.ad_skip_undo
            self.ad_skip_undo = None
            if monotonic() - skip_time < UNDO_TIME:
                logger.info("back to: %ss", ptsToSeconds(position))
                self.doSeek(position)
                return
        position = self.getSeekPosition()
        if self.getSeek() is None:
            return
        logger.info("position: %ss", ptsToSeconds(position))
        self.ad_skip_running = True
        self.showPVRStatePic(False)             # the pause icon is in the same place
        setStatePic(self.ad_skip_dialog, "dvr_forward.svg")
        self.ad_skip_dialog["state"].setText("")
        self.ad_skip_dialog.show()
        Thread(target=self.runAdSkip, args=(self.ad_skip_scanner, position, monotonic()), name="adSkip", daemon=True).start()

    def runAdSkip(self, scanner, position, start_time):     # in the thread of the scan
        result, end = None, None
        try:
            result, end = scanner.findEnd(position, lambda time: reactor.callFromThread(self.showAdSkipProgress, scanner, time - position))
        except Exception as e:  # pylint: disable=broad-except
            logger.exception("exception: %s", e)
        reactor.callFromThread(self.adSkipDone, scanner, position, start_time, result, end)

    def showAdSkipProgress(self, scanner, distance):
        if self.ad_skip_running and scanner is self.ad_skip_scanner:
            seconds = ptsToSeconds(distance)
            self.ad_skip_dialog["state"].setText(f"{seconds // 60}:{seconds % 60:02d}")

    def adSkipDone(self, scanner, position, start_time, result, end):
        logger.info("result: %s, end: %s, %.1fs", result, end and ptsToSeconds(end), monotonic() - start_time)
        if not self.ad_skip_running or scanner is not self.ad_skip_scanner:
            return                              # stopped, or the player was closed
        self.ad_skip_running = False
        self.hideAdSkip()
        if result == FOUND:
            now = self.getSeekPosition()
            if abs(ptsToSeconds(now - position)) > MAX_DRIFT + monotonic() - start_time or now >= end:
                logger.info("the position was changed during the scan: %ss", ptsToSeconds(now))
                return
            self.ad_skip_undo = (now, monotonic())
            self.doSeek(end)
            if self.seekstate != self.SEEK_STATE_PLAY:
                self.setSeekState(self.SEEK_STATE_PLAY)
        elif result != CANCELLED and self.execing:
            text = {
                NO_LOGO: _("No channel logo found in this recording."),
                NO_BREAK: _("No ad break found here."),
                NO_END: _("The end of the ad break was not found."),
            }.get(result, _("The ad break can't be skipped in this recording."))
            self.session.open(MessageBox, text, MessageBox.TYPE_INFO, timeout=5)
