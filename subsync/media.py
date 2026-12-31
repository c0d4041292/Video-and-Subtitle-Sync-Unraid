"""Read audio and subtitles. Media files are only ever opened for reading."""
import json
import logging
import os
import re
import subprocess
import tempfile

import numpy as np
import onnxruntime

from . import config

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


def spoken_language(s):
    """'en', another code, or None when the track does not say."""
    tag = (s.get("tags", {}).get("language") or "").lower()
    if tag in ("", "und", "unk", "mis", "zxx"):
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


def _load(path):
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
    s = _load(path)
    words = re.findall(r"[^\W\d_]+(?:'[^\W\d_]+)?", re.sub(r"<[^>]*>|\{[^}]*\}", "", s).lower())
    if len(words) < 100:
        return True
    return sum(w in _ENGLISH for w in words) / len(words) >= 0.08


def read_text(path):
    """Times of spoken lines. Sound descriptions such as [door slams] and songs are left out."""
    s = _load(path)
    cues = []
    if path.lower().endswith((".ass", ".ssa")):
        for m in _ASS.finditer(s):
            if "\\p1" not in m[9]:
                cues.append((_sec(m.groups()[:4]), _sec(m.groups()[4:8]), m[9].replace("\\N", " ")))
    else:
        ms = list(_ARROW.finditer(s))
        for m, nxt in zip(ms, ms[1:] + [None]):
            body = s[m.end():nxt.start() if nxt else len(s)].split("\n", 1)
            lines = (body[1] if len(body) > 1 else "").strip().split("\n")
            if nxt and len(lines) > 1 and lines[-1].strip().isdigit():
                lines = lines[:-1]
            elif nxt and lines[-1].strip().isdigit():
                lines = []
            cues.append((_sec(m.groups()[:4]), _sec(m.groups()[4:]), " ".join(lines)))
    return clean((a, b) for a, b, t in cues if re.search(r"\w", _NOISE.sub("", t)))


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
    out = {}
    for i, pk in by.items():
        pk.sort()
        pgs, cues = codec.get(i) == "hdmv_pgs_subtitle", []
        for n, (t, dur, size) in enumerate(pk):
            if pgs and size < 64:            # a "clear the screen" packet
                continue
            nxt = pk[n + 1][0] if n + 1 < len(pk) else t + 3
            cues.append((t, t + dur if dur and not pgs else min(nxt, t + 7)))
        out[i] = clean(cues)
    return out


def read_external(path):
    if path.lower().endswith((".sup", ".idx")):
        with tempfile.TemporaryDirectory(prefix="subsync-") as tmp:
            out = os.path.join(tmp, "image.mks")      # repackaged so each picture is one packet
            subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-copyts", "-i", path, "-map", "0:s:0", "-c", "copy",
                            "-f", "matroska", out], capture_output=True, timeout=600)
            return next(iter(image_cues(out).values()), []) if os.path.exists(out) else []
    return read_text(path)
