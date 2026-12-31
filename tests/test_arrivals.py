"""Messages from Radarr and Sonarr, from the webhook to the results. The payloads hold the fields that matter here."""
import json
import os
import sys
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, "..", "web"), os.path.join(HERE, "..")]
import media                                      # noqa: E402
import server                                     # noqa: E402
from subsync import __main__ as app               # noqa: E402
from subsync import arrivals, config, saved       # noqa: E402
from subsync.store import Store                   # noqa: E402


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A page and a checker that share a data folder, and a clock that is moved by hand."""
    class Home:
        now, seen = 1.8e9, []
        films, shows, conf = tmp_path / "movies", tmp_path / "tv/Shows", tmp_path / "config"

        def put(self, path, text="x", at=1e9):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
            os.utime(path, (at, at))
            return str(path)

        def send(self, body, kind="application/json"):
            req = urllib.request.Request(f"http://127.0.0.1:{httpd.server_port}/api/webhook", json.dumps(body).encode(),
                                         {"Content-Type": kind})
            try:
                with urllib.request.urlopen(req) as r:
                    return r.status, json.load(r).get("problem")
            except urllib.error.HTTPError as e:
                return e.code, None

        def pass_time(self, minutes=0, step=1):
            """Let the clock run, with the checker looking every minute."""
            for _ in range(0, minutes + 1, step):
                self.arrivals.take_in()
                for r in self.store.arrivals_due(self.now):
                    self.arrivals.one(r)
                app.work(self.store, False)
                self.now += 60 * step
            self.now -= 60 * step

        def rows(self):
            return {os.path.basename(r["path"]): r["status"] for r in self.store.db.execute("SELECT * FROM files")}

    h = Home()
    h.seen = []
    h.put(h.films / "Other (2000)/Other (2000).mkv"), h.put(h.shows / "Other/Other S01E01.mkv")
    h.put(tmp_path / "tv/Anime/Skipped/Skipped - 1.mkv")
    h.conf.mkdir()
    roots = [str(h.films), str(h.shows), str(tmp_path / "tv/Anime")]
    monkeypatch.setattr(config, "MEDIA_PATHS", roots)
    monkeypatch.setattr(config, "SKIP_LIBRARIES", {"anime"})
    monkeypatch.setenv("MEDIA_PATHS", ":".join(roots))
    monkeypatch.setattr(config, "CONFIG_DIR", str(h.conf))
    monkeypatch.setattr(media, "CONFIG_DIR", str(h.conf))
    monkeypatch.setattr(server, "DB_PATH", str(h.conf / "results.db"))
    monkeypatch.setattr(arrivals, "FOLDER", str(h.conf / "arrivals"))
    monkeypatch.setattr(saved, "FOLDER", str(h.conf / "speech"))
    monkeypatch.setattr(arrivals.time, "time", lambda: h.now)

    def fake(s, i, p, kind="full"):
        h.seen.append(os.path.basename(p))
        s.finish(i, dict(duration_s=1, status="in_sync", reason=None, message=None), [])
    monkeypatch.setattr(app, "one", fake)
    h.store = Store(str(h.conf))
    h.arrivals = arrivals.Arrivals(h.store, threading.Event(), app.root_of, app.look, lambda p: app.accept(h.store, p), app.is_video)
    server._cached.clear()
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield h
    httpd.shutdown()


def movie(h, event, **kw):
    return {"eventType": event, "movie": {"id": 1, "title": "Film", "folderPath": str(h.films / "Film (2001)")}, **kw}


def show(h, event, **kw):
    return {"eventType": event, "series": {"id": 1, "title": "Show", "path": str(h.shows / "Show")}, **kw}


def test_import_waits_until_nothing_changes(home):
    h = home
    app.scan(h.store)
    h.seen.clear()
    p = h.put(h.films / "Film (2001)/Film (2001).mkv")
    assert h.send(movie(h, "Download", isUpgrade=False, movieFile={"path": p})) == (200, None)
    h.pass_time(6)
    assert server.load(server.read_results)["arrivals"] == {"waiting": 1, "names": ["Film (2001)"]}
    h.put(h.films / "Film (2001)/Film (2001).en.srt")              # Bazarr adds a subtitle; the wait starts again
    h.pass_time(13)
    assert h.seen == []
    h.pass_time(10)
    assert h.seen == ["Film (2001).mkv"] and h.rows()["Film (2001).mkv"] == "in_sync"
    h.pass_time(180)
    assert len(h.seen) == 1                                        # nothing changed since
    os.unlink(p)
    h.put(h.films / "Film (2001)/Film (2001).mp4", "converted")    # Tdarr
    h.pass_time(60)
    assert h.seen[1:] == ["Film (2001).mp4"] and "Film (2001).mkv" not in h.rows()
    h.pass_time(15 * 1440, 30)
    assert len(h.seen) == 2 and not h.store.db.execute("SELECT 1 FROM arrivals").fetchone()


def test_it_goes_ahead_of_the_scan(home):
    h = home
    for n in range(3):
        h.put(h.films / f"A{n} (2000)/A{n} (2000).mkv")
    h.store.add(app.list_videos()[0])                              # listed, not checked yet
    p = str(h.films / "Other (2000)/Other (2000).mkv")
    h.send(movie(h, "Download", movieFile={"path": p}))
    h.arrivals.take_in()
    for _ in range(2):
        for r in h.store.arrivals_due(h.now):
            h.arrivals.one(r)
        h.now += 601
    assert h.store.take(True)["path"] == p


def test_upgrade_replaces_the_old_file(home):
    h = home
    old = h.put(h.shows / "Show/Show S01E01 SD.mkv")
    app.scan(h.store)
    assert "Show S01E01 SD.mkv" in h.rows()
    os.unlink(old)
    new = [h.put(h.shows / f"Show/Show S01E0{n} HD.mkv") for n in (1, 2)]
    h.send(show(h, "Download", isUpgrade=True, episodeFile={"path": new[0]}, deletedFiles=[{"path": old}]))
    h.send(show(h, "Download", episodeFiles=[{"relativePath": os.path.basename(p)} for p in new]))      # "import complete"
    h.pass_time()
    assert "Show S01E01 SD.mkv" not in h.rows()
    h.pass_time(11)
    assert {"Show S01E01 HD.mkv", "Show S01E02 HD.mkv"} <= set(h.rows()) and len(h.seen) == len(set(h.seen))
    # An upgrade can also keep the name, and arrive while the old version is being checked.
    h.store.request([new[0]])
    r = h.store.take(False)
    h.put(h.shows / "Show/Show S01E01 HD.mkv", "better", 1.1e9)
    h.send(show(h, "Download", isUpgrade=True, episodeFile={"path": new[0]}, deletedFiles=[{"path": new[0]}]))
    h.pass_time(15)
    assert h.seen.count("Show S01E01 HD.mkv") == 1
    app.one(h.store, r["id"], r["path"])
    h.pass_time(5)
    assert h.seen.count("Show S01E01 HD.mkv") == 3


def test_rename_keeps_the_result(home):
    h = home
    old, sub = h.put(h.films / "Film (2001)/a.mkv"), h.put(h.films / "Film (2001)/a.en.srt")
    left = h.put(h.films / "Film (2001)/b.mkv"), h.put(h.films / "Film (2001)/b.en.srt")
    app.scan(h.store)
    fid = h.store.db.execute("SELECT id FROM files WHERE path=?", (old,)).fetchone()[0]
    h.store.db.execute("INSERT INTO subtitles (file_id,source,sub_path,status) VALUES (?,'external',?,'in_sync')", (fid, sub))
    h.store.db.commit()
    h.seen.clear()
    folder = h.films / "Film (2001) new"
    folder.mkdir()
    for x, y in ((old, "c.mkv"), (sub, "c.en.srt"), (left[0], "d.mkv")):       # b's subtitle keeps its old name
        os.rename(x, folder / y)
    body = movie(h, "Rename", renamedMovieFiles=[{"previousPath": old, "path": str(folder / "c.mkv")},
                                                 {"previousPath": left[0], "relativePath": "d.mkv"}])
    body["movie"]["folderPath"] = str(folder)
    h.send(body)
    h.pass_time(30)
    assert h.seen == ["d.mkv"] and not {"a.mkv", "b.mkv"} & set(h.rows())
    row = h.store.db.execute("SELECT f.id, s.sub_path FROM files f JOIN subtitles s ON s.file_id=f.id").fetchone()
    assert tuple(row) == (fid, str(folder / "c.en.srt"))
    assert h.store.db.execute("SELECT count(*) FROM history WHERE path=?", (str(folder / "c.mkv"),)).fetchone()[0] == 1


def test_deleted_videos_leave_the_list(home):
    h = home
    paths = [h.put(h.shows / f"Show/Show S01E0{n}.mkv") for n in (1, 2, 3)]
    h.put(h.shows / "Show 2/Show 2 S01E01.mkv")
    app.scan(h.store)
    h.send(show(h, "SeriesDelete", deletedFiles=False))            # only taken out of Sonarr
    h.pass_time(5)
    assert len(h.rows()) == 6
    os.unlink(paths[0])
    h.send(show(h, "EpisodeFileDelete", episodeFile={"path": paths[0]}, deleteReason="Manual"))
    h.pass_time()
    assert len(h.rows()) == 5
    r = h.store.take(True) or h.store.request([paths[1]]) or h.store.take(True)
    h.send(show(h, "SeriesDelete", deletedFiles=True))
    h.pass_time()                                                  # the message came before the files were gone
    os.unlink(paths[1]), os.unlink(paths[2])
    h.pass_time(3)
    assert sorted(h.rows()) == ["Other (2000).mkv", "Other S01E01.mkv", "Show 2 S01E01.mkv"]
    h.store.finish(r["id"], dict(duration_s=1, status="in_sync", reason=None, message=None), [dict(source="external", status="in_sync")])


def test_an_unmounted_library_loses_nothing(home):
    h = home
    app.scan(h.store)
    os.rename(h.films, h.films.with_name("away"))
    h.films.mkdir()
    h.send({"eventType": "MovieDelete", "deletedFiles": True, "movie": {"title": "O", "folderPath": str(h.films / "Other (2000)")}})
    h.pass_time(120)
    assert "Other (2000).mkv" in h.rows()


def test_a_scan_keeps_what_came_in_meanwhile(home, monkeypatch):
    h, real = home, app.list_videos

    def listing(known=()):
        out = real(known)
        h.store.add({p: app.look(p) for p in [h.put(h.films / "Film (2001)/Film (2001).mkv")]})
        h.store.request([str(h.films / "Film (2001)/Film (2001).mkv")])
        app.work(h.store, False)
        return out
    monkeypatch.setattr(app, "list_videos", listing)
    app.scan(h.store)
    assert h.rows()["Film (2001).mkv"] == "in_sync" and h.seen.count("Film (2001).mkv") == 1


def test_messages_that_ask_for_nothing(home, tmp_path):
    h = home
    app.scan(h.store)
    h.seen.clear()
    assert h.send(movie(h, "Test", movieFile={"path": "C:\\testpath"})) == (200, None)
    assert media.connections()["radarr"]["event"] == "Test" and "sonarr" not in media.connections()
    assert h.send(show(h, "Grab"))[0] == 200
    anime = str(tmp_path / "tv/Anime/Skipped/Skipped - 1.mkv")
    assert h.send(show(h, "Download", episodeFile={"path": anime})) == (200, None)              # skipped on purpose
    for bad in ("/data/x.mkv", str(h.films) + "/../secret/x.mkv", str(h.films) + "2/x.mkv"):
        assert "no such folder" in h.send(movie(h, "Download", movieFile={"path": bad}))[1]
    assert "no such folder" in media.connections()["radarr"]["problem"]
    for odd in ([], 3, {}, {"eventType": 5, "movie": {"id": 1}}, {"movie": "x", "eventType": "Download"},
                movie(h, "Download", movieFile=[1], deletedFiles=True), movie(h, "Rename", renamedMovieFiles={"a": 1}),
                movie(h, "Download", movieFile={"path": 5, "relativePath": None}), movie(h, "Download", movieFile={"path": "/a\0b"})):
        assert h.send(odd) == (200, None), odd
    assert h.send(movie(h, "Download"), kind="text/plain")[0] == 415       # another website cannot send this
    (h.conf / "arrivals").mkdir(exist_ok=True)
    (h.conf / "arrivals/x.json").write_text('{"new": 1}')
    h.pass_time(30)
    assert h.seen == [] and not os.listdir(h.conf / "arrivals")
    assert h.send(show(h, "Rename", renamedEpisodeFiles=[{"previousPath": f"{h.shows}/Show/{n} old.mkv", "path": f"{h.shows}/Show/{n}.mkv"}
                                                         for n in range(2000)])) == (200, None)        # larger than other requests
