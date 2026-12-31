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
from subsync import bazarr, replace
from subsync.align import STEP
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
        if what == "GET system/status":
            return 200, {"data": {"bazarr_version": "1.6.2"}}
        if what == "GET system/jobs":
            return 200, {"data": self.jobs[-10:]}
        if what == "GET movies":
            subs = [dict(path=p, code2="en", forced=False, hi=False) for p in [self.sub] if os.path.exists(self.real(p))]
            film = dict(radarrId=7, title="Film", profileId=1, path="/elsewhere/Film (2001)/Film (2001).mkv", subtitles=subs)
            return 200, {"data": [film]}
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
    monkeypatch.setattr(replace, "listen", lambda path: speech)
    store = Store(str(conf))
    store.add({str(video): (dict(title="Film", kind="movie", library="Movies", series=None, season=None, episode=None,
                                 episode_end=None), 1, 1, "")})
    fid = store.take(True)["id"]
    store.finish(fid, dict(duration_s=1, status="needs_attention", reason="offset", message="x"),
                 [dict(source="external", sub_path=str(sub), forced=0, status="needs_attention")])
    checked = []
    worker = replace.Replacer(store, threading.Event(), lambda p: str(lib), checked.append)
    worker.pause = lambda s: None
    stands = []

    def start(offers, **kw):
        stands.append(Stand(str(lib), offers, **kw))
        monkeypatch.setenv("BAZARR_URL", f"http://127.0.0.1:{stands[-1].httpd.server_port}")
        return stands[-1]

    def press():
        os.makedirs(replace.FOLDER, exist_ok=True)
        with open(os.path.join(replace.FOLDER, "a.json"), "w") as f:
            json.dump(dict(path=str(video), sub_path=str(sub)), f)
        worker.take_in()
        return store.replacement("waiting")

    def last():
        return dict(store.db.execute("SELECT * FROM replacements ORDER BY id DESC").fetchone())
    film = dict(start=start, press=press, last=last, worker=worker, store=store, sub=sub, checked=checked, video=str(video))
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


def test_closer_one_is_kept(film):
    film.start([("a", text(2, offset=1.5)), ("b", text(3, offset=-30))])
    film.worker.one(film.press())
    assert film.last()["result"] == "replaced" and "not in sync yet" in film.last()["message"]
    assert film.sub.read_text() == text(2, offset=1.5)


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


def test_requests_are_checked(film):
    film.start([])
    assert film.press() and film.press()["id"] == film.last()["id"] == 1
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
