"""Replacing a subtitle, against a small stand-in that answers like Bazarr 1.6.2 did when this was written."""
import json
import os
import random
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, urlsplit

import numpy as np
import pytest

sys.path[:0] = [os.path.dirname(__file__), os.path.dirname(os.path.dirname(__file__))]
from make_samples import srt, subtitles
from subsync import bazarr, media, replace
from subsync.align import STEP
from subsync.check import externals, signature
from subsync.store import Store

KEY = "k" * 32


def talk():
    rng, lines, t = random.Random(3), [], 30.0
    while t < 1700:
        d = rng.uniform(0.6, 4)
        lines.append((t, t + d))
        t += d + rng.choice([0.2, 0.4, 0.9, 2, 5, 20])
    return lines


LINES = talk()


def text(seed, **shift):
    return srt(subtitles(LINES, seed, **shift))


class Stand:
    """offers: what the subtitle sites have. Bazarr sees the library as /elsewhere, and works on the real folder."""

    def __init__(self, folder, offers, known=True):
        self.folder, self.offers, self.jobs, self.log = folder, list(offers), [], []
        self.down, self.history = set(), []
        self.sites = {"opensubtitlescom": "Good", "other": "Good"}
        self.listed, self.copies, self.missing = "Film (2001).mkv", 1, set()
        self.sub = "/elsewhere/Film (2001)/Film (2001).en.srt"
        if known:
            self.history.append(self.row("old", self.sub))
        stand = self

        class H(BaseHTTPRequestHandler):
            def go(self):
                url = urlsplit(self.path)
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if self.headers["X-API-KEY"] != KEY:
                    code, out = 401, None
                else:
                    code, out = stand.answer(self.command + " " + url.path[5:], dict(parse_qsl(url.query)), body)
                raw = b"" if out is None else json.dumps(out).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            do_GET = do_POST = do_PATCH = do_DELETE = go

            def log_message(self, *a):
                pass
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def row(self, sid, path):
        return dict(action=1, provider="site", subs_id=sid, subtitles_path=path, blacklisted=False)

    def real(self, p):
        return os.path.join(self.folder, p.removeprefix("/elsewhere/"))

    def job(self, name, message=""):
        self.jobs.append(dict(job_id=len(self.jobs) + 1, job_name=name, status="completed", progress_message=message))

    def download(self):
        if self.offers:
            sid, body = self.offers.pop(0)
            with open(self.real(self.sub), "w") as f:
                f.write(body)
            self.history.insert(0, self.row(sid, self.sub))

    def answer(self, what, q, body):
        self.log.append(what)
        if what in self.down:
            return 500, None
        if what in self.missing:
            return 404, "Movie not found"
        if what == "GET system/status":
            return 200, {"data": {"bazarr_version": "1.6.2"}}
        if what == "GET providers":
            return 200, {"data": [dict(name=n, status=s, retry="-") for n, s in self.sites.items()]}
        if what == "GET system/jobs":
            return 200, {"data": self.jobs[-10:]}
        if what == "GET movies":
            subs = [dict(path=p, code2="en", forced=False, hi=False) for p in [self.sub] if os.path.exists(self.real(p))]
            film = dict(radarrId=7, title="Film", profileId=1, path="/elsewhere/Film (2001)/" + self.listed, subtitles=subs)
            return 200, {"data": [film] * self.copies}
        if what == "GET series":
            return 200, {"data": []}
        if what == "GET movies/history":
            assert q == {"radarrid": "7"}
            return 200, {"data": self.history}
        if what == "POST movies/blacklist":
            assert q["subtitles_path"] == self.sub and q["radarrid"] == "7"
            for h in self.history:
                h["blacklisted"] |= h["subs_id"] == q["subs_id"]
            os.unlink(self.real(self.sub))
            self.download()
            self.job("Downloaded missing subtitles for Film (2001)")
        elif what == "DELETE movies/subtitles":
            os.unlink(self.real(self.sub))
        elif what == "PATCH movies/subtitles":
            self.download()
            self.job("Searched EN for Film")
        elif what == "POST movies/subtitles":
            head, _, rest = body.partition(b"\r\n\r\n")
            with open(self.real(self.sub), "wb") as f:
                f.write(rest.rsplit(b"\r\n--", 1)[0])
            self.history.insert(0, dict(action=4, provider="manual", subs_id=None, subtitles_path=self.sub, blacklisted=False))
            self.job("Uploading " + head.split(b'filename="')[1].split(b'"')[0].decode())
        else:
            return 404, None
        return 204, None


def look(path):
    st = os.stat(path)
    return None, st.st_size, st.st_mtime, signature(externals(path, True))


@pytest.fixture
def film(tmp_path, monkeypatch):
    lib, conf = tmp_path / "Movies", tmp_path / "config"
    (lib / "Film (2001)").mkdir(parents=True)
    video, sub = lib / "Film (2001)" / "Film (2001).mkv", lib / "Film (2001)" / "Film (2001).en.srt"
    video.touch()
    sub.write_text(text(1, offset=4))
    conf.mkdir()
    (conf / "bazarr-key").write_text(KEY + "\n")
    monkeypatch.setattr(bazarr, "KEY_FILE", str(conf / "bazarr-key"))
    monkeypatch.setattr(replace, "FOLDER", str(conf / "replace-requests"))
    monkeypatch.setattr(replace, "COPIES", str(conf / "replaced"))
    monkeypatch.setattr(replace.config, "CONFIG_DIR", str(conf))
    speech = np.zeros(int(1800 / STEP), np.float32)
    for a, b in LINES:
        speech[int(a / STEP):int(b / STEP)] = 1
    heard = []
    monkeypatch.setattr(replace, "listen", lambda path, starting: heard.append(path) or speech)
    store = Store(str(conf))
    store.add({str(video): (dict(title="Film", kind="movie", library="Movies", series=None, season=None, episode=None,
                                 episode_end=None), *look(str(video))[1:])})
    fid = store.take(True)["id"]
    store.finish(fid, dict(duration_s=1, status="needs_attention", reason="offset", message="x"),
                 [dict(source="external", sub_path=str(sub), forced=0, status="needs_attention")])
    checked = []
    worker = replace.Replacer(store, threading.Event(), lambda p: str(lib), checked.append, look)
    worker.pause = lambda s: None
    stands = []

    def start(offers, **kw):
        stands.append(Stand(str(lib), offers, **kw))
        monkeypatch.setenv("BAZARR_URL", f"http://127.0.0.1:{stands[-1].httpd.server_port}")
        return stands[-1]

    def press(action="search"):
        os.makedirs(replace.FOLDER, exist_ok=True)
        with open(os.path.join(replace.FOLDER, "a.json"), "w") as f:
            json.dump(dict(path=str(video), sub_path=str(sub), action=action), f)
        worker.take_in()
        return store.replacement("waiting")

    def last():
        return dict(store.db.execute("SELECT * FROM replacements WHERE state!='waiting' ORDER BY id DESC").fetchone())
    film = dict(start=start, press=press, last=last, worker=worker, store=store, sub=sub, checked=checked, heard=heard, video=str(video))
    yield type("Film", (), film)
    for s in stands:
        s.httpd.shutdown()


def test_second_offer_is_in_sync(film):
    stand = film.start([("a", text(2, offset=9)), ("b", text(3)), ("c", text(4))])
    film.worker.one(film.press())
    assert film.last()["result"] == "replaced" and "in sync" in film.last()["message"]
    assert film.sub.read_text() == text(3) and [o[0] for o in stand.offers] == ["c"]
    assert film.checked == [film.video] and film.last()["undo"] is None


@pytest.mark.parametrize("offers", [[], [("a", text(2, offset=9))], [(str(n), text(n, offset=6 + n)) for n in range(5)]])
def test_old_one_comes_back(film, offers):
    stand, old = film.start(offers), film.sub.read_bytes()
    film.worker.one(film.press())
    assert film.last()["result"] == "kept" and film.sub.read_bytes() == old
    assert len(stand.offers) == max(0, len(offers) - 3)


def signature_of(film):
    return film.store.db.execute("SELECT subs_signature FROM files").fetchone()[0]


@pytest.mark.parametrize("offers", [[], [("same", text(1, offset=4))]])
def test_no_listening_without_something_to_compare(film, offers):
    film.start(offers)
    film.worker.one(film.press())
    assert film.last()["result"] == "kept" and not film.heard
    conf = replace.config.CONFIG_DIR
    copy = film.last()["copy"]
    assert open(os.path.join(conf, copy), "rb").read() == film.sub.read_bytes()
    film.store.db.execute("UPDATE replacements SET copy=NULL")
    film.store.db.commit()
    assert Store(conf).db.execute("SELECT copy FROM replacements").fetchone()[0] == copy          # filled in for older rows
    assert not film.checked and signature_of(film) == look(film.video)[3]          # so the scanner leaves it alone too


def test_put_back_is_checked_again_if_something_else_changed(film):
    film.start([])
    r = film.press()
    find = replace.Attempt.search

    def search(self):
        out = find(self)
        film.sub.with_name("Film (2001).nl.srt").write_text(text(3))
        return out
    replace.ACTIONS["search"] = search
    try:
        film.worker.one(r)
    finally:
        replace.ACTIONS["search"] = find
    assert signature_of(film) != look(film.video)[3]                  # the sync that follows ends with a check


def test_old_one_was_in_sync_after_all(film):
    film.sub.write_text(text(1))
    film.store.db.execute("UPDATE files SET subs_signature=?", (look(film.video)[3],))
    film.start([("a", text(2, offset=9))])
    film.worker.one(film.press())
    assert film.last()["result"] == "kept" and film.sub.read_text() == text(1) and film.checked == [film.video]


def test_closer_one_is_kept(film):
    film.start([("a", text(2, offset=1.5)), ("b", text(3, offset=-30))])
    film.worker.one(film.press())
    assert film.last()["result"] == "replaced" and "not in sync yet" in film.last()["message"]
    assert film.sub.read_text() == text(2, offset=1.5)


def test_subtitles_that_match_nothing():
    none = dict(status="needs_attention", reason="no_match", max_offset_s=None)
    late = dict(status="needs_attention", reason="offset", max_offset_s=9)
    assert replace.better(late, none) and not replace.better(none, late) and not replace.better(none, none)
    assert not replace.better(late, dict(status="could_not_check", reason="unclear", max_offset_s=50))


def test_subtitle_bazarr_did_not_download(film):
    stand, old = film.start([("a", text(2, offset=9))], known=False), film.sub.read_bytes()
    film.worker.one(film.press())
    assert "PATCH movies/subtitles" in stand.log and film.sub.read_bytes() == old


def test_put_back_waits_for_bazarr(film):
    stand, old = film.start([]), film.sub.read_bytes()
    stand.down.add("POST movies/subtitles")
    film.worker.one(film.press())
    r = film.last()
    assert r["state"] == "restoring" and "still has to be put back" in r["message"] and not film.sub.exists()
    copy = os.path.join(replace.config.CONFIG_DIR, r["message"].rsplit(": ", 1)[1])
    assert open(copy, "rb").read() == old
    assert film.press() is None                                       # not again while this is unfinished
    stand.down.clear()
    film.worker.put_back(film.store.replacement("restoring"), "Interrupted.")
    assert film.last()["state"] == "done" and film.sub.read_bytes() == old


def test_restart_in_the_middle(film):
    film.start([("a", text(2, offset=9))])
    old, tell = film.sub.read_bytes(), replace.Attempt.tell

    def killed(self, message):
        if message.startswith("Checking"):
            raise replace.Stopping
        tell(self, message)
    replace.Attempt.tell = killed
    try:
        with pytest.raises(replace.Stopping):
            film.worker.one(film.press())
    finally:
        replace.Attempt.tell = tell
    assert film.last()["state"] == "working" and film.sub.read_bytes() != old
    turns = iter([False, True])
    film.worker.stop.wait = lambda s: next(turns)
    film.worker.run()
    assert film.last()["state"] == "done" and film.sub.read_bytes() == old


@pytest.mark.parametrize("change", ["key", "down", "gone", "synced"])
def test_nothing_is_touched(film, change, monkeypatch):
    stand = film.start([("a", text(2))])
    r = film.press()
    if change == "key":
        with open(bazarr.KEY_FILE, "w") as f:
            f.write("wrong")
    elif change == "down":
        monkeypatch.setenv("BAZARR_URL", "http://127.0.0.1:9")
    elif change == "gone":
        film.sub.unlink()
    else:
        film.sub.write_text(text(5))
    film.worker.one(r)
    assert film.last()["state"] == "done" and film.last()["result"] == ("kept" if change == "synced" else "failed")
    assert "othing was changed" in film.last()["message"] and "127.0.0.1" not in film.last()["message"]
    assert not any(x.split()[0] != "GET" for x in stand.log)


def starts(p):
    return np.array([a for a, _ in media.read_external(str(p))])


@pytest.mark.parametrize("shift", [dict(offset=-20), dict(speed=1.086), dict(cuts=[(1200, 40)]), dict(cuts=[(1500, -4)])])
def test_sync(film, shift):
    stand = film.start([])
    film.sub.write_text(text(1, **shift))
    film.worker.one(film.press("sync"))
    r = film.last()
    assert r["result"] == "synced" and len(json.loads(r["seen"])) == 2 and "PATCH movies/subtitles" not in stand.log
    (film.sub.parent / "right.srt").write_text(text(1))
    now, right = starts(film.sub), starts(film.sub.parent / "right.srt")
    off = np.array([np.abs(right - t).min() for t in now])
    assert len(right) - len(now) <= 1 and np.median(off) < 0.2 and np.sum(off > 0.7) <= 2 and list(now) == sorted(now)


def test_sync_of_another_film(film):
    stand = film.start([])
    film.sub.write_text(srt(subtitles([(a * 0.7 + 7 * np.sin(a), a * 0.7 + 7 * np.sin(a) + 2) for a, _ in LINES[5:]], 1)))
    old = film.sub.read_bytes()
    film.worker.one(film.press("sync"))
    assert film.last()["result"] == "no_fix" and film.sub.read_bytes() == old
    assert not any(x.split()[0] != "GET" for x in stand.log)


def follow(film):
    """The work that waits after a search."""
    r = film.store.replacement("waiting")
    assert r["action"] == "sync" and r["auto"] == 1 and film.store.replacement("working") is None
    return r


@pytest.mark.parametrize("offers", [[], [("a", text(2, offset=9))], [("a", text(2, offset=1.5))]])
def test_sync_follows_a_search(film, offers):
    film.start(offers)
    film.worker.one(film.press())
    assert film.last()["action"] == "search" and film.checked == []
    film.worker.one(follow(film))
    assert film.last()["result"] == "synced" and film.checked == [film.video] and film.store.replacement("waiting") is None


def test_no_sync_after_a_search_that_worked(film):
    film.start([("a", text(2))])
    film.worker.one(film.press())
    assert film.last()["result"] == "replaced" and film.store.replacement("waiting") is None and film.checked == [film.video]


def test_sync_that_cannot_work_is_not_repeated(film):
    film.start([])
    film.sub.write_text(srt(subtitles([(a * 0.7 + 7 * np.sin(a), a * 0.7 + 7 * np.sin(a) + 2) for a, _ in LINES[5:]], 1)))
    film.worker.one(film.press())
    film.worker.one(follow(film))
    assert film.last()["result"] == "no_fix"
    film.worker.one(film.press())
    assert film.last()["action"] == "search" and film.store.replacement("waiting") is None


def automatic(film):
    """What is started by itself now, and how the page is told."""
    film.worker.automatic()
    r = film.store.replacement("waiting")
    return r and r["action"], dict(film.store.db.execute("SELECT waiting, next_at, used FROM auto_search").fetchone())


def add_video(film, name):
    """Another one that needs attention. Bazarr does not know it."""
    path = film.video.replace("Film (2001).mkv", name + ".mkv")
    film.store.add({path: (dict(title=name, kind="movie", library="Movies", series=None, season=None, episode=None,
                                episode_end=None), 1, 1, "new")})
    film.store.finish(film.store.take(True)["id"], dict(duration_s=1, status="needs_attention", reason="offset", message="x"),
                      [dict(source="external", sub_path=path[:-4] + ".srt", forced=0, status="needs_attention")])


def limit_to(n, **more):
    with open(os.path.join(replace.config.CONFIG_DIR, "settings.json"), "w") as f:
        json.dump({"daily_downloads": n, **more}, f)


def used_up(film, downloads, hours_ago=0, action="search"):
    at = replace.now(replace.timedelta(hours=-hours_ago))
    film.store.db.execute("INSERT INTO replacements (path,sub_path,state,result,requested_at,finished_at,action,downloads) "
                          "VALUES ('x','x','done','kept',?,?,?,?)", (at, at, action, downloads))


def test_searches_follow_each_other_without_a_wait(film):
    film.start([])
    limit_to(3)
    for name in "AB":
        add_video(film, name)
    done = []
    for _ in range(3):
        assert film.worker.automatic() == 1                          # look again at once
        r = film.store.replacement("waiting")
        done.append(r["path"])
        film.store.update_replacement(r["id"], state="done", result="kept", seen='[""]', downloads=0)
        film.store.db.execute("DELETE FROM files WHERE path=?", (r["path"],))
    assert len(set(done)) == 3 and automatic(film) == (None, dict(waiting=0, next_at=None, used=0))


def test_run_goes_from_one_search_to_the_next(film, monkeypatch):
    film.start([])
    limit_to(3)
    for name in "AB":
        add_video(film, name)
    clock, waits = [1000.0], []
    monkeypatch.setattr(replace.time, "monotonic", lambda: clock[0])

    def wait(s):
        clock[0] += s
        waits.append(s)
        return len(waits) > 20
    film.worker.stop.wait = wait
    film.worker.run()
    rows = film.store.db.execute("SELECT path, state FROM replacements WHERE action='search'").fetchall()
    assert len({r["path"] for r in rows}) == 3 and all(r["state"] == "done" for r in rows)      # within a minute


def test_daily_limit_counts_downloads(film):
    film.start([(str(n), text(n, offset=6 + n)) for n in range(5)])
    limit_to(5)
    used_up(film, 9, hours_ago=25)                                   # too long ago
    action, state = automatic(film)
    assert action == "search" and state["used"] == 0
    film.worker.one(film.store.replacement("waiting"))
    assert film.last()["downloads"] == 3
    film.store.db.execute("DELETE FROM replacements WHERE state='waiting'")
    add_video(film, "Other")
    action, state = automatic(film)                                  # 2 left, and a search can use 3
    assert action is None and state["used"] == 3 and state["waiting"] == 1
    assert 86000 < replace.seconds_until(state["next_at"]) <= 86401
    limit_to(6)
    assert automatic(film)[0] == "search"


def test_when_the_limit_has_room_again(film):
    film.start([])
    limit_to(10)
    used_up(film, 4, hours_ago=20), used_up(film, 0, hours_ago=10), used_up(film, 6, hours_ago=2)
    used_up(film, 1, hours_ago=1, action="delete")
    action, state = automatic(film)                                  # 11 used: 4 of them go in 4 hours, and that leaves 3
    assert action is None and state["used"] == 11 and 3.9 < replace.seconds_until(state["next_at"]) / 3600 <= 4.01


def test_small_limit_is_kept_to(film):
    film.start([(str(n), text(n, offset=6 + n)) for n in range(5)])
    limit_to(2)
    assert automatic(film)[0] == "search"
    film.worker.one(film.store.replacement("waiting"))
    assert film.last()["downloads"] == 2 and film.last()["result"] == "kept"


def test_downloads_of_earlier_searches_are_estimated(film):
    for action, result, seen in (("search", "kept", '["a","b","c"]'), ("search", "kept", '["a"]'), ("search", "failed", None),
                                 ("find", "found", '["find"]'), ("find", "none", '["find"]'), ("sync", "synced", '["a","b"]')):
        film.store.db.execute("INSERT INTO replacements (path,sub_path,state,result,requested_at,action,seen) "
                              "VALUES ('x','x','done',?,?,?,?)", (result, replace.now(), action, seen))
    assert [n for _, n in film.store.downloads("2020")] == [2, 1]


def test_full_disk_pauses_searches(film, monkeypatch):
    film.start([])
    limit_to(9)

    def full(*a):
        raise OSError(replace.errno.ENOSPC, "No space left on device")
    monkeypatch.setattr(replace.shutil, "copyfile", full)
    old = film.sub.read_bytes()
    assert automatic(film)[0] == "search"
    film.worker.one(film.store.replacement("waiting"))
    assert film.last()["result"] == "failed" and film.worker.troubles == 1 and film.sub.read_bytes() == old
    assert automatic(film)[0] is None


def test_daily_limit_from_the_settings_page(film, monkeypatch):
    chosen = os.path.join(replace.config.CONFIG_DIR, "settings.json")
    monkeypatch.setattr(replace.config, "AUTO_SEARCHES", 7)
    for text_, want in (("", 21), ('{"daily_downloads": 300}', 300), ('{"daily_downloads": 0}', 0), ('{"daily_downloads": "9"}', 21),
                        ('{"daily_downloads": 5000}', 1000), ('{"auto_searches": 300}', 900), ('{"auto_searches": 0}', 0),
                        ('{"auto_searches": 300, "daily_downloads": 50}', 50)):
        with open(chosen, "w") as f:
            f.write(text_)
        assert replace.daily_downloads() == want


FITS_NOWHERE = srt(subtitles([(a * 0.7 + 7 * np.sin(a), a * 0.7 + 7 * np.sin(a) + 2) for a, _ in LINES[5:]], 1))


@pytest.fixture
def sync_first(film, monkeypatch):
    with open(os.path.join(replace.config.CONFIG_DIR, "settings.json"), "w") as f:
        json.dump({"fix_order": "sync_first"}, f)
    monkeypatch.setattr(replace.config, "AUTO_SEARCHES", 1)
    film.start([])
    # One search has used 3 downloads already, so today's limit is reached.
    film.store.db.execute("INSERT INTO replacements (path,sub_path,state,result,requested_at,action,auto,downloads) "
                          "VALUES ('x','x','done','kept',?,'search',1,3)", (replace.now(),))

    def next_one():
        film.worker.automatic()
        r = film.store.replacement("waiting")
        return r and r["action"]
    return next_one


def test_sync_first_needs_no_search(film, sync_first):
    assert sync_first() == "sync"
    film.worker.one(film.store.replacement("waiting"))
    assert film.last()["result"] == "synced" and film.store.replacement("waiting") is None
    assert len(film.store.downloads("2020")) == 1                   # not counted as a search


def test_search_follows_a_sync_that_did_not_work(film, sync_first):
    film.sub.write_text(FITS_NOWHERE)
    assert sync_first() == "sync"
    film.worker.one(film.store.replacement("waiting"))
    assert film.last()["result"] == "no_fix"
    assert sync_first() is None                                       # the limit counts for searches
    film.store.db.execute("UPDATE replacements SET requested_at='2020-01-01T00:00:00Z'")
    assert sync_first() == "search"
    film.worker.one(film.store.replacement("waiting"))
    assert film.last()["result"] == "kept" and sync_first() is None   # and that was all


def test_subtitle_that_fits_nowhere_goes_straight_to_bazarr(film, sync_first):
    film.store.db.execute("UPDATE subtitles SET reason='no_match'")
    assert sync_first() is None
    film.store.db.execute("UPDATE replacements SET requested_at='2020-01-01T00:00:00Z'")
    assert sync_first() == "search"


def test_sync_button_goes_on_to_a_search_if_syncs_come_first(film, sync_first):
    film.sub.write_text(FITS_NOWHERE)
    film.worker.one(film.press("sync"))
    r = film.store.replacement("waiting")
    assert film.last()["result"] == "no_fix" and r["action"] == "search"
    film.worker.one(r)
    assert film.last()["result"] == "kept" and film.store.replacement("waiting") is None


def test_sync_first_and_pauses(film, sync_first, monkeypatch):
    film.worker.trouble(True)                                         # sites that refuse do not matter for a sync
    assert sync_first() == "sync"
    film.store.db.execute("DELETE FROM replacements WHERE state='waiting'")
    film.worker.trouble()
    assert sync_first() is None
    film.worker.sync_after = 0
    monkeypatch.setattr(replace.config, "AUTO_SEARCHES", 0)
    assert sync_first() is None                                       # 0 means that nothing runs by itself


def test_subtitles_searched_for_earlier_are_synced_too(film, sync_first):
    film.store.db.execute("INSERT INTO replacements (path,sub_path,state,result,requested_at,finished_at,action,auto,seen) "
                          "VALUES (?,?,'done','kept',?,?,'search',0,?)",
                          (film.video, str(film.sub), replace.now(), replace.now(), json.dumps([replace.timing(str(film.sub))])))
    assert sync_first() == "sync"


@pytest.fixture
def bare(film, monkeypatch):
    """The film without a subtitle, and with the option on."""
    film.sub.unlink()
    with open(os.path.join(replace.config.CONFIG_DIR, "settings.json"), "w") as f:
        json.dump({"find_missing": True}, f)
    monkeypatch.setattr(replace.config, "AUTO_SEARCHES", 300)
    film.store.db.execute("DELETE FROM subtitles")
    film.store.db.execute("UPDATE files SET status='could_not_check', reason='no_subtitles', subs_signature=?", (look(film.video)[3],))

    def next_one():
        film.store.db.execute("UPDATE replacements SET requested_at='2020-01-01T00:00:00Z' WHERE state='done'")
        film.worker.automatic()
        r = film.store.replacement("waiting")
        return r and r["action"]
    return next_one


def test_find_for_a_video_without_subtitles(film, bare):
    stand = film.start([("a", text(2))], known=False)
    assert bare() == "find"
    film.worker.one(film.store.replacement("waiting"))
    r = film.last()
    assert r["result"] == "found" and r["now_path"] == str(film.sub) and film.sub.exists() and "PATCH movies/subtitles" in stand.log
    assert film.checked == [film.video] and film.store.replacement("waiting") is None and not film.heard
    assert film.last()["downloads"] == 1                              # counts toward the daily limit


def test_nothing_to_find(film, bare):
    film.start([], known=False)
    assert bare() == "find"
    film.worker.one(film.store.replacement("waiting"))
    assert film.last()["result"] == "none" and film.checked == [] and bare() is None
    film.store.db.execute("UPDATE replacements SET finished_at='2020-01-01T00:00:00Z'")
    assert bare() == "find"                                           # again after a month


def test_find_is_off_unless_chosen_and_the_button_still_works(film, bare):
    film.start([("a", text(2))], known=False)
    os.unlink(os.path.join(replace.config.CONFIG_DIR, "settings.json"))
    assert bare() is None
    assert not film.store.add_replacement(film.video, str(film.sub), "find")
    os.makedirs(replace.FOLDER, exist_ok=True)
    with open(os.path.join(replace.FOLDER, "a.json"), "w") as f:
        json.dump(dict(path=film.video, sub_path="", action="find"), f)
    film.worker.take_in()
    film.worker.one(film.store.replacement("waiting"))
    assert film.last()["result"] == "found" and film.last()["auto"] == 0


def test_find_when_bazarr_cannot(film, bare):
    stand = film.start([])
    stand.copies = 0
    assert bare() == "find"
    film.worker.one(film.store.replacement("waiting"))
    assert film.last()["result"] == "failed" and film.worker.troubles == 0 and bare() is None
    film.store.db.execute("DELETE FROM replacements")
    stand.down.add("GET movies")
    assert bare() == "find"
    film.worker.one(film.store.replacement("waiting"))
    assert film.last()["result"] == "failed" and film.worker.troubles == 1
    film.worker.auto_after = 0
    assert bare() == "find"                                           # trouble with Bazarr is tried again soon


def test_out_of_sync_goes_before_missing(film, bare):
    film.start([])
    film.sub.write_text(text(1, offset=4))
    other = film.video.replace("Film (2001).mkv", "Other.mkv")
    film.store.db.execute("UPDATE files SET path=?", (other,))
    film.store.add({film.video: (dict(title="Film", kind="movie", library="Movies", series=None, season=None, episode=None,
                                      episode_end=None), *look(film.video)[1:])})
    film.store.finish(film.store.take(True)["id"], dict(duration_s=1, status="needs_attention", reason="offset", message="x"),
                      [dict(source="external", sub_path=str(film.sub), forced=0, status="needs_attention")])
    assert bare() == "search" and film.store.db.execute("SELECT waiting FROM auto_search").fetchone()[0] == 1


def test_pause_doubles_until_a_search_works(film, monkeypatch):
    stand = film.start([])
    up = os.environ["BAZARR_URL"]
    monkeypatch.setenv("BAZARR_URL", "http://127.0.0.1:9")
    pauses = []
    for _ in range(8):
        film.worker.one(film.press())
        assert film.last()["result"] == "failed"
        pauses.append(round((film.worker.auto_after - replace.time.time()) / 60))
    assert pauses == [15, 30, 60, 120, 240, 480, 720, 720]
    monkeypatch.setenv("BAZARR_URL", up)
    old = film.sub.read_bytes()
    film.worker.one(film.press("sync"))
    assert film.last()["result"] == "synced" and film.worker.troubles == 8          # says nothing about the sites
    film.sub.write_bytes(old)
    film.worker.one(film.press())
    assert film.last()["result"] == "kept" and film.worker.troubles == 0 and film.worker.auto_after == 0


@pytest.mark.parametrize("change, says", [
    (dict(listed="Other.mkv"), 'another file for this movie: "Other.mkv"'), (dict(copies=0), "does not have this video"),
    (dict(copies=2), "more than once"), (dict(missing={"POST movies/blacklist"}), "could not find this video")])
def test_failure_about_one_video_is_skipped_without_a_pause(film, monkeypatch, change, says):
    stand, old = film.start([]), film.sub.read_bytes()
    vars(stand).update(change)
    monkeypatch.setattr(replace.config, "AUTO_SEARCHES", 300)
    film.worker.automatic()
    film.worker.one(film.store.replacement("waiting"))
    r = film.last()
    assert r["result"] == "failed" and says in r["message"] and film.sub.read_bytes() == old
    assert film.worker.troubles == 0 and film.worker.auto_after == 0 and film.store.replacement("waiting") is None
    if "missing" in change:
        return
    film.store.db.execute("UPDATE replacements SET requested_at='2020-01-01T00:00:00Z'")
    film.worker.automatic()
    assert film.store.replacement("waiting") is None
    film.store.db.execute("UPDATE replacements SET finished_at='2020-01-01T00:00:00Z'")
    film.worker.automatic()
    assert film.store.replacement("waiting") is not None               # it may have been put right after a week


def test_one_file_with_two_episodes():
    """Bazarr lists such a file once for each episode. Two shows with the same file name are still a duplicate."""
    client, shows = bazarr.Bazarr("", ""), [1]

    def call(method, path, params=()):
        if path == "series":
            return {"data": [dict(sonarrSeriesId=i, path="/elsewhere/Show", title="Show", profileId=1) for i in shows]}
        name = "/elsewhere/Show/Season 1/Show - S01E03-E04.mkv"
        return {"data": [dict(sonarrEpisodeId=i, season=1, episode=i, path=name) for i in (4, 3)]}
    client.call = call
    assert client.find("Show/Season 1/Show - S01E03-E04.mkv", "episode")["ids"] == {"seriesid": 1, "episodeid": 3}
    shows.append(2)
    with pytest.raises(bazarr.VideoError, match="more than once"):
        client.find("Show/Season 1/Show - S01E03-E04.mkv", "episode")


def test_throttled_sites_pause_searches_even_if_the_sync_works(film, monkeypatch):
    film.start([])
    for way in ("reject", "search"):
        monkeypatch.setattr(type(bazarr.connect()), way, lambda self, *a: lambda pause: "All providers are throttled")
    for n in (1, 2):
        film.sub.write_text(text(1, offset=4))
        film.worker.one(film.press())
        assert film.worker.troubles == n
        film.worker.one(follow(film))
        assert film.last()["result"] == "synced" and film.worker.troubles == n


@pytest.mark.parametrize("known", [True, False])
@pytest.mark.parametrize("sites, pauses", [
    (dict(opensubtitlescom="DownloadLimitExceeded", other="Good"), True), (dict(opensubtitlescom="Timeout", other="Timeout"), True),
    (dict(opensubtitlescom="Good", other="DownloadLimitExceeded"), False), (dict(opensubtitlescom="Timeout", other="Good"), False)])
def test_sites_that_refuse_without_saying_so(film, sites, pauses, known):
    """Bazarr does not always mention it in the job. The subtitle must not count as searched for then."""
    film.start([], known=known).sites = sites
    limit_to(9)
    old = film.sub.read_bytes()
    assert automatic(film)[0] == "search"
    film.worker.one(film.store.replacement("waiting"))
    assert film.last()["result"] == "kept" and film.sub.read_bytes() == old
    assert film.worker.troubles == pauses and ("not answering" in film.last()["message"]) == pauses
    film.store.db.execute("DELETE FROM replacements WHERE state='waiting'")
    assert automatic(film)[1]["waiting"] == pauses                   # still to be searched for, after the pause


def test_troublesome_video_does_not_hold_up_the_rest(film, monkeypatch):
    film.start([])
    monkeypatch.setattr(replace.config, "AUTO_SEARCHES", 300)
    other = film.video.replace("Film (2001).mkv", "Other.mkv")
    film.store.add({other: (dict(title="Other", kind="movie", library="Movies", series=None, season=None, episode=None,
                                 episode_end=None), 1, 1, "")})
    film.store.finish(film.store.take(True)["id"], dict(duration_s=1, status="needs_attention", reason="offset", message="x"),
                      [dict(source="external", sub_path=other[:-4] + ".srt", forced=0, status="needs_attention")])
    old = "2020-01-01T00:00:00Z"
    fail = lambda: film.store.db.execute("INSERT INTO replacements (path,sub_path,state,result,requested_at,action,auto,seen) "
                                         "VALUES (?,?,'done','failed',?,'search',1,'[]')", (film.video, str(film.sub), old))
    fail()
    film.worker.automatic()
    assert film.store.replacement("waiting")["path"] == other
    film.store.update_replacement(film.store.replacement("waiting")["id"], state="done", result="kept", seen='["x"]', requested_at=old)
    film.store.db.execute("DELETE FROM files WHERE path=?", (other,))
    film.worker.automatic()
    assert film.store.replacement("waiting")["path"] == film.video     # tried again, but not for ever
    film.store.db.execute("DELETE FROM replacements WHERE state='waiting'")
    fail(), fail()
    film.worker.automatic()
    assert film.store.replacement("waiting") is None


def test_missing_scene():
    """Lines of a scene that the video does not have are left out; everything else stays, in order."""
    block = "{}\n00:00:{:02},000 --> 00:00:{:02},000\nLine {}\n\n"
    old = "".join(block.format(i, i * 4, i * 4 + 3, i) for i in range(1, 11))
    new = media.map_srt(old, lambda a, b: (a, b) if a < 20 else (a - 8, b - 8))
    got = media.tidy_srt(new, old)
    s = [a for a, _ in media._times(got)[1]]
    assert s == sorted(s) and len(s) >= 8 and got.count("\n\n") == len(s)


def test_delete(film):
    stand, old = film.start([]), film.sub.read_bytes()
    film.worker.one(film.press("delete"))
    r = film.last()
    assert r["result"] == "deleted" and not film.sub.exists() and stand.history[0]["blacklisted"]
    copy = os.path.join(replace.config.CONFIG_DIR, r["message"].split("data folder: ")[1].rstrip("."))
    assert open(copy, "rb").read() == old


@pytest.mark.parametrize("known", [True, False])
def test_delete_with_another_on_offer(film, known):
    film.start([("a", text(2, offset=9))], known=known)
    film.worker.one(film.press("delete"))
    assert film.last()["result"] == "deleted" and film.sub.exists() == known


def test_automatic_search(film, monkeypatch):
    stand = film.start([("a", text(2, offset=9))])
    film.worker.automatic()
    assert film.store.replacement("waiting") is None                 # off unless asked for
    monkeypatch.setattr(replace.config, "AUTO_SEARCHES", 10)
    film.worker.automatic()
    r = film.store.replacement("waiting")
    assert r["auto"] == 1
    film.worker.one(r)
    assert film.last()["result"] == "kept" and film.store.replacement("waiting")["action"] == "sync"
    film.store.update_replacement(film.store.replacement("waiting")["id"], state="done", result="no_fix", seen=film.last()["seen"])

    def flag():
        fid = film.store.db.execute("SELECT id FROM files").fetchone()[0]
        film.store.db.execute("UPDATE files SET subs_signature=? WHERE id=?", (str(os.stat(film.sub).st_mtime_ns), fid))
        film.store.finish(fid, dict(duration_s=1, status="needs_attention", reason="offset", message="x"),
                          [dict(source="external", sub_path=str(film.sub), forced=0, status="needs_attention")])

    def waiting():
        film.worker.automatic()
        return film.store.db.execute("SELECT waiting FROM auto_search").fetchone()[0], film.store.replacement("waiting")
    flag()
    assert waiting() == (0, None)                                    # the same subtitle is not searched for twice
    film.sub.write_text(text(2, offset=9))
    flag()
    assert waiting() == (0, None)                                    # nor one that was tried and rejected
    film.sub.write_text(text(6, offset=5))
    flag()
    monkeypatch.setattr(replace.config, "AUTO_SEARCHES", 0)
    assert waiting() == (0, None)
    monkeypatch.setattr(replace.config, "AUTO_SEARCHES", 10)
    assert waiting()[1]["auto"] == 1
    monkeypatch.setenv("BAZARR_URL", "http://127.0.0.1:9")
    film.worker.one(film.store.replacement("waiting"))               # Bazarr is down: later, not never
    film.store.db.execute("UPDATE replacements SET requested_at='2020-01-01T00:00:00Z'")
    flag()
    assert waiting() == (1, None)
    film.worker.auto_after = 0
    assert waiting()[1]["auto"] == 1
    assert len(stand.offers) == 0


def test_requests_are_checked(film):
    film.start([])
    assert film.press() and film.press()["id"] == 1
    assert not film.store.add_replacement(film.video, "/etc/passwd")
    assert not film.store.add_replacement("/etc/passwd", str(film.sub))


def test_setup_check(film, capsys):
    film.start([])
    bazarr.check_setup()
    assert "1.6.2" in capsys.readouterr().out
    with open(bazarr.KEY_FILE, "w") as f:
        f.write("wrong")
    with pytest.raises(SystemExit) as e:
        bazarr.check_setup()
    assert e.value.code == 3
