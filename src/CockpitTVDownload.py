# Copyright (C) 2018-2026 by xcentaurix

import json
import os
import queue
import re
import shutil
import sys
import threading
import time
import traceback
import types
import zlib
from io import BytesIO

from Screens.MessageBox import MessageBox
from Tools.Directories import fileExists
from enigma import eDVBDB, eEPGCache, eTimer
from twisted.internet import threads, reactor

from .PiconFetcher import PiconFetcher
from .PRSServiceRef import escapeServiceName
from .M3UPlaylist import writeM3UPlaylist
from .Debug import logger


def loadNoDataLocations(path):
    """Read a NODATA_FILE (one cc per line) into a set - shared by
    TVDownloadBase (which also writes it) and each plugin's Cockpit screen
    (which only needs to read it, to know a missing bouquet is a known
    geo-block rather than one a re-update could still fix)."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            return {line.strip() for line in f if line.strip()}
    except OSError:
        return set()


_SID_LOCK = threading.Lock()
SID_RETENTION_SECONDS = 90 * 24 * 3600   # a channel that has not been listed for this long gives up its service id


def loadServiceIds(path):
    """The service ids that were given to channels: {tsid: {channel id: [sid, last time it was listed]}}. {} if there is no (valid) file."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    result = {}
    if isinstance(data, dict):
        for tsid, channels in data.items():
            if not isinstance(channels, dict):
                continue
            result[tsid] = {cid: [entry[0], entry[1]] for cid, entry in channels.items()
                            if isinstance(entry, list) and len(entry) == 2 and isinstance(entry[0], int) and 0 < entry[0] <= 0xFFFF
                            and isinstance(entry[1], (int, float))}
    return result


def saveServiceIds(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=0, sort_keys=True)
    os.replace(tmp, path)     # a partly written file never replaces the good one


_SHUTDOWN = threading.Event()   # set when Enigma2 shuts down: the threads of the download that wait for the reactor give up


class ShutdownAbort(BaseException):
    """Raised in the download thread when Enigma2 shuts down. Not an Exception: the download goes on to its next location when a
    location fails (except Exception), and now it has to end, all the way up."""


def _setShutdown():
    _SHUTDOWN.set()


# "before": the reactor runs this while it still runs its calls, then joins the thread pool (during shutdown)
reactor.addSystemEventTrigger("before", "shutdown", _setShutdown)


def callOnReactor(function, *args, **kwargs):
    """What threads.blockingCallFromThread(reactor, ...) does (*function* runs in the reactor thread, the result or the exception comes
    back here), except that it gives up with ShutdownAbort when Enigma2 shuts down. When the reactor stops it joins its thread pool and
    runs no more calls: a thread of the pool that waits for the reactor then waits for ever, and the join waits for the thread - the
    shutdown hung, after a restart in the middle of the download of the bouquets."""
    if _SHUTDOWN.is_set():
        raise ShutdownAbort()
    done = threading.Event()
    outcome = []

    def run():
        try:
            outcome.append((True, function(*args, **kwargs)))
        except BaseException as error:
            outcome.append((False, error))
        done.set()

    reactor.callFromThread(run)
    while not done.wait(0.5):
        if _SHUTDOWN.is_set():
            raise ShutdownAbort()
    succeeded, value = outcome[0]
    if succeeded:
        return value
    raise value


def startThread(target):
    """*target* in a thread of its own, a daemon. Not in the thread pool of the reactor (threads.deferToThread): the reactor joins the
    pool when Enigma2 shuts down, and the download takes minutes - a restart would wait for the end of it."""
    thread = threading.Thread(target=target, name=getattr(target, "__name__", "thread"), daemon=True)
    thread.start()
    return thread


_CLAIM_LOCK = threading.Lock()


def _sharedDownloadLock():
    """The one lock of the updates of all TV Cockpit plugins (Pluto TV, Rakuten TV, Samsung TV Plus). Each plugin has a copy of this
    module of its own, so a lock of the module would only be one of that plugin: it is kept in a module of its own in sys.modules,
    which the copies share. setdefault: the first copy that is imported creates it, the others take that one."""
    name = "cockpit_tvdownload_shared"
    module = types.ModuleType(name)
    module.lock = threading.Lock()
    return sys.modules.setdefault(name, module).lock


# Held by the update of a plugin from its start to the end of its EPG import: the updates of the plugins run one after the other.
# Run together (after a restart all of them are due) they took turns with the main thread for the Python lock so often that
# opening the movie list took 4.4 s instead of 0.6 s.
DOWNLOAD_LOCK = _sharedDownloadLock()


def acquireDownloadLock(owner, onWait=None, cancelled=None):
    """Wait for DOWNLOAD_LOCK; *onWait* is called once if the update of another plugin is running. False if Enigma2 shuts down
    meanwhile or *cancelled* (a callable) becomes true (the lock is not held then)."""
    if DOWNLOAD_LOCK.acquire(blocking=False):
        return True
    logger.info("%s: waits for the update of another plugin", owner)
    if onWait:
        onWait()
    while not DOWNLOAD_LOCK.acquire(timeout=0.5):
        if _SHUTDOWN.is_set() or (cancelled and cancelled()):
            logger.info("%s: does not wait any longer (%s)", owner, "shutdown" if _SHUTDOWN.is_set() else "cancelled")
            return False
    logger.info("%s: the update of the other plugin has finished", owner)
    return True


def waitForEpgImport(timeout=900):
    """Wait until the EPG import thread has imported what was queued so far (the update holds DOWNLOAD_LOCK until then: the import
    runs after the download, and the next update would run with it otherwise)."""
    done = threading.Event()
    queueEpgImportDone(done.set)
    deadline = time.monotonic() + timeout
    while not done.wait(0.5):
        if _SHUTDOWN.is_set() or time.monotonic() > deadline:
            return


UPDATE_INTERVAL_MINUTES = 60 * 5  # between the silent updates; a stored bouquet variant older than this is stale
BOUQUET_DIR = "/etc/enigma2/"
PROXY_SUFFIX = ".proxy"
NOPROXY_SUFFIX = ".noproxy"


class Throttle:
    """Lets a background thread give way to the main thread: tick() in a loop of the thread pauses it for *pause* seconds
    after each *work* seconds it has run. Only one thread runs Python code at a time: a download and the EPG import
    running flat out made the main thread wait for its turn so often that opening the movie list took 4.4 s instead of
    0.6 s. A sleep lets it run; the background work takes longer, which nobody waits for."""

    def __init__(self, work=0.01, pause=0.01):
        self.work = work
        self.pause = pause
        self.started = time.monotonic()
        self.background = threading.current_thread() is not threading.main_thread()   # the main thread is never paused

    def tick(self):
        if self.background and time.monotonic() - self.started >= self.work:
            time.sleep(self.pause)
            self.started = time.monotonic()


def readBouquet(path):
    """(name, [service entries]) of a bouquet file, the entries without the leading "#SERVICE " and the line end
    (the form eDVBDB.addOrUpdateBouquet takes). None if there is no such file."""
    name = None
    entries = []
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.rstrip("\r\n")
                if line.startswith("#NAME "):
                    name = line[len("#NAME "):]
                elif line.startswith("#SERVICE "):
                    entries.append(line[len("#SERVICE "):])
    except OSError:
        return None
    return name, entries


def patchBouquetName(path, name):
    """addOrUpdateBouquet doesn't update #NAME for existing bouquets, so patch the file."""
    if os.path.isfile(path):
        with open(path, "r", encoding="utf-8") as f:
            lines = f.readlines()
        if lines and lines[0].startswith("#NAME"):
            lines[0] = f"#NAME {name}\r\n"
            with open(path, "w", encoding="utf-8") as f:
                f.writelines(lines)


def refreshChannelList():
    """Show the changed bouquets in the channel list that is open, without restarting Enigma2.

    eDVBDB.addOrUpdateBouquet() has replaced the bouquet in Enigma2's database, but the list box of the channel
    selection keeps its own copy of the services of the root it shows. resetRoot() reads the root again and keeps
    the selection. Call it on the main thread."""
    try:
        from Screens.InfoBar import InfoBar   # pylint: disable=import-outside-toplevel
        channelSelection = InfoBar.instance and InfoBar.instance.servicelist
        if channelSelection and channelSelection.servicelist.instance:
            root = channelSelection.getRoot()
            # a root that is not a bouquet (e.g. the providers of IPTVServiceCockpit) isn't read from the database
            if root and "FROM BOUQUET" in root.getPath():
                channelSelection.servicelist.resetRoot()
    except Exception as e:   # pylint: disable=broad-except
        logger.error("Failed to refresh the channel list: %s", e)


def removeBouquetVariants(bouquet_file, suffixes=(PROXY_SUFFIX, NOPROXY_SUFFIX)):
    """Delete the stored proxy / non-proxy copies (<bouquet>.proxy, <bouquet>.noproxy) of every bouquet matching
    *bouquet_file*, a BOUQUET_FILE template (only the ones with the given *suffixes*). eDVBDB.removeBouquet()
    doesn't know them: they are not loaded bouquets."""
    variant_re = re.compile(re.escape(bouquet_file) % ".+" + "(" + "|".join(re.escape(x) for x in suffixes) + ")")
    try:
        filenames = os.listdir(BOUQUET_DIR)
    except OSError:
        return
    for filename in filenames:
        if variant_re.fullmatch(filename):
            try:
                os.remove(BOUQUET_DIR + filename)
            except OSError as e:
                logger.error("Failed to remove %s: %s", filename, e)


# Why a location came back without bouquet (see TVDownloadBase.noCategories)
FAIL_GEO = "geo"            # the service refused the request (HTTP 403/451): geo-blocked
FAIL_NETWORK = "network"    # the service could not be reached or answered with an error
FAIL_EMPTY = "empty"        # the service answered, but lists no channels for the location
FAIL_NOSTREAM = "nostream"  # channels are listed, but no stream address could be resolved for any of them


def classifyFailure(error, geoStatuses=(403, 451)):
    """(reason, detail) of a failed request: *error* is the exception. detail is the HTTP status, if there was one."""
    status = getattr(getattr(error, "response", None), "status_code", None)
    if status in geoStatuses:
        return FAIL_GEO, status
    return FAIL_NETWORK, status


class FailureTracker:
    """What the requests of a plugin remember about why fetching the channels of a location failed, to tell
    geo-blocking from an outage from a location without channels. A request class inherits it, records the
    exceptions of its fetches and clears the record when a fetch succeeded."""

    def recordFailure(self, key, error, geoStatuses=(403, 451)):
        reason, detail = classifyFailure(error, geoStatuses)
        failures = self.__dict__.setdefault("_failures", {})
        if key not in failures or reason == FAIL_GEO:   # a refusal says more than an outage
            failures[key] = (reason, detail)

    def clearFailure(self, key):
        self.__dict__.setdefault("_failures", {}).pop(key, None)

    def failure(self, key):
        """(reason, detail) of the failed fetch for *key*, None if it didn't fail."""
        return self.__dict__.setdefault("_failures", {}).get(key)


class TVDownloadBase:
    """Shared bouquet/EPG download workflow for FAST-channel TV Cockpit plugins
    (Pluto TV, Rakuten TV, Samsung TV Plus, ...).

    A concrete plugin subclasses this (redeclaring ``downloadActive`` on its own
    class so the flag is shared between that plugin's interactive and silent
    download instances, but independent from other plugins) and provides:

    Required class attributes:
        downloadActive (bool)   -- must be redeclared, not inherited, per plugin
        LOG_PREFIX (str)        -- tag used in internal (untranslated) log prints
        TIMER_FILE (str)        -- from the plugin's own Variables.py
        NODATA_FILE (str)       -- from the plugin's own Variables.py; persists which
                                    selected locations came back empty (e.g.
                                    geo-blocked) on their last attempt, so the
                                    "needs updating" status doesn't nag forever
                                    about a location a re-update can't fix
        BOUQUET_FILE (str)      -- from the plugin's own Variables.py
        BOUQUET_NAME (str)      -- from the plugin's own Variables.py: the title of a bouquet, %s is the code of the location
        TSIDS (dict)            -- from the plugin's own Config.py
        SILENT_IN_PROGRESS_TEXT, PICONS_LABEL, FETCHING_PICONS_TEXT,
        UPDATE_COMPLETED_TEXT, PROCESSING_TEXT, WAITING_FOR_CHANNEL_TEXT
                                 -- translated (via the plugin's own `_`) strings
        FINALIZE_DELAY (float)  -- optional pause after writing a bouquet, before
                                    the next country/region starts; defaults to 0
        WAITING_FOR_OTHER_TEXT (str) -- shown while the update waits for the one of
                                    another plugin (DOWNLOAD_LOCK); defaults to a
                                    plain, untranslated message
        EPGIMPORT_MISSING_TEXT (str) -- shown once at completion (interactive) or
                                    logged (silent) if a plugin's _importGuide sets
                                    self.epgimport_missing = True; defaults to a
                                    plain, untranslated message - override with a
                                    translated (via the plugin's own `_`) string

    Required hook methods:
        _selectedLocations(self) -> list[str]
        _defaultLocation(self) -> str
        _picons_config(self) -> ConfigElement
        _configFolder(self) -> str -- the plugin's configured export folder
                                    (config.plugins.<plugin>.config_folder.value),
                                    used for the default _afterBouquetWritten's
                                    M3U export and by plugins' own _importGuide
                                    for the XMLTV export
        _fetchChannels(self, cc) -> list[dict]
        buildM3U(self, channel)
        _buildBouquetEntry(self, key, chitem) -> (ref, stream_url, ch_name, ch_logourl)
        _proxyEnabled(self) -> bool -- the plugin's "Stream proxy" setting. A bouquet is built for it (read
                                    once per bouquet into self.bouquetProxy, which the plugin's
                                    _buildBouquetEntry/_afterBouquetWritten must use instead of the setting)

    Proxy / non-proxy bouquets:
        <bouquet>.tv is always the bouquet Enigma2 uses and reflects the current setting. Every bouquet that is
        written is also stored as <bouquet>.tv.proxy or <bouquet>.tv.noproxy (by the setting it was built for), and
        so is its channellist export. Changing the setting puts the stored variant in place of <bouquet>.tv
        (switchBouquetVariants; addOrUpdateBouquet, no restart), locations without a stored variant are generated.

    Optional hooks:
        _importGuide(self, cc)   -- called once per country/region before the
                                     per-channel loop; no-op by default
        _clearPluginState(self)  -- called whenever channelsList/categories are
                                     reset; no-op by default
        _afterBouquetWritten(self, cc, bouquet_name) -- called once per
                                     country/region right after its bouquet
                                     file is written. Default: if
                                     CHANNELLIST_FILE is set, writes an
                                     Extended-M3U export to
                                     <_configFolder()>/<CHANNELLIST_FILE % cc>
                                     from self.m3uEntries, reusing each
                                     channel's already-resolved bouquet
                                     stream_url (no extra network calls).
                                     Override this entirely (as PlutoTVCockpit
                                     does) when the bouquet's own stream_url
                                     isn't suitable for external consumption
                                     (e.g. a lazy-resolved custom scheme) and
                                     a different, independently-built URL is
                                     needed for the export instead.

    Optional class attribute:
        CHANNELLIST_FILE (str)  -- printf-style filename template (e.g.
                                    "channellist.rakutentvcockpit_%s.m3u8"),
                                    formatted with cc, for the default
                                    _afterBouquetWritten's M3U export. None
                                    (the default) disables the export.
    """

    downloadActive = False
    FINALIZE_DELAY = 0
    EPGIMPORT_MISSING_TEXT = "EPGImport plugin not installed - no EPG data was imported."
    WAITING_FOR_OTHER_TEXT = "Waiting for the update of another plugin..."   # override with a translated string
    CHANNELLIST_FILE = None

    def __init__(self, silent=False, locations=None, guide=True):
        self.channelsList = {}
        self.categories = []
        self.m3uEntries = {}  # group -> [(chid, name, logo, stream_url), ...], for _afterBouquetWritten
        self.state = 1  # this is a hack
        self.cancelled = False   # set by the exit of the download screen (TVDownloadScreenMixin.cleanup): the update stops
        self.silent = silent
        self.epgcache = eEPGCache.getInstance()
        self.epgimport_missing = False  # set by importXMLTVGuide() callers; persists for the whole
        #                                 run (not reset per-region) so it can be surfaced once at
        #                                 completion instead of only ever appearing in the debug log
        self._downloadLocations = locations  # restrict cc() to just these (None/empty = every selected location)
        self.guide = guide   # False: the channels only, the guide is not fetched and the one in the EPG cache stays (the setup
        #                      changed just the stream proxy or the stream source: the EPG cache is keyed by SID:TSID:ONID, the
        #                      guide doesn't change with the stream addresses). A location without a bouquet gets its guide.
        self.bouquetGuide = guide   # per location, see _downloadBouquetThread
        self._updatedLocations = []  # cc's that actually resolved channels and had their bouquet (re)written
        self._bouquetsChanged = False  # a bouquet was written whose channels differ from the ones in the channel list
        # (not _setDownloadActive(False) here: a download that is running would be reported as finished by the
        # instance that is created for the next one)
        logger.info("%s: created for %s", type(self).__name__, locations or "the selected locations")
        logger.debug("created by:\n%s", "".join(traceback.format_stack(limit=8)[:-1]))

    # ------------------------------------------------------------------
    # downloadActive is shared between a plugin's interactive and silent
    # download instances, so it must live on the plugin-level base class
    # (whichever ancestor first declares it), not on `type(self)`.
    # ------------------------------------------------------------------

    def _downloadActiveOwner(self):
        for klass in type(self).__mro__:
            if "downloadActive" in klass.__dict__:
                return klass
        return TVDownloadBase

    def _isDownloadActive(self):
        return self._downloadActiveOwner().downloadActive

    def _setDownloadActive(self, value):
        self._downloadActiveOwner().downloadActive = value

    # ------------------------------------------------------------------
    # Optional hooks
    # ------------------------------------------------------------------

    def _importGuide(self, cc):
        pass

    def _clearPluginState(self):
        pass

    def _afterBouquetWritten(self, cc, bouquet_name):
        if self.CHANNELLIST_FILE:
            path = os.path.join(self._configFolder(), self.CHANNELLIST_FILE % cc)
            writeM3UPlaylist(path, bouquet_name, self.categories, self.m3uEntries)

    def _bouquetServiceName(self, ch_name):
        """The name of a channel as it is written into the bouquet line. enigma2 splits "<name>•<provider>" there: the service is
        called <name>, and <provider> is what the Providers list files it under (a plugin that has a provider name appends it; picons
        and everything else keep using the plain name)."""
        return ch_name

    def _bouquetName(self, cc):
        """The title of the bouquet of a location, with its code and not its country name, which a channel list cuts off ("Pluto TV (US)")."""
        return self.BOUQUET_NAME % cc.upper()

    def _fetchFailure(self, cc):  # pylint: disable=unused-argument
        """(reason, detail) why the channels of *cc* could not be fetched (FAIL_GEO, FAIL_NETWORK), None if the
        request didn't fail: then there are simply no channels (FAIL_EMPTY). The plugin gets it from its request."""
        return None

    def _streamFailure(self, cc):  # pylint: disable=unused-argument
        """(reason, detail) why no channel of *cc* got a stream address, None if the plugin can't tell (then it is
        FAIL_NOSTREAM). A service that answers a blocked location with an error when the stream is asked for
        (Rakuten TV) says FAIL_GEO here."""
        return None

    def _proxyEnabled(self):
        raise NotImplementedError

    def _bouquetsSwitched(self, locations):
        """Called (on the main thread) with the locations whose bouquet was replaced by the stored one of the other
        stream proxy setting, and not generated again. A plugin whose guide depends on the stream addresses of the
        bouquet imports it again here."""

    # ------------------------------------------------------------------
    # Proxy / non-proxy variants of the bouquets
    # ------------------------------------------------------------------

    @staticmethod
    def _variantSuffix(proxy):
        return PROXY_SUFFIX if proxy else NOPROXY_SUFFIX

    def _variantSources(self, cc):
        """The files of a location that differ between proxy and non-proxy: the bouquet (first, it is the one
        Enigma2 loads) and the channellist export."""
        paths = [BOUQUET_DIR + self.BOUQUET_FILE % cc]
        if self.CHANNELLIST_FILE:
            paths.append(os.path.join(self._configFolder(), self.CHANNELLIST_FILE % cc))
        return paths

    @staticmethod
    def _replaceFile(source, destination):
        """Copy *source* over *destination* in one step, so nobody reads a half written file."""
        temp = destination + ".tmp"
        shutil.copyfile(source, temp)
        os.replace(temp, destination)

    def _storeVariants(self, cc, proxy):
        """Store the files just written for *cc* as the variant for *proxy*."""
        for path in self._variantSources(cc):
            if os.path.isfile(path):
                try:
                    self._replaceFile(path, path + self._variantSuffix(proxy))
                except OSError as e:
                    logger.error("%s: failed to store %s: %s", cc, path, e)

    def switchBouquetVariants(self):
        """Make the bouquets of the selected locations those of the current "Stream proxy" setting.

        The stored variant of the setting replaces the bouquet in Enigma2's database (and the file) the way a
        generated bouquet does, eDVBDB.addOrUpdateBouquet(): the other bouquets are left alone and the open channel
        list shows the change at once, no restart of Enigma2 is needed. Returns the locations that have to be
        generated: those without a stored variant (or without a bouquet at all), and those whose variant is older
        than the update interval. The stale ones are switched to first, so the bouquet is the one of the setting
        even if generating it fails. Call it on the main thread."""
        suffix = self._variantSuffix(self._proxyEnabled())
        missing = []
        switched = []
        for cc in [x for x in self._selectedLocations() if x] or [self._defaultLocation()]:
            sources = self._variantSources(cc)
            bouquet = sources[0]
            current = readBouquet(bouquet)
            variant = readBouquet(bouquet + suffix)
            if current is None or variant is None:
                missing.append(cc)
                continue
            try:
                if [x.lower() for x in variant[1]] != [x.lower() for x in current[1]]:   # Enigma2 writes the hex fields lower case
                    name = variant[0] or self._bouquetName(cc)
                    eDVBDB.getInstance().addOrUpdateBouquet(name, os.path.basename(bouquet), variant[1], False)
                    patchBouquetName(bouquet, name)
                    switched.append(cc)
                for path in sources[1:]:   # the channellist export
                    if os.path.isfile(path + suffix):
                        self._replaceFile(path + suffix, path)
                if time.time() - os.path.getmtime(bouquet + suffix) > UPDATE_INTERVAL_MINUTES * 60:
                    missing.append(cc)
            except (OSError, TypeError) as e:
                logger.error("%s: failed to switch the bouquet: %s", cc, e)
                missing.append(cc)
        if switched:
            refreshChannelList()
            if (kept := [cc for cc in switched if cc not in missing]):   # the others are generated
                self._bouquetsSwitched(kept)
        return missing

    # ------------------------------------------------------------------
    # Workflow
    # ------------------------------------------------------------------

    def _existingBouquets(self):
        """Yield (cc, filename) for every userbouquet file on disk matching
        this plugin's BOUQUET_FILE template, by reversing the %s placeholder
        back into a capturing group."""
        cc_re = re.compile(re.escape(self.BOUQUET_FILE) % "(.+)")
        try:
            filenames = os.listdir("/etc/enigma2/")
        except OSError:
            return
        for filename in filenames:
            m = cc_re.fullmatch(filename)
            if m:
                yield m.group(1), filename

    def _removeBouquet(self, cc, filename):
        """Delete an existing bouquet that's no longer part of the location
        config, via eDVBDB.removeBouquet() (which takes a filename regex, so
        the literal filename is escaped) - along with that location's
        supplementary channellist/XMLTV exports, which would otherwise be
        left orphaned on disk with no bouquet left to match them to."""
        eDVBDB.getInstance().removeBouquet(re.escape(filename))
        for path in self._variantSources(cc):
            for suffix in (PROXY_SUFFIX, NOPROXY_SUFFIX):
                self._removeIfExists(path + suffix)
        if self.CHANNELLIST_FILE:
            self._removeIfExists(os.path.join(self._configFolder(), self.CHANNELLIST_FILE % cc))
        self._removeIfExists(os.path.join(self._configFolder(), self.XMLTV_FILE % cc))

    @staticmethod
    def _removeIfExists(path):
        try:
            os.remove(path)
        except OSError:
            pass

    # ------------------------------------------------------------------
    # Service ids of the channels
    #
    # The service id is part of a service reference, and so of what Enigma2 compares to find a service (the playing one in the
    # channel list or the EPG, a timer, the last service, a recording's .meta, the picon name). It used to be the number that
    # the provider gives the channel, and a provider renumbers its channels: the next update of the bouquet then gave the
    # channel another reference, and everything that held the old one (the service that is playing, in the first place: the
    # EPG then opened on the first channel of the bouquet) no longer found it. A channel keeps the id that it got: it is
    # remembered per location in <plugin>.sids, next to the .nodata file. A channel that is new gets the one it always got
    # (the number of the provider, or the next free one if that is taken), so the first run after an update of the plugin
    # makes the same ids as before.
    # ------------------------------------------------------------------

    def _sidsFile(self):
        return os.path.splitext(self.NODATA_FILE)[0] + ".sids"

    def _beginServiceIds(self):
        """Start giving service ids to the channels of the location self.tsid (call it where the channels are numbered afresh)."""
        self.usedServiceIds = set()
        with _SID_LOCK:
            self._sidKnown = loadServiceIds(self._sidsFile()).get(self.tsid, {})
        self._sidReserved = {entry[0] for entry in self._sidKnown.values()}   # also the ones of channels that are not listed now
        self._sidAssigned = {}

    def _assignServiceId(self, channel_id, number, crc_on_collision=False):
        """The service id of a channel: the one it had, else *number* (the one of the provider) or, if that is taken, the next free one.
        *crc_on_collision*: a hash of the channel id before the next free one (what the Pluto TV plugin always did)."""
        known = self._sidKnown.get(channel_id)
        if known and known[0] not in self.usedServiceIds and channel_id not in self._sidAssigned:
            sid = known[0]
        else:
            def taken(value):
                return value in self.usedServiceIds or value in self._sidReserved
            crc = (zlib.crc32(channel_id.encode("utf-8")) & 0xFFFF) or 1
            sid = number if number > 0 else crc
            if taken(sid) and crc_on_collision:
                sid = crc
            while taken(sid):
                sid = (sid + 1) & 0xFFFF or 1
        self._sidAssigned.setdefault(channel_id, sid)
        self.usedServiceIds.add(sid)
        return sid

    def _saveServiceIds(self):
        """Remember the ids that were given since _beginServiceIds (and the ones of channels that were listed lately)."""
        now = time.time()
        try:
            with _SID_LOCK:
                data = loadServiceIds(self._sidsFile())
                location = {cid: entry for cid, entry in self._sidKnown.items() if now - entry[1] < SID_RETENTION_SECONDS}
                for cid, sid in self._sidAssigned.items():
                    location[cid] = [sid, now]
                data[self.tsid] = location
                saveServiceIds(self._sidsFile(), data)
        except OSError as e:
            logger.error("%s: failed to save the service ids: %s", self.tsid, e)

    def _loadNoDataLocations(self):
        return loadNoDataLocations(self.NODATA_FILE)

    def _saveNoDataLocations(self, locations):
        os.makedirs(os.path.dirname(self.NODATA_FILE), exist_ok=True)
        with open(self.NODATA_FILE, "w", encoding="utf-8") as f:
            f.write("\n".join(sorted(locations)))

    def _markLocationNoData(self, cc):
        """Remember that *cc* came back empty (e.g. geo-blocked) this run, so a
        status check elsewhere doesn't keep claiming a re-update would help."""
        locations = self._loadNoDataLocations()
        if cc not in locations:
            locations.add(cc)
            self._saveNoDataLocations(locations)

    def _markLocationUpdated(self, cc):
        """Clear any stale no-data marker for *cc* once it's successfully updated."""
        locations = self._loadNoDataLocations()
        if cc in locations:
            locations.discard(cc)
            self._saveNoDataLocations(locations)

    def cc(self):
        locations = [x for x in self._selectedLocations() if x] or [self._defaultLocation()]
        # Remove bouquets of not selected locations. Don't touch the ones we are updating so they retain their current position.
        for cc, filename in self._existingBouquets():
            if cc not in locations:
                self._removeBouquet(cc, filename)
        # A caller-restricted subset (e.g. "update just this one bouquet") only
        # narrows what gets (re)built below - it must never narrow the pruning
        # above, or picking a single location would delete every other one.
        yield from (self._downloadLocations if self._downloadLocations else locations)

    def _claimDownload(self):
        """Mark a download as running, False if there is one. The flag was only set by the thread that runs the
        download, so two instances that started together (the screens of two updates opened at once) both found
        it clear and downloaded at the same time."""
        with _CLAIM_LOCK:
            if self._isDownloadActive():
                return False
            self._setDownloadActive(True)
            return True

    def download(self):
        if not self._claimDownload():
            if not self.silent:
                self.session.openWithCallback(self.close, MessageBox, self.SILENT_IN_PROGRESS_TEXT, MessageBox.TYPE_INFO, timeout=30)
            logger.info("A download is in progress, %s is not started.", type(self).__name__)
            return
        logger.info("%s: download of %s", type(self).__name__, self._downloadLocations or "the selected locations")
        # Bouquets and picons are deliberately NOT blanket-cleared here, for
        # either a manual or a silent run: cc() below already removes any
        # bouquet whose location is no longer selected, a selected location's
        # bouquet is fully replaced by addOrUpdateBouquet() once its own fetch
        # succeeds, and PiconFetcher.addPicon() only queues a channel whose
        # picon file isn't already on disk. Wiping everything upfront here
        # used to force a full bouquet+picon re-fetch on every manual update
        # and left a location's bouquet permanently empty whenever its fetch
        # failed (e.g. a geo/VPN mismatch for that country), since nothing
        # then rewrote it for the rest of the run. A full reset is still
        # available as an explicit action (e.g. a "Remove picons" button)
        # via PiconFetcher(...).removeall(), just no longer automatic here.
        try:
            self._updatedLocations = []
            self._bouquetsChanged = False
            self.ccGenerator = self.cc()
            self.piconFetcher = PiconFetcher(self._picons_config(), self)
            startThread(self._downloadThread)
        except Exception:
            self._setDownloadActive(False)   # the claim, nothing runs
            raise

    def _downloadThread(self):
        """Run the entire download workflow in a background thread, after the update of another plugin (DOWNLOAD_LOCK)."""
        if not acquireDownloadLock(type(self).__name__, lambda: reactor.callFromThread(self.updateStatus, self.WAITING_FOR_OTHER_TEXT),
                                   lambda: self.cancelled):
            if not self.cancelled:   # (cancelled: cleanup() has cleared the flag, and a silent update may have claimed it since)
                self._setDownloadActive(False)   # Enigma2 shuts down
            return
        try:
            self._managerThread()
            waitForEpgImport()
        except ShutdownAbort:
            logger.info("Enigma2 is shutting down: the download is stopped")
            self._setDownloadActive(False)
        except Exception as e:
            logger.error("Error in download thread: %s", e)
            self._setDownloadActive(False)
        finally:
            DOWNLOAD_LOCK.release()

    def _managerThread(self):
        if self.cancelled:   # the download screen was left: no further location (cleanup() has cleared the flag)
            logger.info("%s: the update is cancelled", type(self).__name__)
            return
        self._setDownloadActive(True)
        if cc := next(self.ccGenerator, None):
            self._downloadBouquetThread(cc)
        else:
            self.channelsList.clear()
            self.categories.clear()
            self._clearPluginState()
            self._setDownloadActive(False)
            self.ccGenerator = None
            if self.piconFetcher.piconList:
                self.total = len(self.piconFetcher.piconList)
                reactor.callFromThread(self.updateProgressBar, 0)
                reactor.callFromThread(self.updateAction, self.PICONS_LABEL)
                reactor.callFromThread(self.updateStatus, self.FETCHING_PICONS_TEXT)
                self.piconFetcher.fetchPicons()
                reactor.callFromThread(self.updateProgressBar, self.total)
            self.piconFetcher = None
            if self.epgimport_missing:
                # Surfaced once here instead of only as a per-region debug-log
                # print: otherwise bouquets/channels update fine and nothing
                # ever indicates *why* the guide stayed empty.
                reactor.callFromThread(self.updateStatus, self.EPGIMPORT_MISSING_TEXT)
                time.sleep(5)
            reactor.callFromThread(self.updateStatus, self.UPDATE_COMPLETED_TEXT)
            time.sleep(3)
            if self._bouquetsChanged:
                self._bouquetsChanged = False
                reactor.callFromThread(refreshChannelList)   # instead of a restart of Enigma2
            reactor.callFromThread(self.exitOk)
            reactor.callFromThread(self.start)

    def manager(self):
        """Legacy entry point - redirects to threaded version."""
        startThread(self._managerThread)

    def _downloadBouquetThread(self, cc):
        self.bouquet = []
        self.resolved_count = 0
        self.bouquetCC = cc
        self.bouquetProxy = self._proxyEnabled()   # the setting this bouquet is built for, even if it is changed meanwhile
        self.bouquetGuide = self.guide or not os.path.isfile(BOUQUET_DIR + self.BOUQUET_FILE % cc)
        self.tsid = self.TSIDS.get(cc, "0")
        self._beginServiceIds()
        reactor.callFromThread(self.stop)
        self.channelsList.clear()
        self.categories.clear()
        self.m3uEntries.clear()
        self._clearPluginState()
        reactor.callFromThread(self.updateAction, cc)
        reactor.callFromThread(self.updateProgressBar, 0)
        reactor.callFromThread(self.updateStatus, self.PROCESSING_TEXT)

        try:
            self._buildBouquet(cc)
        except Exception as e:
            # A single location's failure (network error, bad API response, ...)
            # must not abort the remaining selected locations - log it and move
            # on to the next one via the same path a successful location uses.
            logger.error("%s: failed to update, skipping to the next location: %s", cc, e)
            self._managerThread()

    BOUQUET_CHUNK = 40   # services handed to Enigma2 per call (see _writeBouquet)
    BOUQUET_CHUNK_PAUSE = 0.25   # seconds the main thread gets between two calls

    def _writeBouquet(self, bouquet_name, bouquet_file, services):
        """Hand *services* to Enigma2's bouquet database, a chunk per call on the reactor thread.

        eDVBDB.addOrUpdateBouquet() with the whole list is one call that takes the main thread (and the GIL, so every
        other thread as well) for as long as it needs: about 11 ms a service, 5 s for a bouquet of 467 channels with
        long stream addresses, during which the GUI stood still. Per chunk the reactor gets time in between, the
        bouquet fills up step by step. appendServicesToBouquet() puts each service in front of the ones there, so the
        chunks go last to first (within a chunk the order is kept). Without that method (an Enigma2 build that doesn't
        have it) the bouquet is written in one call."""
        database = eDVBDB.getInstance()
        append = getattr(database, "appendServicesToBouquet", None)
        if append is None or len(services) <= self.BOUQUET_CHUNK:
            callOnReactor(database.addOrUpdateBouquet, bouquet_name, bouquet_file, services, False)
            return
        starts = list(range(0, len(services), self.BOUQUET_CHUNK))
        for index, start in enumerate(reversed(starts)):
            chunk = services[start:start + self.BOUQUET_CHUNK]
            if index == 0:   # empties the bouquet (or creates it) and takes the last chunk
                callOnReactor(database.addOrUpdateBouquet, bouquet_name, bouquet_file, chunk, False)
            else:
                callOnReactor(append, bouquet_file, chunk)
            time.sleep(self.BOUQUET_CHUNK_PAUSE)

    def _buildBouquet(self, cc):
        channels = sorted(self._fetchChannels(cc), key=lambda x: x["number"])
        for channel in channels:
            self.buildM3U(channel)
        self._saveServiceIds()

        # Sort categories alphabetically, and channels within each category by name
        self.categories.sort(key=str.casefold)
        for _group, channels_in_group in self.channelsList.items():
            channels_in_group.sort(key=lambda ch: ch[2].casefold())

        # Not len(channels): a plugin's buildM3U() may silently drop entries
        # (e.g. an ignore list), and updateprogress()'s category/chitem walk
        # must match the real entry count exactly, or it runs past the last
        # category before self.total is reached and the run never reaches 100%.
        self.total = sum(len(v) for v in self.channelsList.values())

        if len(self.categories) == 0:
            reason, detail = self._fetchFailure(cc) or (FAIL_EMPTY, None)
            logger.error("%s: no channels (%s%s)", cc, reason, f", HTTP {detail}" if detail else "")
            if reason in (FAIL_GEO, FAIL_EMPTY):   # only these are settled, an outage may be over the next time
                self._markLocationNoData(cc)
            reactor.callFromThread(self.noCategories, cc, reason, detail)
            self._managerThread()  # no data for this location - skip it, continue with the rest of the queue
        else:
            if self.categories[0] in self.channelsList:
                self.subtotal = len(self.channelsList[self.categories[0]])
            else:
                self.subtotal = 0
            self.key = 0
            self.chitem = 0

            if self.bouquetGuide:
                self._importGuide(cc)
            else:
                logger.info("%s: the guide is left as it is (only the stream addresses changed)", cc)

            throttle = Throttle()
            for i in range(self.total + 1):
                if self.cancelled:   # the download screen was left: this bouquet is not written
                    logger.info("%s: the update is cancelled", type(self).__name__)
                    break
                self.updateprogress(param=i)
                throttle.tick()

    def updateprogress(self, param):
        if hasattr(self, "state") and self.state == 1:  # hack for exit before end
            reactor.callFromThread(self.updateProgressBar, param)
            if param < self.total:
                key = self.categories[self.key]
                if self.chitem == self.subtotal:
                    self.chitem = 0
                    found = False
                    while not found:
                        self.key += 1
                        key = self.categories[self.key]
                        found = key in self.channelsList
                    self.subtotal = len(self.channelsList[key])

                if self.chitem == 0:
                    self.bouquet.append(f"1:64:{self.key}:0:0:0:0:0:0:0::{escapeServiceName(self.categories[self.key])}")

                chid = self.channelsList[key][self.chitem][1]
                ref, stream_url, ch_name, ch_logourl = self._buildBouquetEntry(key, self.chitem)
                if stream_url:
                    self.resolved_count += 1
                    self.bouquet.append(f"{ref}:{stream_url}:{escapeServiceName(self._bouquetServiceName(ch_name))}")
                    # _buildBouquetEntry's stream_url has colons pre-escaped as %3a
                    # (required for embedding in the colon-joined bouquet string
                    # above) - the M3U export needs a real, plain URL instead, so
                    # this reverses that one escaping step rather than writing
                    # "https%3a//..." as literal text into the playlist file.
                    self.m3uEntries.setdefault(key, []).append((chid, ch_name, ch_logourl, stream_url.replace("%3a", ":")))
                    self.piconFetcher.addPicon(ref, ch_name, ch_logourl, self.silent)
                else:
                    # No resolvable stream this build (e.g. a transient API
                    # failure for this one channel) - skip it entirely rather
                    # than writing a bouquet line with an empty URL slot.
                    logger.debug("%s: no resolvable stream URL, skipping from bouquet", ch_name)
                self.chitem += 1
                reactor.callFromThread(self.updateStatus, self.WAITING_FOR_CHANNEL_TEXT + ch_name)
            elif self.total > 0 and self.resolved_count == 0:
                # Every channel's stream URL failed to resolve (e.g. a geo/VPN
                # mismatch for this location's streaming endpoint specifically,
                # even though its channel list fetched fine) - writing self.bouquet
                # here would replace a previously good bouquet with one that has
                # only category headers and no channels. Leave it untouched and
                # move on, the same as the no-categories case above.
                logger.error("%s: no channel resolved a stream URL, leaving existing bouquet unchanged", self.bouquetCC)
                reason, detail = self._streamFailure(self.bouquetCC) or (FAIL_NOSTREAM, None)
                if reason in (FAIL_GEO, FAIL_EMPTY):   # settled: the location is blocked, not worth asking again
                    self._markLocationNoData(self.bouquetCC)
                reactor.callFromThread(self.noCategories, self.bouquetCC, reason, detail)
                self._managerThread()
            else:
                self._updatedLocations.append(self.bouquetCC)
                self._markLocationUpdated(self.bouquetCC)
                bouquet_name = self._bouquetName(self.bouquetCC)
                bouquet_file = self.BOUQUET_FILE % self.bouquetCC
                bouquet_path = "/etc/enigma2/" + bouquet_file
                previous = readBouquet(bouquet_path)   # before the file is replaced
                # (lower case: Enigma2 writes the hex fields of the references that way, the bouquet is built upper case)
                if previous is None or [x.lower() for x in previous[1]] != [x.lower() for x in self.bouquet]:
                    self._bouquetsChanged = True   # the channel list that is open shows the old ones
                # Wait for it: it runs on the reactor thread, and the patch below reads and rewrites the very file it
                # writes. Not waiting, the patch could read the old bouquet before it was replaced and write that
                # back over the new one: Enigma2 then runs with the new addresses until the next restart, and loads
                # the old ones from the file then (lazy addresses of the stream proxy replaced by direct ones).
                self._writeBouquet(bouquet_name, bouquet_file, self.bouquet)
                patchBouquetName(bouquet_path, bouquet_name)
                self._afterBouquetWritten(self.bouquetCC, bouquet_name)
                self._storeVariants(self.bouquetCC, self.bouquetProxy)
                if self.bouquetGuide:   # else the next update stays due when it was: the guide it brings is not that of now
                    os.makedirs(os.path.dirname(self.TIMER_FILE), exist_ok=True)  # create config folder recursive if not exists
                    with open(self.TIMER_FILE, "w", encoding="utf-8") as f:
                        f.write(str(time.time()))
                time.sleep(self.FINALIZE_DELAY)  # let the reactor paint 100% before the next phase resets it to 0%
                self._managerThread()

    # ------------------------------------------------------------------
    # No-op defaults, overridden by the interactive Screen and the silent timer
    # ------------------------------------------------------------------

    def start(self):
        pass

    def stop(self):
        pass

    def exitOk(self, answer=None):
        pass

    def updateProgressBar(self, param):
        pass

    def updateStatus(self, name):
        pass

    def updateAction(self, cc=""):
        pass

    def noCategories(self, cc="", reason=None, detail=None):
        pass


class TVDownloadScreenMixin:
    """Shared UI plumbing for the interactive download-progress Screen.

    The host class (which must also inherit its plugin's TVDownloadBase
    subclass and Screen, in that order) still owns __init__ (skinName, title
    and widget creation need the plugin's own translated strings), and must
    define EXIT_CONFIRM_TEXT plus a _restartSilentTimer() hook.
    """

    def init(self):
        self["progress"].setValue(0)
        threads.deferToThread(self.download)

    def exit(self):
        self.session.openWithCallback(self.cleanup, MessageBox, self.EXIT_CONFIRM_TEXT, MessageBox.TYPE_YESNO, timeout=30)

    def cleanup(self, answer=None):
        if answer:
            # Cancels the update: one that waits for the update of another plugin does not start, one that runs stops at its next
            # channel (updateprogress: state) or location (_managerThread). What has been written so far is kept.
            self.cancelled = True
            self.state = 0
            self._setDownloadActive(False)
            self.exitOk(answer)

    def exitOk(self, answer=True):
        if answer and getattr(self, "session", None) is not None:   # not if the screen has been closed meanwhile (it has lost its session)
            if self.session.current_dialog is not self:
                # A message is still on top of this screen (e.g. "no data for this region", shown for 10 s while the
                # update went on): Session.close asserts that the screen to close is the one on top, so closing now
                # fails, the setup behind this screen never gets to save its settings, and the screen stays open.
                # Tried again by an eTimer: a reactor.callLater is not run while nothing else wakes the twisted reactor,
                # which is the case here (the update is over), and the screen was never closed.
                self.exitTimer = eTimer()
                self.exitTimer.callback.append(lambda: self.exitOk(answer))
                self.exitTimer.start(500, True)
                return
            self._restartSilentTimer()
            self.close(self._updatedLocations)

    def updateProgressBar(self, param):
        try:
            progress = min(((param + 1) * 100) // self.total, 100)
        except Exception:
            progress = 0
        logger.debug("progress: %s", progress)
        self["progress"].setValue(progress)
        try:
            self["wait"].text = str(progress) + " %"
        except KeyError:   # the screen of the plugin has no such label (a traceback in the log for every update)
            pass

    def updateStatus(self, name):
        self["status"].text = name


class TVDownloadSilentMixin:
    """Shared background/silent-timer plumbing for FAST-channel TV Cockpit plugins.

    The host class still owns __init__ (it must call the plugin's
    TVDownloadBase.__init__(self, silent=True) and create self.timer), and
    must define BOUQUET_MARKER, FRIENDLY_NAME and LOCATION_WORD.
    """

    def init(self, session):  # called on session start
        self.session = session
        with open("/etc/enigma2/bouquets.tv", "r", encoding="utf-8") as f:
            bouquets = f.read()
        if self.BOUQUET_MARKER in bouquets:
            self.start(True)

    def start(self, fromSessionStart=False):
        self.stop()
        minutes = UPDATE_INTERVAL_MINUTES
        if fileExists(self.TIMER_FILE):
            with open(self.TIMER_FILE, "r", encoding="utf-8") as f:
                last = float(f.read().strip())
            minutes -= int((time.time() - last) / 60)
            if minutes < 0:
                minutes = 1  # do we want to do this so close to reboot
        self.timer.startLongTimer(minutes * 60)
        if not fromSessionStart:
            self.afterUpdateCallbacks()

    def stop(self):
        self.timer.stop()

    def afterUpdateCallbacks(self):
        for f in self.afterUpdate:
            if callable(f):
                f()

    def noCategories(self, cc="", reason=None, detail=None):  # pylint: disable=unused-argument
        # Just a per-location notice now - the queue continues with the next
        # location (TVDownloadBase._buildBouquet), and the timer/TIMER_FILE
        # bookkeeping this used to do here happens once, correctly, at the
        # true end of the run (TVDownloadBase._managerThread's finalize branch).
        logger.debug("There is no data for %s (%s), it is possible that %s is not available in your %s.", cc, reason, self.FRIENDLY_NAME, self.LOCATION_WORD)


_EPG_IMPORT_QUEUE = queue.SimpleQueue()
_EPG_IMPORT_THREAD = []   # the one worker, started by the first job
_EPG_IMPORT_LOCK = threading.Lock()


def _epgImportWorker():
    throttle = Throttle()   # thousands of events after a download: gives way to the main thread (see Throttle)
    while True:
        job = _EPG_IMPORT_QUEUE.get()
        try:
            job()
        except Exception as e:   # pylint: disable=broad-except
            logger.error("EPG import job failed: %s", e)
        throttle.tick()


def _queueEpgJob(job):
    with _EPG_IMPORT_LOCK:
        if not _EPG_IMPORT_THREAD:
            thread = threading.Thread(target=_epgImportWorker, name="EPGImport", daemon=True)
            thread.start()
            _EPG_IMPORT_THREAD.append(thread)
    _EPG_IMPORT_QUEUE.put(job)


def queueEpgImport(epgcache, log_prefix, sref, events, on_failure=None):
    """Import *events* of the service *sref* into *epgcache* on the EPG import thread, in the order of the calls.

    eEPGCache.importEvents() releases the Python lock but takes the lock of the EPG cache on the calling thread, which
    the EIT reader and every EPG lookup hold as well: on the main thread a single call took 230-560 ms (logged as
    "importEvents took ..."), which shows the busy spinner. Chunking the events doesn't help (one event per call took
    just as long), so the calls are made on a thread of their own and the main thread never waits for the lock.
    *on_failure* is called (on that thread) if the import raised."""
    def job():
        started = time.monotonic()
        try:
            epgcache.importEvents(sref, events)
        except Exception as e:   # pylint: disable=broad-except
            logger.error("%s: importEvents failed for %s: %s", log_prefix, sref, e)
            if on_failure:
                on_failure()
        elapsed = time.monotonic() - started
        if elapsed > 0.1:   # would have been a main thread stall (busy spinner) of this length
            logger.debug("%s: importEvents took %.0f ms for %s (EPG import thread)", log_prefix, elapsed * 1000, sref)
    _queueEpgJob(job)


def queueEpgImportDone(callback):
    """Call *callback* on the EPG import thread once everything queued before it has been imported."""
    _queueEpgJob(callback)


def importXMLTVGuide(epgcache, log_prefix, path, xmltv_bytes, channels_map):
    """Import EPG events from an XMLTV byte blob into eEPGCache via EPGImport's
    converter, using a pre-built {channel_id: service_ref} mapping.

    *xmltv_bytes* is also written to *path*, a supplementary artifact for
    tools other than Enigma2's own EPG cache to consume, from the same guide
    data already fetched here. Best-effort: a failure to write it doesn't
    affect the return value or abort the actual eEPGCache import below.

    Returns False if the EPGImport plugin itself isn't installed (the import
    was skipped entirely, not just unsuccessful) so callers can surface this
    to the user instead of it only ever showing up as a debug-log print
    nobody reads - this is a hard requirement (there is no fallback path),
    so silently no-op'ing left users with bouquets/channels updating fine
    and no indication at all of why the guide stayed empty. Returns True
    otherwise, regardless of how many events actually matched a channel
    (that part already gets its own "N EPG events imported" print).
    """
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as fp:
            fp.write(xmltv_bytes)
    except OSError as e:
        logger.error("%s: failed to write XMLTV guide to %s: %s", log_prefix, path, e)

    try:
        from Plugins.Extensions.EPGImport.xmltvconverter import XMLTVConverter
    except ImportError:
        logger.error("%s: EPGImport not available, skipping EPG import", log_prefix)
        return False

    try:
        xmltv_parser = XMLTVConverter(channels_map, {})
        evt_cnt = 0
        fail_cnt = [0]  # mutable cell - changed by the EPG import thread, can't rebind a plain int from there

        def _countFailure():
            fail_cnt[0] += 1

        def _logSummary():
            if fail_cnt[0]:
                logger.error("%s: %s of %s EPG events failed to import (see errors above)", log_prefix, fail_cnt[0], evt_cnt)
            else:
                logger.debug("%s: %s EPG events imported", log_prefix, evt_cnt)

        throttle = Throttle()   # parsing the guide of a whole region: gives way to the main thread (see Throttle)
        for item in xmltv_parser.enumFile(BytesIO(xmltv_bytes)):
            throttle.tick()
            if not item:
                continue
            sref, event = item
            queueEpgImport(epgcache, log_prefix, sref, [event], _countFailure)
            evt_cnt += 1

        # Reported after the last event, so it is the real outcome instead of the enumerate-time
        # event count, which used to log "imported" even when importEvents() itself threw.
        queueEpgImportDone(_logSummary)
    except Exception as e:
        logger.error("%s: EPG import error: %s", log_prefix, e)
    return True
