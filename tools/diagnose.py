"""Collect timing data for videos that could not be checked or whose subtitles seem out of sync, to improve the checker.

Media is only read. The one file written is diagnose.zip in the data folder. It holds file names, track details, when
speech was heard and when subtitles were shown. It holds no subtitle text, sound or picture.
"""
import io
import json
import os
import re
import sqlite3
import subprocess
import tempfile
import time
import zipfile

import numpy as np

from subsync import config, media, saved
from subsync.check import externals

LIMIT = 30                                          # videos to look at, as there can be very many
EACH = 3                                            # from one show with one kind of subtitle
db = sqlite3.connect(f"file:{config.CONFIG_DIR}/results.db?mode=ro", uri=True, timeout=30)
db.row_factory = sqlite3.Row


def chosen():
    """A few videos of every kind of trouble. Subtitles inside a video usually belong to it, so those that match nothing go
    first, then big or changing offsets. Separate files are left out: theirs proved to be real."""
    groups = {}
    for r in db.execute("SELECT * FROM files WHERE status='could_not_check' AND reason IN ('unclear', 'read_error') OR "
                        "status='needs_attention' AND reason IN ('no_match', 'jump', 'drift', 'offset') ORDER BY path"):
        subs = [dict(s) for s in db.execute("SELECT * FROM subtitles WHERE file_id=?", (r["id"],))]
        bad = [s for s in subs if s["status"] == "needs_attention" and not s["forced"]
               and not re.search(r"(?i)forced|commentary", s["title"] or "")]
        if r["status"] == "needs_attention":
            bad = [s for s in bad if s["source"] == "embedded" and (
                s["reason"] in ("no_match", "jump") or abs(s["max_offset_s"] or 0) > 2)]
            if not bad:
                continue
        kind = 2 if r["status"] != "needs_attention" else 0 if bad[0]["reason"] == "no_match" else 1
        groups.setdefault((kind, r["series"] or "a movie"), []).append((r, subs))
    out = []
    for (kind, _), found in sorted(groups.items(), key=lambda g: (g[0][0], -len(g[1]))):
        most = EACH if kind == 0 else EACH - 1
        step = max(1, len(found) // most)           # spread over the seasons
        out += found[::step][:most]
    return out[:LIMIT]


picked = chosen()
rows, stored = [r for r, _ in picked], {r["id"]: subs for r, subs in picked}
db.close()
target = os.path.join(config.CONFIG_DIR, "diagnose.zip")


def tags(s):
    t = s.get("tags", {})
    return dict(index=s["index"], codec=s.get("codec_name"), channels=s.get("channels"), layout=s.get("channel_layout"),
                language=t.get("language"), title=t.get("title"), start=s.get("start_time"),
                flags=[k for k, v in s.get("disposition", {}).items() if v])


def last_pictures(path, duration):
    """The time of the last pictures found when looking at a few places in the file. Shows whether its length is right."""
    out = {}
    for part in (0.3, 0.5, 0.7, 0.9, 0.98):
        p = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "V:0", "-read_intervals", f"{part * duration:.0f}%+2",
                            "-of", "csv=p=0", "-show_entries", "packet=pts_time", path], capture_output=True, text=True,
                           errors="replace", timeout=300)
        out[part] = [p.returncode, (p.stdout.split() or [None])[-1], p.stderr[-200:]]
    return out


def raw_times(path):
    """Start of every line in the order of the file, before any cleaning up."""
    return [media._sec(m.groups()[:4]) for m in media._ARROW.finditer(media.load_text(path))]


def season(path, arrays):
    """Line times of the other episodes in this folder, to see whether subtitles belong to another episode."""
    folder, out = os.path.dirname(path), {}
    for f in sorted(os.listdir(folder)):
        if f.lower().endswith(".srt") and len(out) < 40:
            out[f] = f"season{len(out)}"
            arrays[out[f]] = np.array(media.read_external(os.path.join(folder, f)), np.float32)
    return out


def listen(path, info, arrays):
    """Speech in the track that was checked, and the times of every subtitle, other languages too, to compare with."""
    streams = info["streams"]
    subs = [s for s in streams if s.get("codec_type") == "subtitle"]
    first, cues, left = float(info["format"].get("start_time") or 0), {}, []
    for s in subs[:40]:
        got = media.indexed_cues(path, subs, [s], first)
        if got is None:
            left.append(s)
        else:
            cues[f"inside {s['index']}"] = got[s["index"]] or []
    audio = media.pick_audio(streams)
    speech = saved.load(path, audio)
    if speech is None:
        with tempfile.TemporaryDirectory() as tmp:
            speech, more = media.read(path, left, audio, tmp)
        cues.update({f"inside {k}": v or [] for k, v in more.items()})
    folder, files = os.path.dirname(path), {}
    alone = sum(os.path.splitext(f)[1].lower() in (".mkv", ".mp4", ".avi", ".m4v") for f in os.listdir(folder)) == 1
    for p in externals(path, alone):
        cues[f"beside {os.path.basename(p)}"] = media.read_external(p)
        if p.lower().endswith(".srt"):
            st, raw = os.stat(p), raw_times(p)
            files[os.path.basename(p)] = dict(size=st.st_size, mtime=st.st_mtime, lines=len(raw), array=f"raw{len(files)}")
            arrays[f"raw{len(files) - 1}"] = np.array(raw, np.float32)
    arrays["speech"] = np.round(speech * 255).astype(np.uint8)
    arrays.update({f"cues{i}": np.array(c, np.float32) for i, c in enumerate(cues.values())})
    return dict(listened_to=audio["index"], cues={k: len(c) for k, c in cues.items()}, files=files,
                heard_s=len(speech) * media.STEP, season=season(path, arrays) if re.search(r"(?i)s\d+e\d+", path) else {})


with zipfile.ZipFile(target + ".part", "w", zipfile.ZIP_DEFLATED) as z:
    for n, r in enumerate(rows):
        t0, arrays, meta = time.time(), {}, dict(dict(r), subtitles=stored[r["id"]])
        print(f"[{n + 1}/{len(rows)}] {r['title']}: {r['reason']}", end="", flush=True)
        try:
            info = media.probe(r["path"])
            found = {k: [tags(s) for s in info["streams"] if s.get("codec_type") == k] for k in ("audio", "subtitle")}
            meta.update(format=info["format"], **found)
            if r["reason"] == "read_error":
                meta["video"] = [dict(codec=s.get("codec_name"), tags=s.get("tags")) for s in info["streams"] if s.get("codec_type") == "video"]
                meta["tracks"] = [dict(index=s["index"], tags=s.get("tags")) for s in info["streams"]]
                meta["pictures"] = last_pictures(r["path"], float(info["format"].get("duration") or 0))
            print(". Audio:", ", ".join(f"{a['language'] or 'no language'}{' (' + a['title'] + ')' if a['title'] else ''}"
                                        for a in found["audio"]) or "none", flush=True)
            meta.update(listen(r["path"], info, arrays))
        except Exception as e:
            meta["error"] = repr(e)[:300]
            print("    failed:", repr(e)[:200], flush=True)
        meta["seconds"] = round(time.time() - t0)
        if arrays:
            buf = io.BytesIO()
            np.savez_compressed(buf, **arrays)
            z.writestr(f"{n:02}.npz", buf.getvalue())
        z.writestr(f"{n:02}.json", json.dumps(meta, indent=1))
os.replace(target + ".part", target)
print("Done. Saved diagnose.zip in the Subcheckarr data folder.")
