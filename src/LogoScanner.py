# Copyright (C) 2018-2027 by xcentaurix
# License: GNU General Public License v3.0

"""Finds the end of an ad break in a recording (.ts, H.264) by the logo of the channel.

Only single key frames are read from the file and decoded with ffmpeg (in batches: starting ffmpeg takes longer than decoding a
picture). The logo is learned from the recording itself: the median of the edges in the corners of pictures spread over an hour
keeps what stands still. The parts of the logo are compared one by one: in the trailers of an ad break RTL shows its logo without
the "HD" that it has in the programme.

The logos that were learned from long recordings are saved for their channel: RTL and SAT.1 have theirs further down in a film with
black bars. They are used in addition to the one of the recording, and alone as long as the recording (a new timeshift) is too short to
learn it.

Pluto has no logo, but its ads are encoded in another way than the programme: the settings of the encoder (the sequence parameter
set, SPS) that come with every key frame tell them apart, and nothing has to be decoded.

Some channels (Samsung TV: Free Comedy, Filmgold) announce their ad breaks in the stream (SCTE-35): then only that is read.

No enigma2 in here, and nothing that must run in the main thread: use it in a thread of its own."""

import json
import os
import struct
import subprocess
import tempfile
from collections import Counter
from threading import Lock
from .Debug import logger


PTS_SECOND = 90000
PTS_MASK = (1 << 33) - 1
PACKET = 188
READ_SIZE = PACKET * 1000
MAX_READ = PACKET * 40000           # 7.5 MB: a key frame has to begin and end within it
MAX_SCRAMBLED = 200 * 1000 * 1000   # how far into the file the first key frame is looked for, if the start is scrambled
FIELD_DISTANCE = 2000               # PTS: the second field of a picture is at most 20 ms behind the first

TILE_W, TILE_H = 240, 135           # a corner is a quarter of the picture wide and high, scaled to this
TILE_SIZE = TILE_W * TILE_H
CORNERS = ("0:0", "iw-iw/4:0", "0:ih-ih/4", "iw-iw/4:ih-ih/4")

LEARN_PICTURES = 31
LEARN_WINDOW = 30 * 60              # seconds before and after the position
LEARN_AGAIN = 10 * 60               # seconds from the position it was learned at: if no end is found, the logo may be another one here
MIN_LEARN_LENGTH = 10 * 60          # seconds: in a shorter recording an ad could be taken for the logo
MIN_EDGE = 8                        # brightness step of an edge of the logo
MIN_LOGO_POINTS = 80
MIN_PART_POINTS = 60
MIN_PRESENCE = 0.75                 # of the pictures with the most frequent edges of a corner: what is there more rarely is no logo
MIN_SAVE_LENGTH = 20 * 60           # seconds: in a shorter recording an ad break with trailers could spoil the logo ("RTL" without the "HD")
MIN_SAVE_POINTS = 200               # a logo that is saved for the channel has at least so many points,
MIN_SAVE_HEIGHT = 8                 # is so many lines high (the edge of the black bar of a film is one line)
MIN_SAVE_PRESENCE = 0.5             # and is complete in so many of the pictures
MAX_SAVED = 4                       # logos of a channel, the one that was there last is the first
MIN_SAVED_PRESENCE = 0.25           # a saved logo is there if it is complete in so many of the pictures
MIN_MATCH = 0.5                     # correlation from which on a part of the logo is there
BRIGHT = 160                        # brightness from which on a part of the (white) logo may be invisible
MAX_BRIGHT_START = 15               # seconds: how far a bright start of the programme can go back

MAX_POSITION_ERROR = 20             # seconds
BATCH = 12
FIRST_STEP = 5                      # seconds between two pictures of the first batch, then
STEP = 10
MAX_BREAK_START = 90                # seconds: the break has to begin within this time
MAX_BREAK = 15 * 60
LEAD_TIME = 2                       # seconds: the end of the ads is shown, so that the change to the programme can be seen

# the settings of the clip that Pluto fills its ad breaks with (DE and US, 2026): 1280x720, 30 pictures per second
PLUTO_ADS = bytes.fromhex("6764001facd9405005bb0110000003001000000303c0f1831960")
MAX_ADS = 0.75                      # of the pictures: with more of them the programme has the same settings

CUE_STREAM = 0x86                   # the stream type of SCTE-35
CUE_SECTION = 0xfc
SPLICE_INSERT = 5
CUE_STEP = 30                       # seconds of the recording that are searched for cues at once
MAX_CUE_AHEAD = 60                  # seconds: a cue comes a few seconds before the time it announces
MAX_CUE_LATE = 5                    # seconds: or it is behind the key frame before that time
CUE_SEARCH = 10                     # seconds before the end of the ads from which on its key frame is looked for

MISSING, HIDDEN, PARTLY, COMPLETE = range(4)
FOUND, NO_LOGO, NO_BREAK, NO_END, CANCELLED, FAILED = "found", "no logo", "no break", "no end", "cancelled", "failed"


class ScanCancelled(Exception):
    pass


class Picture():

    def __init__(self, offset, end, time, data):
        self.offset = offset        # where it was looked for in the file, and where the search for the next one goes on
        self.end = end
        self.time = time            # PTS from the start of the file
        self.data = data


class Cue():

    def __init__(self, ads, time, length):
        self.ads = ads              # True: the ads begin, False: the programme goes on
        self.time = time            # PTS from the start of the file
        self.length = length        # of the ads, None if it is not announced


class LogoScanner():

    def __init__(self, path, logo_dir=None):
        self.path = path
        self.logo_dir = logo_dir    # where the logos of the channels are saved
        self.video_pid = None
        self.first_pts = None
        self.logo = None            # (corner, [part, ...]), a part is a list of (index, distance to the neighbour, edge)
        self.logo_time = 0
        self.ad_settings = None     # the settings of the encoder that only the ads have: used instead of the logo
        self.pluto_ads = True       # False: the programme has the settings of the ads
        self.logos = []             # those that are looked for: the one of the recording and the saved ones of the channel
        self.provisional = False    # learned from a recording that is too short for saving the logo: to be learned again
        self.young = False          # learned from a short recording, which may have been ads mostly: not used again
        self.cue_pid = None         # of the stream that announces the ad breaks, 0: there is none
        self.one_decoder = True
        self.cancelled = False
        self.lock = Lock()          # a scan waits until the logo is learned

    def cancel(self):
        self.cancelled = True

    def renew(self):
        """A scanner for the same file that is not cancelled and knows what this one has learned."""
        scanner = LogoScanner(self.path, self.logo_dir)
        scanner.logo, scanner.logo_time, scanner.one_decoder = self.logo, self.logo_time, self.one_decoder
        scanner.ad_settings, scanner.pluto_ads, scanner.young = self.ad_settings, self.pluto_ads, self.young
        scanner.cue_pid, scanner.provisional = self.cue_pid, self.provisional
        return scanner

    def checkCancelled(self):
        if self.cancelled:
            raise ScanCancelled()

    # reading key frames

    @staticmethod
    def getPayload(data, i):
        return i + 4 + (data[i + 4] + 1 if data[i + 3] & 0x20 else 0)

    @staticmethod
    def getPts(data, o):
        """The PTS of the PES header at o, None if it has none."""
        if not data[o + 7] & 0x80:
            return None
        p = data[o + 9:o + 14]
        return ((p[0] >> 1) & 7) << 30 | p[1] << 22 | (p[2] >> 1) << 15 | p[3] << 7 | p[4] >> 1

    @staticmethod
    def findSync(data):
        for i in range(min(PACKET, len(data) - 2 * PACKET)):
            if data[i] == data[i + PACKET] == data[i + 2 * PACKET] == 0x47:
                return i
        return None

    def readPicture(self, offset):
        """The first key frame at or behind offset, None if there is none (end of the file, not H.264, scrambled)."""
        self.checkCancelled()
        offset = max(0, int(offset))
        data = bytearray()
        picture = None
        picture_pts = None
        pid = self.video_pid
        with open(self.path, "rb", buffering=0) as f:
            f.seek(offset)
            i = None
            while len(data) < MAX_READ:
                block = f.read(READ_SIZE)
                if not block:
                    return None
                data += block
                if i is None:
                    i = self.findSync(data)
                    if i is None:
                        return None
                while i + PACKET <= len(data):
                    start = i
                    i += PACKET
                    flags = data[start + 1]
                    packet_pid = (flags & 0x1f) << 8 | data[start + 2]
                    if (pid is not None and packet_pid != pid) or data[start] != 0x47 or data[start + 3] & 0xc0 or not data[start + 3] & 0x10:
                        continue
                    o = self.getPayload(data, start)
                    if flags & 0x40 and o + 14 <= i and data[o:o + 3] == b"\0\0\1":
                        if pid is None:
                            if not 0xe0 <= data[o + 3] <= 0xef:
                                continue
                            pid = packet_pid
                        pts = self.getPts(data, o)
                        payload = data[o + 9 + data[o + 8]:i]
                        if picture is not None:
                            # the second field of an interlaced picture belongs to it, anything else is the next picture
                            if pts is not None and (pts - picture_pts) & PTS_MASK > FIELD_DISTANCE:
                                self.video_pid = pid
                                if self.first_pts is None:
                                    self.first_pts = picture_pts
                                return Picture(offset, offset + start, (picture_pts - self.first_pts) & PTS_MASK, bytes(picture))
                        elif pts is not None and self.hasNal(payload, 7):      # broadcasts send the sequence parameters with every key frame
                            picture = bytearray()
                            picture_pts = pts
                        if picture is not None:
                            picture += payload
                    elif picture is not None:
                        picture += data[o:i]
        return None

    @staticmethod
    def findNal(data, nal_type):
        """Where the first NAL unit of the type begins (behind the start code), -1 if there is none."""
        pos = data.find(b"\0\0\1")
        while 0 <= pos < len(data) - 3:
            if data[pos + 3] & 0x9f == nal_type:
                return pos + 3
            pos = data.find(b"\0\0\1", pos + 3)
        return -1

    def hasNal(self, data, nal_type):
        return self.findNal(data, nal_type) >= 0

    def getSettings(self, picture):
        """The settings of the encoder (SPS) that come with the key frame."""
        start = self.findNal(picture.data, 7)
        end = picture.data.find(b"\0\0\1", start)
        return picture.data[start:end].rstrip(b"\0")

    def isScrambled(self, offset):
        with open(self.path, "rb") as f:
            f.seek(offset)
            data = f.read(READ_SIZE)
        sync = self.findSync(data)
        flags = data[sync + 3::PACKET] if sync is not None else b""
        return sum(1 for flag in flags if flag & 0xc0) > len(flags) // 2

    def findFirstPicture(self, size):
        """The first key frame of the file. Its start may be scrambled: the channel was not descrambled yet when the recording began."""
        offset = 0
        picture = self.readPicture(offset)
        while not picture and offset + MAX_READ < min(size, MAX_SCRAMBLED) and self.isScrambled(offset):
            offset += MAX_READ
            picture = self.readPicture(offset)
        if picture and offset:
            logger.info("the start is scrambled, the first key frame is behind: %s", offset)
        return picture

    def findPosition(self, time):
        """(offset of the time in the file, bytes per second of the file)"""
        size = os.path.getsize(self.path)
        first = self.findFirstPicture(size)
        last = None
        tail = 4 * 1024 * 1024
        while first and not last and tail < size:
            last = self.readPicture(size - tail)
            tail *= 2
        if not last or last.time <= PTS_SECOND:
            return None, 0
        rate = (last.offset - first.offset) * PTS_SECOND / last.time
        low, high = (first.offset, 0), (last.offset, last.time)
        if time >= last.time:
            return last.offset, rate
        offset = 0
        for _ in range(10):
            offset = low[0] + (high[0] - low[0]) * (time - low[1]) / (high[1] - low[1])
            picture = self.readPicture(offset)
            if not picture or not low[1] <= picture.time <= high[1]:
                break               # the PTS does not run through the file, or this is its end
            if abs(picture.time - time) < PTS_SECOND:
                break
            if picture.time < time:
                low = (offset, picture.time)
            else:
                high = (offset, picture.time)
            if high[1] - low[1] < PTS_SECOND:
                break
        picture = self.readPicture(offset)
        if not picture or abs(picture.time - time) > MAX_POSITION_ERROR * PTS_SECOND:
            logger.info("the position was not found, the PTS does not run through the file")
            return None, 0
        return int(offset), rate

    # announced ad breaks

    def getSections(self, data, pid):
        """(position in data, section) of the sections that begin in the packets of the pid, as far as they are in one packet."""
        sync = self.findSync(data)
        header = bytes((0x47, 0x40 | pid >> 8, pid & 0xff))
        pos = data.find(header) if sync is not None else -1
        while 0 <= pos <= len(data) - PACKET:
            if (pos - sync) % PACKET == 0:
                packet = data[pos:pos + PACKET]
                start = self.getPayload(packet, 0)
                if packet[3] & 0x10 and start < PACKET:
                    yield pos, packet[start + 1 + packet[start]:]
            pos = data.find(header, pos + 1)

    def findCuePid(self):
        """The PID of the stream that announces the ad breaks, 0 if there is none."""
        if self.cue_pid is None:
            with open(self.path, "rb") as f:
                data = f.read(MAX_READ)
            pat = next((section for _pos, section in self.getSections(data, 0) if section[:1] == b"\0"), b"")
            programs = [pat[i:i + 4] for i in range(8, min(len(pat), 3 + (int.from_bytes(pat[1:3], "big") & 0xfff)) - 7, 4)]
            pmt_pid = next((int.from_bytes(program[2:], "big") & 0x1fff for program in programs if program[:2] != b"\0\0"), None)
            pmt = b""
            if pmt_pid:
                pmt = next((section for _pos, section in self.getSections(data, pmt_pid) if section[:1] == b"\2"), b"")
            if len(pmt) < 12:
                return 0                # a recording that has just begun: it may come yet
            self.cue_pid = 0
            pos = 12 + (int.from_bytes(pmt[10:12], "big") & 0xfff)
            end = min(len(pmt), 3 + (int.from_bytes(pmt[1:3], "big") & 0xfff) - 4)
            while pos + 5 <= end:
                if pmt[pos] == CUE_STREAM:
                    self.cue_pid = int.from_bytes(pmt[pos + 1:pos + 3], "big") & 0x1fff
                    logger.info("the ad breaks are announced: PID %s", self.cue_pid)
                    break
                pos += 5 + (int.from_bytes(pmt[pos + 3:pos + 5], "big") & 0xfff)
        return self.cue_pid

    def getCue(self, section, offset):
        """The cue in the section that was found at the offset, None if it says nothing about an ad break."""
        if len(section) < 30 or section[0] != CUE_SECTION or section[4] & 0x80 or not section[13]:     # encrypted, a sign of life
            return None
        flags = section[19]
        if section[13] != SPLICE_INSERT or section[18] & 0x80 or flags & 0x50 != 0x40 or not section[20] & 0x80:
            logger.info("cue not understood: %s", section[:40].hex())
            return None
        picture = self.readPicture(offset)
        if not picture:
            return None
        adjustment = int.from_bytes(section[4:9], "big")
        time = (int.from_bytes(section[20:25], "big") + adjustment - self.first_pts) & PTS_MASK
        ahead = (time - picture.time + MAX_CUE_LATE * PTS_SECOND) & PTS_MASK
        if ahead > (MAX_CUE_AHEAD + MAX_CUE_LATE) * PTS_SECOND:
            # StreamProxyCockpit moves the PTS of the segments behind a discontinuity, but not the times in the cues
            logger.info("cue at %ss ignored, its time does not fit: %ss", picture.time // PTS_SECOND, time // PTS_SECOND)
            return None
        length = int.from_bytes(section[25:30], "big") & PTS_MASK if flags & 0x20 else None
        logger.info("cue at %ss: %s at %.2fs, length: %s", picture.time // PTS_SECOND, "ads" if flags & 0x80 else "programme",
                    time / PTS_SECOND, length and length // PTS_SECOND)
        return Cue(bool(flags & 0x80), time, length)

    def getCues(self, start, end):
        """The cues between two offsets of the file."""
        cues = []
        with open(self.path, "rb") as f:
            for offset in range(int(start), int(end), MAX_READ):
                self.checkCancelled()
                f.seek(offset)
                data = f.read(min(MAX_READ, int(end) - offset) + PACKET)
                cues += [self.getCue(section, offset + pos) for pos, section in self.getSections(data, self.cue_pid)]
        return [cue for cue in cues if cue]

    def scanCues(self, position, offset, rate, on_progress):
        """(FOUND, time to seek to) or (reason, None), None if no ad break is announced around the position."""
        step = CUE_STEP * rate
        last = None                     # the last cue before the position
        start = offset
        while not last and start > 0 and offset - start < MAX_BREAK * rate:
            cues = self.getCues(max(0, start - step), start)
            start = max(0, start - step)
            last = cues[-1] if cues else None
        end = None
        in_ads = False
        if last and last.ads:
            end = last.time + last.length if last.length else None
            in_ads = end is None or end > position
        elif last and last.time > position:
            in_ads, end = True, last.time       # the last seconds of the ads
        known = last is not None
        if not in_ads:
            end = None
        if not in_ads or last.ads:
            # the end is announced once more shortly before it, the ads may be shorter or longer than announced at their start
            limit = end or position + (MAX_BREAK_START if known and not in_ads else MAX_BREAK) * PTS_SECOND
            start = offset
            done = False
            while not done:
                picture = self.readPicture(start)
                if not picture or picture.time > limit:
                    break
                if on_progress:
                    on_progress(max(position, picture.time))
                for cue in self.getCues(start, start + step):
                    if cue.time <= position and not cue.ads:
                        continue
                    known = True
                    if not cue.ads:             # without a start: the recording began in the ads
                        in_ads, end, done = True, cue.time, True
                        break
                    if not in_ads:
                        if cue.time - position > MAX_BREAK_START * PTS_SECOND:
                            done = True
                            break
                        in_ads = True
                        end = cue.time + cue.length if cue.length else None
                        limit = end or cue.time + MAX_BREAK * PTS_SECOND
                start += step
        if not known:
            return None
        if not in_ads:
            return NO_BREAK, None
        time = self.findCueStart(end) if end else None
        return (FOUND, time) if time is not None else (NO_END, None)

    def findCueStart(self, end):
        """The time to seek to for the end of the ads, None if it is not recorded yet."""
        offset, rate = self.findPosition(max(0, end - CUE_SEARCH * PTS_SECOND))
        before = None
        picture = self.readPicture(offset) if rate else None
        while picture and picture.time < end - PTS_SECOND // 10:
            before = picture
            picture = self.readPicture(picture.end)
        return self.getStartTime(before or picture, picture) if picture else None

    # decoding

    def runFfmpeg(self, inputs, filters, size, data=None):
        """The gray pictures of size bytes that come out of the filters."""
        self.checkCancelled()
        cmd = ["nice", "-n", "10", "ffmpeg", "-v", "error"] + inputs
        cmd += ["-filter_complex", filters, "-fps_mode", "passthrough", "-f", "rawvideo", "-pix_fmt", "gray", "-"]
        process = subprocess.run(cmd, input=data, capture_output=True, timeout=60, check=False)
        if process.stderr:
            logger.debug("ffmpeg: %s", process.stderr[-300:])
        self.checkCancelled()
        out = process.stdout
        return [out[i:i + size] for i in range(0, len(out) - size + 1, size)]

    def decode(self, pictures, picture_filter, filters, size):
        """The gray pictures of size bytes that the filters make of the pictures, None for those that can't be decoded."""
        if not pictures:
            return []
        # one decoder for all of them is the fastest, but it takes them for a video and drops those that seem to come too late in it
        # (of the key frames of ARD, which are no IDR pictures, nearly all) or that look like a part of the one before (ZDF)
        if self.one_decoder and all(self.hasNal(picture.data, 5) for picture in pictures):
            result = self.runFfmpeg(["-threads", "2", "-skip_loop_filter", "all", "-f", "h264", "-i", "-"], f"{picture_filter},format=gray,setsar=1,{filters}",
                                    size, b"".join(picture.data for picture in pictures))
            if len(result) == len(pictures):
                return result
        self.one_decoder = False
        # a decoder for each picture
        with tempfile.TemporaryDirectory(prefix="adskip") as tmp_dir:
            inputs = []
            graph = ""
            for i, picture in enumerate(pictures):
                path = os.path.join(tmp_dir, f"{i}.h264")
                with open(path, "wb") as f:
                    f.write(picture.data)
                inputs += ["-threads", "1", "-skip_loop_filter", "all", "-f", "h264", "-i", path]
                graph += f"[{i}:v]trim=end_frame=1,{picture_filter},format=gray,setsar=1[p{i}];"
            graph += "".join(f"[p{i}]" for i in range(len(pictures))) + f"concat=n={len(pictures)},{filters}"
            result = self.runFfmpeg(inputs, graph, size)
        if len(result) == len(pictures):
            return result
        logger.debug("%s pictures decoded, not %s", len(result), len(pictures))
        if len(pictures) == 1:
            return [None]
        return [self.decode([picture], picture_filter, filters, size)[0] for picture in pictures]

    def getTiles(self, pictures, corner):
        """The corner of each picture, None for those that can't be decoded."""
        return self.decode(pictures, f"crop=iw/4:ih/4:{CORNERS[corner]},scale={TILE_W}:{TILE_H}", "null", TILE_SIZE)

    # the logo

    def prepare(self, position):
        """Learns the logo ahead of the first scan. False if the recording is too short for it, or for saving it (yet)."""
        with self.lock:
            try:
                offset, rate = self.findPosition(position)
                length = os.path.getsize(self.path) / rate if rate else 0
                if not rate:
                    logger.info("not learning the logo, the recording can't be scanned")
                elif self.findCuePid():
                    logger.info("not learning the logo, the ad breaks are announced")
                elif (self.logo or self.ad_settings) and not self.young and not (self.provisional and length >= MIN_SAVE_LENGTH):
                    logger.info("the logo or the settings of the ads are known")
                    return not self.provisional
                elif length < MIN_LEARN_LENGTH:
                    logger.info("not learning the logo, the recording is too short")
                    return False
                else:
                    self.logo_time = position
                    self.learnLogo(offset, rate)
                    logger.info("logo: %s", self.logo and (self.logo[0], [len(part) for part in self.logo[1]]))
                    return not self.provisional
            except ScanCancelled:
                logger.info("cancelled")
            except (OSError, subprocess.SubprocessError) as e:
                logger.error("exception: %s", e)
            return True

    def learnLogo(self, offset, rate):
        size = os.path.getsize(self.path)
        self.logo, self.ad_settings = None, None
        self.young = size / rate < MIN_LEARN_LENGTH
        self.provisional = bool(self.logo_dir) and size / rate < MIN_SAVE_LENGTH
        start = max(0, offset - LEARN_WINDOW * rate)
        end = min(size, offset + LEARN_WINDOW * rate)
        # the edges (step to the right and to the lower neighbour, 128 = none) of the four corners of each picture
        corners = "".join(f"[c{i}]crop={TILE_W}:{TILE_H}:{CORNERS[i]}[t{i}];" for i in range(4))
        filters = ("split=4[c0][c1][c2][c3];" + corners + "[t0][t1][t2][t3]vstack=inputs=4,split[x][y];"
                   "[x]convolution=0m='0 0 0 0 -1 1 0 0 0':0rdiv=1:0bias=128[dx];"
                   "[y]convolution=0m='0 0 0 0 -1 0 0 1 0':0rdiv=1:0bias=128[dy];"
                   "[dx][dy]vstack")
        pictures = [self.readPicture(start + (end - start) * i / LEARN_PICTURES) for i in range(LEARN_PICTURES)]
        pictures = [picture for picture in pictures if picture]
        settings = Counter(self.getSettings(picture) for picture in pictures).most_common()
        logger.debug("pictures with the same settings: %s", [count for _settings, count in settings])
        ads = dict(settings).get(PLUTO_ADS, 0)
        self.pluto_ads = ads <= MAX_ADS * len(pictures)
        if ads and self.pluto_ads:
            logger.info("the ads have the settings of Pluto: %s of %s pictures", ads, len(pictures))
            self.ad_settings = {PLUTO_ADS}
            return
        edges = []
        for first in range(0, len(pictures), BATCH):
            edges += self.decode(pictures[first:first + BATCH], f"scale={4 * TILE_W}:{4 * TILE_H}", filters, 8 * TILE_SIZE)
        edges = [picture for picture in edges if picture]
        logger.debug("pictures: %s", len(edges))
        if len(edges) < LEARN_PICTURES // 2:
            return
        # the median of them: what is there in most of the pictures
        radius = (len(edges) - 1) // 2
        medians = self.runFfmpeg(["-f", "rawvideo", "-pix_fmt", "gray", "-s", f"{TILE_W}x{8 * TILE_H}", "-i", "-"],
                                 f"tmedian=radius={radius}", 8 * TILE_SIZE, b"".join(edges[:2 * radius + 1]))
        if not medians:
            return
        logos = []
        for corner in range(4):
            dx = medians[0][corner * TILE_SIZE:(corner + 1) * TILE_SIZE]
            dy = medians[0][(corner + 4) * TILE_SIZE:(corner + 5) * TILE_SIZE]

            # what a programme shows in more than half of the pictures (the amounts of a quiz show, SAT.1) is in the median too, but it
            # is there more rarely than the logo
            groups = [(self.countPictures(edges, corner, [self.getPart(dx, dy, group[2])]), group) for group in self.getGroups(dx, dy)]
            most = max((count for count, group in groups if len(group[2]) >= MIN_PART_POINTS), default=0)
            logger.debug("corner: %s, pictures with, points of the groups: %s", corner,
                         [(count, len(group[2])) for count, group in groups if len(group[2]) >= MIN_PART_POINTS])
            parts = self.getParts(dx, dy, [group for count, group in groups if count >= MIN_PRESENCE * most])
            points = sum(len(part) for part in parts)
            logger.debug("corner: %s, points of the parts: %s", corner, [len(part) for part in parts])
            if points > MIN_LOGO_POINTS:
                count = self.countPictures(edges, corner, parts)
                logos.append((count, points, corner, parts))
                logger.debug("corner: %s, complete in %s of %s pictures", corner, count, len(edges))
        if logos:
            # the logo of the channel is there most of the time, a banner for another programme (RTLZWEI) or the clock of a sports
            # event (ARD) is not. If there is hardly a difference (a logo of the programme at the bottom, VOX) the upper corners win
            most = max(logo[0] for logo in logos) - len(edges) // 20
            self.logo = max((logo for logo in logos if logo[0] >= most), key=lambda logo: (logo[2] < 2, logo[0], logo[1]))[2:]
        if not self.young:
            self.compareSavedLogos(edges)
        if not self.logo and len(settings) > 1:
            logger.info("no logo, but different settings: the most frequent ones are those of the programme")
            self.ad_settings = {kind for kind, _count in settings[1:]}

    def countPictures(self, edges, corner, parts):
        """In how many of the pictures (their edges) all of the parts are there."""
        tiles = {1: corner * TILE_SIZE, TILE_W: (corner + 4) * TILE_SIZE}
        return sum(all(self.getCorrelation([picture[tiles[d] + i] for i, d, _edge in part], part) >= MIN_MATCH for part in parts)
                   for picture in edges)

    # the saved logos of the channel

    def getLogoPath(self):
        """The file for the logos of the channel of the recording, None if the channel is not known."""
        if not self.logo_dir:
            return None
        try:
            with open(self.path + ".meta", encoding="utf-8", errors="replace") as f:
                service = f.readline().strip().split(":")[3:7]      # service, transport stream, network, namespace
            if len(service) == 4 and int(service[0], 16) and int(service[3], 16):
                return os.path.join(self.logo_dir, "_".join(f"{int(number, 16):X}" for number in service) + ".json")
        except (OSError, ValueError):
            pass
        return None

    def loadLogos(self):
        """The saved logos of the channel."""
        path = self.getLogoPath()
        if not path or not os.path.isfile(path):
            return []
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            logos = [(logo["corner"], [[(int(i), int(d), float(edge)) for i, d, edge in part] for part in logo["parts"]]) for logo in data["logos"]]
            if data["tile"] == [TILE_W, TILE_H] and all(corner in range(4) and parts and all(
                    part and all(0 <= i < TILE_SIZE - d and d in (1, TILE_W) for i, d, _edge in part) for part in parts) for corner, parts in logos):
                return logos
            logger.error("no logos: %s", path)
        except (OSError, ValueError, KeyError, TypeError) as e:
            logger.error("exception: %s: %s", path, e)
        return []

    def saveLogos(self, logos):
        path = self.getLogoPath()
        if not path:
            return
        data = {"tile": [TILE_W, TILE_H], "logos": [
            {"corner": corner, "parts": [[(i, d, round(edge, 1)) for i, d, edge in part] for part in parts]} for corner, parts in logos[:MAX_SAVED]]}
        try:
            os.makedirs(self.logo_dir, exist_ok=True)
            with open(path + ".tmp", "w", encoding="utf-8") as f:
                json.dump(data, f, separators=(",", ":"))
            os.replace(path + ".tmp", path)
            logger.info("logos saved: %s: %s", path, self.describe(logos[:MAX_SAVED]))
        except OSError as e:
            logger.error("exception: %s", e)

    @staticmethod
    def describe(logos):
        return [(corner, [len(part) for part in parts]) for corner, parts in logos]

    def compareSavedLogos(self, edges):
        """Saves the logo that was learned from the pictures (their edges) if none of the saved ones is there. Without a good logo a saved one
        that is there is used."""
        saved = self.loadLogos()
        counts = [self.countPictures(edges, *logo) for logo in saved]
        count, good = 0, False
        if self.logo:
            count = self.countPictures(edges, *self.logo)
            lines = [i // TILE_W for part in self.logo[1] for i, _d, _edge in part]
            good = len(lines) >= MIN_SAVE_POINTS and max(lines) - min(lines) >= MIN_SAVE_HEIGHT and count >= MIN_SAVE_PRESENCE * len(edges)
        logger.debug("learned logo: %s, complete in %s of %s pictures, the saved ones of the channel in %s",
                     "good" if good else "doubtful" if self.logo else None, count, len(edges), counts)
        best = counts.index(max(counts)) if saved else None
        if saved and counts[best] >= max(MIN_PRESENCE * count, MIN_SAVED_PRESENCE * len(edges)):
            if best:
                self.saveLogos([saved[best]] + saved[:best] + saved[best + 1:])
            if not good:
                logger.info("using a saved logo of the channel: there is no good one in the recording")
                self.logo = saved[best]
        elif good and not self.provisional:
            self.saveLogos([self.logo] + saved)

    @staticmethod
    def getGroups(dx, dy):
        """The edges that are connected with each other: (left, right, [index, ...])"""
        edges = {i for i in range(TILE_SIZE) if abs(dx[i] - 128) >= MIN_EDGE or abs(dy[i] - 128) >= MIN_EDGE}
        groups = []
        while edges:
            todo = [edges.pop()]
            group = []
            while todo:
                i = todo.pop()
                group.append(i)
                for y in (-TILE_W, 0, TILE_W):
                    for j in (i + y - 1, i + y, i + y + 1):
                        if j in edges:
                            edges.remove(j)
                            todo.append(j)
            columns = [i % TILE_W for i in group]
            left, right, top, bottom = min(columns), max(columns), min(group) // TILE_W, max(group) // TILE_W
            # what goes on beyond the corner is no logo: black bars, a news ticker
            if left > 1 and right < TILE_W - 3 and top > 1 and bottom < TILE_H - 3:
                groups.append((left, right, group))
        return groups

    @staticmethod
    def getPart(dx, dy, group):
        part = [(i, 1, dx[i] - 128) for i in group] + [(i, TILE_W, dy[i] - 128) for i in group]
        mean = sum(edge for _i, _d, edge in part) / len(part)
        return [(i, d, edge - mean) for i, d, edge in part]

    def getParts(self, dx, dy, groups):
        """The edges of the logo, split into its parts from left to right."""
        # groups above each other are one part, and small ones go to their left neighbour (the first to the right one)
        parts = []
        for left, right, group in sorted(groups):
            if parts and (left <= parts[-1][0] or len(group) < MIN_PART_POINTS or len(parts[-1][1]) < MIN_PART_POINTS):
                parts[-1] = max(right, parts[-1][0]), parts[-1][1] + group
            else:
                parts.append((right, group))
        return [self.getPart(dx, dy, group) for _right, group in parts]

    @staticmethod
    def getCorrelation(edges, part):
        """The correlation of the edges of a picture with those of a part of the logo: 1 = the same, 0 = nothing in common."""
        mean = sum(edges) / len(edges)
        square = sum((edge - mean) ** 2 for edge in edges) * sum(edge * edge for _i, _d, edge in part)
        return sum(edge * p[2] for edge, p in zip(edges, part)) / square ** 0.5 if square else 0

    def getMatch(self, tile, part):
        return self.getCorrelation([tile[i + d] - tile[i] for i, d, _edge in part], part)

    def getState(self, tile, parts):
        """Whether the logo with the parts is in the corner of a picture."""
        there, hidden = 0, 0
        for part in parts if tile else []:
            if self.getMatch(tile, part) >= MIN_MATCH:
                there += 1
            elif sum(tile[i] for i, _d, _edge in part) >= BRIGHT * len(part):
                hidden += 1
        if not tile or there + hidden < len(parts):
            return MISSING
        return COMPLETE if not hidden else PARTLY if there else HIDDEN

    def getStates(self, pictures):
        """For each picture: COMPLETE - one of the logos is there as a whole, PARTLY - a part is there, the others can't be seen because it is
        too bright, HIDDEN - it is too bright for all of it, MISSING - it is not there. If the ads have settings of their own, they alone
        decide: COMPLETE is the programme, MISSING the ads."""
        if self.ad_settings:
            result = [MISSING if self.getSettings(picture) in self.ad_settings else COMPLETE for picture in pictures]
        else:
            result = [MISSING] * len(pictures)
            for corner in sorted({logo[0] for logo in self.logos}):
                tiles = self.getTiles(pictures, corner)
                for logo in self.logos:
                    if logo[0] == corner:
                        result = [max(state, self.getState(tile, logo[1])) for state, tile in zip(result, tiles)]
        logger.info("from %ss: %s", pictures[0].time // PTS_SECOND if pictures else 0, "".join("-?pP"[state] for state in result))
        return result

    def chooseLogo(self, pictures):
        """Looks only for the logo that is in the last of the pictures from now on. Returns the states of the pictures."""
        logos = self.logos
        for logo in logos:
            self.logos = [logo]
            states = self.getStates(pictures)
            if states[-1] == COMPLETE:
                return states
        self.logos = logos
        return self.getStates(pictures)

    # the ad break

    def findEnd(self, position, on_progress=None):
        """(FOUND, PTS from the start of the file) of the programme behind the ad break that begins at position, or (reason, None)"""
        with self.lock:
            try:
                result = self.scan(position, on_progress)
                if result[0] == NO_END and self.logo and not self.ad_settings and abs(position - self.logo_time) > LEARN_AGAIN * PTS_SECOND:
                    logger.info("no end: the logo may have changed, learning it again")
                    self.logo = None
                    result = self.scan(position, on_progress)
                return result
            except ScanCancelled:
                return CANCELLED, None
            except (OSError, subprocess.SubprocessError) as e:
                logger.error("exception: %s", e)
                return FAILED, None

    def scan(self, position, on_progress):
        offset, rate = self.findPosition(position)
        logger.info("position: %ss, offset: %s, rate: %s", position // PTS_SECOND, offset, rate)
        if not rate:
            return FAILED, None
        result = self.scanCues(position, offset, rate, on_progress) if self.findCuePid() else None
        if result:
            return result
        if self.young:
            # Rakuten: a recording that began in an ad break, the caption of the break was learned
            logger.info("the recording was too short when the logo was learned, learning it again")
            self.logo, self.ad_settings, self.pluto_ads, self.young = None, None, True, False
        saved = self.loadLogos()
        only_saved = bool(saved) and not self.logo and not self.ad_settings and os.path.getsize(self.path) / rate < MIN_LEARN_LENGTH
        logger.info("saved logos of the channel: %s%s", self.describe(saved), ", using only them: the recording is too short" if only_saved else "")
        start = offset
        pictures = []
        states = []
        programme = []
        break_start = None
        at_end = False
        step = FIRST_STEP
        while not at_end:
            batch = []
            while len(batch) < BATCH:
                picture = self.readPicture(offset)
                if not picture:
                    at_end = True
                    break
                offset = max(offset + step * rate, picture.end)
                batch.append(picture)
            step = STEP
            if any(not 0 <= b.time - a.time < 5 * 60 * PTS_SECOND for a, b in zip((pictures[-1:] + batch), (pictures[-1:] + batch)[1:])):
                logger.info("the PTS does not run through the file")
                return FAILED, None
            pictures += batch
            if not self.ad_settings and self.pluto_ads and any(self.getSettings(picture) == PLUTO_ADS for picture in batch):
                logger.info("the ads have the settings of Pluto")
                self.ad_settings = {PLUTO_ADS}
                states = []             # those of the logo
            if not self.logo and not self.ad_settings and not only_saved:
                self.logo_time = position
                self.learnLogo(start, rate)
                if not self.logo and not self.ad_settings:
                    return NO_LOGO, None
            if not states:
                self.logos = ([self.logo] if self.logo else []) + [logo for logo in saved if logo != self.logo]
            states += self.getStates(pictures[len(states):])
            programme = [state == COMPLETE for state in states]
            if not batch:
                break
            if on_progress:
                on_progress(batch[-1].time)

            # a single picture says nothing (the logo can't be seen on white): two of three have to agree
            if break_start is None:
                break_start = next((i for i in range(len(programme) - 2) if not programme[i] and programme[i:i + 3].count(False) >= 2), None)
                if break_start is None:
                    if pictures[-1].time - position > MAX_BREAK_START * PTS_SECOND:
                        return NO_BREAK, None
                    continue
                if pictures[break_start].time - position > MAX_BREAK_START * PTS_SECOND:
                    return NO_BREAK, None
            end = next((i for i in range(break_start + 1, len(programme) - 2) if programme[i] and programme[i:i + 3].count(True) >= 2), None)
            if end is not None:
                if len(self.logos) > 1 and not self.ad_settings:
                    first = max(0, end - 4)
                    states[first:end + 1] = self.chooseLogo(pictures[first:end + 1])
                before = end - 1
                while before and states[before] != MISSING and pictures[end].time - pictures[before].time < MAX_BRIGHT_START * PTS_SECOND:
                    before -= 1
                return FOUND, self.findStart(pictures[before], pictures[end])
            if pictures[-1].time - pictures[break_start].time > MAX_BREAK * PTS_SECOND:
                break
        return (NO_END if break_start is not None else NO_BREAK), None

    def findStart(self, before, programme):
        """The time to seek to for the playback to start LEAD_TIME before the first key frame with the logo between the two pictures."""
        pictures = [before]
        offset = before.end
        while offset < programme.end:
            picture = self.readPicture(offset)
            if not picture or picture.time > programme.time:
                break
            pictures.append(picture)
            offset = picture.end
        if pictures[-1].time < programme.time:
            pictures.append(programme)
        states = self.getStates(pictures[1:])
        first = len(states)
        for i in range(len(states) - 1, -1, -1):
            if states[i] == COMPLETE:
                first = i + 1
            elif i == 0 or states[i - 1] != COMPLETE:
                break
        # VOX: the programme began with 7 seconds of white, on which only a part of the logo can be seen
        for i in range(first - 2, -1, -1):
            if states[i] == MISSING:
                break
            if states[i] != HIDDEN:
                first = i + 1
        return self.getStartTime(pictures[first - 1], pictures[first])

    def getStartTime(self, last_ad, programme):
        """The time to seek to for the playback to start LEAD_TIME before the programme, from the two key frames around its start."""
        logger.info("first key frame of the programme: %.2fs", programme.time / PTS_SECOND)
        if programme.time - last_ad.time > LEAD_TIME * PTS_SECOND:
            # Pluto has a key frame every 5 seconds only. No lead here: 5 seconds more of the ads look as if the end was not reached
            return self.getSeekTime(last_ad.time, programme.time)
        lead = min(LEAD_TIME * PTS_SECOND, programme.time)
        return self.getSeekTime(last_ad.time - lead, programme.time - lead)

    def getSeekTime(self, before, time):
        """The playback starts with the first key frame behind the point that Enigma2 seeks to (eDVBTSTools::getOffset).
        With an .ap file it takes the last access point that is not behind the time. Its times begin at the start of the file, ours at
        the first key frame. Without one (timeshift, copied recordings) it interpolates and is satisfied with an error of 300 ms: the
        middle between the key frame and the one before."""
        try:
            with open(self.path + ".ap", "rb") as f:
                (offset, pts), (offset2, pts2) = struct.iter_unpack(">QQ", f.read(32))
        except (OSError, ValueError, struct.error):
            return max(0, time - min((time - before) // 2, PTS_SECOND // 2))
        begin = pts
        if offset and offset2 > offset:
            begin = pts - (pts2 - pts) * offset // (offset2 - offset)
        shift = self.first_pts - begin if pts else 0        # it starts with 0: stream time
        return time + shift + PTS_SECOND // 10
