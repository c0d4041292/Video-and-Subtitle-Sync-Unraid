"""Status page for the subtitle sync checker.

Reads the checker's results.db (format version 1, see sync-results-format.md)
without ever writing to it, and serves one page plus one JSON endpoint.
Uses only the Python standard library.
"""
import json
import os
import sqlite3
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

import sample

HERE = Path(__file__).resolve().parent
DB_PATH = os.environ.get("RESULTS_DB", "/config/results.db")
PORT = int(os.environ.get("PORT", "8585"))
FORMAT_VERSION = 1
STATUSES = ("pending", "checking", "in_sync", "needs_attention", "could_not_check")


# Added to version 1 for TV shows. A results file from an older checker has only movies.
TV_COLUMNS = {"kind": "'movie'", "series": "NULL", "season": "NULL", "episode": "NULL",
              "episode_end": "NULL", "library": "'Movies'"}


class ResultsError(Exception):
    """A problem the person should see on the page. `code` is for the page."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


# ---- Reading the checker's results. Only this part knows the database format. ----

def open_results(path):
    if not os.path.exists(path):
        raise ResultsError("no_results", "The checker has not written any results yet.")
    return sqlite3.connect(f"file:{quote(path)}?mode=ro", uri=True, timeout=5)


def read_results(db):
    """Return the scan row, counts per status, and the files the page lists."""
    db.row_factory = sqlite3.Row
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version == 0:
        raise ResultsError("no_results", "The checker is still setting up its results file.")
    if version != FORMAT_VERSION:
        raise ResultsError(
            "wrong_version",
            f"The results use format version {version}, but this page reads version "
            f"{FORMAT_VERSION}. Update the status page.")

    db.execute("BEGIN")  # one consistent snapshot across the queries below
    scan = db.execute(
        "SELECT state, started_at, finished_at, heartbeat_at, next_scan_at, message "
        "FROM scan WHERE id = 1").fetchone()
    present = {r["name"] for r in db.execute("PRAGMA table_info(files)")}
    tv = {c: c if c in present else default for c, default in TV_COLUMNS.items()}
    libraries = {}
    for name, status, n in db.execute(
            f"SELECT COALESCE({tv['library']}, 'Other'), status, COUNT(*) FROM files "
            "GROUP BY 1, 2 ORDER BY 1"):
        libraries.setdefault(name, dict.fromkeys(STATUSES, 0))[status] = n
    checking = [r["title"] for r in db.execute(
        "SELECT title FROM files WHERE status = 'checking' ORDER BY title LIMIT 10")]
    files = {r["id"]: {**dict(r), "subtitles": []} for r in db.execute(
        "SELECT id, path, title, duration_s, status, reason, message, checked_at, "
        f"{tv['kind']} AS kind, {tv['series']} AS series, {tv['season']} AS season, "
        f"{tv['episode']} AS episode, {tv['episode_end']} AS episode_end, "
        f"COALESCE({tv['library']}, 'Other') AS library FROM files "
        "WHERE status IN ('needs_attention', 'could_not_check')")}
    for r in db.execute(
            "SELECT s.file_id, s.source, s.stream_index, s.sub_path, s.codec, s.language, "
            "s.title, s.forced, s.status, s.reason, s.message, s.offset_s, s.drift_s, "
            "s.max_offset_s, s.confidence, s.confidence_level "
            "FROM subtitles s JOIN files f ON f.id = s.file_id "
            "WHERE f.status IN ('needs_attention', 'could_not_check') ORDER BY s.id"):
        sub = dict(r)
        files[sub.pop("file_id")]["subtitles"].append(sub)

    return {
        "scan": dict(scan) if scan else None,
        "libraries": [{"name": name, "counts": c} for name, c in libraries.items()],
        "checking": checking,
        "files": list(files.values()),
    }


def load_sample():
    db = sample.build()
    try:
        return read_results(db)
    finally:
        db.close()


def load_live():
    # The checker may be mid-write; a read-only reader can only wait and try again.
    for attempt in range(4):
        db = open_results(DB_PATH)
        try:
            return read_results(db)
        except sqlite3.OperationalError as e:
            if attempt == 3:
                raise ResultsError("unreadable", f"The results file could not be read ({e}).")
            time.sleep(0.25)
        except sqlite3.DatabaseError as e:
            raise ResultsError("unreadable", f"The results file could not be read ({e}).")
        finally:
            db.close()


# SQLite lets connections in one process share a read lock, so overlapping reads could keep
# the checker from ever writing. One read at a time, reused briefly, always leaves it a gap.
CACHE_S = 2
_read_lock = threading.Lock()
_cached = {"at": float("-inf"), "results": None}


def load_results(use_sample):
    if use_sample:
        return load_sample()
    with _read_lock:
        if time.monotonic() - _cached["at"] > CACHE_S:
            _cached["results"] = load_live()
            _cached["at"] = time.monotonic()
        return _cached["results"]


# ---- Web server ----

def status_payload(use_sample):
    payload = {
        "sample": use_sample,
        "now": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "error": None,
    }
    try:
        payload.update(load_results(use_sample))
    except ResultsError as e:
        payload["error"] = {"code": e.code, "message": str(e)}
    except (sqlite3.Error, OSError) as e:
        payload["error"] = {"code": "unreadable",
                            "message": f"The results file could not be opened ({e})."}
    return payload


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        url = urlsplit(self.path)
        if url.path == "/":
            self.reply(200, "text/html; charset=utf-8", (HERE / "index.html").read_bytes())
        elif url.path == "/api/status":
            use_sample = parse_qs(url.query).get("sample") == ["1"]
            body = json.dumps(status_payload(use_sample)).encode()
            self.reply(200, "application/json", body)
        elif url.path == "/healthz":
            self.reply(200, "text/plain", b"ok")
        else:
            self.reply(404, "text/plain", b"Not found")

    def reply(self, code, content_type, body):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; style-src 'unsafe-inline'; "
                         "script-src 'unsafe-inline'; connect-src 'self'; img-src data:; "
                         "base-uri 'none'; form-action 'none'")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass  # the page refreshes itself; logging every request would fill docker.img


if __name__ == "__main__":
    print(f"Status page on port {PORT}, reading {DB_PATH}", flush=True)
    ThreadingHTTPServer(("", PORT), Handler).serve_forever()
