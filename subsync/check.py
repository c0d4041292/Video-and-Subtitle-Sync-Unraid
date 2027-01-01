"""Check one movie or episode: every embedded and separate subtitle against its audio."""
import os
import re
import tempfile

import numpy as np

from . import config, media, saved
from .align import STEP, align, quick_spans


LOOSE_LIMIT_S = 1.0       # lines of live captions differ by more than the usual limit among themselves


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


RULES = "2"                # raise to check everything again; store.RULES does so for some results only


def signature(subs):
    return "|".join([f"rules {RULES}", *filter(None, map(stamp, subs))])


def stamp(sub):
    """Tells one version of a subtitle file from the next, without reading it."""
    try:
        st = os.stat(sub)
    except OSError:
        return None
    return f"{sub}:{st.st_size}:{int(st.st_mtime)}"


# "hi" is left out because it usually means "hearing impaired"; the words then decide.
_CODES = set("ar bg bn bs ca cs da de el es et eu fa fi fr gl he hr hu id is it ja ka ko lt lv mk ms nb nl no pb pl pt "
             "ro ru sk sl sq sr sv ta te th tr uk ur vi zh ara bul cat ces chi cze dan deu dut ell est fas fin fra fre "
             "ger glg gre heb hin hrv hun ind ita jpn kor lav lit mac may msa nld nob nor per pol por ron rum rus slk "
             "slo slv spa srp swe tam tel tha tur ukr urd vie zho".split())
_NAMES = set("arabic bulgarian chinese croatian czech danish dutch finnish french german greek hebrew hindi hungarian "
             "indonesian italian japanese korean norwegian polish portuguese romanian russian serbian slovak spanish "
             "swedish thai turkish ukrainian vietnamese".split())


def _ext_tags(path, sub):
    """Language ('en', another one, or None if the name does not say) and whether it is a forced track."""
    s, e = os.path.splitext(os.path.basename(path))[0], os.path.splitext(os.path.basename(sub))[0]
    rest = e[len(s):] if e.startswith(s) else e
    parts = [p for p in re.split(r"[^a-z]+", rest.lower()) if p]
    lang = next((p for p in parts if p in _CODES or p in _NAMES or p in ("en", "eng", "english")), None)
    return "en" if lang in ("eng", "english") else lang, int("forced" in parts)


def _secs(x):
    x = abs(x)
    return f"{x:.1f} seconds" if x < 60 else f"{int(x // 60)} min {int(x % 60)} s"


def _side(x):
    return "late" if x > 0 else "early"


def _state(x):
    return "in sync" if abs(x) <= config.THRESHOLD_S else f"{_secs(x)} {_side(x)}"


def partial(row):
    """Whether a track holds only some of the lines, or other speech than the film's. Such a track fits nowhere for certain."""
    return bool(row["forced"] or re.search(r"(?i)\bcommentary\b", row.get("title") or ""))


def judge(speech, cues, row, spans=None, tell=None):
    """Fill in the result columns of one subtitle row. tell, if given, is called with the fraction that is done."""
    row.update(status="could_not_check", reason=None, message=None, offset_s=None, drift_s=None,
               max_offset_s=None, jump_at_s=None, confidence=None, confidence_level=None)
    if row.pop("unsupported", False):
        return dict(row, reason="unsupported_subtitle", message="This subtitle type cannot be read yet.")
    if len(cues) < config.MIN_CUES:
        what = "a forced track with" if row["forced"] else "only"
        return dict(row, reason="too_few_lines", message=f"This is {what} {len(cues)} spoken lines, too few to compare.")
    if partial(row):
        what = "a forced track, with only some of the lines" if row["forced"] else "a commentary track"
        return dict(row, reason="too_few_lines", message=f"This is {what}, so its timing is not compared with the speech.")
    r = align(speech, cues, config.MAX_OFFSET_S, spans=spans, tell=tell)
    level = "high" if r.confidence >= 0.6 else "medium" if r.confidence >= 0.2 else "low"
    row.update(offset_s=round(r.offset_s, 2), drift_s=round(r.drift_s, 2), max_offset_s=round(r.max_offset_s, 2),
               confidence=round(r.confidence, 2), confidence_level=level)
    if level == "low":
        return _unmatched(speech, cues, row, spans)
    limit = max(config.THRESHOLD_S, LOOSE_LIMIT_S) if r.loose else config.THRESHOLD_S
    if abs(r.max_offset_s) <= limit and r.gap:
        return dict(row, reason="unclear", message="Part of this is in sync, but a long stretch did not match clearly.")
    if abs(r.max_offset_s) <= limit:
        return dict(row, status="in_sync", message="In sync, but loosely, like live captions. Single lines can be a second or two "
                    "off." if r.loose else None)
    row["status"] = "needs_attention"
    speed = r.drift_s / (len(speech) * STEP)
    if r.kind == "drift" and abs(speed) >= 0.02:
        return dict(row, reason="drift", message=f"The subtitles run {abs(speed):.1%} too {'slow' if speed > 0 else 'fast'}"
                    f", so they drift further off all the way through. At worst they are {_secs(r.max_offset_s)} "
                    f"{_side(r.max_offset_s)}.")
    if r.kind == "drift":
        return dict(row, reason="drift", message=f"The timing drifts by {_secs(r.drift_s)} from start to end. At its "
                    f"worst the subtitles are {_secs(r.max_offset_s)} {_side(r.max_offset_s)}.")
    if r.kind == "jump":
        row["jump_at_s"] = round(r.jump_at_s)
        at = f"{int(r.jump_at_s // 3600)}:{int(r.jump_at_s % 3600 // 60):02}"
        how = f"Around {at} (h:mm) the timing changes, and after that" if r.jumps == 1 else \
            f"The timing changes {r.jumps} times, first around {at} (h:mm), and by the end"
        return dict(row, reason="jump",
                    message=f"The subtitles start {_state(r.before_s)}. {how} they are {_state(r.after_s)}.")
    if r.loose:
        return dict(row, reason="offset", message=f"The subtitles follow the speech loosely, like live captions, and are mostly "
                    f"about {_secs(r.offset_s)} {_side(r.offset_s)}.")
    return dict(row, reason="offset", message=f"The subtitles are {_secs(r.offset_s)} {_side(r.offset_s)}.")


def _unmatched(speech, cues, row, spans):
    """No offset fits. Say so as a fact where there is enough speech and dialogue to know, and as a doubt elsewhere."""
    unclear = dict(row, reason="unclear", message="No reliable match with the speech. The subtitles may belong to another "
                   "version, or the audio is hard to follow.")
    if spans is not None:
        return unclear                            # a full check follows
    heard, length, last = np.flatnonzero(np.asarray(speech) > 0.5), len(speech) * STEP, sorted(a for a, _ in cues)[-5]   # not a credit
    share = len(heard) / max(len(speech), 1)
    if share < 0.02:
        return dict(unclear, message=f"Hardly any speech was heard in this video ({_secs(len(heard) * STEP)} in all), so there "
                    "is too little to compare.")
    after = np.sum(heard > last / STEP) * STEP
    if last > length + 60:
        why = f"They run on for {_secs(last - length)} after the video ends, so they were made for another version or film."
    elif share >= 0.1 and last < 0.75 * length and after > 120:
        why = f"They also stop after {_secs(last)}, although people keep talking, so they are incomplete or for another film."
    elif share >= 0.1 and len(cues) >= max(100, 4 * length / 60):
        why = "They were probably made for another version or film."
    else:
        return unclear
    row.update(offset_s=None, drift_s=None, max_offset_s=None)
    return dict(row, status="needs_attention", reason="no_match", message=f"The subtitles do not fit the speech anywhere. {why}")


def _judge_all(speech, pairs, spans, tell):
    """tell is called with the fraction of all the comparing that is done."""
    out = []
    for i, (row, found) in enumerate(pairs):
        tell(i / len(pairs))
        out.append(judge(speech, found, row, spans, lambda x, i=i: tell((i + x) / len(pairs))))
    return out


def _embedded_rows(streams, cues):
    out = []
    for s in streams:
        if cues.get(s["index"], []) is None:
            continue                              # the words turned out not to be English
        tags = s.get("tags", {})
        out.append((dict(source="embedded", stream_index=s["index"], sub_path=None, codec=s.get("codec_name"),
                         language=tags.get("language"), title=tags.get("title"),
                         forced=int(bool(s["disposition"].get("forced") or re.search(r"(?i)\bforced\b", tags.get("title") or ""))),
                         unsupported=s["index"] not in cues),
                    cues.get(s["index"], [])))
    return out


def _external_rows(external):
    out = []
    for p, lang, forced in external:
        row = dict(source="external", stream_index=None, sub_path=p, language=lang, title=None, forced=forced,
                   codec=os.path.splitext(p)[1][1:].lower())
        try:
            found = media.read_external(p)
        except OSError:
            found, row["unsupported"] = [], True
        out.append((row, found))
    return out


def _quick(path, audio, external, inside, duration, report, compared):
    """Rows from listening to parts of the file and None, or None and why that did not settle it."""
    pairs = inside + _external_rows(external)
    enough = [found for row, found in pairs if len(found) >= config.MIN_CUES and not partial(row)]
    if not enough:
        return [judge(None, found, row) for row, found in pairs], None      # nothing to compare, so nothing to read
    spans = quick_spans(duration, max(found[-1][1] for found in enough))
    try:
        with tempfile.TemporaryDirectory(prefix="subsync-") as tmp:
            speech = media.read_parts(path, audio, spans, duration, tmp, report)
    except media.ReadError:
        return None, "no_parts"
    rows = _judge_all(speech, pairs, spans, compared)
    return (None, "unsure") if any(r["reason"] == "unclear" or _doubtful(r) for r in rows) else (rows, None)


def _doubtful(row):
    """Trouble that a few minutes of sound can suggest by chance, so that all of it has to confirm it."""
    return row["status"] == "needs_attention" and (
        row["reason"] != "offset" or row["confidence"] < 0.6 or abs(row["max_offset_s"]) > 10)


def check(path, subs, report=None, quick=False):
    """Returns (file columns, [subtitle rows]).

    quick reads only parts of the file. Subtitles inside the video are found through its index. It turns into a full check
    when there is no such index, or when the parts do not give a clear answer.
    report, if given, is called with (length in seconds, fraction read, 'quick' or 'full', full_reason, fraction
    compared). The fraction read is None until audio arrives. The fraction compared is None until all of it is read. full_reason says why a quick check became a full one: 'embedded' (subtitles inside the
    video, and no index to find them with), 'unsure' (no clear answer from the parts), 'no_parts' (the file cannot be read in parts) or 'kept' (what was
    heard in an earlier full check is used again)."""
    info = media.probe(path)
    streams = info.get("streams", [])
    duration = float(info.get("format", {}).get("duration") or 0) or None
    asked, quick = quick, quick and duration is not None
    base = dict(check_type="quick" if quick else "full", full_reason=None, duration_s=duration, status="could_not_check", reason=None, message=None)
    tracks = [s for s in streams if s.get("codec_type") == "subtitle"]
    embedded = [s for s in tracks if media.spoken_language(s) in ("en", None)]
    named = [(p, *_ext_tags(path, p)) for p in subs]
    external = [(p, lang, forced) for p, lang, forced in named if lang == "en" or lang is None and media.looks_english(p)]
    none = dict(base, reason="no_english_subtitles", message="This video has subtitles, but none in English."), []
    if not tracks and not subs:
        return dict(base, reason="no_subtitles", message="This video has no subtitles."), []
    if not embedded and not external:
        return none
    if not any(s.get("codec_type") == "audio" for s in streams):
        return dict(base, reason="no_audio", message="This file has no audio track."), []
    audio = media.pick_audio(streams)
    if not audio:
        marked = dict.fromkeys(media.spoken_language(s) for s in streams if s.get("codec_type") == "audio")
        return dict(base, status="foreign_language", reason="no_english_audio",
                    message=f"This video has no English audio track. Its audio is marked as: {', '.join(marked)}."), []

    def tell(part, kind="full", compared=None):
        if report and duration:
            report(duration, part, kind, base["full_reason"], compared)

    first = float(info["format"].get("start_time") or 0)
    inside = media.indexed_cues(path, tracks, embedded, first) if embedded else {}
    quick = quick and inside is not None
    base["check_type"] = "quick" if quick else "full"
    if asked and not quick:
        base["full_reason"] = "embedded" if inside is None else "no_parts"
    tell(None, base["check_type"])
    speech = None if embedded else saved.load(path, audio)
    if speech is not None and not whole(path, speech, duration):
        speech = None
    if speech is not None:
        base.update(check_type="full", full_reason="kept" if asked else None)
        quick = False
    if quick:
        rows, why = _quick(path, audio, external, _embedded_rows(embedded, inside), duration, lambda s: tell(min(s / duration, 0.999), "quick"),
                           lambda x: tell(1.0, "quick", x))
        if rows is not None:
            return none if not rows else dict(base, **summary(rows)), rows
        base.update(check_type="full", full_reason=why)
        tell(None)
    read, cues = speech is None, {}
    if read:
        with tempfile.TemporaryDirectory(prefix="subsync-") as tmp:
            speech, cues = media.read(path, embedded if inside is None else [], audio, tmp, duration and (lambda s: tell(min(s / duration, 0.999))))
    pairs = _embedded_rows(embedded, cues if inside is None else inside) + _external_rows(external)
    if not complete(speech, duration):
        heard = len(speech) * STEP
        if media.picture_after(path, heard + 60):
            return dict(base, reason="read_error", message="The audio stops well before the end of the file."), []
        ends = [found[-5][0] for _, found in pairs if len(found) >= config.MIN_CUES]
        if ends and min(ends) > heard + 60:
            return dict(base, reason="read_error", message=f"The video stops after {_secs(heard)}, but the file says it lasts "
                        f"{_secs(duration)} and the subtitles go on. It may be cut short."), []
        base["duration_s"] = duration = heard     # the length written in the file is wrong

    rows = _judge_all(speech, pairs, None,
                      lambda x: tell(1.0, compared=x))
    if not rows:
        return none
    result = summary(rows)
    # Work on a separate .srt file may follow, and needs the speech again.
    if result["status"] not in ("needs_attention", "could_not_check") or not any(
            p.lower().endswith(".srt") and not forced for p, _, forced in external):
        saved.forget(path)
    elif read:
        saved.save(path, audio, speech)
    return dict(base, **result), rows


def complete(speech, duration):
    return not duration or len(speech) * 512 / 16000 >= duration * 0.9 - 60


def whole(path, speech, duration):
    """Whether this is the speech of the whole video, also when the file claims to be longer than it is."""
    return complete(speech, duration) or not media.picture_after(path, len(speech) * STEP + 60)


def summary(rows):
    """The file columns that follow from its subtitle rows. Needs only status, reason, message, max_offset_s and forced."""
    full = [r for r in rows if not r["forced"]]
    count, fine = len(full), sum(r["status"] == "in_sync" for r in full)
    out = dict(_timing(rows), english_subtitles=count)
    if count < 2:
        return out
    if out["status"] == "in_sync" and not fine:
        out.update(_timing(full))                 # only a forced track is in sync, which says little about the others
    extra = f"This video has {count} English subtitles."
    if out["status"] == "in_sync":
        rest = "Their timing is fine." if fine == count else f"{fine} in sync, {count - fine} could not be checked."
        return dict(out, status="extra_subtitles", reason="multiple_subtitles", message=f"{extra} {rest}")
    return dict(out, message=f"{out['message']} {extra}")


def _timing(rows):
    bad = [r for r in rows if r["status"] == "needs_attention"]
    if bad:
        w = max(bad, key=lambda r: float("inf") if r["max_offset_s"] is None else abs(r["max_offset_s"]))
        more = f" {len(bad)} of {len(rows)} subtitles are out of sync." if len(rows) > 1 else ""
        return dict(status="needs_attention", reason=w["reason"], message=w["message"] + more)
    if any(r["status"] == "in_sync" for r in rows):
        return dict(status="in_sync", reason=None, message=None)
    order = ["unclear", "unsupported_subtitle", "too_few_lines"]
    w = min(rows, key=lambda r: order.index(r["reason"]))
    return dict(status="could_not_check", reason=w["reason"], message=w["message"])
