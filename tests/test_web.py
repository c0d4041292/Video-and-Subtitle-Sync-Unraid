"""The status page's server: browsing stays inside the libraries, and requests reach the checker's folder."""
import json
import os
import sys
import time
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, "..", "web"), os.path.join(HERE, "..")]
import media                                      # noqa: E402
import sample                                     # noqa: E402
import server                                     # noqa: E402


@pytest.fixture
def site(tmp_path, monkeypatch):
    movies, anime = tmp_path / "media" / "Films", tmp_path / "media" / "Anime"
    (movies / "One (2001)" / "Extras").mkdir(parents=True)
    (anime / "Show").mkdir(parents=True)
    (tmp_path / "secret").mkdir()
    (tmp_path / "secret" / "x.mkv").touch()
    (tmp_path / "media" / "Films2").mkdir()
    for n in ("One (2001).mkv", "One (2001).en.srt", "One (2001)-trailer.mkv"):
        (movies / "One (2001)" / n).touch()
    (movies / "link").symlink_to(tmp_path / "secret")
    monkeypatch.setenv("MEDIA_PATHS", f"{movies}:{anime}")
    monkeypatch.setenv("SKIP_LIBRARIES", "anime")
    monkeypatch.setattr(media, "CONFIG_DIR", str(tmp_path / "config"))
    (tmp_path / "config").mkdir()
    monkeypatch.setattr(server, "DB_PATH", str(tmp_path / "config" / "results.db"))
    server._cached.clear()
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    def call(path, body=None, kind="application/json", raw=False):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(f"http://127.0.0.1:{httpd.server_port}{path}", data, {"Content-Type": kind})
        try:
            with urllib.request.urlopen(req) as r:
                if raw:
                    return r.status, r.headers, r.read().decode()
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            if raw:
                return e.code, e.headers, e.read().decode()
            return e.code, json.load(e)
    call.movies, call.root = str(movies), tmp_path
    yield call
    httpd.shutdown()


def browse(site, path, extra=""):
    return site("/api/browse?path=" + urllib.request.quote(str(path)) + extra)


def test_same_rules_as_checker():
    checker = pytest.importorskip("subsync.__main__")
    for name in ("VIDEO", "EXTRAS", "EXTRA_END"):
        assert getattr(media, name) == getattr(checker, name)


def test_browse(site):
    assert [e["name"] for e in site("/api/browse")[1]["entries"]] == ["Films"]       # Anime is left out
    assert [e["name"] for e in browse(site, site.movies)[1]["entries"]] == ["One (2001)"]
    inside = browse(site, site.movies + "/One (2001)")[1]["entries"]
    assert [(e["name"], e["folder"]) for e in inside] == [("One (2001).mkv", False)]


def test_nothing_outside_the_libraries(site):
    m = site.movies
    for p in ("/", "/etc", m + "/..", m + "/../../secret", m + "/link", m + "2", m + "/", "/movies\0",
              str(site.root / "media" / "Anime"), str(site.root / "media" / "Anime" / "Show")):
        assert browse(site, p)[0] == 403, p
        assert browse(site, p, "&results=1")[0] == 403, p
        assert site("/api/check", {"path": p, "type": "full"})[0] == 403, p
    assert not (site.root / "config" / "requests").exists()


def test_check_request(site):
    path = site.movies + "/One (2001)"
    assert site("/api/check", {"path": path, "type": "full"}) == (200, {"waiting": [path]})
    assert site("/api/check", {"path": path, "type": "full"})[0] == 200                              # asking twice queues once
    files = os.listdir(site.root / "config" / "requests")
    assert len(files) == 1 and files[0].endswith(".json")
    assert json.loads((site.root / "config" / "requests" / files[0]).read_text()) == {"path": path, "type": "full"}
    assert site("/api/check", {"path": path + "/One (2001).mkv", "type": "full"})[0] == 200
    assert site("/api/check", {"path": path + "/One (2001).en.srt", "type": "full"})[0] == 404
    assert site("/api/check", {"path": path + "/gone.mkv", "type": "full"})[0] == 404


def test_check_refuses_other_websites_and_nonsense(site):
    assert site("/api/check", {"path": site.movies, "type": "full"}, kind="text/plain")[0] == 415
    for body in ({}, [], "x", {"path": site.movies}, {"path": site.movies, "type": "odd"}, {"path": site.movies, "type": []},
                 *({"path": p, "type": "full"} for p in (5, "", None))):
        assert site("/api/check", body)[0] == 400
    assert not (site.root / "config" / "requests").exists()


def test_results(site):
    import sqlite3
    db = sqlite3.connect(server.DB_PATH)
    sample.build().backup(db)
    path = site.movies + "/One (2001)/One (2001).mkv"
    db.execute("UPDATE files SET path=?, requested_at='2026-01-01T00:00:00Z' WHERE title='Sample Movie 001'", (path,))
    db.commit()
    db.close()
    status = site("/api/status")[1]
    assert status["requested"] == 1 and "files" not in status
    for kind in ("in_sync", "extra_subtitles", "needs_attention", "could_not_check", "foreign_language"):
        got = site("/api/files?status=" + kind)[1]
        assert len(got["files"]) == sum(lib["counts"][kind] for lib in status["libraries"]) > 1
        assert {f["status"] for f in got["files"]} == {kind} and got["last_checked"] == status["last_checked"]
        assert kind != "extra_subtitles" or all(len(f["subtitles"]) > 1 for f in got["files"])
    assert browse(site, site.movies)[1]["results"]["One (2001)"] == {"counts": {"in_sync": 1}, "requested": 1}
    inside = browse(site, site.movies + "/One (2001)")[1]["results"]["One (2001).mkv"]["file"]
    assert inside["path"] == path and inside["status"] == "in_sync" and len(inside["subtitles"]) == 1
    assert site("/api/browse")[1]["results"]["Films"]["counts"] == {"in_sync": 1}


def test_replace_request(site, monkeypatch):
    import sqlite3
    folder = site.movies + "/One (2001)"
    path, sub = folder + "/One (2001).mkv", folder + "/One (2001).en.srt"
    db = sqlite3.connect(server.DB_PATH)
    sample.build().backup(db)
    db.execute("UPDATE files SET path=? WHERE id=1", (path,))
    db.execute("DELETE FROM subtitles WHERE file_id=1")
    db.execute("INSERT INTO subtitles (file_id,source,sub_path,forced,status) VALUES (1,'external',?,0,'needs_attention')", (sub,))
    db.commit()
    ask = {"path": path, "sub_path": sub, "action": "search"}
    waiting = site.root / "config" / "replace-requests"

    assert site("/api/replace", ask)[0] == 409 and site("/api/status")[1]["can_replace"] is False        # not set up
    (site.root / "config" / "bazarr-key").write_text("very-secret")
    monkeypatch.setenv("BAZARR_URL", "http://hidden.example:6767")
    assert site("/api/replace", ask, kind="text/plain")[0] == 415
    for body in ({}, {"path": path}, {**ask, "sub_path": 5}, {**ask, "path": ""}, {**ask, "action": "x"}):
        assert site("/api/replace", body)[0] == 400, body
    assert site("/api/replace", {**ask, "sub_path": "/etc/passwd"})[0] == 403
    assert site("/api/replace", {**ask, "sub_path": folder + "/other.srt"})[0] == 404
    assert not waiting.exists()

    for _ in range(3):                                                               # repeated presses count once
        assert site("/api/replace", ask) == (200, {"replace_waiting": [path]})
    assert [json.loads(f.read_text()) for f in waiting.iterdir()] == [ask]

    db.execute("CREATE TABLE IF NOT EXISTS replacements (id INTEGER PRIMARY KEY, path TEXT, sub_path TEXT, state TEXT, "
               "result TEXT, message TEXT, requested_at TEXT, finished_at TEXT, undo TEXT)")
    db.execute("INSERT INTO replacements (path,sub_path,state,undo) VALUES (?,?,'working','internal')", (path, sub))
    db.execute("INSERT INTO replacements (path,sub_path,state,finished_at) VALUES ('/old','/old','done','2001-01-01T00:00:00Z')")
    db.commit()
    for f in waiting.iterdir():
        f.unlink()
    assert site("/api/replace", ask) == (200, {"replace_waiting": []})                # already under way
    server._cached.clear()
    status = site("/api/status")[1]
    assert status["can_replace"] is True and [r["path"] for r in status["replacements"]] == [path]
    assert not any(x in json.dumps(status) for x in ("very-secret", "hidden.example", "internal"))

    db.execute("DELETE FROM replacements")
    for c in ("action", "now_path", "seen", "stamp"):
        if c not in [r[1] for r in db.execute("PRAGMA table_info(replacements)")]:
            db.execute(f"ALTER TABLE replacements ADD COLUMN {c} TEXT")
    db.execute("UPDATE files SET subs_signature=? WHERE id=1", (f"rules 2|{sub}:5:50",))
    for action, result, seen, version, offer in (
            ("search", "failed", [], 5, None), ("search", "kept", ["a"], 5, "sync"), ("sync", "no_fix", ["a"], 5, "delete"),
            ("search", "kept", ["a", "b"], 5, "delete"), ("search", "failed", [], 6, "delete"),
            ("search", "kept", ["a"], 6, None),                                                    # changed since then
            ("search", "kept", ["c"], 5, "sync"), ("sync", "no_fix", ["c"], 5, "delete"),
            ("search", "replaced", ["c", "d"], 5, "sync"), ("search", "kept", None, None, "sync")):
        db.execute("INSERT INTO replacements (path,sub_path,state,action,result,seen,stamp) VALUES (?,?,'done',?,?,?,?)",
                   (path, sub, action, result, None if seen is None else json.dumps(seen), version and f"{sub}:{version}:50"))
        db.commit()
        server._cached.clear()
        assert site("/api/status")[1]["offers"].get(sub) == offer, (action, result, seen)
        for a in ("sync", "delete"):
            assert site("/api/replace", {**ask, "action": a})[0] == (200 if a == offer else 409)
            for f in waiting.iterdir():
                f.unlink()
    # The file changed after a failed sync, and a search of the new one failed: still nothing to offer.
    db.execute("DELETE FROM replacements")
    db.execute("UPDATE files SET subs_signature=? WHERE id=1", (f"rules 2|{sub}:6:50",))
    for action, result, version in (("sync", "no_fix", 5), ("search", "failed", 6)):
        db.execute("INSERT INTO replacements (path,sub_path,state,action,result,seen,stamp) VALUES (?,?,'done',?,?,'[]',?)",
                   (path, sub, action, result, f"{sub}:{version}:50"))
    db.commit()
    server._cached.clear()
    assert site("/api/status")[1]["offers"] == {}

    # With syncs first, a sync is offered without a search before it, unless the subtitles fit nowhere.
    settings = site.root / "config" / "settings.json"
    settings.write_text('{"fix_order": "sync_first"}')
    db.execute("DELETE FROM replacements")
    for reason, code in (("offset", 200), ("no_match", 409)):
        db.execute("UPDATE subtitles SET reason=? WHERE file_id=1", (reason,))
        db.commit()
        server._cached.clear()
        assert (site("/api/status")[1]["offers"].get(sub) == "sync") == (code == 200)
        assert site("/api/replace", {**ask, "action": "sync"})[0] == code
        for f in waiting.iterdir():
            f.unlink()
    settings.unlink()

    # A video without subtitles has no subtitle to name.
    find = {"path": path, "sub_path": "", "action": "find"}
    assert site("/api/replace", find)[0] == 409 and site("/api/replace", {**find, "action": "search"})[0] == 400
    assert site("/api/replace", {**ask, "action": "find"})[0] == 400
    was = db.execute("SELECT status, reason FROM files WHERE id=1").fetchone()
    db.execute("UPDATE files SET status='could_not_check', reason='no_subtitles' WHERE id=1")
    db.commit()
    assert site("/api/replace", find) == (200, {"replace_waiting": [path]})
    assert [json.loads(f.read_text()) for f in waiting.iterdir()] == [find]
    for f in waiting.iterdir():
        f.unlink()
    db.execute("INSERT INTO replacements (path,sub_path,state,action,result,seen,now_path) VALUES (?,'','done','find','found','[]',?)",
               (path, sub))
    db.commit()
    server._cached.clear()
    assert site("/api/status")[1]["offers"] == {}                     # finding one says nothing about its timing
    db.execute("DELETE FROM replacements")
    db.execute("UPDATE files SET status=?, reason=? WHERE id=1", tuple(was))
    db.execute("UPDATE subtitles SET status='in_sync' WHERE file_id=1")
    db.commit()
    db.close()
    assert site("/api/replace", ask)[0] == 409


def test_old_results_wait_for_a_new_check(site, monkeypatch):
    """Listed and counted as before the update, marked, and not to be changed until the new check."""
    import sqlite3
    path, sub = site.movies + "/One (2001)/One (2001).mkv", site.movies + "/One (2001)/One (2001).en.srt"
    db = sqlite3.connect(server.DB_PATH)
    sample.build().backup(db)
    for c in ("old_status", "old_reason", "old_message"):
        db.execute(f"ALTER TABLE files ADD COLUMN {c} TEXT")
    db.execute("UPDATE files SET path=?, status='pending', reason=NULL, message=NULL, old_status='needs_attention', old_reason='offset', "
               "old_message='Late.' WHERE id=1", (path,))
    db.execute("DELETE FROM subtitles WHERE file_id=1")
    db.execute("INSERT INTO subtitles (file_id,source,sub_path,forced,status) VALUES (1,'external',?,0,'needs_attention')", (sub,))
    db.commit()
    db.close()
    listed = site("/api/files?status=needs_attention")[1]["files"]
    f = next(f for f in listed if f["path"] == path)
    assert (f["reason"], f["message"], f["recheck"], len(f["subtitles"])) == ("offset", "Late.", 1, 1)
    status = site("/api/status")[1]
    assert sum(f["recheck"] for f in listed) == status["recheck"] == 1
    assert len(listed) == sum(lib["counts"]["needs_attention"] for lib in status["libraries"])
    assert browse(site, site.movies)[1]["results"]["One (2001)"]["counts"] == {"needs_attention": 1}
    monkeypatch.setenv("BAZARR_URL", "http://bazarr")
    (site.root / "config" / "bazarr-key").write_text("0123456789")
    for action in ("search", "sync", "delete"):
        code, got = site("/api/replace", {"path": path, "sub_path": sub, "action": action})
        assert code == 409 and "checked again" in got["error"]
    text = site("/api/failures", raw=True)[2]
    assert '"waiting_to_be_checked_again": 1' in text and text.count('"recheck": 1') == 1


def test_progress(site):
    import sqlite3
    db = sqlite3.connect(server.DB_PATH)
    sample.build().backup(db)
    got = site("/api/progress")[1]
    assert [(v["title"], v["progress"]) for v in got["checking"]] == [("Sample Movie 147", 0.43), ("Sample Movie 148", None)]
    assert "files" not in got and got["checking"] == site("/api/status")[1]["checking"]
    assert got["checking"][0]["compared"] is None
    for c in ("progress", "progress_at", "check_started_at"):                        # an older results file
        db.execute(f"ALTER TABLE files DROP COLUMN {c}")
    db.commit()
    db.close()
    server._cached.clear()
    assert [v["progress"] for v in site("/api/progress")[1]["checking"]] == [None, None]


def test_settings(site):
    chosen = site.root / "config" / "settings.json"
    start = {"default_check": "full", "compact": False, "theme": "system", "videos_at_once": 1, "scan_order": "path", "daily_downloads": 0,
             "fix_order": "search_first", "find_missing": False}
    assert site("/api/status")[1]["settings"] == start
    picked = {}
    for name, value in (("default_check", "quick"), ("compact", True), ("theme", "dark"), ("videos_at_once", 6), ("scan_order", "runtime_long"), ("daily_downloads", 300),
                        ("fix_order", "sync_first"), ("find_missing", True)):
        picked[name] = value
        assert site("/api/settings", {"name": name, "value": value}) == (200, {"settings": {**start, **picked}})
        assert json.loads(chosen.read_text()) == picked and not list(chosen.parent.glob("*.tmp"))
    assert site("/api/settings", {"name": "compact", "value": False}, kind="text/plain")[0] == 415
    for name, bad in (("default_check", ("other", None, ["quick"], {})), ("compact", ("yes", None, 1, [])),
                      ("theme", ("pink", None, '"><script>', ["dark"])), ("videos_at_once", (0, 7, -1, "2", 2.0, True, None)),
                      ("scan_order", ("size", None, ["path"], 1)),
                      ("find_missing", (1, "yes", None)), ("fix_order", ("other", None, True, [])), ("daily_downloads", (-1, 1001, "300", 2.5, True, None)),
                      ("other", (1,)), (None, (1,)), (["theme"], ("dark",))):
        for value in bad:
            assert site("/api/settings", {"name": name, "value": value})[0] == 400, (name, value)
    assert site("/api/status")[1]["settings"] == picked
    assert '<html lang="en" data-theme="dark">' in server.page().decode()
    for broken in ("", "[]", '{"default_check": "x"}', '{"default_check": [], "videos_at_once": 99, "more": 1}'):
        chosen.write_text(broken)
        assert site("/api/status")[1]["settings"] == start
    for searches, downloads in ((100, 300), (600, 1000), (0, 0), (-1, 0), ("9", 0)):      # a number of searches, before
        chosen.write_text(json.dumps({"auto_searches": searches}))
        assert site("/api/status")[1]["settings"]["daily_downloads"] == downloads
    chosen.write_text('{"auto_searches": 100}')
    site("/api/settings", {"name": "compact", "value": True})
    assert json.loads(chosen.read_text()) == {"daily_downloads": 300, "compact": True}      # kept when something else is saved


def test_history(site):
    import sqlite3
    assert site("/api/history")[0] == 503                          # no results yet
    db = sqlite3.connect(server.DB_PATH)
    sample.build().backup(db)
    assert site("/api/history") == (200, {"history": [], "more": False})
    db.execute("CREATE TABLE history (id TEXT, at, started_at, action, path, sub_path, result, reason, message, check_type, auto, copy)")
    add = "INSERT INTO history (id,at,action,path,sub_path,result,auto) VALUES (?,?,?,?,?,?,0)"
    for n in range(150):
        db.execute(add, (f"c{n}", f"2026-01-01T00:{n // 60:02}:{n % 60:02}Z", "check", f"/m/Film {n} 100%.mkv", None, "in_sync"))
    db.execute(add, ("r1", "2026-01-02T00:00:00Z", "sync", "/m/gone.mkv", "/m/gone.srt", "synced"))
    db.execute(add, ("r2", "2025-01-01T00:00:00Z", "delete", "/m/gone.mkv", "/m/gone.srt", "deleted"))
    db.commit()
    first, second = (site(f"/api/history?offset={n}")[1] for n in (0, 100))
    assert first["more"] and not second["more"] and [len(x["history"]) for x in (first, second)] == [100, 52]
    assert [first["history"][0]["action"], first["history"][1]["id"], second["history"][-1]["action"]] == ["sync", "c149", "delete"]
    assert len(site("/api/history?kind=fixes")[1]["history"]) == 2 and len(site("/api/history?kind=checks&offset=100")[1]["history"]) == 50
    assert len(site("/api/history?find=film%207%20")[1]["history"]) == 1 and len(site("/api/history?find=gone")[1]["history"]) == 2
    assert site("/api/history?find=1_0")[1]["history"] == [] and len(site("/api/history?find=0%25")[1]["history"]) == 100
    assert site("/api/history?offset=x&find=%27;")[0] == 200


def test_why_a_quick_check_became_full(site):
    import sqlite3
    db = sqlite3.connect(server.DB_PATH)
    sample.build().backup(db)
    history = "CREATE VIEW history AS SELECT id, checked_at AS at, NULL AS started_at, 'check' AS action, path, NULL AS sub_path, " \
              "status AS result, reason, message, check_type, 0 AS auto{} FROM files WHERE checked_at IS NOT NULL"

    def reasons():
        server._cached.clear()
        answers = (("/api/progress", "checking"), ("/api/files?status=needs_attention", "files"), ("/api/history", "history"))
        return [{v["full_reason"] for v in site(url)[1][key]} for url, key in answers]
    db.execute(history.format(""))
    db.commit()
    assert reasons() == [{None}] * 3                               # an older results file
    db.executescript("DROP VIEW history; ALTER TABLE files ADD COLUMN full_reason TEXT; UPDATE files SET full_reason = 'embedded';"
                     + history.format(", full_reason"))
    assert reasons() == [{"embedded"}] * 3
    db.close()


def test_failures_file(site, monkeypatch):
    import sqlite3
    assert site("/api/failures", raw=True)[0] == 503               # no results yet
    db = sqlite3.connect(server.DB_PATH)
    sample.build().backup(db)
    assert "SUBTITLE FIXES THAT DID NOT WORK (0) ==\nNone." in site("/api/failures", raw=True)[2]
    (site.root / "config" / "bazarr-key").write_text("0123456789abcdef\n")
    db.execute("CREATE TABLE history (id TEXT, at, action, path, sub_path, result, message, auto)")
    said = "Odd answer 0123456789abcdef from http://me:pw123@host:1/x?apikey=zzz9&a=1 with X-API-KEY: qqq8 and password=hunter2"
    for n, result in enumerate(("failed", "kept", "no_fix", "synced", "failed")):
        db.execute("INSERT INTO history VALUES (?,?,?,?,?,?,?,0)", (f"s{n}", f"2026-01-0{n + 1}", "search" if n < 4 else "check",
                                                                    "/m/Secret: Ä b.mkv", "/m/Ä b.srt", result, said))
    db.commit()
    code, headers, text = site("/api/failures", raw=True)
    assert code == 200 and "attachment; filename=\"subcheckarr-failures-" in headers["Content-Disposition"]
    for secret in ("0123456789abcdef", "pw123", "zzz9", "qqq8", "hunter2"):
        assert secret not in text
    parts = {p.split(" (")[0]: [json.loads(x) for x in p.splitlines()[1:] if x.startswith("{\"")] for p in text.split("\n== ")[1:]}
    status = site("/api/status")[1]["libraries"]
    for name, key in (("NEEDS ATTENTION", "needs_attention"), ("COULD NOT CHECK", "could_not_check")):
        assert len(parts[name]) == sum(v["counts"][key] for v in status) > 0
    assert parts["NEEDS ATTENTION"][0]["subtitles"][0]["offset_s"] and all(v["path"] and v["reason"] for v in parts["COULD NOT CHECK"])
    fixes = parts["SUBTITLE FIXES THAT DID NOT WORK"]
    assert [f["result"] for f in fixes] == ["no_fix", "kept", "failed"] and fixes[0]["path"] == "/m/Secret: Ä b.mkv"
    import report
    monkeypatch.setattr(report, "MOST", 2)
    assert "the newest 2 of them listed" in site("/api/failures", raw=True)[2]
    db.close()


def test_only_new_failures(site):
    import sqlite3
    last = site.root / "config" / "failures-downloaded.json"
    assert site("/api/failures?new=1", raw=True)[0] == 503 and not last.exists()       # a failed download does not count
    db = sqlite3.connect(server.DB_PATH)
    sample.build().backup(db)
    db.execute("CREATE TABLE history (id TEXT, at, action, path, sub_path, result, message, auto)")
    db.execute("INSERT INTO history VALUES ('a','2026-01-01T00:00:00Z','sync','/m/Old.mkv','/m/a.srt','failed','x',0)")
    db.execute("UPDATE files SET checked_at='2026-01-01T00:00:00Z'")
    db.commit()

    def fetch(new):
        """Returns once the time is saved too, which happens right after the file was sent."""
        before = last.stat().st_mtime_ns if last.exists() else None
        got = site("/api/failures" + ("?new=1" if new else ""), raw=True)
        for _ in range(200):
            if last.exists() and last.stat().st_mtime_ns != before:
                return [json.loads(x)["path"] for x in got[2].splitlines() if x.startswith('{"')], got[1], got[2]
            time.sleep(0.01)
        raise AssertionError("the time was not saved")
    first = fetch(True)[0]
    assert "/m/Old.mkv" in first and len(first) > 2                # never downloaded before, so all of them
    assert site("/api/status")[1]["failures_at"] == json.loads(last.read_text())["at"] > "2026-01-02"
    listed, headers, text = fetch(True)
    assert listed == [] and "since the previous download" in text and "-new-failures-" in headers["Content-Disposition"]
    path = db.execute("SELECT path FROM files WHERE status='needs_attention'").fetchone()[0]
    db.execute("UPDATE files SET checked_at='2099-01-01T00:00:00Z' WHERE path=?", (path,))
    db.execute("INSERT INTO history VALUES ('b','2099-01-01T00:00:00Z','sync','/m/New.mkv','/m/b.srt','no_fix','x',0)")
    db.commit()
    assert fetch(True)[0] == ["/m/New.mkv", path]
    assert len(fetch(False)[0]) == len(first) + 1                  # the other button still has all
    last.write_text('{"at": 5}')
    assert len(fetch(True)[0]) == len(first) + 1
    db.close()


def test_both_kinds_of_check_can_be_asked_for(site):
    path = site.movies + "/One (2001)"
    for kind in ("quick", "full", "quick"):
        assert site("/api/check", {"path": path, "type": kind})[0] == 200
    left = [json.loads(f.read_text())["type"] for f in sorted((site.root / "config" / "requests").iterdir())]
    assert left == ["quick", "full"]                                                 # in order, each once
