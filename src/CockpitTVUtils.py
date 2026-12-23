# Copyright (C) 2018-2026 by xcentaurix

import io
import os
from pickle import load as pickle_load, dump as pickle_dump
from time import time

from Components.config import ConfigSelection
from Components.Harddisk import harddiskmanager
from Tools.Directories import fileExists
from twisted.internet.reactor import callFromThread
import requests

from .Debug import logger


class MountedDataFolder:
    """Tracks a plugin's data folder on whichever removable/mounted partition the
    user picked, offering a `config.plugins.<plugin>.datalocation` ConfigSelection
    and recreating `<mountpoint>/<folder_name>` whenever the choice or the set of
    mounted partitions changes.
    """

    def __init__(self, config_subsection, folder_name):
        self._config_subsection = config_subsection
        self._folder_name = folder_name
        self._data_folder = ""
        choices = self._getMountChoices()
        if not choices:
            choices = [("/tmp", "/tmp")]
        config_subsection.datalocation = ConfigSelection(choices=choices, default=self._getMountDefault(choices))
        harddiskmanager.on_partition_list_change.append(self._onPartitionChange)
        config_subsection.datalocation.addNotifier(self._updateDataFolder, immediate_feedback=False)

    def get(self):
        return self._data_folder

    @staticmethod
    def _getMountChoices():
        choices = []
        for p in harddiskmanager.getMountedPartitions():
            if os.path.exists(p.mountpoint):
                d = os.path.normpath(p.mountpoint)
                if p.mountpoint != "/":
                    choices.append((p.mountpoint, d))
        choices.sort()
        return choices

    @staticmethod
    def _getMountDefault(choices):
        choices = {x[1]: x[0] for x in choices}
        return choices.get("/media/hdd") or choices.get("/media/usb") or ""

    def _onPartitionChange(self, *_args, **_kwargs):
        choices = self._getMountChoices()
        self._config_subsection.datalocation.setChoices(choices=choices, default=self._getMountDefault(choices))
        self._updateDataFolder()

    def _updateDataFolder(self, *_args, **_kwargs):
        self._data_folder = ""
        if v := self._config_subsection.datalocation.value:
            if os.path.exists(v):
                self._data_folder = os.path.join(v, self._folder_name)
                os.makedirs(self._data_folder, exist_ok=True)


class ResumePoints:
    # We can't use the ResumePoints class built in to enigma because
    # the id's are hashes, not srefs, so would be deleted on reboot.
    def __init__(self, resume_point_file):
        self.resumePointFile = resume_point_file
        self.resumePointCache = {}
        self.loadResumePoints()
        self.cleanCache()  # get rid of stale entries on reboot

    def loadResumePoints(self):
        self.resumePointCache.clear()
        if fileExists(self.resumePointFile):
            with open(self.resumePointFile, "rb") as f:
                self.resumePointCache.update(pickle_load(f, encoding="utf8"))

    def saveResumePoints(self):
        os.makedirs(os.path.dirname(self.resumePointFile), exist_ok=True)
        with open(self.resumePointFile, "wb") as f:
            pickle_dump(self.resumePointCache, f, protocol=5)

    def setResumePoint(self, session, sid, duration=None, position=None):
        # duration/position (90 kHz) override what the player reports: a
        # stream's own length is unreliable (often 0), so callers that know the
        # real length pass it, and the end of playback passes position=duration.
        if position is None:
            service = session.nav.getCurrentService()
            if not (service and session.nav.getCurrentlyPlayingServiceOrGroup()):
                return
            if not (seek := service.seek()):
                return
            pos = seek.getPlayPosition()
            if pos[0]:
                return
            position = pos[1]
            if duration is None:
                duration = sl[1] if (sl := seek.getLength()) else None
        self.resumePointCache[sid] = [int(time()), position, duration]
        self.saveResumePoints()

    def getResumePoint(self, sid):
        last = None
        length = 0
        if sid and (entry := self.resumePointCache.get(sid)):
            entry[0] = int(time())  # update LRU timestamp
            last = entry[1]
            length = entry[2]
        return last, length

    def cleanCache(self):
        changed = False
        now = int(time())
        for sid, v in list(self.resumePointCache.items()):
            if now > v[0] + 30 * 24 * 60 * 60:  # keep resume points a maximum of 30 days
                del self.resumePointCache[sid]
                changed = True
        if changed:
            self.saveResumePoints()


def _isWebP(data):
    return data[:4] == b'RIFF' and data[8:12] == b'WEBP'


def _convertWebP(data):
    """Enigma2 can't load WebP: (data, ext) of the picture as PNG (with transparency) or JPEG, None if PIL can't read it."""
    try:
        from PIL import Image
        with Image.open(io.BytesIO(data)) as img:
            output = io.BytesIO()
            if img.mode in ('RGBA', 'LA') or 'transparency' in img.info:
                img.convert('RGBA').save(output, 'PNG')
                return output.getvalue(), '.png'
            img.convert('RGB').save(output, 'JPEG', quality=90)
            return output.getvalue(), '.jpg'
    except Exception as exc:  # no PIL, PIL without WebP support, broken picture
        logger.debug("downloadPoster: WebP conversion failed: %r", exc)
        return None


def downloadPoster(poster_session, data_folder, url, name, callback):
    """Download and cache a poster image as PNG or JPEG (what Enigma2 can load),
    verifying cached files' magic bytes still match their extension (a CDN's
    content-type header can be wrong).
    """
    logger.debug("downloadPoster: name=%r url=%r data_folder=%r", name, url, data_folder)
    if not name or not data_folder:
        logger.debug("downloadPoster: %s - giving up, no callback fired", "no name" if not name else "no data_folder")
        return
    base = os.path.join(data_folder, name)
    for ext in ('.png', '.jpg'):
        filename = base + ext
        if fileExists(filename):
            try:
                with open(filename, "rb") as f:
                    header = f.read(12)
                is_png = header[:2] == b'\x89P'
                if (ext == '.png') == is_png and not _isWebP(header):
                    logger.debug("downloadPoster: using cached %s", filename)
                    callFromThread(callback, filename, name)
                    return
                os.remove(filename)  # stale: wrong format for extension
            except OSError as exc:
                logger.debug("downloadPoster: cache check failed for %s: %r", filename, exc)
    try:
        response = poster_session.get(url, timeout=5)
        response.raise_for_status()
        rc = response.content
        if len(rc) > 2:
            if _isWebP(rc):
                converted = _convertWebP(rc)
            else:
                converted = rc, '.png' if rc[:2] == b'\x89P' else '.jpg'
            if converted:
                rc, ext = converted
                filename = base + ext
                with open(filename, "wb") as f:
                    f.write(rc)
                logger.debug("downloadPoster: downloaded %d bytes to %s", len(rc), filename)
                callFromThread(callback, filename, name)
                return
        else:
            logger.debug("downloadPoster: response too short (%d bytes)", len(rc))
    except requests.exceptions.RequestException as exc:
        logger.debug("downloadPoster: request failed: %r", exc)
    callFromThread(callback, "", name)


def pickBestImage(imgs):
    """Pick poster and best available image from a covers list."""
    poster = ""
    image = ""
    if len(imgs) > 2:
        image = imgs[2].get("url", "")
    if len(imgs) > 1 and not image:
        image = imgs[1].get("url", "")
    if len(imgs) > 0:
        poster = imgs[0].get("url", "")
    return poster, image
