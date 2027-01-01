"""Read audio and subtitles. Media files are only ever opened for reading."""
import bisect
import json
import logging
import os
import re
import subprocess
import tempfile

import numpy as np
import onnxruntime

from . import config, mkv

onnxruntime.disable_telemetry_events()
log = logging.getLogger("subsync")
IMAGE_CODECS = {"hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle"}
TEXT_CODECS = {"subrip", "srt", "ass", "ssa", "mov_text", "webvtt", "text"}
STEP = 512 / 16000            # seconds of audio for each speech value
WARM_S = 2.0                  # read before each part, to settle the speech detector
SUB_EXT = {".srt", ".ass", ".ssa", ".vtt", ".sup", ".idx"}


class ReadError(Exception):
    pass


def probe(path):
    p = subprocess.run(["ffprobe", "-v", "error", "-of", "json", "-show_format", "-show_streams", path],
                       capture_output=True, text=True, errors="replace", timeout=300)
    if p.returncode:
        raise ReadError((p.stderr.strip().splitlines() or ["ffprobe failed"])[-1])
    return json.loads(p.stdout)


def picture_after(path, t):
    """Whether the video track still has pictures after this time. Also true if that cannot be found out."""
    try:
        p = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "V:0", "-read_intervals", f"{t:.0f}%+30", "-of", "csv=p=0",
                            "-show_entries", "packet=pts_time", path], capture_output=True, text=True, errors="replace", timeout=300)
    except subprocess.TimeoutExpired:
        return True
    times = re.findall(r"^-?\d+(?:\.\d+)?", p.stdout, re.M)
    # Past the end, a file gives its last pictures instead, or nothing at all.
    return bool(p.returncode) or any(float(x) > t for x in times)


def runtime(path):
    """The length in seconds, reading as little as possible. 0 if the file does not say."""
    try:
        t = mkv.runtime(path)
    except mkv.Unusable:
        try:
            p = subprocess.run(["ffprobe", "-v", "error", "-probesize", "100000", "-analyzeduration", "0", "-of", "csv=p=0",
                                "-show_entries", "format=duration", path], capture_output=True, text=True, errors="replace", timeout=60)
            t = float(p.stdout.strip())
        except (ValueError, subprocess.TimeoutExpired):
            return 0.0
    return t if 0 < t < 1e6 else 0.0              # also refuses "not a number"


def spoken_language(s):
    """'en', another code, or None when the track does not say."""
    tag = (s.get("tags", {}).get("language") or "").lower()
    if tag in ("", "und", "unk", "mis", "mul", "zxx"):
        return None
    return "en" if tag.split("-")[0] in ("en", "eng", "english") else tag


def pick_audio(streams):
    """The English track to listen to, or one with no language given if none is marked English."""
    audio = [s for s in streams if s.get("codec_type") == "audio"]
    english = [s for s in audio if spoken_language(s) == "en"]
    audio = english or [s for s in audio if spoken_language(s) is None]

    def rank(s):
        d, title = s.get("disposition", {}), s.get("tags", {}).get("title", "").lower()
        extra = d.get("comment") or d.get("visual_impaired") or "comment" in title or "descri" in title
        return (bool(extra), not d.get("default"), s["index"])
    return min(audio, key=rank) if audio else None


class Vad:
    """Silero speech detector on the CPU, one thread. Use one per running check."""

    def __init__(self):
        o = onnxruntime.SessionOptions()
        o.intra_op_num_threads = o.inter_op_num_threads = 1
        self.s = onnxruntime.InferenceSession(config.MODEL, o, providers=["CPUExecutionProvider"])
        self.h = self.c = np.zeros((1, 1, 128), np.float32)
        self.tail = np.zeros(64, np.float32)

    def feed(self, x):
        full = np.concatenate([self.tail, x])
        self.tail = full[-64:]
        frames = np.lib.stride_tricks.sliding_window_view(full, 576)[::512]
        p, self.h, self.c = self.s.run(None, {"input": frames.copy(), "h": self.h, "c": self.c})
        return p.reshape(-1)


def read(path, subs, audio, tmp, report=None):
    """One pass over the file: returns speech probabilities and {stream index: cues}.

    A text track with no language given that turns out not to be English gets None instead of cues.
    report, if given, is called with the seconds of audio read so far."""
    text = [s for s in subs if s.get("codec_name") in TEXT_CODECS]
    image = [s for s in subs if s.get("codec_name") in IMAGE_CODECS]
    try:
        speech = _pass(path, audio, text, image, tmp, report)
    except ReadError as e:
        if not subs:
            raise
        log.warning("Embedded subtitles skipped in %s: %s", path, e)
        # One broken subtitle track should not stop the separate ones being checked.
        for f in os.listdir(tmp):
            os.unlink(os.path.join(tmp, f))
        text, image = [], []
        speech = _pass(path, audio, text, image, tmp, report)
    cues = {}
    for s in text:
        f = os.path.join(tmp, f"{s['index']}.srt")
        foreign = spoken_language(s) is None and not looks_english(f)
        cues[s["index"]] = None if foreign else read_text(f)
    if image:
        by_pos = image_cues(os.path.join(tmp, "image.mks"))
        cues.update({s["index"]: by_pos.get(n, []) for n, s in enumerate(image)})
    return speech, cues


def read_parts(path, audio, spans, duration, tmp, report=None):
    """Speech in the given (start, end) parts only, skipping over the rest of the file. The rest is zero."""
    speech, done = np.zeros(int(duration / STEP) + 1, np.float32), 0.0
    for a, b in spans:
        start = max(0.0, a - WARM_S)
        p = _pass(path, audio, [], [], tmp, None, (start, b - start))
        i, skip, want = int(a / STEP), round((a - start) / STEP), int((min(b, duration) - a) / STEP)
        p = p[skip:skip + want][:len(speech) - i]
        if len(p) < want * 0.9:
            raise ReadError("skipping within this file does not work")
        speech[i:i + len(p)] = p
        done += b - a
        if report:
            report(done / sum(y - x for x, y in spans) * duration)
    return speech


def _pass(path, audio, text, image, tmp, report=None, part=None):
    # In surround sound the centre speaker carries the dialogue.
    centre = "FC" if audio.get("channels", 0) >= 5 else None
    af = "pan=mono|c0=0.7*FC+0.15*FL+0.15*FR," if centre else ""
    seek = ["-ss", f"{part[0]:.3f}", "-t", f"{part[1]:.3f}"] if part else []
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-threads", "2", *seek, "-i", path,
           "-map", f"0:{audio['index']}", "-af", af + "aresample=16000:async=1:first_pts=0",
           "-ac", "1", "-f", "s16le", "pipe:1"]
    for s in text:
        cmd += ["-map", f"0:{s['index']}", "-c:s", "srt", "-flush_packets", "0",
                os.path.join(tmp, f"{s['index']}.srt")]
    if image:
        for s in image:
            cmd += ["-map", f"0:{s['index']}"]
        cmd += ["-c", "copy", "-f", "matroska", os.path.join(tmp, "image.mks")]
    vad, out, chunk, done = Vad(), [], 512 * 1000 * 2, 0
    with tempfile.TemporaryFile() as err:
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=err)
        try:
            while True:
                buf = p.stdout.read(chunk)
                x = np.frombuffer(buf[:len(buf) // 2 * 2], np.int16).astype(np.float32) / 32768
                if len(x) % 512:
                    x = np.pad(x, (0, 512 - len(x) % 512))
                if len(x):
                    out.append(vad.feed(x))
                    done += len(x) / 16000
                    if report:
                        report(done)
                if len(buf) < chunk:
                    break
            rc = p.wait(timeout=600)
        finally:
            if p.poll() is None:
                p.kill()
                p.wait()
        err.seek(0)
        lines = err.read().decode(errors="replace").strip().splitlines()
    if rc or not out:
        raise ReadError(lines[-1] if lines else "no audio could be read")
    return np.concatenate(out)


_TIME = r"(?:(\d+):)?(\d{1,2}):(\d{1,2})[.,](\d{1,3})"
_ARROW = re.compile(_TIME + r"\s*-->\s*" + _TIME)
_ASS = re.compile(r"^Dialogue:[^,]*," + _TIME + r"\s*," + _TIME + r"\s*,(?:[^,]*,){6}(.*)$", re.M)
_NOISE = re.compile(r"<[^>]*>|\{[^}]*\}|\[[^\]]*\]|\([^)]*\)|[♪♫#*]+[^♪♫]*[♪♫#*]*")


def _sec(g):
    return int(g[0] or 0) * 3600 + int(g[1]) * 60 + int(g[2]) + int(g[3].ljust(3, "0")) / 1000


def load_text(path):
    try:
        with open(path, "rb") as f:
            raw = f.read(20_000_000)
    except FileNotFoundError:
        return ""
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        s = raw.decode("utf-16", "replace")
    else:
        try:
            s = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            s = raw.decode("latin-1")
    return s.replace("\r\n", "\n").replace("\r", "\n")


# Everyday English words that are not also common words in other languages.
_ENGLISH = set("the you and is it of that what this have are your with not was we they know just get there here "
               "don't i'm it's you're can't".split())


def looks_english(path):
    """A guess from the words, for subtitles that do not say their language. Unsure counts as English."""
    if path.lower().endswith((".sup", ".idx")):       # pictures, no words to look at
        return True
    return english_words(load_text(path))


def english_words(s):
    words = re.findall(r"[^\W\d_]+(?:'[^\W\d_]+)?", re.sub(r"<[^>]*>|\{[^}]*\}", "", s).lower())
    if len(words) < 100:
        return True
    return sum(w in _ENGLISH for w in words) / len(words) >= 0.08


def read_text(path):
    """Times of spoken lines. Sound descriptions such as [door slams] and songs are left out."""
    s = load_text(path)
    if path.lower().endswith((".ass", ".ssa")):
        cues = []
        for m in _ASS.finditer(s):
            if "\\p1" not in m[9]:
                cues.append((_sec(m.groups()[:4]), _sec(m.groups()[4:8]), m[9].replace("\\N", " ")))
        return _spoken(cues)
    return srt_cues(s)


def srt_cues(s):
    cues, ms = [], list(_ARROW.finditer(s))
    for m, nxt in zip(ms, ms[1:] + [None]):
        body = s[m.end():nxt.start() if nxt else len(s)].split("\n", 1)
        lines = (body[1] if len(body) > 1 else "").strip().split("\n")
        if nxt and len(lines) > 1 and lines[-1].strip().isdigit():
            lines = lines[:-1]
        elif nxt and lines[-1].strip().isdigit():
            lines = []
        cues.append((_sec(m.groups()[:4]), _sec(m.groups()[4:]), " ".join(lines)))
    return _spoken(cues)


def _spoken(cues):
    return clean((a, b) for a, b, t in cues if re.search(r"\w", _NOISE.sub("", t)))


def _times(s):
    ms = list(_ARROW.finditer(s))
    return ms, [(_sec(m.groups()[:4]), _sec(m.groups()[4:])) for m in ms]


def map_srt(s, move):
    """Change only the times: move(start, end) gives the new ones."""
    ms, times = _times(s)
    return _write(s, ms, [move(a, b) for a, b in times])


def tidy_srt(s, before):
    """Clean up after moving lines. before: the same file as it was.

    A line that did not run into the next one still does not. Where a scene is missing from the video, lines spoken in
    it land among others; the fewest possible are left out to restore the order. Returns None if that is a lot."""
    (ms, new), (_, old) = _times(s), _times(before)
    order = sorted(range(len(ms)), key=lambda i: old[i][0])
    ends, last, link = [], [], {}                 # the longest run of lines that are in order
    for i in order:
        k = bisect.bisect_right(ends, new[i][0])
        link[i] = last[k - 1] if k else None
        ends[k:k + 1], last[k:k + 1] = [new[i][0]], [i]
    keep, i = [], last[-1] if last else None
    while i is not None:
        keep.append(i)
        i = link[i]
    if len(ms) - len(keep) > max(5, 0.03 * len(ms)):
        return None
    times = [None] * len(ms)
    for i, nxt in zip(keep, [None] + keep):       # last line first
        a, b = new[i]
        if nxt is not None and old[i][1] <= old[nxt][0]:
            b = min(b, new[nxt][0])
        times[i] = a, b
    return _write(s, ms, times)


def _write(s, ms, times):
    out = [s[:_number(s, ms, 0)]] if ms else [s]
    for i, m in enumerate(ms):
        if times[i]:
            end = _number(s, ms, i + 1) if i + 1 < len(ms) else len(s)
            out.append(s[_number(s, ms, i):m.start()] + " --> ".join(map(_stamp, times[i])) + s[m.end():end])
    return "".join(out)


def _number(s, ms, i):
    """Where the block of line i begins: at its number, if it has one."""
    after = ms[i - 1].end() if i else 0
    m = re.search(r"(?:^|\n)([ \t]*\d+[ \t]*\n[ \t]*)$", s[after:ms[i].start()])
    return after + m.start(1) if m else ms[i].start()


def _stamp(t):
    ms = round(t * 1000)
    return f"{ms // 3600000:02}:{ms // 60000 % 60:02}:{ms // 1000 % 60:02},{ms % 1000:03}"


def clean(cues):
    """Sort, drop impossible lengths, merge overlaps."""
    out = []
    for a, b in sorted(cues):
        if b <= a:
            continue
        b = min(b, a + 10)
        if out and a < out[-1][1]:
            out[-1] = (out[-1][0], max(b, out[-1][1]))
        else:
            out.append((a, b))
    return out


def image_cues(path):
    """Picture subtitles need no text recognition: only their show and hide times matter."""
    p = subprocess.run(["ffprobe", "-v", "error", "-of", "json", "-show_entries",
                        "packet=stream_index,pts_time,duration_time,size:stream=index,codec_name", path],
                       capture_output=True, text=True, timeout=600)
    if p.returncode:
        return {}
    d = json.loads(p.stdout)
    codec = {s["index"]: s.get("codec_name") for s in d.get("streams", [])}
    by = {}
    for k in d.get("packets", []):
        if "pts_time" in k:
            by.setdefault(k["stream_index"], []).append(
                (float(k["pts_time"]), float(k.get("duration_time", 0) or 0), int(k["size"])))
    return {i: _pictures(pk, codec.get(i)) for i, pk in by.items()}


def _pictures(pk, codec):
    """pk: [(time, how long or 0, size in bytes)]"""
    pk.sort()
    pgs, cues = codec == "hdmv_pgs_subtitle", []
    for n, (t, dur, size) in enumerate(pk):
        if pgs and size < 64:                # a "clear the screen" packet
            continue
        nxt = pk[n + 1][0] if n + 1 < len(pk) else t + 3
        cues.append((t, t + dur if dur and not pgs else min(nxt, t + 7)))
    return clean(cues)


def indexed_cues(path, tracks, subs, start=0.0):
    """What read() returns for these subtitle streams, without reading the whole file. None if the file has no good index.

    tracks: all subtitle streams of the file, in order. start: the file's first time, which ffmpeg counts from."""
    try:
        got = mkv.lines(path, [tracks.index(s) for s in subs], len(tracks))
    except mkv.Unusable as e:
        log.info("Subtitles in %s need a full read: %s", path, e)
        return None
    cues = {}
    for s in subs:
        found = [(t - start, e and e - start, c, size) for t, e, c, size in got[tracks.index(s)]]
        codec, tags = s.get("codec_name"), s.get("tags", {})
        said = next((v for k, v in tags.items() if k.upper().startswith("NUMBER_OF_FRAMES") and v.isdigit()), None)
        if len(found) < 0.9 * int(said) if said else not found:
            log.info("Subtitles in %s need a full read: the index does not list them all", path)
            return None
        if codec in IMAGE_CODECS:
            cues[s["index"]] = _pictures([(t, e - t if e else 0, size) for t, e, _, size in found], codec)
            continue
        if codec not in ("subrip", "srt", "ass", "ssa", "text"):
            return None
        texts = [c.decode("utf-8", "replace") for _, _, c, _ in found]
        if codec in ("ass", "ssa"):
            texts = ["" if re.search(r"\\p[1-9]", t) else t for t in texts]          # drawn shapes, not words
            texts = [(t.split(",", 8) + [""] * 9)[8].replace("\\N", " ") for t in texts]
        if spoken_language(s) is None and not english_words(" ".join(texts)):
            cues[s["index"]] = None
            continue
        after = [t for t, *_ in found[1:]] + [float("inf")]
        cues[s["index"]] = _spoken([(t, e or min(n, t + 7), x) for (t, e, *_), n, x in zip(found, after, texts)])
    return cues


def read_external(path):
    if path.lower().endswith((".sup", ".idx")):
        with tempfile.TemporaryDirectory(prefix="subsync-") as tmp:
            out = os.path.join(tmp, "image.mks")      # repackaged so each picture is one packet
            subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-copyts", "-i", path, "-map", "0:s:0", "-c", "copy",
                            "-f", "matroska", out], capture_output=True, timeout=600)
            return next(iter(image_cues(out).values()), []) if os.path.exists(out) else []
    return read_text(path)
