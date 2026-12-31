"""Subtitles inside an .mkv, found through the file's own index instead of by reading the whole file.

mkvmerge and ffmpeg both list every subtitle line in that index (the "cues"), with its place in the file. The lines are
small, so fetching them all takes little reading. Anything unusual raises Unusable, and the whole file is read instead."""
import os
import struct
import zlib

SEGMENT, SEEKHEAD, SEEK, SEEK_ID, SEEK_POS = 0x18538067, 0x114D9B74, 0x4DBB, 0x53AB, 0x53AC
INFO, SCALE, LENGTH, TRACKS, ENTRY = 0x1549A966, 0x2AD7B1, 0x4489, 0x1654AE6B, 0xAE
NUMBER, KIND, ENCODINGS, ENCODING, SCOPE, ENC_TYPE, COMPRESSION, ALGO, SETTINGS = (
    0xD7, 0x83, 0x6D80, 0x6240, 0x5032, 0x5033, 0x5034, 0x4254, 0x4255)
CUES, POINT, TIME, POSITIONS, TRACK, CLUSTER_AT, INSIDE, LASTS = 0x1C53BB6B, 0xBB, 0xB3, 0xB7, 0xF7, 0xF1, 0xF0, 0xB2
CLUSTER, GROUP, BLOCK, DURATION, SIMPLE = 0x1F43B675, 0xA0, 0xA1, 0x9B, 0xA3
SUBTITLE = 17
PIECE = 4096                  # read at once; enough for nearly every line of text
MAX_LIST = 64_000_000         # bytes for the index; far more than any film has


class Unusable(Exception):
    pass


def _number(b, i, keep):
    """A length-prefixed number at b[i], with or without its length mark. Returns (value, next position)."""
    if i >= len(b) or not b[i]:
        raise Unusable("not a Matroska number")
    n = 9 - b[i].bit_length()
    if i + n > len(b):
        raise Unusable("cut off")
    v = int.from_bytes(b[i:i + n], "big")
    if keep:
        return v, i + n
    v &= (1 << 7 * n) - 1
    if v == (1 << 7 * n) - 1:
        raise Unusable("an element of unknown length")
    return v, i + n


def _head(b, i=0):
    """(id, length, start of the content) of the element at b[i]."""
    kind, i = _number(b, i, True)
    size, i = _number(b, i, False)
    return kind, size, i


def _parts(b):
    i = 0
    while i < len(b):
        kind, size, i = _head(b, i)
        if i + size > len(b):
            raise Unusable("cut off")
        yield kind, b[i:i + size]
        i += size


def _int(b):
    return int.from_bytes(b, "big")


def runtime(path):
    """The length of the film in seconds, from the start of the file only."""
    with open(path, "rb", buffering=0) as f:
        b = f.read(65536)
    _, size, i = _head(b)
    kind, i = _number(b, i + size, True)
    if kind != SEGMENT or i >= len(b) or not b[i]:
        raise Unusable("not a Matroska file")
    i += 9 - b[i].bit_length()                    # the segment's own length may be unknown
    while True:
        kind, size, i = _head(b, i)
        if kind == CLUSTER or i + size > len(b):
            raise Unusable("no length near the start")
        if kind == INFO:
            info = dict(_parts(b[i:i + size]))
            raw = info.get(LENGTH, b"")
            if len(raw) not in (4, 8):
                raise Unusable("no length given")
            return struct.unpack(">f" if len(raw) == 4 else ">d", raw)[0] * _int(info.get(SCALE, b"\x0f\x42\x40")) / 1e9
        i += size


class File:
    def __init__(self, path):
        self.f = open(path, "rb", buffering=0)
        try:
            self._open()
        except BaseException:
            self.f.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.f.close()

    def _at(self, pos, n):
        return os.pread(self.f.fileno(), n, pos)

    def _element(self, pos, want):
        kind, size, i = _head(self._at(pos, 16))
        if kind != want or size > MAX_LIST:
            raise Unusable("something else where the file's own list points")
        b = self._at(pos + i, size)
        if len(b) < size:
            raise Unusable("cut off")
        return b

    def _open(self):
        start = self._at(0, 65536)
        _, size, i = _head(start)
        kind, i = _number(start, i + size, True)
        n = 9 - start[i].bit_length() if i < len(start) and start[i] else 0
        if kind != SEGMENT or not n:
            raise Unusable("not a Matroska file")
        self.base = pos = i + n                   # the segment's own length may be unknown
        where = {}
        while pos < 60000:                        # the list of contents is among the first elements
            kind, size, i = _head(start, pos)
            if kind == SEEKHEAD:
                for k, b in _parts(start[i:i + size]):
                    if k == SEEK:
                        d = dict(_parts(b))
                        where.setdefault(_int(d.get(SEEK_ID, b"")), _int(d.get(SEEK_POS, b"")))
            elif kind == CLUSTER:
                break
            else:
                where[kind] = pos - self.base
            pos = i + size
        if not {INFO, TRACKS, CUES} <= set(where):
            raise Unusable("no index")
        info = dict(_parts(self._element(self.base + where[INFO], INFO)))
        self.scale = _int(info.get(SCALE, (1_000_000).to_bytes(4, "big"))) / 1e9
        self.tracks = []                          # subtitles only, in order: (number, how it was packed)
        for k, b in _parts(self._element(self.base + where[TRACKS], TRACKS)):
            if k == ENTRY and _int((d := dict(_parts(b)))[KIND]) == SUBTITLE:
                self.tracks.append((_int(d[NUMBER]), self._packing(d.get(ENCODINGS, b""))))
        self.cues = where[CUES]

    @staticmethod
    def _packing(b):
        todo = [dict(_parts(e)) for k, e in _parts(b) if k == ENCODING]
        if not todo:
            return None
        d = todo[0]
        c = dict(_parts(d.get(COMPRESSION, b"")))
        algo = _int(c.get(ALGO, b"\0"))
        if len(todo) > 1 or _int(d.get(ENC_TYPE, b"\0")) or _int(d.get(SCOPE, b"\1")) != 1 or algo not in (0, 3):
            raise Unusable("packed in an unusual way")
        return algo, c.get(SETTINGS, b"")

    def lines(self, wanted):
        """wanted: positions among the subtitle tracks. Returns {position: [(start, end or None, content, size)]}."""
        number = {self.tracks[n][0]: n for n in wanted}
        found = []
        for k, b in _parts(self._element(self.base + self.cues, CUES)):
            if k != POINT:
                continue
            point = list(_parts(b))
            t = next(_int(v) for k, v in point if k == TIME)
            for k, v in point:
                if k == POSITIONS:
                    d = dict(_parts(v))
                    if (n := number.get(_int(d[TRACK]))) is not None:
                        if INSIDE not in d:
                            raise Unusable("the index gives no exact places")
                        found.append((_int(d[CLUSTER_AT]), _int(d[INSIDE]), n, t, _int(d[LASTS]) if LASTS in d else None))
        out, head = {n: [] for n in wanted}, {}
        for cluster, inside, n, t, lasts in sorted(found, key=lambda x: x[:2]):       # one sweep over the disk
            if cluster not in head:
                kind, _ = _number(b := self._at(self.base + cluster, 16), 0, True)
                if kind != CLUSTER or not b[4]:
                    raise Unusable("the index is wrong")
                head = {cluster: 4 + 9 - b[4].bit_length()}
            size, content, d = self._line(self.base + cluster + head[cluster] + inside, *self.tracks[n])
            lasts = d if d is not None else lasts
            out[n].append((t * self.scale, (t + lasts) * self.scale if lasts else None, content, size))
        return {n: sorted(v, key=lambda x: x[0]) for n, v in out.items()}

    def _line(self, pos, number, packing):
        """(size, content, how long it shows) of one subtitle. The content of large pictures is left out."""
        b = self._at(pos, PIECE)
        kind, size, i = _head(b)
        if kind not in (GROUP, SIMPLE):
            raise Unusable("the index is wrong")
        large, lasts = size > 1_000_000, None
        if i + size > len(b) and not large:
            b = self._at(pos, i + size)
        end, parts = i + size, [(kind, i, size)]
        if kind == GROUP:
            parts = []
            while i < min(end, len(b)):
                k, n, i = _head(b, i)
                parts.append((k, i, n))
                i += n
        block = next(((i, n) for k, i, n in parts if k in (BLOCK, SIMPLE)), None)
        if not block:
            raise Unusable("the index is wrong")
        for k, i, n in parts:
            if k == DURATION:
                lasts = _int(b[i:i + n])
        i, n = block
        track, j = _number(b, i, False)
        if track != number or b[j + 2] & 6:                   # 6: several lines in one block, never used for subtitles
            raise Unusable("the index is wrong")
        content = b"" if large else b[j + 3:i + n]
        if packing and content:
            content = zlib.decompress(content) if packing[0] == 0 else packing[1] + content
        return len(content) or n, content, lasts


def lines(path, wanted, count):
    """See File.lines. count: how many subtitle tracks there should be."""
    try:
        with File(path) as f:
            if len(f.tracks) != count:
                raise Unusable("the tracks do not match")
            return f.lines(wanted)
    except (OSError, KeyError, IndexError, ValueError, StopIteration, zlib.error) as e:
        raise Unusable(repr(e)) from e
