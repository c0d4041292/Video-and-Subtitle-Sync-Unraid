"""Status page for the subtitle sync checker.

Reads the checker's results.db (format version 1, see sync-results-format.md)
without ever writing to it, and serves one page and the JSON behind it. Folder browsing and
check requests are in media.py.
Uses only the Python standard library.
"""
import gzip
import json
import os
import sqlite3
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

import arr
import media
import report
import sample

HERE = Path(__file__).resolve().parent
DB_PATH = os.environ.get("RESULTS_DB", "/config/results.db")
PORT = int(os.environ.get("PORT", "8585"))
FORMAT_VERSION = 1
STATUSES = ("pending", "checking", "in_sync", "extra_subtitles", "needs_attention", "could_not_check", "foreign_language")


# Added to version 1 later on, with what to assume when an older results file lacks them.
ADDED_COLUMNS = {"kind": "'movie'", "series": "NULL", "season": "NULL", "episode": "NULL",
                 "episode_end": "NULL", "library": "'Movies'", "requested_at": "NULL",
                 "check_started_at": "NULL", "progress": "NULL", "progress_at": "NULL",
                 "check_type": "NULL", "full_reason": "NULL", "compared": "NULL",
                 "old_status": "NULL", "old_reason": "NULL", "old_message": "NULL"}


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


def start_reading(db):
    """Check the version, begin one consistent snapshot, and return how to select each added column."""
    db.row_factory = sqlite3.Row
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version == 0:
        raise ResultsError("no_results", "The checker is still setting up its results file.")
    if version != FORMAT_VERSION:
        raise ResultsError(
            "wrong_version",
            f"The results use format version {version}, but this page reads version "
            f"{FORMAT_VERSION}. Update the status page.")
    db.execute("BEGIN")
    return added_columns(db)


def added_columns(db):
    present = {r["name"] for r in db.execute("PRAGMA table_info(files)")}
    return {c: c if c in present else default for c, default in ADDED_COLUMNS.items()}


LISTED = ("in_sync", "extra_subtitles", "needs_attention", "could_not_check", "foreign_language")


def shown(col, table=""):
    """The status to list a video under. One that waits to be checked again after an update stays where it was."""
    return f"{table}status" if col["old_status"] == "NULL" else f"COALESCE({table}old_status, {table}status)"


def files_with(db, col, statuses, where="", values=()):
    marks = ",".join("?" * len(statuses))
    files = {r["id"]: {**dict(r), "subtitles": []} for r in db.execute(
        f"SELECT id, path, title, duration_s, {shown(col)} AS status, COALESCE({col['old_reason']}, reason) AS reason, "
        f"COALESCE({col['old_message']}, message) AS message, {col['old_status']} IS NOT NULL AS recheck, checked_at, "
        f"{col['kind']} AS kind, {col['series']} AS series, {col['season']} AS season, "
        f"{col['episode']} AS episode, {col['episode_end']} AS episode_end, {col['check_type']} AS check_type, "
        f"{col['full_reason']} AS full_reason, "
        f"COALESCE({col['library']}, 'Other') AS library FROM files f "
        f"WHERE {shown(col)} IN ({marks}) {where}", (*statuses, *values))}
    for r in db.execute(
            "SELECT s.file_id, s.source, s.stream_index, s.sub_path, s.codec, s.language, "
            "s.title, s.forced, s.status, s.reason, s.message, s.offset_s, s.drift_s, "
            "s.max_offset_s, s.confidence, s.confidence_level "
            "FROM subtitles s JOIN files f ON f.id = s.file_id "
            f"WHERE {shown(col, 'f.')} IN ({marks}) {where} ORDER BY s.id", (*statuses, *values)):
        sub = dict(r)
        files[sub.pop("file_id")]["subtitles"].append(sub)
    return list(files.values())


def read_results(db):
    """The scan row, and counts per library and status. The lists of files are read apart, because they can be long."""
    col = start_reading(db)
    scan = db.execute(
        "SELECT state, started_at, finished_at, heartbeat_at, next_scan_at, message "
        "FROM scan WHERE id = 1").fetchone()
    libraries = {}
    for name, status, n in db.execute(
            f"SELECT COALESCE({col['library']}, 'Other'), {shown(col)}, COUNT(*) FROM files "
            "GROUP BY 1, 2 ORDER BY 1"):
        libraries.setdefault(name, dict.fromkeys(STATUSES, 0))[status] = n
    return {
        "scan": dict(scan) if scan else None,
        "libraries": [{"name": name, "counts": c} for name, c in libraries.items()],
        **being_checked(db, col),
        "recheck": db.execute(f"SELECT COUNT(*) FROM files WHERE {col['old_status']} IS NOT NULL").fetchone()[0],
        "requested": db.execute(
            f"SELECT COUNT(*) FROM files WHERE {col['requested_at']} IS NOT NULL").fetchone()[0],
        **read_replacements(db),
        "arrivals": read_arrivals(db),
        "runtimes": dict(db.execute("SELECT COUNT(*) AS waiting, COUNT(duration_s) AS known FROM files WHERE status = 'pending'").fetchone()),
    }


def being_checked(db, col):
    return {
        "checking": [dict(r) for r in db.execute(
            f"SELECT id, title, duration_s, {col['check_started_at']} AS started_at, "
            f"{col['progress']} AS progress, {col['progress_at']} AS progress_at, {col['check_type']} AS check_type, "
            f"{col['full_reason']} AS full_reason, {col['compared']} AS compared "
            "FROM files WHERE status = 'checking' ORDER BY id")],
        "last_checked": db.execute("SELECT MAX(checked_at) FROM files").fetchone()[0],
    }


def read_progress(db):
    """Only what moves during a check. The page asks for this every few seconds."""
    return being_checked(db, start_reading(db))


def list_reader(status):
    def read(db):
        return {"files": files_with(db, start_reading(db), (status,)),
                "last_checked": db.execute("SELECT MAX(checked_at) FROM files").fetchone()[0]}
    return read


# Made once, because load() keeps one recent answer for each of these.
READ_LIST = {s: list_reader(s) for s in LISTED}


def read_folder(db, folder):
    """What is known about each entry of a folder: {name: {"counts", "requested", ...}}."""
    col = start_reading(db)
    start = folder + "/"
    entries = {}
    for r in db.execute(
            f"SELECT path, CASE status WHEN 'checking' THEN status ELSE {shown(col)} END AS status, "
            f"COALESCE({col['old_reason']}, reason) AS reason, checked_at, {col['requested_at']} AS requested_at "
            "FROM files WHERE path >= ? AND path < ?", (start, folder + "0")):  # "0" follows "/"
        name, _, deeper = r["path"][len(start):].partition("/")
        e = entries.setdefault(name, {"counts": {}, "requested": 0})
        e["counts"][r["status"]] = e["counts"].get(r["status"], 0) + 1
        e["requested"] += r["requested_at"] is not None
        if not deeper:
            e["reason"], e["checked_at"] = r["reason"], r["checked_at"]
    # Videos right in this folder come with their subtitles, so that they can be opened and fixed there.
    for f in files_with(db, col, LISTED, "AND f.path >= ? AND f.path < ? AND instr(substr(f.path, ?), '/') = 0",
                        (start, folder + "0", len(start) + 1)):
        entries[f["path"][len(start):]]["file"] = f
    return entries


def has_table(db, name):
    return db.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (name,)).fetchone()


def read_arrivals(db):
    """New videos from Radarr and Sonarr that are not being checked yet, because they may still change."""
    if not has_table(db, "arrivals"):
        return {"waiting": 0, "names": []}
    names = [os.path.splitext(os.path.basename(r["path"]))[0] for r in db.execute(
        "SELECT a.path FROM arrivals a WHERE NOT a.gone AND NOT a.settled AND a.signature IS NOT NULL ORDER BY a.seen_at, a.path")]
    return {"waiting": len(names), "names": names[:5]}


def read_replacements(db):
    """Work on subtitles: what is under way or ended in the last day, newest first, what can be done next for each
    subtitle, and the state of the automatic search."""
    out = {"replacements": [], "offers": {}, "auto_search": None}
    if not has_table(db, "replacements"):
        return out
    present = {r["name"] for r in db.execute("PRAGMA table_info(replacements)")}
    action, auto, now_path, seen, stamp = (c if c in present else d for c, d in (
        ("action", "'search'"), ("auto", "0"), ("now_path", "NULL"), ("seen", "NULL"), ("stamp", "NULL")))
    series = "f.series" if any(r["name"] == "series" for r in db.execute("PRAGMA table_info(files)")) else "NULL"
    offers = {}
    for r in db.execute(f"SELECT r.path, r.sub_path, r.result, {action} AS action, {now_path} AS now_path, {seen} AS seen, "
                        f"{stamp} AS stamp, f.subs_signature FROM replacements r JOIN files f ON f.path = r.path "
                        "WHERE r.state = 'done' AND r.result IS NOT 'failed' ORDER BY r.id"):   # failed says nothing
        if r["action"] == "find":                 # says nothing about the timing of what was found
            continue
        p, tried = r["now_path"] or r["sub_path"], set(json.loads(r["seen"] or "[]"))
        offer, unfixable = offers.get(p, (None, set()))[:2]
        if r["result"] == "deleted":
            offer = None
        elif r["result"] == "no_fix":
            offer, unfixable = "delete", tried
        elif r["result"] == "kept" and offer == "delete" and unfixable and unfixable <= tried:
            pass                                  # searched again, but it is still the one that could not be synced
        else:
            offer = "sync"
        # Only for the version of the file that was worked on. Older rows do not say which that was.
        current = r["stamp"] is None or r["stamp"] in r["subs_signature"].split("|")
        offers[p] = offer, unfixable, current
    out["offers"] = {p: offer for p, (offer, _, current) in offers.items() if offer and current}
    if media.settings()["fix_order"] == "sync_first":       # then a sync needs no search before it
        for r in db.execute("SELECT sub_path FROM subtitles WHERE source = 'external' AND NOT forced AND status != 'in_sync' "
                            "AND reason IS NOT 'no_match' AND lower(sub_path) LIKE '%.srt'"):
            out["offers"].setdefault(r["sub_path"], "sync")
    out["replacements"] = [dict(r) for r in db.execute(
        f"SELECT r.id, r.path, r.sub_path, r.state, r.result, r.message, r.finished_at, {action} AS action, {auto} AS auto, "
        f"f.title, {series} AS series FROM replacements r LEFT JOIN files f ON f.path = r.path WHERE r.state != 'done' "
        "OR r.finished_at > strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-1 day') ORDER BY r.id DESC")]
    if has_table(db, "auto_search"):
        r = db.execute("SELECT * FROM auto_search").fetchone()
        out["auto_search"] = {"waiting": r["waiting"], "next_at": r["next_at"], "used": dict(r).get("used")} if r else None
    return out


HISTORY_PAGE = 100


def read_history(db, kind, find, offset):
    """Finished checks and work on subtitles, newest first, one page at a time."""
    start_reading(db)
    if not has_table(db, "history"):               # made by the checker when it starts
        return {"history": [], "more": False}
    present = {r["name"] for r in db.execute("PRAGMA table_info(history)")}
    copy, full_reason = (f"h.{c}" if c in present else "NULL" for c in ("copy", "full_reason"))
    where, values = [], []
    if kind in ("checks", "fixes"):
        where.append("h.action = 'check'" if kind == "checks" else "h.action != 'check'")
    if find:
        where.append("COALESCE(f.title, h.path) LIKE ? ESCAPE '!'")
        values.append("%" + "".join("!" + c if c in "!%_" else c for c in find) + "%")
    rows = db.execute(
        "SELECT h.id, h.at, h.action, h.path, h.sub_path, h.result, h.reason, h.message, h.check_type, h.auto, "
        f"{copy} AS copy, {full_reason} AS full_reason, f.title FROM history h LEFT JOIN files f ON f.path = h.path "
        + ("WHERE " + " AND ".join(where) if where else "") + " ORDER BY h.at DESC, h.id DESC LIMIT ? OFFSET ?",
        (*values, HISTORY_PAGE + 1, offset)).fetchall()
    return {"history": [dict(r) for r in rows[:HISTORY_PAGE]], "more": len(rows) > HISTORY_PAGE}


def history_payload(query):
    kind, find, offset = query.get("kind", ""), query.get("find", "")[:200], query.get("offset", "0")
    offset = min(int(offset), 1000000) if offset.isascii() and offset.isdigit() else 0
    try:
        with _read_lock:
            return load_live(lambda db: read_history(db, kind, find, offset))
    except (ResultsError, sqlite3.Error, OSError):
        raise media.BrowseError(503, "The history could not be read just now. Try again in a moment.")


FAILED_FIXES = ("failed", "no_fix", "kept")


def read_failures(db, since):
    """Everything for the troubleshooting file, from one moment. since: leave out what was found before this time, or None."""
    results = read_results(db)
    col = added_columns(db)
    files = {s: files_with(db, col, (s,), "AND f.checked_at >= ?" if since else "", (since,) if since else ()) for s in report.STATUS}
    fixes, total = [], 0
    if has_table(db, "history"):
        which = f"FROM history h LEFT JOIN files f ON f.path = h.path WHERE h.action != 'check' AND h.result IN ({','.join('?' * len(FAILED_FIXES))}) AND h.at >= ?"
        values = (*FAILED_FIXES, since or "")
        total = db.execute("SELECT COUNT(*) " + which, values).fetchone()[0]
        fixes = [dict(r) for r in db.execute(
            "SELECT h.at, h.action, h.auto, h.result, f.title, h.path, h.sub_path, h.message " + which
            + " ORDER BY h.at DESC, h.id DESC LIMIT ?", (*values, report.MOST))]
    return results, files, fixes, total


def failures(only_new):
    """The file's name, its text, and the time from which the next one goes on."""
    now = datetime.now(timezone.utc)
    since = media.failures_at() if only_new else None
    try:
        with _read_lock:
            found = load_live(lambda db: read_failures(db, since))
    except (ResultsError, sqlite3.Error, OSError):
        raise media.BrowseError(503, "The results could not be read just now. Try again in a moment.")
    name = f"subcheckarr-new-failures-{now:%Y-%m-%d-%H%M}.txt" if only_new else f"subcheckarr-failures-{now:%Y-%m-%d}.txt"
    return name, report.build(f"{now:%Y-%m-%d %H:%M} UTC", *found, since), f"{now:%Y-%m-%dT%H:%M:%SZ}"


def read_subtitle(db, path, sub_path):
    """The subtitle's status, which videos already have work under way, and what the page offers for this subtitle."""
    col = start_reading(db)
    r = db.execute(f"SELECT s.status, s.forced, {col['old_status']} IS NOT NULL AS recheck FROM subtitles s JOIN files f ON f.id = s.file_id "
                   "WHERE f.path = ? AND s.sub_path = ?", (path, sub_path)).fetchone()
    if not sub_path:                              # a video without any
        r = db.execute("SELECT status, 0 AS forced, 0 AS recheck FROM files WHERE path = ? AND status = 'could_not_check' "
                       "AND reason IN ('no_subtitles', 'no_english_subtitles')", (path,)).fetchone()
    work = read_replacements(db)
    return r, [x["path"] for x in work["replacements"] if x["state"] != "done"], work["offers"].get(sub_path)


def load_sample(read):
    db = sample.build()
    try:
        return read(db)
    finally:
        db.close()


def load_live(read):
    # The checker may be mid-write; a read-only reader can only wait and try again.
    for attempt in range(4):
        db = open_results(DB_PATH)
        try:
            return read(db)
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
_cached = {}


def load(read, use_sample=False):
    if use_sample:
        return load_sample(read)
    with _read_lock:
        at, results = _cached.get(read, (float("-inf"), None))
        if time.monotonic() - at > CACHE_S:
            results = load_live(read)
            _cached[read] = (time.monotonic(), results)
        return results


def load_folder(folder):
    with _read_lock:
        return load_live(lambda db: read_folder(db, folder))


# ---- Web server ----

def results_payload(read, use_sample):
    payload = {
        "sample": use_sample,
        "now": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "error": None,
    }
    if read is read_results:                      # before the results, for the same reason as in browse_payload
        payload["waiting"] = [] if use_sample else media.waiting()
        payload["replace_waiting"] = [] if use_sample else [d["path"] for d in media.left("replace-requests")]
    try:
        payload.update(load(read, use_sample))
    except ResultsError as e:
        payload["error"] = {"code": e.code, "message": str(e)}
    except (sqlite3.Error, OSError) as e:
        payload["error"] = {"code": "unreadable",
                            "message": f"The results file could not be opened ({e})."}
    if read is read_results:
        payload["settings"] = media.settings()
        payload["connections"] = {} if use_sample else media.connections()
        payload["failures_at"] = None if use_sample else media.failures_at()
        payload["can_replace"] = not use_sample and media.can_replace()
    return payload


def browse_payload(path, results_only):
    """A folder's entries and what is known about them. With results_only the disk is left alone."""
    # Read before the results: a request that the checker takes in meanwhile is then in one of the two, not in neither.
    payload = {"path": path, "waiting": media.waiting()}
    if not results_only:
        payload["entries"] = media.listing(path)
    elif path:
        media.allowed(path)
    try:
        if path:
            payload["results"] = load_folder(path)
        else:
            payload["results"] = {}
            for root in media.roots():
                known = list(load_folder(root).values())
                counts = {}
                for e in known:
                    for status, n in e["counts"].items():
                        counts[status] = counts.get(status, 0) + n
                payload["results"][media.library_name(root)] = {
                    "counts": counts, "requested": sum(e["requested"] for e in known)}
    except (ResultsError, sqlite3.Error, OSError):
        payload["results"] = {}  # browsing still works before the first results exist
    return payload


def page():
    # The chosen colors are in the page from the start, so that a dark page does not flash white first.
    html = (HERE / "index.html").read_text(encoding="utf-8")
    return html.replace('<html lang="en">', f'<html lang="en" data-theme="{media.settings()["theme"]}">', 1).encode()


def ask_for_check(body):
    media.request_check(body["path"], body["type"])
    return {"waiting": media.waiting()}


def ask_for_settings(body):
    media.change_setting(body["name"], body["value"])
    return {"settings": media.settings()}


def ask_for_replacement(body):
    path, sub_path = body["path"], body["sub_path"]
    subtitle, active, offer = None, [], None
    if isinstance(path, str) and isinstance(sub_path, str):
        try:
            with _read_lock:
                subtitle, active, offer = load_live(lambda db: read_subtitle(db, path, sub_path))
        except (ResultsError, sqlite3.Error, OSError):
            raise media.BrowseError(503, "The results could not be read just now. Try again in a moment.")
    media.request_replacement(path, sub_path, body["action"], subtitle, active, offer)
    return {"replace_waiting": [d["path"] for d in media.left("replace-requests")]}


ACTIONS = {"/api/check": (ask_for_check, ("path", "type")), "/api/replace": (ask_for_replacement, ("path", "sub_path", "action")),
           "/api/settings": (ask_for_settings, ("name", "value"))}


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        url = urlsplit(self.path)
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        use_sample = query.get("sample") == "1"
        if url.path == "/":
            self.reply(200, "text/html; charset=utf-8", page())
        elif url.path == "/api/status":
            self.reply_json(200, results_payload(read_results, use_sample))
        elif url.path == "/api/progress":
            self.reply_json(200, results_payload(read_progress, use_sample))
        elif url.path == "/api/files" and query.get("status") in READ_LIST:
            self.reply_json(200, results_payload(READ_LIST[query["status"]], use_sample))
        elif url.path == "/api/browse":
            self.reply_or_error(lambda: browse_payload(query.get("path", ""), query.get("results") == "1"))
        elif url.path == "/api/history":
            self.reply_or_error(lambda: history_payload(query))
        elif url.path == "/api/failures":
            try:
                name, text, at = failures(query.get("new") == "1")
            except media.BrowseError as e:
                return self.reply(e.code, "text/plain; charset=utf-8", str(e).encode())
            self.reply(200, "text/plain; charset=utf-8", text.encode("utf-8", "replace"), name)
            try:
                media.failures_downloaded(at)     # after it was sent, so that a download that broke off does not count
            except media.BrowseError as e:
                print(f"The time of this download was not saved: {e}", flush=True)
        elif url.path == "/healthz":
            self.reply(200, "text/plain", b"ok")
        else:
            self.reply(404, "text/plain", b"Not found")

    def do_POST(self):
        if self.path not in ACTIONS and self.path != arr.PATH:
            return self.reply(404, "text/plain", b"Not found")
        # Another website open in the same browser cannot send this type without permission,
        # which this server never gives, so it cannot start anything here.
        if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
            return self.reply_json(415, {"error": "Send JSON."})
        act, needed = ACTIONS.get(self.path, (None, ()))
        try:
            length = int(self.headers.get("Content-Length", ""))
            if not 0 < length <= (8192 if act else arr.MAX_BYTES):
                raise ValueError
            body = json.loads(self.rfile.read(length))
            if not act:                           # Radarr or Sonarr
                message = arr.read_message(body)
                return self.reply_or_error(lambda: {"problem": message and media.arrived(*message)})
            body = {k: body[k] for k in needed}
        except (ValueError, KeyError, TypeError):
            self.close_connection = True
            return self.reply_json(400, {"error": "The request was not understood."})
        self.reply_or_error(lambda: act(body))

    def reply_or_error(self, make):
        try:
            code, payload = 200, make()
        except media.BrowseError as e:
            code, payload = e.code, {"error": str(e)}
        self.reply_json(code, payload)

    def reply_json(self, code, payload):
        self.reply(code, "application/json", json.dumps(payload).encode())

    def reply(self, code, content_type, body, save_as=None):
        packed = len(body) > 2000 and "gzip" in self.headers.get("Accept-Encoding", "")
        if packed:
            body = gzip.compress(body, 3)
        self.send_response(code)
        if packed:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Type", content_type)
        if save_as:
            self.send_header("Content-Disposition", f'attachment; filename="{save_as}"')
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
