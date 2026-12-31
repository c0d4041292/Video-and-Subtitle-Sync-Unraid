"""Check one movie or episode: every embedded and separate subtitle against its audio."""
import os
import tempfile

from . import config, media
from .align import align


def externals(path, only_video):
    """Separate subtitle files that belong to this movie."""
    folder, stem = os.path.dirname(path), os.path.splitext(os.path.basename(path))[0]
    found = []

    def take(d, everything):
        """Collect from one folder, without walking the rest of the library."""
        dirs = []
        try:
            entries = sorted(os.scandir(d), key=lambda e: e.name)
        except OSError:
            return dirs
        for e in entries:
            s, ext = os.path.splitext(e.name)
            if e.is_dir():
                dirs.append(e)
            elif ext.lower() in media.SUB_EXT and (everything or s == stem or s.startswith(stem + ".")):
                found.append(e.path)
        return dirs

    for sub in take(folder, False):
        if sub.name.lower() in ("subs", "subtitles"):
            for inner in take(sub.path, only_video):
                if inner.name == stem:            # Subs/<episode name>/2_English.srt
                    take(inner.path, True)
    return found


def signature(subs):
    out = []
    for s in subs:
        try:
            st = os.stat(s)
            out.append(f"{s}:{st.st_size}:{int(st.st_mtime)}")
        except OSError:
            pass
    return "|".join(out)


def _ext_tags(path, sub):
    s, e = os.path.splitext(os.path.basename(path))[0], os.path.splitext(os.path.basename(sub))[0]
    parts = (e[len(s):] if e.startswith(s) else e.replace("_", ".")).lower().split(".")
    lang = next((p for p in parts if 2 <= len(p) <= 3 and p.isalpha() and p not in ("sdh", "cc", "hi")), None)
    return lang, int("forced" in parts)


def _secs(x):
    x = abs(x)
    return f"{x:.1f} seconds" if x < 60 else f"{int(x // 60)} min {int(x % 60)} s"


def _side(x):
    return "late" if x > 0 else "early"


def judge(speech, cues, row):
    """Fill in the result columns of one subtitle row."""
    row.update(status="could_not_check", reason=None, message=None, offset_s=None, drift_s=None,
               max_offset_s=None, confidence=None, confidence_level=None)
    if row.pop("unsupported", False):
        return dict(row, reason="unsupported_subtitle", message="This subtitle type cannot be read yet.")
    if len(cues) < config.MIN_CUES:
        what = "a forced track with" if row["forced"] else "only"
        return dict(row, reason="too_few_lines", message=f"This is {what} {len(cues)} spoken lines, too few to compare.")
    r = align(speech, cues, config.MAX_OFFSET_S)
    level = "high" if r.confidence >= 0.6 else "medium" if r.confidence >= 0.2 else "low"
    row.update(offset_s=round(r.offset_s, 2), drift_s=round(r.drift_s, 2), max_offset_s=round(r.max_offset_s, 2),
               confidence=round(r.confidence, 2), confidence_level=level)
    if level == "low":
        return dict(row, reason="unclear", message="No reliable match with the speech. The subtitles may belong to "
                    "another version, or the audio is hard to follow.")
    if abs(r.max_offset_s) <= config.THRESHOLD_S and r.gap:
        return dict(row, reason="unclear", message="Part of this is in sync, but a long stretch did not match clearly.")
    if abs(r.max_offset_s) <= config.THRESHOLD_S:
        return dict(row, status="in_sync")
    row["status"] = "needs_attention"
    if r.kind == "drift":
        return dict(row, reason="drift", message=f"The timing drifts by {_secs(r.drift_s)} from start to end. At its "
                    f"worst the subtitles are {_secs(r.max_offset_s)} {_side(r.max_offset_s)}.")
    if r.kind == "jump":
        return dict(row, reason="jump", message=f"The timing changes suddenly partway through. At its worst the "
                    f"subtitles are {_secs(r.max_offset_s)} {_side(r.max_offset_s)}.")
    return dict(row, reason="offset", message=f"The subtitles are {_secs(r.offset_s)} {_side(r.offset_s)}.")


def check(path, subs):
    """Returns (file columns, [subtitle rows])."""
    info = media.probe(path)
    streams = info.get("streams", [])
    duration = float(info.get("format", {}).get("duration") or 0) or None
    base = dict(duration_s=duration, status="could_not_check", reason=None, message=None)
    embedded = [s for s in streams if s.get("codec_type") == "subtitle"]
    audio = media.pick_audio(streams)
    if not embedded and not subs:
        return dict(base, reason="no_subtitles", message="This video has no subtitles."), []
    if not audio:
        return dict(base, reason="no_audio", message="This file has no audio track."), []

    with tempfile.TemporaryDirectory(prefix="subsync-") as tmp:
        speech, cues = media.read(path, info, audio, tmp)
    if duration and len(speech) * 512 / 16000 < duration * 0.9 - 60:
        return dict(base, reason="read_error", message="The audio stops well before the end of the file."), []

    rows = []
    for s in embedded:
        tags = s.get("tags", {})
        rows.append(judge(speech, cues.get(s["index"], []), dict(
            source="embedded", stream_index=s["index"], sub_path=None, codec=s.get("codec_name"),
            language=tags.get("language"), title=tags.get("title"), forced=int(bool(s["disposition"].get("forced"))),
            unsupported=s["index"] not in cues)))
    for p in subs:
        lang, forced = _ext_tags(path, p)
        row = dict(source="external", stream_index=None, sub_path=p, language=lang, title=None, forced=forced,
                   codec=os.path.splitext(p)[1][1:].lower())
        try:
            found = media.read_external(p)
        except OSError:
            found, row["unsupported"] = [], True
        rows.append(judge(speech, found, row))
    return dict(base, **summary(rows)), rows


def summary(rows):
    bad = [r for r in rows if r["status"] == "needs_attention"]
    if bad:
        w = max(bad, key=lambda r: abs(r["max_offset_s"]))
        more = f" {len(bad)} of {len(rows)} subtitles need attention." if len(rows) > 1 else ""
        return dict(status="needs_attention", reason=w["reason"], message=w["message"] + more)
    if any(r["status"] == "in_sync" for r in rows):
        return dict(status="in_sync", reason=None, message=None)
    order = ["unclear", "unsupported_subtitle", "too_few_lines"]
    w = min(rows, key=lambda r: order.index(r["reason"]))
    return dict(status="could_not_check", reason=w["reason"], message=w["message"])
