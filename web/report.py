"""The text file for troubleshooting: what needs attention, what could not be checked, and which subtitle fixes failed."""
import json
import os
import re

import media

MOST = 5000                   # videos or fixes in one section, so that the file stays small enough to use
STATUS = {"could_not_check": "COULD NOT CHECK", "needs_attention": "NEEDS ATTENTION"}
FILE = ("title", "path", "reason", "message", "check_type", "full_reason", "checked_at", "duration_s", "recheck")
SUBTITLE = ("source", "stream_index", "sub_path", "codec", "language", "title", "forced", "status", "reason", "message",
            "offset_s", "drift_s", "max_offset_s", "confidence", "confidence_level")
INTRO = """\
Subcheckarr failure report, made {now}

Subcheckarr checks whether English subtitles are in time with the English speech in movies and TV episodes. It listens for
speech, and compares when people talk with when subtitles are shown. It can ask Bazarr for another subtitle, change the
times in an .srt file (sync), or have Bazarr delete it.

How to read this file:
- Each line after a heading is one JSON object. Fields without a value are left out. Times are in UTC.
- offset_s: how late the subtitles are, in seconds. Negative means early. drift_s: how much that changes from start to end.
  max_offset_s: the worst offset. confidence: 0 to 1, how sure the match is.
- check_type "quick" listened to parts of the video, and "full" to all of it.
- recheck 1: this is an older result, and the video is waiting to be checked again after an update.
- source "embedded" is a subtitle inside the video file. "external" is a separate file.
"""
ONLY_NEW = """\
- Only what was found since the previous download, {since}, is listed. Videos that were checked again since then are
  included, also if the problem is the same. "videos" in the summary counts everything.
"""
SECRETS = [
    (re.compile(r"(?i)\b((?:x-)?api[-_ ]?key|token|password|passwd|secret|authorization)(\s*[=:]\s*)(?:bearer\s+|basic\s+)?[^\s&\"',;]+"), r"\1\2[removed]"),
    (re.compile(r"(?i)(\b[a-z][a-z0-9+.-]*://)[^\s/@]+@"), r"\1[removed]@"),
]


def clean(text):
    """No message should hold a key or password. This makes sure, should one ever quote an answer from another app."""
    for pattern, instead in SECRETS:
        text = pattern.sub(instead, text)
    return text


def without_key(text):
    try:
        with open(os.path.join(media.CONFIG_DIR, "bazarr-key"), encoding="utf-8") as f:
            key = f.read().strip()
    except OSError:
        return text
    return text.replace(key, "[removed]") if len(key) >= 8 else text


def picked(values, wanted):
    return {k: clean(values[k]) if k == "message" else values[k] for k in wanted if values.get(k) is not None}


def line(values, wanted):
    return json.dumps(picked(values, wanted), ensure_ascii=False)


def section(title, rows, total):
    note = f", the newest {len(rows)} of them listed" if total > len(rows) else ""
    return "\n".join([f"== {title} ({total}{note}) ==", *(rows or ["None."]), ""])


def build(now, results, files, fixes, fixes_total, since=None):
    """files: {status: [file rows with their subtitles]}. fixes: rows of the history, newest first.
    since: the time of the previous download, if only what came after it is in here."""
    counts = {}
    for library in results["libraries"]:
        for status, n in library["counts"].items():
            counts[status] = counts.get(status, 0) + n
    scan, auto = results["scan"] or {}, results["auto_search"]
    about = {"videos": counts, "settings": media.settings(), "bazarr_connected": media.can_replace(),
             "waiting_to_be_checked_again": results["recheck"], "scan": picked(scan, scan), "automatic_searches": auto}
    reasons = {status: {} for status in STATUS}
    out = []
    for status, title in STATUS.items():
        rows = sorted(files[status], key=lambda f: f["checked_at"] or "", reverse=True)
        for f in rows:
            reasons[status][f["reason"]] = reasons[status].get(f["reason"], 0) + 1
        out.append(section(title, [
            line({**f, "recheck": f["recheck"] or None, "subtitles": [picked(s, SUBTITLE) for s in f["subtitles"]] or None},
                 (*FILE, "subtitles")) for f in rows[:MOST]], len(rows)))
    fixed = section("SUBTITLE FIXES THAT DID NOT WORK", [
        line(r, ("at", "action", "auto", "result", "title", "path", "sub_path", "message")) for r in fixes], fixes_total)
    about["reasons"] = reasons
    text = "\n".join([INTRO.format(now=now) + (ONLY_NEW.format(since=since) if since else ""), "== SUMMARY ==", json.dumps(about, ensure_ascii=False, indent=1), "", out[0], fixed, out[1]])
    return without_key(text)
