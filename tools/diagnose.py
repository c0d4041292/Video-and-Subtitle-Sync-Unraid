"""Collect timing data for the videos that could not be checked, to improve the checker.

Media is only read. The one file written is diagnose.zip in the data folder. It holds file names, track details, when
speech was heard and when subtitles were shown. It holds no subtitle text, sound or picture.
"""
import io
import json
import os
import sqlite3
import tempfile
import time
import zipfile

import numpy as np

from subsync import config, media, saved
from subsync.check import externals

LIMIT = 30                                          # videos to listen to, in case there are very many
db = sqlite3.connect(f"file:{config.CONFIG_DIR}/results.db?mode=ro", uri=True, timeout=30)
db.row_factory = sqlite3.Row
rows = db.execute("SELECT * FROM files WHERE status='could_not_check' ORDER BY reason!='unclear', reason, path").fetchall()
stored = {r["id"]: [dict(s) for s in db.execute("SELECT * FROM subtitles WHERE file_id=?", (r["id"],))] for r in rows}
db.close()
target = os.path.join(config.CONFIG_DIR, "diagnose.zip")


def tags(s):
    t = s.get("tags", {})
    return dict(index=s["index"], codec=s.get("codec_name"), channels=s.get("channels"), layout=s.get("channel_layout"),
                language=t.get("language"), title=t.get("title"), start=s.get("start_time"),
                flags=[k for k, v in s.get("disposition", {}).items() if v])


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
    folder = os.path.dirname(path)
    alone = sum(os.path.splitext(f)[1].lower() in (".mkv", ".mp4", ".avi", ".m4v") for f in os.listdir(folder)) == 1
    for p in externals(path, alone):
        cues[f"beside {os.path.basename(p)}"] = media.read_external(p)
    arrays["speech"] = np.round(speech * 255).astype(np.uint8)
    arrays.update({f"cues{i}": np.array(c, np.float32) for i, c in enumerate(cues.values())})
    return dict(listened_to=audio["index"], cues={k: len(c) for k, c in cues.items()})


with zipfile.ZipFile(target + ".part", "w", zipfile.ZIP_DEFLATED) as z:
    heard = 0
    for n, r in enumerate(rows):
        t0, arrays, meta = time.time(), {}, dict(dict(r), subtitles=stored[r["id"]])
        print(f"[{n + 1}/{len(rows)}] {r['title']}: {r['reason']}", end="", flush=True)
        try:
            info = media.probe(r["path"])
            found = {k: [tags(s) for s in info["streams"] if s.get("codec_type") == k] for k in ("audio", "subtitle")}
            meta.update(format=info["format"], **found)
            print(". Audio:", ", ".join(f"{a['language'] or 'no language'}{' (' + a['title'] + ')' if a['title'] else ''}"
                                        for a in found["audio"]) or "none", flush=True)
            if r["reason"] in ("unclear", "read_error") and heard < LIMIT:
                heard += 1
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
