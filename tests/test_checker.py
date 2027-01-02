"""Known-answer tests. Needs ffmpeg and espeak-ng. Run: python -m pytest tests"""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import wave

import numpy as np
import pytest

sys.path[:0] = [os.path.dirname(__file__), os.path.dirname(os.path.dirname(__file__))]
from make_samples import movie, srt, subtitles
from subsync import config, disks, media, mkv, saved, store
from subsync import __main__ as app
from subsync.align import STEP, Result, _loose, _starts, _whole, align, cue_signal
from subsync.check import _doubtful, _embedded_rows, _ext_tags, check, externals, judge, summary
from subsync.names import describe
from subsync.store import SCHEMA, Store

F = 24000 / 1001


@pytest.fixture(scope="session")
def lib(tmp_path_factory):
    d = tmp_path_factory.mktemp("m")
    x, lines = movie(7, 45)
    wav = d / "a.wav"
    with wave.open(str(wav), "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(16000)
        w.writeframes((x * 32767).astype(np.int16).tobytes())
    return d, wav, lines


def ff(*a):
    subprocess.run(["ffmpeg", "-v", "error", "-y", *map(str, a)], check=True)


def write(p, text):
    p.write_text(text)
    return p


def test_many_subtitles_one_movie(lib):
    d, wav, lines = lib
    good = write(d / "g.srt", srt(subtitles(lines, 1)))
    late = write(d / "l.srt", srt(subtitles(lines, 2, offset=3)))
    forced = write(d / "f.srt", srt(subtitles(lines, 3)[:5]))
    out = d / "Movie One (2001).mkv"
    ff("-f", "lavfi", "-i", "color=s=64x36:r=2:d=2700", "-i", wav, "-i", good, "-i", late, "-i", forced,
       "-map", 0, "-map", 1, "-map", 2, "-map", 3, "-map", 4, "-c:v", "libx264", "-preset", "ultrafast",
       "-ac", 6, "-c:a", "ac3", "-c:s:0", "srt", "-c:s:1", "ass", "-c:s:2", "srt", "-disposition:s:2", "forced",
       "-metadata:s:s:0", "language=eng",
       "-metadata:s:a:0", "language=eng", out)
    write(d / "Movie One (2001).de.srt", srt(subtitles(lines, 4)))
    write(d / "Movie One (2001).en.srt", srt(subtitles(lines, 4, speed=F / 25)))
    write(d / "Movie One (2001).eng.hi.srt", srt(subtitles(lines, 4, cuts=[(1300, -6)])))
    before = out.stat()
    cols, rows = check(str(out), externals(str(out), True))
    assert (before.st_size, before.st_mtime_ns) == (out.stat().st_size, out.stat().st_mtime_ns)
    got = {(r["source"], r["stream_index"] or os.path.basename(r["sub_path"]).split(".")[1]): r for r in rows}
    a, b, c = (got["embedded", i] for i in (2, 3, 4))
    assert a["status"] == "in_sync" and a["language"] == "eng" and abs(a["offset_s"]) < 0.25
    assert b["reason"] == "offset" and abs(b["offset_s"] - 3) < 0.25
    assert c["reason"] == "too_few_lines" and c["forced"] == 1
    pal, cut = got["external", "en"], got["external", "eng"]
    assert pal["reason"] == "drift" and abs(pal["drift_s"] + 2700 * (1 - F / 25)) < 2
    assert cut["reason"] == "jump" and abs(cut["max_offset_s"] + 6) < 0.3 and abs(cut["jump_at_s"] - 1300) < 200
    assert "start in sync" in cut["message"] and "seconds early" in cut["message"] and len(rows) == 5
    assert cols["status"] == "needs_attention" and cols["english_subtitles"] == 4 and "4 English subtitles" in cols["message"]


def test_wrong_length_in_the_file(lib):
    """One late line in another subtitle track makes a file claim to be much longer than its sound and pictures."""
    d, wav, lines = lib
    late = write(d / "late.srt", "1\n01:44:58,000 --> 01:45:00,000\nJunk\n")
    out = d / "Long (2004).mkv"
    ff("-f", "lavfi", "-i", "color=s=64x36:r=2:d=2700", "-i", wav, "-i", late, "-map", 0, "-map", 1, "-map", 2, "-c:v", "libx264",
       "-preset", "ultrafast", "-c:a", "ac3", "-c:s", "srt", "-metadata:s:a:0", "language=eng", "-metadata:s:s:0", "language=ger", out)
    assert float(media.probe(str(out))["format"]["duration"]) > 6200
    sub = write(d / "Long (2004).en.srt", srt(subtitles(lines, 4)))
    for quick in (True, False):
        cols, rows = check(str(out), [str(sub)], quick=quick)
        assert cols["status"] == "in_sync" and abs(cols["duration_s"] - 2700) < 2
    write(sub, srt(subtitles(lines, 4) + [(t, t + 2) for t in range(2800, 6000, 20)]))
    cols, rows = check(str(out), [str(sub)])
    assert cols["reason"] == "read_error" and "cut short" in cols["message"] and not rows
    short = d / "s.wav"
    ff("-i", wav, "-t", 1200, short)
    ff("-f", "lavfi", "-i", "color=s=64x36:r=2:d=2700", "-i", short, "-map", 0, "-map", 1, "-c:v", "libx264", "-preset", "ultrafast",
       "-c:a", "ac3", "-metadata:s:a:0", "language=eng", out)
    cols, rows = check(str(out), [str(sub)])
    assert cols["reason"] == "read_error" and "audio stops" in cols["message"]


def test_delayed_audio_track(lib):
    """An audio track that starts 5 s into the file is what the viewer hears, so it must count."""
    d, wav, lines = lib
    s = write(d / "x.srt", srt(subtitles(lines, 1)))
    ff("-f", "lavfi", "-i", "color=s=64x36:r=2:d=2700", "-itsoffset", 5, "-i", wav, "-i", s, "-map", 0, "-map", 1,
       "-map", 2, "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-c:s", "mov_text", d / "Delay.mp4")
    _, rows = check(str(d / "Delay.mp4"), [])
    assert abs(rows[0]["offset_s"] + 5) < 0.3


def pgs(cues):
    """A minimal .sup file: a small picture shown and cleared for each line."""
    def seg(t, kind, body):
        return b"PG" + int(t * 90000).to_bytes(4, "big") + bytes(4) + bytes([kind]) + len(body).to_bytes(2, "big") + body
    size, out = (64).to_bytes(2, "big") + (36).to_bytes(2, "big"), b""
    rle = (b"\x01" * 8 + b"\x00\x00") * 8
    win = b"\x01\x00" + bytes(4) + b"\x00\x08\x00\x08"
    for n, (a, b) in enumerate(cues):
        c = (2 * n % 65536).to_bytes(2, "big")
        out += seg(a, 0x16, size + b"\x10" + c + b"\x80\x00\x00\x01" + b"\x00\x00\x00\x00" + bytes(4))
        out += seg(a, 0x17, win) + seg(a, 0x14, b"\x00\x00\x01\xeb\x80\x80\xff")
        out += seg(a, 0x15, b"\x00\x00\x00\xc0" + (len(rle) + 4).to_bytes(3, "big") + b"\x00\x08\x00\x08" + rle)
        out += seg(a, 0x80, b"")
        out += seg(b, 0x16, size + b"\x10" + c + b"\x00\x00\x00\x00") + seg(b, 0x17, win) + seg(b, 0x80, b"")
    return out


def test_picture_subtitles(lib):
    d, wav, lines = lib
    (d / "p.sup").write_bytes(pgs(media.clean(subtitles(lines, 1, offset=-2))))
    ff("-copyts", "-i", wav, "-i", d / "p.sup", "-map", 0, "-map", 1, "-c:a", "flac", "-c:s", "copy", d / "Pic.mkv")
    _, rows = check(str(d / "Pic.mkv"), [str(d / "p.sup")])
    assert rows[0]["codec"] == "hdmv_pgs_subtitle"
    assert [abs(r["offset_s"] + 2) < 0.25 for r in rows] == [True, True]


def test_progress(lib, tmp_path):
    d, wav, lines = lib
    write(d / "Prog.srt", srt(subtitles(lines, 1)))
    ff("-i", wav, "-c:a", "flac", d / "Prog.mkv")
    got = []
    check(str(d / "Prog.mkv"), [str(d / "Prog.srt")], lambda total, part, kind, why, compared: got.append((total, part, compared)))
    parts, comparing = [p for _, p, c in got[1:] if c is None], [c for _, p, c in got if p == 1.0]
    assert comparing[0] == 0 and comparing == sorted(comparing) and len(comparing) > 30 and got[-1][1] == 1.0
    assert got[0][1] is None and 0.99 < parts[-1] < 1 and parts == sorted(parts) and len(parts) > 50
    assert all(abs(t - 2700) < 1 for t, *_ in got) and abs(parts[len(parts) // 2] - 0.5) < 0.05
    st = Store(str(tmp_path))
    st.add({"/movies/a.mkv": (describe("/movies/a.mkv", "/movies"), 1, 1, "")})
    fid, row = st.take(True)["id"], lambda: st.db.execute("SELECT * FROM files").fetchone()
    assert row()["check_started_at"] and row()["progress"] is None
    report = app.reporter(st, fid)
    report(100.0, 0.9, "full"), report(100.0, 1.0, "full", None, 0.0)
    assert (row()["duration_s"], row()["progress"], row()["compared"]) == (100.0, 1.0, 0.0) and row()["progress_at"]
    report(100.0, 1.0, "full", None, 0.1)                         # too soon after the last one to be worth writing
    assert row()["compared"] == 0
    st = Store(str(tmp_path))                                     # stopped halfway and started again
    assert row()["status"] == "pending" and row()["progress"] is None and row()["check_started_at"] is None
    st.finish(st.take(True)["id"], dict(duration_s=100, status="in_sync", reason=None, message=None), [])
    assert row()["progress_at"] is None and row()["check_started_at"] is None


def test_quick_check(lib, tmp_path):
    d, wav, lines = lib
    m = d / "Quick.mkv"
    ff("-f", "lavfi", "-i", "color=s=64x36:r=2:d=2700", "-i", wav, "-c:v", "libx264", "-preset", "ultrafast", "-g", 20,
       "-c:a", "ac3", m)
    got = []

    def run(cues):
        got.clear()
        return check(str(m), [str(write(tmp_path / "s.srt", srt(cues)))], lambda *a: got.append(a), True)
    cols, rows = run(subtitles(lines, 1))
    assert (cols["status"], cols["check_type"]) == ("in_sync", "quick") and abs(rows[0]["offset_s"]) < 0.25
    assert {k for _, _, k, *_ in got} == {"quick"} and got[0][1] is None and got[-1][1] > 0.99
    cols, rows = run(subtitles(lines, 2, offset=2))
    assert (cols["reason"], cols["check_type"]) == ("offset", "quick") and abs(rows[0]["offset_s"] - 2) < 0.25
    cols, rows = run(subtitles(lines, 2, cuts=[(1400, 5)]))
    assert (cols["reason"], cols["check_type"]) == ("jump", "full") and abs(rows[0]["max_offset_s"] - 5) < 0.3   # confirmed
    saved.forget(str(m))
    cols, rows = run(subtitles(movie(8, 45)[1], 1))              # no clear answer: the whole file is read
    assert (cols["reason"], cols["check_type"]) == ("no_match", "full") and got[-1] == (got[0][0], 1.0, "full", "unsure", 1.0)
    first = next(i for i, g in enumerate(got) if g[2] == "full")                 # the bar starts again for the full check
    assert got[first][1] is None and got[first - 1][1] == 1.0 and got[first + 1][1] < 0.1 and got[first + 1][4] is None
    assert cols["full_reason"] == "unsure"


def test_flagged_video_is_listened_to_once(lib, tmp_path, monkeypatch):
    _, wav, lines = lib
    out = tmp_path / "Movie Twelve (2012).mkv"
    ff("-i", wav, "-c:a", "aac", "-metadata:s:a:0", "language=eng", out)
    sub = write(tmp_path / "Movie Twelve (2012).en.srt", srt(subtitles(lines, 5, offset=3)))
    monkeypatch.setattr(saved, "FOLDER", str(tmp_path / "speech"))
    kept = lambda: os.listdir(tmp_path / "speech") if (tmp_path / "speech").exists() else []
    first = check(str(out), [str(sub)])
    assert first[0]["status"] == "needs_attention" and len(kept()) == 1
    listen = media.read
    monkeypatch.setattr(media, "read", None)
    again = check(str(out), [str(sub)], quick=True)
    assert again[0]["check_type"] == "full" and again[0]["status"] == "needs_attention"
    assert again[1][0]["offset_s"] == pytest.approx(first[1][0]["offset_s"], abs=0.02)
    write(sub, srt(subtitles(lines, 5)))
    assert check(str(out), [str(sub)])[0]["status"] == "in_sync" and not kept()

    monkeypatch.setattr(media, "read", listen)
    write(sub, srt(subtitles(lines, 5, offset=3)))
    check(str(out), [str(sub)])
    audio = media.pick_audio(media.probe(out)["streams"])
    f = tmp_path / "speech" / kept()[0]
    data = f.read_bytes()
    for bad in (b"", b"junk", data[:-40], b"[[9, 1, 1, 1], 5]\n" + data.split(b"\n", 1)[1]):
        f.write_bytes(bad)
        assert saved.load(str(out), audio) is None
    f.write_bytes(data)
    assert saved.load(str(out), audio) is not None
    os.utime(out, (1, 1))                                             # the video was replaced
    assert saved.load(str(out), audio) is None
    monkeypatch.setattr(saved, "FOLDER", str(sub))                    # nothing can be saved there
    assert check(str(out), [str(sub)])[0]["status"] == "needs_attention"


def test_saved_speech_has_a_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(saved, "FOLDER", str(tmp_path / "speech"))
    monkeypatch.setattr(saved, "LIMIT", 2500)
    noise = np.random.default_rng(1).random(1999)
    for n in range(4):
        write(tmp_path / str(n), "")
        saved.save(str(tmp_path / str(n)), dict(index=0), noise)
        if (tmp_path / "speech").exists():
            os.utime(saved._file(str(tmp_path / str(n))), (n + 1, n + 1))
    have = [saved.load(str(tmp_path / str(n)), dict(index=0)) is not None for n in range(4)]
    assert not have[0] and have[3]
    assert np.abs(saved.load(str(tmp_path / "3"), dict(index=0)) - noise).max() <= 0.51 / saved.LEVELS


def test_quick_check_of_subtitles_inside(lib, tmp_path):
    d, wav, lines = lib
    good, late = write(tmp_path / "a.srt", srt(subtitles(lines, 1))), write(tmp_path / "b.srt", srt(subtitles(lines, 2, offset=3)))
    ff("-i", good, tmp_path / "a.ass")

    def make(name, *extra):
        ff("-i", wav, "-i", good, "-i", late, "-i", tmp_path / "a.ass", "-map", 0, "-map", 1, "-map", 2, "-map", 3, "-c", "copy",
           "-c:a", "flac", "-metadata:s:s:0", "language=cze", "-metadata:s:s:1", "language=eng", *extra, tmp_path / name)
        return str(tmp_path / name)
    m = make("In.mkv")
    cols, rows = check(m, [], None, True)
    assert (cols["check_type"], cols["full_reason"], cols["reason"], cols["english_subtitles"]) == ("quick", None, "offset", 2)
    assert [r["stream_index"] for r in rows] == [2, 3] and abs(rows[0]["offset_s"] - 3) < 0.25 and rows[1]["status"] == "in_sync"
    full, _ = check(m, [])
    assert (full["check_type"], full["full_reason"], full["reason"]) == ("full", None, "offset")
    no_index = tmp_path / "Bare.mkv"
    no_index.write_bytes(open(m, "rb").read().replace(b"\x1c\x53\xbb\x6b", b"\x1c\x53\xbb\x6c"))
    cols, _ = check(str(no_index), [], None, True)
    assert (cols["check_type"], cols["full_reason"], cols["reason"]) == ("full", "embedded", "offset")

    # The index gives the same lines as reading everything.
    streams = media.probe(m)["streams"]
    tracks = [s for s in streams if s["codec_type"] == "subtitle"]
    want = media.read(m, tracks, streams[0], str(tmp_path))[1]
    got = media.indexed_cues(m, tracks, tracks)
    assert got.keys() == want.keys() and all(np.allclose(got[k], want[k], atol=0.02) for k in want)

    drawn = (tmp_path / "a.ass").read_text() + "".join(          # shapes that a translated sign is painted with
        f"Dialogue: 0,0:0{n // 60}:{n % 60:02}.00,0:0{n // 60}:{n % 60:02}.50,Default,,0,0,0,,{{\\p1}}m 0 0 l 9 9{{\\p0}}\n" for n in range(200))
    (tmp_path / "a.ass").write_text(drawn)
    m = make("Drawn.mkv")
    tracks = [s for s in media.probe(m)["streams"] if s["codec_type"] == "subtitle"]
    assert len(media.indexed_cues(m, tracks, tracks)[tracks[2]["index"]]) == len(want[tracks[2]["index"]])


def test_a_damaged_index_is_noticed(lib, tmp_path):
    d, wav, lines = lib
    s = write(tmp_path / "s.srt", srt(subtitles(lines[:60], 1)))
    ff("-t", 200, "-i", wav, "-i", s, "-map", 0, "-map", 1, "-c:a", "libopus", "-b:a", "16k", "-c:s", "copy", tmp_path / "x.mkv")
    data, rng = (tmp_path / "x.mkv").read_bytes(), np.random.default_rng(1)
    assert len(mkv.lines(tmp_path / "x.mkv", [0], 1)[0]) > 50
    unusable = 0
    for n in range(600):
        b = bytearray(data)
        area = (0, 1500) if n % 2 else (len(b) - 3000, len(b))    # the headers, and the index at the end
        for i in rng.integers(*area, 6):
            b[i] = rng.integers(256)
        (tmp_path / "y.mkv").write_bytes(b if n % 10 else b[:rng.integers(len(b))])
        try:
            mkv.lines(tmp_path / "y.mkv", [0], 1)
        except mkv.Unusable:                                      # and nothing else
            unusable += 1
    assert unusable > 100


def test_wrong_subtitles_are_not_called_in_sync(lib):
    d, wav, lines = lib
    _, other = movie(8, 45)
    s = write(d / "w.srt", srt(subtitles(other, 1)))
    ff("-i", wav, "-c:a", "flac", d / "Wrong.mkv")
    _, rows = check(str(d / "Wrong.mkv"), [str(s)])
    assert rows[0]["reason"] == "no_match" and rows[0]["status"] == "needs_attention" and rows[0]["max_offset_s"] is None


def test_episode_subtitles_are_not_mixed_up(tmp_path):
    for p in ("S01E01.mkv", "S01E02.mkv", "S01E01.en.srt", "S01E02.en.hi.srt", "S01E010.en.srt", "Subs/S01E01/2_English.srt",
              "Subs/S01E02/2_English.srt", "Subs/S01E02.de.srt", "Other/S01E01.fr.srt"):
        (tmp_path / p).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / p).write_text("")

    def got(ep):
        return sorted(os.path.relpath(x, tmp_path) for x in externals(str(tmp_path / ep), False))
    assert got("S01E01.mkv") == ["S01E01.en.srt", "Subs/S01E01/2_English.srt"]
    assert got("S01E02.mkv") == ["S01E02.en.hi.srt", "Subs/S01E02.de.srt", "Subs/S01E02/2_English.srt"]


def test_show_called_extras_is_kept(tmp_path, monkeypatch):
    for p in ("Extras/Season 01/e1.mkv", "Show/Extras/bonus.mkv", "Show/Specials/s0.mkv"):
        (tmp_path / p).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / p).write_text("")
        os.utime(tmp_path / p, (1e9, 1e9))
    monkeypatch.setattr(config, "MEDIA_PATHS", [str(tmp_path)])
    monkeypatch.setattr(config, "CONFIG_DIR", str(tmp_path / "none"))
    assert sorted(os.path.basename(x) for x in app.list_videos()[0]) == ["e1.mkv", "s0.mkv"]


@pytest.mark.parametrize("root, path, want", [
    ("/movies", "Film (2009)/Film (2009) S01E01.mkv", ("movie", None, None, None, None, "Film (2009)")),
    ("/movies", "A/1984 (1984) {edition-Final Cut} - [Remux-2160p] [AC3-2.0].mkv", ("movie", None, None, None, None, "1984 (1984) - Final Cut")),
    ("/movies", "A/No Year.mkv", ("movie", None, None, None, None, "No Year")),
    ("/tv/TVShows", "Show (2010)/Season 01/Show (2010) - S01E02 - Pilot.mkv", ("episode", "Show (2010)", 1, 2, None, "Show (2010) S01E02")),
    ("/tv/TVShows", "Show/Season 1/Show - S01E01-E02 - A 720p.mkv", ("episode", "Show", 1, 1, 2, "Show S01E01-E02")),
    ("/tv/TVShows", "Show/s/show.s01e01e02.720p.mkv", ("episode", "Show", 1, 1, 2, "Show S01E01-E02")),
    ("/tv/TVShows", "Show/s/Show - S01E01-02 - A.mkv", ("episode", "Show", 1, 1, 2, "Show S01E01-E02")),
    ("/tv/TVShows", "Show/s/Show - S08E05 - 11 Chefs Compete.mkv", ("episode", "Show", 8, 5, None, "Show S08E05")),
    ("/tv/TVShows", "Show/s/Show S01E03-1080p.mkv", ("episode", "Show", 1, 3, None, "Show S01E03")),
    ("/tv/TVShows", "Show/Specials/Show - S00E05.mkv", ("episode", "Show", 0, 5, None, "Show S00E05")),
    ("/tv/TVShows", "Show/Show 3x07.mkv", ("episode", "Show", 3, 7, None, "Show S03E07")),
    ("/tv/Anime", "Hero 100/[Grp] Hero 100 - 137 [1080p].mkv", ("episode", "Hero 100", None, 137, None, "Hero 100 - 137")),
    ("/tv/Anime", "Hero 100/Hero 100 - 07v2.mkv", ("episode", "Hero 100", None, 7, None, "Hero 100 - 7")),
    ("/tv/Anime", "Hero 100/OVA.mkv", ("episode", "Hero 100", None, None, None, "Hero 100: OVA")),
])
def test_names(root, path, want):
    d = describe(f"{root}/{path}", root)
    assert tuple(d[k] for k in ("kind", "series", "season", "episode", "episode_end", "title")) == want
    assert d["library"] == {"/movies": "Movies"}.get(root, root.split("/")[-1])


def test_old_results_file_is_upgraded(tmp_path):
    db = sqlite3.connect(tmp_path / "results.db")
    db.executescript(SCHEMA)
    db.execute("INSERT INTO files (path,title,size_bytes,mtime,subs_signature,status) VALUES ('/movies/a.mkv','a',1,1,'','in_sync')")
    db.commit(), db.close()
    st = Store(str(tmp_path))
    st.add({"/movies/a.mkv": (describe("/movies/a.mkv", "/movies"), 1, 1, "")})
    r = st.db.execute("SELECT * FROM files").fetchone()
    assert (r["status"], r["kind"], r["library"]) == ("in_sync", "movie", "Movies")


def test_trial_list(tmp_path, monkeypatch, capsys):
    for i in range(30):
        for p in (f"m/Film {i}/Film {i}.mkv", f"m/Film {i}/Extras/x.mkv", f"t/Show {i}/S1/e1.mkv", f"t/Show {i}/S1/e2.mkv"):
            (tmp_path / p).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / p).write_text("")
    monkeypatch.setattr(config, "MEDIA_PATHS", [str(tmp_path / "m"), str(tmp_path / "t")])
    monkeypatch.setattr(config, "CONFIG_DIR", str(tmp_path))
    app.trial(["Known Bad (2001)"])
    got = app.wanted()
    assert len(set(got)) == 21 and got[-1] == "known bad (2001)" and not any("extras" in x for x in got)
    app.trial(["Another"])
    assert app.wanted() == got + ["another"]                      # the random picks stay


def test_new_trial_of_a_given_size(small):
    root, st, seen = small
    (root / "config/only.txt").write_text("one/e1")
    app.scan(st)
    app.trial(["Extra"], 2)
    got = app.wanted()
    assert len(got) == 3 and got[-1] == "extra" and not any("one/e1" in x for x in got)     # none done before
    assert len({x.split("/tv/")[1].split("/")[0] for x in got[:2]}) == 2                      # from both libraries
    app.trial([], 50)
    assert len(app.wanted()) == 3                                 # one for each show, however many were asked for
    # A replaced file from an earlier trial is still noticed.
    (root / "tv/Shows/One/e1.en.srt").write_text("x")
    (root / "config/only.txt").write_text("nothing")
    seen.clear(), app.scan(st)
    assert seen == ["Shows/One/e1.mkv"]


def test_text_parsing(tmp_path):
    t = ("1\r\n00:00:01,000 --> 00:00:02,500\r\n[door slams]\r\n\r\n2\r\n00:00:03,000 --> 00:00:04,000\r\n"
         "<i>H\u00e9llo</i>\r\n\r\n3\r\n00:00:05,000 --> 00:00:06,000\r\n\u266a la la \u266a\r\n")
    for enc in ("utf-8", "utf-16"):
        (tmp_path / "a.srt").write_bytes(t.encode(enc))
        assert media.read_text(str(tmp_path / "a.srt")) == [(3.0, 4.0)]
    (tmp_path / "a.ass").write_text("[Events]\nDialogue: 0,0:00:01.50,0:00:02.00,Default,,0,0,0,,Hi, {\\i1}you\n")
    assert media.read_text(str(tmp_path / "a.ass")) == [(1.5, 2.0)]
    (tmp_path / "a.vtt").write_text("WEBVTT\n\n00:01.000 --> 00:02.000\nHi\n")
    assert media.read_text(str(tmp_path / "a.vtt")) == [(1.0, 2.0)]


def test_scan_keeps_results_and_retries_changes(tmp_path, monkeypatch):
    root, conf = tmp_path / "media", tmp_path / "config"
    (root / "A (2000)" / "Subs").mkdir(parents=True), (root / "B").mkdir(), (root / "A (2000)" / "Trailers").mkdir()
    for p in ("A (2000)/A (2000).mkv", "A (2000)/Trailers/t.mkv", "B/B.mkv"):
        (root / p).write_bytes(b"not a movie")
        os.utime(root / p, (1e9, 1e9))
    monkeypatch.setattr(config, "MEDIA_PATHS", [str(root)])
    monkeypatch.setattr(config, "CONFIG_DIR", str(conf))
    st = Store(str(conf))

    def files():
        return {r["title"]: r["status"] for r in st.db.execute("SELECT * FROM files")}
    app.scan(st)
    assert files() == {"A (2000)": "could_not_check", "B": "could_not_check"}
    assert st.db.execute("SELECT DISTINCT reason FROM files").fetchone()[0] == "read_error"
    seen = []

    def fake(s, i, p, kind="full"):
        seen.append(os.path.basename(p))
        s.finish(i, dict(duration_s=1, status="in_sync", reason=None, message=None), [])
    monkeypatch.setattr(app, "one", fake)
    app.scan(st)
    assert seen == []                                             # nothing changed
    (root / "A (2000)" / "Subs" / "English.srt").write_text("x")
    app.scan(st)
    assert seen == ["A (2000).mkv"]                               # a new separate subtitle
    shutil.move(root, tmp_path / "gone")
    root.mkdir()
    app.scan(st)
    assert len(files()) == 2                                      # an empty mount must not wipe results
    assert "Check the media folder" in st.db.execute("SELECT message FROM scan").fetchone()[0]
    root.rmdir()
    shutil.move(tmp_path / "gone", root)
    (root / "B" / "B.mkv").unlink()
    app.scan(st)
    assert list(files()) == ["A (2000)"]


@pytest.fixture
def small(tmp_path, monkeypatch):
    for p in ("tv/Shows/One/e1.mkv", "tv/Shows/One/e2.mkv", "tv/Shows/Two/e1.mkv", "tv/Anime/Three/e1.mkv", "secret/x.mkv"):
        (tmp_path / p).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / p).write_text("")
        os.utime(tmp_path / p, (1e9, 1e9))
    (tmp_path / "config" / "requests").mkdir(parents=True)
    monkeypatch.setattr(config, "MEDIA_PATHS", [str(tmp_path / "tv/Shows"), str(tmp_path / "tv/Anime")])
    monkeypatch.setattr(config, "CONFIG_DIR", str(tmp_path / "config"))
    seen = []

    def fake(s, i, p, kind="full"):
        seen.append(os.path.relpath(p, tmp_path / "tv"))
        s.finish(i, dict(duration_s=1, status="in_sync", reason=None, message=None), [])
    monkeypatch.setattr(app, "one", fake)
    return tmp_path, Store(str(tmp_path / "config")), seen


def ask(root, path, kind=None):
    (root / "config/requests/r.json").write_text(json.dumps({"path": str(path), **({"type": kind} if kind else {})}))


def test_check_now(small):
    root, st, seen = small
    (root / "config/only.txt").write_text("two/")
    app.scan(st)
    assert seen == ["Shows/Two/e1.mkv"]
    ask(root, root / "tv/Shows/One")
    assert app.requests(st) and st.requested() and not os.listdir(root / "config/requests")
    app.work(st, False)
    assert seen[1:] == ["Shows/One/e1.mkv", "Shows/One/e2.mkv"] and not st.requested()
    app.scan(st)                                                  # a limited scan keeps what was asked for
    assert st.db.execute("SELECT count(*) FROM files").fetchone()[0] == 3 and len(seen) == 3
    ask(root, root / "tv/Shows/One/e2.mkv")
    app.requests(st), app.work(st, False)
    assert seen[3:] == ["Shows/One/e2.mkv"]                       # again, though unchanged


def test_requests_go_first(small):
    root, st, seen = small
    st.add(app.list_videos()[0])
    ask(root, root / "tv/Shows/Two/e1.mkv")
    app.requests(st), app.work(st, True)
    assert seen[0] == "Shows/Two/e1.mkv" and len(seen) == 4


def test_quick_or_full(small):
    root, st, seen = small
    kinds, one = [], root / "tv/Shows/One/e1.mkv"

    def fake(s, i, p, kind="full"):
        kinds.append(kind)
        if len(kinds) == 1:                                       # while it runs, the other kind is asked for
            ask(root, one, "full")
            app.requests(s)
        s.finish(i, dict(duration_s=1, status="in_sync", reason=None, message=None, check_type=kind), [])
    app.one = fake                                                # undone with the fixture's own patch
    ask(root, one, "quick")
    app.requests(st), app.work(st, False)
    assert kinds == ["quick", "full"] and not st.requested()
    assert st.db.execute("SELECT check_type, requested_type FROM files WHERE path=?", (str(one),)).fetchone()[:] == ("full", None)
    settings = root / "config/settings.json"
    settings.write_text('{"default_check": "quick"}')
    ask(root, one)
    app.requests(st), app.work(st, False)
    ask(root, one, "quick"), app.requests(st), ask(root, one, "full"), app.requests(st)      # the later one wins
    app.work(st, False)
    settings.write_text("broken")
    ask(root, one)
    app.requests(st), app.work(st, False)
    assert kinds[2:] == ["quick", "full", "full"]


def test_bad_requests_are_refused(small):
    root, st, seen = small
    os.symlink(root / "secret", root / "tv/Shows/link")
    for bad in ("secret/x.mkv", "tv/Shows/../../secret", "tv/Shows/link/x.mkv", "tv/Shows/none", "tv"):
        ask(root, root / bad)
        app.requests(st)
        assert not st.requested() and st.db.execute("SELECT message FROM scan").fetchone()[0], bad
    ask(root, root / "tv/Shows/Two")
    app.requests(st)
    assert st.requested() and st.db.execute("SELECT message FROM scan").fetchone()[0] is None
    app.work(st, False)
    (root / "config/requests/r.json").write_text("[1")
    assert app.requests(st) and not st.requested() and not os.listdir(root / "config/requests")


def test_skipped_library(small, monkeypatch):
    root, st, seen = small
    app.scan(st)
    assert len(seen) == 4
    monkeypatch.setattr(config, "SKIP_LIBRARIES", {"anime"})
    app.scan(st)
    assert st.db.execute("SELECT count(*) FROM files").fetchone()[0] == 3
    ask(root, root / "tv/Anime")
    app.requests(st)
    assert not st.requested()


def track(kind, lang=None, **kw):
    return dict(index=kw.pop("index", 0), codec_type=kind, disposition={}, tags={"language": lang} if lang else {}, **kw)


@pytest.mark.parametrize("streams, subs, reason", [
    ([track("audio", "eng"), track("subtitle", "spa")], [], "no_english_subtitles"),
    ([track("audio", "eng")], ["A.fr.srt", "A.pt-BR.srt"], "no_english_subtitles"),
    ([track("audio", "jpn"), track("subtitle", "eng")], [], "no_english_audio"),
    ([track("audio", "eng")], [], "no_subtitles"),
])
def test_language_reasons(monkeypatch, streams, subs, reason):
    monkeypatch.setattr(media, "probe", lambda p: dict(streams=streams, format={}))
    assert check("/x/A.mkv", ["/x/" + s for s in subs])[0]["reason"] == reason


def test_foreign_audio(monkeypatch):
    streams = [track("audio", "kor"), track("audio", "chi"), track("audio", "chi"), track("subtitle", "eng")]
    monkeypatch.setattr(media, "probe", lambda p: dict(streams=streams, format={}))
    cols, rows = check("/x/A.mkv", [])
    assert cols["status"] == "foreign_language" and cols["message"].endswith("marked as: kor, chi.") and not rows


def test_languages(tmp_path):
    a = [track("audio", "jpn", index=1), track("audio", "eng", index=2), track("audio", "mul", index=3)]
    assert media.pick_audio(a)["index"] == 2 and media.pick_audio(a[::2])["index"] == 3 and media.pick_audio(a[:1]) is None
    for name, want in (("A.en.hi", ("en", 0)), ("A.hi", (None, 0)), ("A.eng.forced", ("en", 1)), ("A", (None, 0)),
                       ("A.en-US", ("en", 0)), ("3_French", ("french", 0)), ("2_English", ("en", 0))):
        assert _ext_tags("/x/A.mkv", f"/x/{name}.srt") == want, name
    line = "1\n00:00:01,000 --> 00:00:02,000\n{}\n\n"
    en = write(tmp_path / "en.srt", line.format("Do you know what this is? I'm not going there with the others.") * 20)
    fr = write(tmp_path / "fr.srt", line.format("Tu sais ce que c'est? Je ne vais pas avec les autres, on est bien.") * 20)
    assert media.looks_english(str(en)) and not media.looks_english(str(fr))


def fake_speech(seed=3, seconds=5400):
    """Lines and a speech signal, without making audio."""
    rng = np.random.default_rng(seed)
    lines, t = [], 30.0
    while t < seconds - 60:
        d = rng.uniform(0.8, 4)
        lines.append((t, t + d))
        t += d + rng.exponential(2.5) + 0.2
    return cue_signal(lines, int(seconds / STEP)), lines


def test_unusual_stretch():
    speech, lines = fake_speech()
    r = judge(speech, [(a * 1.0863, b * 1.0863) for a, b in lines], dict(forced=0))
    assert r["reason"] == "drift" and abs(r["drift_s"] - 0.0863 * 5400) < 5 and "8.6% too slow" in r["message"]
    _, other = fake_speech(seed=4)
    assert judge(speech, other, dict(forced=0))["reason"] == "no_match"


def few_lines(seed=5):
    """A film in which people hardly speak, and its subtitles, of which many are for things that are not speech."""
    rng = np.random.default_rng(seed)
    at = np.sort(rng.uniform(60, 5200, 150))
    at = at[np.diff(at, prepend=0) > 4]
    lines = [(a, a + rng.uniform(0.6, 2)) for a in at]
    heard = [x for x in lines if rng.random() < 0.6]
    return cue_signal(heard, int(5400 / STEP)), lines


def test_little_dialogue():
    speech, lines = few_lines()
    moved = lambda by, since=0: [(a + by * (a > since), b + by * (a > since)) for a, b in lines]
    assert np.mean(speech > 0.5) < 0.03
    r = judge(speech, lines, dict(forced=0))
    assert r["status"] == "in_sync" and abs(r["offset_s"]) < 0.3
    r = judge(speech, moved(3), dict(forced=0))
    assert r["reason"] == "offset" and abs(r["offset_s"] - 3) < 0.3
    for since in (2000, 3000):
        assert judge(speech, moved(4, since), dict(forced=0))["status"] != "in_sync"
    assert judge(speech, few_lines(6)[1], dict(forced=0))["reason"] == "unclear"


def test_subtitles_of_something_else():
    """Said as a fact only where there is enough to go by, with the reason."""
    speech, lines = fake_speech()
    _, other = fake_speech(seed=4, seconds=6300)
    r = judge(speech, other, dict(forced=0))
    assert r["reason"] == "no_match" and "after the video ends" in r["message"]
    r = judge(speech, [x for x in fake_speech(seed=4)[1] if x[0] < 2500], dict(forced=0))
    assert r["reason"] == "no_match" and "stop after 41 min" in r["message"]
    late = dict(judge(speech, [(a + 5, b + 5) for a, b in lines], dict(forced=0)))
    assert summary([late, r])["reason"] == "no_match"                # the worse of the two
    r = judge(np.zeros(len(speech), np.float32), other[:200], dict(forced=0))
    assert r["reason"] == "unclear" and "Hardly any speech" in r["message"]


def live_captions(seed=8, seconds=3000, wander=1.8):
    """A talk show with live captions: they often stay on screen until the next one, and their delay keeps changing."""
    rng = np.random.default_rng(seed)
    spoken, shown, t, late, filled = [], [], 5.0, 0.0, False
    while t < seconds - 20:
        if rng.random() < 0.2:
            late = rng.uniform(-wander, wander)
        if rng.random() < 0.08:
            filled = not filled
        d, pause = rng.uniform(2, 8), rng.exponential(0.8) + 0.2
        spoken.append((t, t + d))
        shown.append((t + late + rng.normal(0, 0.5), t + d + late + (pause + 3 if filled else rng.normal(0, 0.5))))
        t += d + pause
    return cue_signal(spoken, int(seconds / STEP)), media.clean(shown)


def test_live_captions(monkeypatch):
    """The parts may disagree by a second or two, but other captions, or ones that change halfway, do not pass."""
    speech, shown = live_captions()
    for by in (0, 9):
        r = _loose(speech, [(a + by, b + by) for a, b in shown], 120, 0)
        assert r.loose and not r.gap and abs(r.offset_s - by) < 0.6
    assert _loose(speech, live_captions(9)[1], 120, 0) is None
    assert _loose(speech, [(a + 15 * (a > 1500), b + 15 * (a > 1500)) for a, b in shown], 120, 0) is None
    for late, want in ((0.2, ("in_sync", None)), (1.5, ("needs_attention", "offset"))):
        monkeypatch.setattr("subsync.check.align", lambda *a, **k: Result(late, 0, late, 0.3, "steady", [], loose=True))
        r = judge(speech, shown, dict(forced=0))
        assert (r["status"], r["reason"]) == want and "loosely, like live captions" in r["message"]


def test_lines_without_a_gap():
    """Captions that stay until the next line leave nothing but their starts to compare."""
    def show(seed):
        rng = np.random.default_rng(seed)
        starts = 5 + np.cumsum(rng.uniform(1.2, 4.5, 800))
        starts = starts[starts < 2380]
        ends = np.append(starts[1:], starts[-1] + 2)
        said = [(a, b - rng.uniform(0.1, 0.5)) for a, b in zip(starts, ends)]
        return cue_signal(said, int(2400 / STEP)), list(zip(starts, ends))
    speech, lines = show(1)
    moved = lambda by, since=0: [(a + by * (a >= since), b + by * (a >= since)) for a, b in lines]
    found = lambda cues: _starts(speech, cues, 120, 0.0)
    assert abs(found(lines).offset_s) < 0.3 and not found(lines).gap
    assert abs(found(moved(7)).offset_s - 7) < 0.3
    assert found(show(2)[1]) is None
    assert found(moved(7, 1200)) is None and found(moved(7, 1980)).gap       # half of it is off, or the end


def test_one_stretch_far_off_is_chance():
    """A scene that fits two minutes away, between parts that fit in place, is no cut. A longer or smaller shift still counts."""
    speech, lines = fake_speech()
    moved = lambda by, since, until: [(a + by * (since < a < until), b + by * (since < a < until)) for a, b in lines]
    assert judge(speech, moved(110, 2500, 2700), dict(forced=0))["status"] == "in_sync"
    for by, since, until in ((110, 2500, 3000), (5, 2500, 2900), (-48, 4500, 9999)):
        assert judge(speech, moved(by, since, until), dict(forced=0))["reason"] == "jump"


def test_partial_tracks_are_not_compared():
    """Forced and commentary tracks do not follow the film's speech, so they say nothing about the other subtitles."""
    speech, lines = fake_speech()
    fine = judge(speech, lines, dict(forced=0))
    other = fake_speech(seed=4)[1]
    for row, word in ((dict(forced=1), "forced"), (dict(forced=0, title="Commentary with the director"), "commentary")):
        r = judge(speech, other, row)
        assert r["reason"] == "too_few_lines" and word in r["message"]
        assert summary([fine, r])["status"] != "needs_attention"
    streams = [dict(index=2, codec_name="subrip", tags=dict(title="FORCED Eng"), disposition={}),
               dict(index=3, codec_name="subrip", tags={}, disposition={})]
    assert [row["forced"] for row, _ in _embedded_rows(streams, {2: [], 3: []})] == [1, 0]


def test_quick_check_confirms_odd_trouble():
    row = dict(status="needs_attention", reason="offset", confidence=0.9, max_offset_s=2.0)
    assert not _doubtful(row) and not _doubtful(dict(row, status="in_sync", reason=None, max_offset_s=0.1))
    for change in (dict(reason="jump"), dict(reason="drift"), dict(confidence=0.3), dict(max_offset_s=-48.0)):
        assert _doubtful(dict(row, **change))


def test_several_jumps():
    speech, lines = fake_speech()
    late = [(a + d, b + d) for a, b in lines for d in [10 * sum(a > x for x in (1500, 3000, 4000))]]
    r = judge(speech, late, dict(forced=0))
    assert r["reason"] == "jump" and "3 times, first around 0:2" in r["message"] and "start in sync" in r["message"]
    assert "30." in r["message"] and abs(r["jump_at_s"] - 1500) < 250


def test_new_rules_recheck_only_what_they_may_improve(tmp_path):
    st = Store(str(tmp_path))
    found = {f"/movies/{x}.mkv": (describe(f"/movies/{x}.mkv", "/movies"), 1, 1, "") for x in "abc"}
    st.add(found)
    for reason in ("unclear", "too_few_lines", None):
        st.finish(st.take(True)["id"], dict(duration_s=1, status="x", reason=reason, message=None), [])
    st.add(found)
    assert st.pending() == 0
    for made_by in (2, 3, 4):
        st.db.execute("UPDATE files SET rules=?, status='x', requested_at=NULL", (made_by,))
        st.db.execute("UPDATE files SET reason='unclear' WHERE path LIKE '%a.mkv'")
        st.add(found)
        assert st.pending() == 1 and st.requested() and st.take(True)["path"] == "/movies/a.mkv"


def test_foreign_language_results_move_at_start(tmp_path):
    st = Store(str(tmp_path))
    found = {"/movies/a.mkv": (describe("/movies/a.mkv", "/movies"), 1, 1, "")}
    st.add(found)
    st.finish(st.take(True)["id"], dict(duration_s=1, status="could_not_check", reason="no_english_audio", message="No."), [])
    with st.db:
        st.db.execute("UPDATE files SET rules=3")
    st.db.close()
    st = Store(str(tmp_path))
    assert st.db.execute("SELECT status FROM files").fetchone()[0] == "foreign_language" and not st.pending()
    st.add(found)                                                 # the label may be one that counts as English now
    st.finish(st.take(False)["id"], dict(duration_s=1, status="foreign_language", reason="no_english_audio", message="No."), [])
    st.add(found)
    assert not st.pending()


GOOD = dict(status="in_sync", reason=None, message=None, max_offset_s=0.1, forced=0)
LATE = dict(GOOD, status="needs_attention", reason="offset", message="Late.", max_offset_s=3)
UNCLEAR = dict(GOOD, status="could_not_check", reason="unclear", message="Unclear.")


def test_two_english_subtitles_are_flagged():
    forced = dict(GOOD, forced=1)
    for rows, status, reason, words in (
            ([GOOD], "in_sync", None, None),
            ([GOOD, forced], "in_sync", None, None),
            ([GOOD, GOOD], "extra_subtitles", "multiple_subtitles", "This video has 2 English subtitles. Their timing is fine."),
            ([GOOD, GOOD, UNCLEAR], "extra_subtitles", "multiple_subtitles",
             "This video has 3 English subtitles. 2 in sync, 1 could not be checked."),
            ([GOOD, LATE], "needs_attention", "offset",
             "Late. 1 of 2 subtitles are out of sync. This video has 2 English subtitles."),
            ([UNCLEAR, UNCLEAR], "could_not_check", "unclear", "Unclear. This video has 2 English subtitles."),
            ([UNCLEAR, UNCLEAR, forced], "could_not_check", "unclear", "Unclear. This video has 2 English subtitles.")):
        got = summary(rows)
        assert (got["status"], got["reason"], got["message"]) == (status, reason, words)


def test_older_extra_subtitle_results_are_sorted_again_at_start(tmp_path):
    st = Store(str(tmp_path))
    cases = {"a": [GOOD, GOOD], "b": [UNCLEAR, UNCLEAR], "c": [LATE, GOOD]}
    st.add({f"/movies/{x}.mkv": (describe(f"/movies/{x}.mkv", "/movies"), 1, 1, "") for x in cases})
    for x, rows in cases.items():
        old = dict(status="needs_attention", reason="offset" if x == "c" else "multiple_subtitles", message="old")
        st.finish(st.take(True)["id"], dict(old, duration_s=1), [dict(r, source="external") for r in rows])
    before = [r["checked_at"] for r in st.db.execute("SELECT checked_at FROM files ORDER BY path")]
    st.db.close()
    for _ in range(2):                                            # a second start changes nothing more
        st = Store(str(tmp_path))
        rows = st.db.execute("SELECT status, reason, message, checked_at FROM files ORDER BY path").fetchall()
        assert [r["status"] for r in rows] == ["extra_subtitles", "could_not_check", "needs_attention"]
        assert [r["reason"] for r in rows] == ["multiple_subtitles", "unclear", "offset"]
        assert rows[2]["message"] == "old" and [r["checked_at"] for r in rows] == before
        assert st.pending() == 0
        st.db.close()


def test_history(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "KEEP_PER_VIDEO", 3)
    monkeypatch.setattr(store, "KEEP_CHECKS", 4)
    st = Store(str(tmp_path))
    st.add({f"/movies/{x}.mkv": (describe(f"/movies/{x}.mkv", "/movies"), 1, 1, "") for x in "abc"})

    def run(x, status, note, **kw):
        st.request([f"/movies/{x}.mkv"], "quick")
        st.finish(st.take(False)["id"], dict(duration_s=1, status=status, reason=None, message=note, **kw),
                  [dict(LATE, source="external", sub_path=f"/movies/{x}.en.srt")])

    def log():
        return st.db.execute("SELECT * FROM history ORDER BY id").fetchall()
    run("a", "in_sync", "a", check_type="quick")
    with st.db:
        st.db.execute("DROP VIEW history"), st.db.execute("DROP TABLE checks")      # a results file from before the log
    for _ in range(2):
        st.db.close()
        st = Store(str(tmp_path))
        (r,) = log()
        assert (r["path"], r["action"], r["result"], r["check_type"], r["started_at"]) == (
            "/movies/a.mkv", "check", "in_sync", "quick", None) and r["at"]
    for i in range(4):
        run("b", "needs_attention", f"b{i}")
    assert [r["message"] for r in log()] == ["a", "b1", "b2", "b3"]           # at most three for one video
    assert log()[-1]["started_at"] and log()[-1]["check_type"] == "full"
    run("c", "in_sync", "c")
    assert [r["message"] for r in log()] == ["b1", "b2", "b3", "c"]           # and four in all
    assert st.add_replacement("/movies/b.mkv", "/movies/b.en.srt", "sync")
    assert len(log()) == 4                                        # not finished yet
    st.update_replacement(st.replacement("waiting")["id"], state="done", result="synced", message="Done.")
    st.drop(lambda r: True)                                       # the log outlives the videos
    assert [(r["action"], r["result"], r["sub_path"]) for r in log()][-1] == ("sync", "synced", "/movies/b.en.srt")
    assert len(log()) == 5


def test_videos_at_once(small, monkeypatch):
    root, st, _ = small
    for i in range(12):
        p = root / f"tv/Shows/Many/e{i}.mkv"
        p.parent.mkdir(exist_ok=True)
        p.write_text(""), os.utime(p, (1e9, 1e9))
    settings, lock, busy, most, done = root / "config/settings.json", threading.Lock(), [0], [], [0]
    settings.write_text('{"videos_at_once": 3}')

    def fake(s, i, p, kind="full"):
        with lock:
            busy[0] += 1
            most.append((done[0], busy[0]))
        time.sleep(0.05)
        with lock:
            busy[0] -= 1
            done[0] += 1
            if done[0] == 6:
                settings.write_text('{"videos_at_once": 1}')      # lowered while it runs
        s.finish(i, dict(duration_s=1, status="in_sync", reason=None, message=None), [])
    monkeypatch.setattr(app, "one", fake)
    app.scan(st)
    assert done[0] == 16 and max(n for _, n in most) == 3 and all(n == 1 for d, n in most if d > 8)
    monkeypatch.setattr(config, "WORKERS", 2)
    for text, n in (("{}", 2), ("broken", 2), ('{"videos_at_once": 0}', 2), ('{"videos_at_once": true}', 2),
                    ('{"videos_at_once": "3"}', 2), ('{"videos_at_once": 99}', 6), ('{"videos_at_once": 1}', 1)):
        settings.write_text(text)
        assert app.at_once() == n


def test_why_a_check_was_full(tmp_path):
    st = Store(str(tmp_path))
    st.add({"/movies/a.mkv": (describe("/movies/a.mkv", "/movies"), 1, 1, "")})
    done = dict(duration_s=1, status="in_sync", reason=None, message=None)

    def why():
        return st.db.execute("SELECT full_reason FROM files").fetchone()[0]
    r = st.take(True)
    st.progress(r["id"], 9, 0.1, "full")
    st.request(["/movies/a.mkv"], "quick")                        # a scan is already busy with it
    st.progress(r["id"], 9, 0.2, "full")
    assert why() == "running"
    st.finish(r["id"], done, [])
    assert why() == "running" and not st.requested()
    st.request(["/movies/a.mkv"], "quick")
    r = st.take(False)
    assert why() is None and r["check_type"] == "quick"
    st.progress(r["id"], 9, None, "full", "embedded")
    assert why() == "embedded"
    st.finish(r["id"], dict(done, full_reason="embedded"), [])
    assert [r[0] for r in st.db.execute("SELECT full_reason FROM history ORDER BY id")] == ["running", "embedded"]
    with st.db:
        st.db.execute("DROP VIEW history"), st.db.execute("ALTER TABLE checks DROP COLUMN full_reason")
    st.db.close()
    st = Store(str(tmp_path))                                     # made by the version before
    assert [r[0] for r in st.db.execute("SELECT full_reason FROM history")] == [None, None]


def test_never_two_from_the_same_disk(small, monkeypatch):
    """Six at once are allowed. Ten videos on disk1 come first in the order, then three on disk2."""
    root, st, _ = small
    shutil.rmtree(root / "tv/Shows"), shutil.rmtree(root / "tv/Anime/Three"), (root / "tv/Shows/Many").mkdir(parents=True)
    for i in range(13):
        p = root / f"tv/Shows/Many/e{i:02}.mkv"
        p.write_text(""), os.utime(p, (1e9, 1e9))
    lock, busy, together, order = threading.Lock(), [], [], []
    (root / "config/settings.json").write_text('{"videos_at_once": 6}')

    def disk(p):
        return "disk1" if os.path.basename(p) < "e10.mkv" else "disk2"

    def fake(s, i, p, kind="full"):
        with lock:
            order.append(os.path.basename(p)), busy.append(disk(p)), together.append(sorted(busy))
        time.sleep(0.05)
        with lock:
            busy.remove(disk(p))
        s.finish(i, dict(duration_s=1, status="in_sync", reason=None, message=None), [])
    monkeypatch.setattr(app, "one", fake)
    monkeypatch.setattr(disks.os, "getxattr", lambda p, name: {"system.LOCATION": disk(p).encode()}[name], raising=False)
    monkeypatch.setattr(disks, "_known", {})
    app.scan(st)
    assert len(order) == 13 and set(order[:2]) == {"e00.mkv", "e10.mkv"}
    assert ["disk1", "disk2"] in together and all(len(set(b)) == len(b) for b in together)

    def nowhere(path, name):
        raise OSError(95, "Operation not supported")
    monkeypatch.setattr(disks.os, "getxattr", nowhere, raising=False)
    monkeypatch.setattr(disks, "_known", {})
    st.db.execute("UPDATE files SET status='pending'"), st.db.commit(), order.clear(), together.clear()
    app.work(st, True)
    assert len(order) == 13 and max(map(len, together)) == 6 and sorted(order[:6]) == [f"e0{i}.mkv" for i in range(6)]


def test_picking_by_disk(monkeypatch):
    where = dict(a="disk1", b="disk1", c="disk2", d="disk3")
    monkeypatch.setattr(disks, "_known", {})
    monkeypatch.setattr(disks.os, "getxattr", lambda p, _: where[p].encode(), raising=False)
    rows = [dict(path=p) for p in "abcd"]
    got = lambda *busy: (r := disks.pick(rows, set(busy))) and r["path"]
    assert [got(), got("disk1"), got("disk1", "disk2"), got("disk1", "disk2", "disk3")] == ["a", "c", "d", None]
    where["c"] = "disk1"                          # moved since it was looked up
    assert got("disk1") == "d"
    disks._known.clear(), monkeypatch.setattr(disks, "LOOK_S", -1)        # out of time: gets one further with each try
    assert got("disk1") is None


def test_requests_are_offered_first(tmp_path):
    st = Store(str(tmp_path))
    st.add({f"/movies/{x}.mkv": (describe(f"/movies/{x}.mkv", "/movies"), 1, 1, "") for x in "abc"})
    st.request(["/movies/b.mkv"])
    offered = []
    assert st.take(True, choose=lambda rows: offered.extend(r["path"][8] for r in rows)) is None and offered == list("bac")
    assert st.take(True, choose=lambda rows: rows[1])["path"] == "/movies/a.mkv"
    assert st.take(False, choose=lambda rows: rows[0])["path"] == "/movies/b.mkv"


def test_a_change_in_small_steps():
    rng = np.random.default_rng(3)
    starts = np.cumsum(rng.uniform(2, 7, 900))
    cues = [(a, a + rng.uniform(0.8, 2)) for a in starts]
    n = int(cues[-1][1] / STEP) + 400
    size = 90.0                                                   # as far as one window moves on
    for first in (8, 15):
        for step in (0.25, 0.3):
            late = lambda t: step * np.clip(t // size - first, 0, 3)
            speech = cue_signal([(a - late(a), b - late(a)) for a, b in cues], n)
            r = align(speech, cues)
            assert abs(r.after_s if r.kind == "jump" else r.max_offset_s) > 1.5 * step


def test_a_video_that_is_gone_is_taken_off_the_list(small, monkeypatch):
    root, st, _ = small
    monkeypatch.undo()
    monkeypatch.setattr(config, "MEDIA_PATHS", [str(root / "tv/Shows")])
    monkeypatch.setattr(config, "CONFIG_DIR", str(root / "config"))
    st.add(app.list_videos()[0])
    for _ in range(2):                                            # gone, then the whole folder is not there
        r = st.take(True)
        os.unlink(r["path"])
        if st.pending() == 1:
            shutil.move(root / "tv/Shows", root / "away")
        app.one(st, r["id"], r["path"])
        rows = st.db.execute("SELECT status, reason FROM files WHERE id=?", (r["id"],)).fetchall()
        assert [x[:] for x in rows] == ([("could_not_check", "read_error")] if (root / "away").exists() else [])


def test_order_of_the_scan(small, monkeypatch):
    root, st, seen = small
    names = ["Shows/One/e1.mkv", "Shows/One/e2.mkv", "Shows/Two/e1.mkv", "Anime/Three/e1.mkv"]
    for n, (size, day, _) in zip(names, facts := [(30, 3, 50.0), (10, 1, 90.0), (40, 4, 0.0), (20, 2, 20.0)]):
        p = root / "tv" / n
        p.write_text("x" * size), os.utime(p, (1e9 + day, 1e9 + day))
    lengths = {str(root / "tv" / n): f[2] for n, f in zip(names, facts)}
    looked = []
    monkeypatch.setattr(media, "runtime", lambda p: looked.append(p) or lengths[p])
    settings = root / "config/settings.json"

    def order(name):
        settings.write_text(json.dumps(dict(scan_order=name)))
        with st.db:
            st.db.execute("UPDATE files SET status='pending', requested_at=NULL")
        seen.clear()
        app.work(st, True)
        return [names.index(x) for x in seen]
    settings.write_text("{}")
    app.scan(st)
    assert [names.index(x) for x in seen] == [3, 0, 1, 2]              # as before
    assert order("size_big") == [2, 0, 3, 1] and order("size_small") == [1, 3, 0, 2]
    assert order("added_new") == [2, 0, 3, 1] and order("added_old") == [1, 3, 0, 2]
    assert order("other") == order(["path"]) == [3, 0, 1, 2]

    with st.db:
        st.db.execute("UPDATE files SET duration_s=NULL, status='pending'")
    app.runtimes(st, set())
    assert not looked                                                 # only for the orders that need it
    settings.write_text('{"scan_order": "runtime_short"}')
    os.unlink(root / "tv" / names[1])
    monkeypatch.setattr(media, "runtime", lambda p: looked.append(p) or os.stat(p) and lengths[p])
    app.runtimes(st, missing := set())
    app.runtimes(st, missing)
    assert len(looked) == 4 and missing == {str(root / "tv" / names[1])}
    st.set_runtimes({str(root / "tv" / names[1]): 90.0})
    seen.clear(), app.work(st, True)
    assert [names.index(x) for x in seen] == [3, 0, 1, 2]              # one with no known runtime goes last
    st.set_runtimes(lengths)
    with st.db:
        st.db.execute("UPDATE files SET status='pending'")
    st.set_runtimes(lengths)
    settings.write_text('{"scan_order": "runtime_long"}')
    st.request([str(root / "tv" / names[3])])
    seen.clear(), app.work(st, True)
    assert [names.index(x) for x in seen] == [3, 1, 0, 2]              # what someone asked for still goes first


def test_order_changes_while_scanning(small, monkeypatch):
    root, st, seen = small
    for n, name in enumerate(("One/e1", "One/e2", "Two/e1")):
        (root / f"tv/Shows/{name}.mkv").write_text("x" * (n + 1)), os.utime(root / f"tv/Shows/{name}.mkv", (1e9, 1e9))
    plain = app.one

    def fake(s, i, p, kind="full"):
        plain(s, i, p, kind)
        (root / "config/settings.json").write_text('{"scan_order": "size_big"}')
    monkeypatch.setattr(app, "one", fake)
    app.scan(st)
    assert seen == ["Anime/Three/e1.mkv", "Shows/Two/e1.mkv", "Shows/One/e2.mkv", "Shows/One/e1.mkv"]


def test_date_added_survives_a_rewrite(tmp_path):
    st, name = Store(str(tmp_path)), describe("/movies/a.mkv", "/movies")
    added = lambda: st.db.execute("SELECT added FROM files").fetchone()[0]
    for size, mtime, want in ((1, 50, 50), (2, 90, 50), (3, 20, 20)):
        st.add({"/movies/a.mkv": (name, size, mtime, "")})
        assert added() == want
    with st.db:
        st.db.execute("ALTER TABLE files DROP COLUMN added")
    st.db.close()
    st = Store(str(tmp_path))                                         # made by the version before
    assert added() == 20


def test_runtime(tmp_path):
    for name, extra in (("a.mkv", []), ("a.mp4", []), ("front.mp4", ["-movflags", "+faststart"]), ("a.avi", ["-c:v", "mpeg4"]), ("a.ts", [])):
        ff("-f", "lavfi", "-i", "color=s=64x36:r=5:d=70", *extra, tmp_path / name)
        assert abs(media.runtime(str(tmp_path / name)) - 70) < 1.5, name
    data = (tmp_path / "a.mkv").read_bytes()
    for n in (0, 3, 40, 200, 400):                                    # cut off or not a video at all
        (tmp_path / "b.mkv").write_bytes(data[:n])
        assert media.runtime(str(tmp_path / "b.mkv")) in (0, pytest.approx(70, abs=1.5))
    with pytest.raises(OSError):
        media.runtime(str(tmp_path / "gone.mkv"))


def test_lines_that_go_on_after_a_short_episode():
    """One subtitle file for two episodes: the first fits, and the other's lines all come after the end of the video."""
    speech, lines = fake_speech(seconds=660)
    both = lines + [(a + 660, b + 660) for a, b in fake_speech(seed=4, seconds=1320)[1]]
    for cues in (lines, both):
        assert abs(_whole(speech, cues, 120, 0.0).offset_s) < 0.3


def test_old_results_stay_until_the_new_check(tmp_path):
    """After an update with new rules, a result is kept to be shown, but nothing acts on it."""
    st, path, sub = Store(str(tmp_path)), "/movies/a.mkv", "/movies/a.en.srt"
    found = {path: (describe(path, "/movies"), 1, 1, "")}
    st.add(found)
    row = dict(source="external", sub_path=sub, forced=0, status="needs_attention", reason="offset")
    bad = dict(duration_s=1, status="needs_attention", reason="offset", message="Late.")
    st.finish(st.take(True)["id"], bad, [row])
    assert len(st.flagged()) == 1
    old = lambda: tuple(st.db.execute("SELECT status, old_status, old_reason, old_message FROM files").fetchone())
    st.db.execute("UPDATE files SET rules=1")
    for _ in range(2):                            # also when the library is listed again
        st.add(found)
        assert old() == ("pending", "needs_attention", "offset", "Late.")
    assert not st.flagged() and not any(st.add_replacement(path, sub, a) for a in ("search", "sync", "delete"))
    st.db.execute("INSERT INTO replacements (path,sub_path,state,requested_at,action) VALUES (?,?,'waiting','','delete')", (path, sub))
    st.db.commit()
    assert st.replacement("waiting") is None      # asked for before the update
    st = Store(str(tmp_path))                     # a restart
    fid = st.take(True)["id"]
    assert old()[:2] == ("checking", "needs_attention") and not st.add_replacement(path, sub)
    st.finish(fid, bad, [row])
    assert st.replacement("waiting")
    st.db.execute("DELETE FROM replacements")
    assert old() == ("needs_attention", None, None, None) and st.add_replacement(path, sub)
    st.db.execute("UPDATE files SET rules=1")
    st.add({path: (*found[path][:2], 2, "")})     # another file by now, so the old result says nothing
    assert old() == ("pending", None, None, None)
