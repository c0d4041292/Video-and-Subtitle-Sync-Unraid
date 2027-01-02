"""The results file. Layout: sync-results-format.md, version 1."""
import json
import os
import sqlite3
import threading
from datetime import datetime, timezone

from .check import summary

SCHEMA = """
CREATE TABLE IF NOT EXISTS scan (id INTEGER PRIMARY KEY CHECK (id = 1), state TEXT NOT NULL, started_at TEXT,
  finished_at TEXT, heartbeat_at TEXT, next_scan_at TEXT, message TEXT);
INSERT OR IGNORE INTO scan (id, state) VALUES (1, 'idle');
CREATE TABLE IF NOT EXISTS files (id INTEGER PRIMARY KEY, path TEXT NOT NULL UNIQUE, title TEXT NOT NULL,
  size_bytes INTEGER NOT NULL, mtime REAL NOT NULL, subs_signature TEXT NOT NULL, duration_s REAL,
  status TEXT NOT NULL, reason TEXT, message TEXT, checked_at TEXT);
CREATE INDEX IF NOT EXISTS files_status ON files(status);
CREATE TABLE IF NOT EXISTS subtitles (id INTEGER PRIMARY KEY,
  file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE, source TEXT NOT NULL, stream_index INTEGER,
  sub_path TEXT, codec TEXT, language TEXT, title TEXT, forced INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL,
  reason TEXT, message TEXT, offset_s REAL, drift_s REAL, max_offset_s REAL, confidence REAL, confidence_level TEXT);
CREATE INDEX IF NOT EXISTS subtitles_file ON subtitles(file_id);
CREATE TABLE IF NOT EXISTS replacements (id INTEGER PRIMARY KEY, path TEXT NOT NULL, sub_path TEXT NOT NULL,
  state TEXT NOT NULL, result TEXT, message TEXT, requested_at TEXT NOT NULL, finished_at TEXT, undo TEXT);
CREATE TABLE IF NOT EXISTS auto_search (id INTEGER PRIMARY KEY CHECK (id = 1), waiting INTEGER NOT NULL, next_at TEXT, used INTEGER);
CREATE TABLE IF NOT EXISTS arrivals (path TEXT PRIMARY KEY, app TEXT NOT NULL, gone INTEGER NOT NULL, seen_at REAL NOT NULL,
  next_at REAL NOT NULL, signature TEXT, changed_at REAL, settled INTEGER NOT NULL DEFAULT 0);
PRAGMA user_version = 1;
"""
# The log of finished checks, which outlives the videos. The page reads the history view, which adds the finished work on
# subtitles.
CHECKS = """CREATE TABLE checks (id INTEGER PRIMARY KEY, path TEXT NOT NULL, started_at TEXT, finished_at TEXT NOT NULL,
  check_type TEXT, status TEXT NOT NULL, reason TEXT, message TEXT, full_reason TEXT)"""
HISTORY = """CREATE VIEW history AS
  SELECT 'check-' || id AS id, finished_at AS at, started_at, 'check' AS action, path, NULL AS sub_path, status AS result,
    reason, message, check_type, 0 AS auto, NULL AS copy, full_reason FROM checks
  UNION ALL
  SELECT 'subtitle-' || id, finished_at, requested_at, action, path, sub_path, result, NULL, message, NULL, auto, copy, NULL
    FROM replacements WHERE state='done' AND finished_at IS NOT NULL"""
KEEP_PER_VIDEO, KEEP_CHECKS = 10, 50000
# Added after the first release; older results files get them at start.
NEW_COLUMNS = {"kind": "TEXT NOT NULL DEFAULT 'movie'", "library": "TEXT", "series": "TEXT", "season": "INTEGER",
               "episode": "INTEGER", "episode_end": "INTEGER"}
NAME = ["title", *NEW_COLUMNS]
STATE_COLUMNS = {"requested_at": "TEXT", "english_subtitles": "INTEGER", "rules": "INTEGER",
                 "check_started_at": "TEXT", "progress": "REAL", "progress_at": "TEXT",
                 "check_type": "TEXT", "requested_type": "TEXT", "full_reason": "TEXT",
                 "compared": "REAL", "added": "REAL",
                 "old_status": "TEXT", "old_reason": "TEXT", "old_message": "TEXT"}
# old_* is the result from before newer rules, kept to be shown while the video waits for its new check. Its status is pending, so
# that nothing acts on it.
# added is the earliest modified time seen for a path: Tdarr and the like write a file again, and its own time moves on.
# duration_s of a video that waits is what the start of the file says, 0 if that could not be read, NULL if not looked at.
ORDERS = {"path": "path", "added_new": "added DESC", "added_old": "added", "size_big": "size_bytes DESC", "size_small": "size_bytes",
          "runtime_short": "nullif(duration_s, 0) IS NULL, duration_s", "runtime_long": "coalesce(duration_s, 0) DESC"}
NO_PROGRESS = "check_started_at=NULL,progress=NULL,progress_at=NULL,compared=NULL"
RULES = 8                                 # version of the checking rules, kept with each result
# Which results each version may improve. They are checked again if they were made before it.
CHANGED = {3: ("unclear", "jump"), 4: ("no_english_audio", "read_error"), 5: ("unclear",), 6: ("read_error", "unclear", "no_match"),
           7: ("offset", "drift", "jump", "no_match", "unclear"), 8: ("read_error",)}
# Columns of replacements: action is 'search', 'sync' or 'delete'. now_path is the file it ended up with. seen is the
# timing of every subtitle that was tried, so that it is not searched for again. stamp is the version of now_path, as in
# subs_signature. copy is the saved copy of the old subtitle, within the data folder. downloads is how many subtitles Bazarr
# fetched. now_path, seen, stamp and downloads are NULL in rows from before they existed. Rows are never removed: the
# finished ones are the page's history.
ACTION_COLUMNS = {"action": "TEXT NOT NULL DEFAULT 'search'", "auto": "INTEGER NOT NULL DEFAULT 0", "now_path": "TEXT",
                  "seen": "TEXT", "stamp": "TEXT", "copy": "TEXT", "downloads": "INTEGER"}
SUBTITLE_COLUMNS = {"jump_at_s": "REAL"}


NONE = ("no_subtitles", "no_english_subtitles")          # reasons that a subtitle could be found for
MAX_REPLACEMENTS = 10                     # waiting at once


def now(plus=None):
    t = datetime.now(timezone.utc)
    return (t + plus if plus else t).strftime("%Y-%m-%dT%H:%M:%SZ")


def known_paths(folder):
    """Videos that already have a result. Empty if there is no results file yet."""
    path = os.path.join(folder, "results.db")
    if not os.path.exists(path):
        return set()
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)
    try:
        return {r[0] for r in db.execute("SELECT path FROM files WHERE checked_at IS NOT NULL")}
    finally:
        db.close()


class Store:
    def __init__(self, folder):
        os.makedirs(folder, exist_ok=True)
        self.lock, self.folder = threading.RLock(), folder
        self.noted = None
        self.db = sqlite3.connect(os.path.join(folder, "results.db"), timeout=30, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=DELETE")
        self.db.execute("PRAGMA foreign_keys=ON")
        with self.lock, self.db:
            self.db.executescript(SCHEMA)
            for table, columns in (("files", {**NEW_COLUMNS, **STATE_COLUMNS}), ("subtitles", SUBTITLE_COLUMNS),
                                   ("replacements", ACTION_COLUMNS),
                                   ("auto_search", {"used": "INTEGER"})):
                have = {r["name"] for r in self.db.execute(f"PRAGMA table_info({table})")}
                for c, kind in columns.items():
                    if c not in have:
                        self.db.execute(f"ALTER TABLE {table} ADD COLUMN {c} {kind}")
            self.db.execute(f"UPDATE files SET {NO_PROGRESS}")
            self.db.execute("UPDATE files SET status='pending' WHERE status='checking'")
            self.db.execute("UPDATE files SET added=mtime WHERE added IS NULL")
            self._convert()
            self._start_log()

    def _convert(self):
        self.db.execute("UPDATE files SET status='foreign_language' WHERE status='could_not_check' AND reason='no_english_audio'")
        """Extra subtitles used to count as needs_attention. Their subtitle rows hold all it takes to sort them again."""
        for f in self.db.execute("SELECT id FROM files WHERE status='needs_attention' AND reason='multiple_subtitles'").fetchall():
            rows = self.db.execute("SELECT * FROM subtitles WHERE file_id=? ORDER BY id", (f["id"],)).fetchall()
            if rows:
                self.db.execute("UPDATE files SET status=:status,reason=:reason,message=:message WHERE id=:id",
                                {**summary(rows), "id": f["id"]})
        for r in self.db.execute("SELECT id, sub_path FROM replacements WHERE copy IS NULL AND state='done'").fetchall():
            copy = os.path.join("replaced", str(r["id"]), os.path.basename(r["sub_path"]))
            if os.path.exists(os.path.join(self.folder, copy)):
                self.db.execute("UPDATE replacements SET copy=? WHERE id=?", (copy, r["id"]))

    def _start_log(self):
        """The first time, the log begins with the results that are already there."""
        if not self.db.execute("SELECT 1 FROM sqlite_master WHERE name='checks'").fetchone():
            self.db.execute(CHECKS)
            self.db.execute("INSERT INTO checks (path,finished_at,check_type,status,reason,message) SELECT path,checked_at,"
                            "check_type,status,reason,message FROM files WHERE checked_at IS NOT NULL AND status NOT IN "
                            "('pending','checking') ORDER BY checked_at")
            self.db.execute("CREATE INDEX checks_path ON checks(path, id)")
            self.db.execute("CREATE INDEX checks_time ON checks(finished_at)")
        elif "full_reason" not in {r["name"] for r in self.db.execute("PRAGMA table_info(checks)")}:
            self.db.execute("ALTER TABLE checks ADD COLUMN full_reason TEXT")
        self.db.execute("DROP VIEW IF EXISTS history")     # it may have changed since
        self.db.execute(HISTORY)

    def _log(self, cols):
        self.db.execute("INSERT INTO checks (path,started_at,finished_at,check_type,status,reason,message,full_reason) SELECT path,"
                        "check_started_at,:checked_at,:check_type,:status,:reason,:message,coalesce(:full_reason,full_reason) FROM files WHERE id=:id", cols)
        self.db.execute("DELETE FROM checks WHERE id IN (SELECT id FROM checks WHERE path=(SELECT path FROM files WHERE id=?) "
                        "ORDER BY id DESC LIMIT -1 OFFSET ?)", (cols["id"], KEEP_PER_VIDEO))
        self.db.execute("DELETE FROM checks WHERE id <= (SELECT id FROM checks ORDER BY id DESC LIMIT 1 OFFSET ?)", (KEEP_CHECKS,))

    def scan(self, **kw):
        kw["heartbeat_at"] = now()
        with self.lock, self.db:
            self.db.execute(f"UPDATE scan SET {', '.join(k + '=:' + k for k in kw)} WHERE id=1", kw)

    def add(self, found):
        """found: {path: (name columns, size, mtime, signature)}. New and changed files become pending."""
        with self.lock, self.db:
            old = {r["path"]: r for r in self.db.execute("SELECT * FROM files")}
            for p, (name, size, mtime, sig) in found.items():
                r, names = old.get(p), [name[c] for c in NAME]
                if r is None:
                    self.db.execute(f"INSERT INTO files (path,size_bytes,mtime,added,subs_signature,status,{','.join(NAME)}) "
                                    f"VALUES (?,?,?,?,?,'pending'{',?' * len(NAME)})", (p, size, mtime, mtime, sig, *names))
                    continue
                if [r[c] for c in NAME] != names:
                    self.db.execute(f"UPDATE files SET {','.join(c + '=?' for c in NAME)} WHERE id=?", (*names, r["id"]))
                again = any(r["reason"] in reasons and (r["rules"] or 0) < v for v, reasons in CHANGED.items())
                same = (r["size_bytes"], r["mtime"], r["subs_signature"]) == (size, mtime, sig)
                if again or not same:
                    old_result = (r["status"], r["reason"], r["message"]) if same and r["status"] != "pending" else (None,) * 3
                    # Results to improve go first, so that they are not missing from the lists for long.
                    self.db.execute("UPDATE files SET size_bytes=?,mtime=?,added=min(added, ?),subs_signature=?,status='pending',"
                                    "reason=NULL,message=NULL,old_status=?,old_reason=?,old_message=?,requested_at=coalesce(requested_at, ?) WHERE id=?",
                                    (size, mtime, mtime, sig, *old_result, now() if again and r["status"] != "pending" else None, r["id"]))

    def drop(self, gone):
        """gone(row) decides which rows no longer belong in the results."""
        with self.lock, self.db:
            for r in self.db.execute("SELECT * FROM files").fetchall():
                if gone(r):
                    self.db.execute("DELETE FROM files WHERE id=?", (r["id"],))

    def request(self, paths, kind="full"):
        """Someone asked for these to be checked now, whatever their earlier result. The latest kind asked for wins."""
        with self.lock, self.db:
            for p in paths:
                self.db.execute("UPDATE files SET requested_at=coalesce(requested_at, ?), requested_type=?, status=CASE "
                                "status WHEN 'checking' THEN status ELSE 'pending' END WHERE path=?", (now(), kind, p))
                if kind == "quick":               # a full check that is already running will do, but say so
                    self.db.execute("UPDATE files SET full_reason='running' WHERE path=? AND status='checking' AND "
                                    "check_type='full' AND full_reason IS NULL", (p,))

    def request_note(self, problem):
        """Show why a request failed, and take that down again after one that works."""
        with self.lock, self.db:
            if problem or self.noted:
                self.db.execute("UPDATE scan SET message=? WHERE id=1 AND (message IS ? OR ?)",
                                (problem, self.noted, problem is not None))
            self.noted = problem

    def take(self, scanning, default="full", order="path", choose=None):
        """The next file to check: requested ones first, then, during a scan, the rest in this order.

        Its check_type is the kind asked for, or the default. choose(rows), if given, picks one of all that
        are waiting, in that order, or none."""
        ready = (f"SELECT id, path FROM files WHERE status='pending' AND (requested_at IS NOT NULL OR ?) "
                 f"ORDER BY requested_at IS NULL, requested_at, {ORDERS[order]}, path")
        if choose:
            with self.lock:
                rows = self.db.execute(ready, (scanning,)).fetchall()
            chosen = choose(rows)                 # can take seconds, so nobody has to wait for it
        with self.lock, self.db:
            if choose:
                r = chosen and self.db.execute("SELECT id FROM files WHERE id=? AND status='pending'", (chosen["id"],)).fetchone()
            else:
                r = self.db.execute(ready + " LIMIT 1", (scanning,)).fetchone()
            if r:
                self.db.execute("UPDATE files SET status='checking',check_started_at=?,progress=NULL,progress_at=NULL,compared=NULL,"
                                "full_reason=NULL,check_type=coalesce(requested_type, ?),requested_type=NULL WHERE id=?",
                                (now(), default, r["id"]))
                r = self.db.execute("SELECT id, path, check_type FROM files WHERE id=?", (r["id"],)).fetchone()
            return r

    def progress(self, fid, duration, fraction, kind, why=None, compared=None):
        with self.lock, self.db:
            self.db.execute("UPDATE files SET duration_s=?,progress=?,progress_at=?,check_type=?,compared=?,"
                            "full_reason=coalesce(?, full_reason) WHERE id=? AND status='checking'",
                            (duration, fraction, now(), kind, compared, why, fid))

    def without_runtime(self):
        with self.lock:
            return [r["path"] for r in self.db.execute("SELECT path FROM files WHERE status='pending' AND duration_s IS NULL ORDER BY path")]

    def set_runtimes(self, found):
        with self.lock, self.db:
            self.db.executemany("UPDATE files SET duration_s=? WHERE path=? AND status='pending'", [(t, p) for p, t in found.items()])

    def requested(self):
        with self.lock:
            return self.db.execute("SELECT 1 FROM files WHERE status='pending' AND requested_at IS NOT NULL").fetchone()

    def pending(self):
        with self.lock:
            return self.db.execute("SELECT count(*) FROM files WHERE status='pending'").fetchone()[0]

    def finish(self, fid, cols, rows):
        cols = {"english_subtitles": None, "check_type": "full", "full_reason": None, **cols, "checked_at": now(), "rules": RULES, "id": fid}
        with self.lock, self.db:
            if not self.db.execute("SELECT 1 FROM files WHERE id=?", (fid,)).fetchone():
                return                            # deleted or replaced while it was being checked
            self._log(cols)
            self.db.execute("UPDATE files SET duration_s=:duration_s,status=:status,reason=:reason,message=:message,"
                            "checked_at=:checked_at,english_subtitles=:english_subtitles,check_type=:check_type,full_reason=coalesce(:full_reason,full_reason),"
                            f"rules=:rules,old_status=NULL,old_reason=NULL,old_message=NULL,{NO_PROGRESS} WHERE id=:id", cols)
            # A full check asked for while a quick one was running still has to be done. Anything else is settled now.
            self.db.execute("UPDATE files SET status='pending' WHERE id=? AND requested_type='full' AND check_type='quick'",
                            (fid,))
            self.db.execute("UPDATE files SET requested_at=NULL,requested_type=NULL WHERE id=? AND status!='pending'", (fid,))
            self.db.execute("DELETE FROM subtitles WHERE file_id=?", (fid,))
            for r in rows:
                self.db.execute(f"INSERT INTO subtitles (file_id,{','.join(r)}) VALUES (?{',?' * len(r)})",
                                (fid, *r.values()))

    def still_holds(self, path, before, found):
        """The same subtitle was put back, so the kept result goes for the files as they are now. before and found: as
        for add(). Returns False if there was a check in between, or one is waiting or running."""
        with self.lock, self.db:
            return self.db.execute("UPDATE files SET subs_signature=? WHERE path=? AND size_bytes=? AND mtime=? AND "
                                   "subs_signature=? AND status NOT IN ('pending','checking')",
                                   (found[3], path, *before[1:])).rowcount == 1

    def is_current(self, path, found):
        """Whether the kept result is about the files as they are now."""
        with self.lock:
            r = self.db.execute("SELECT size_bytes,mtime,subs_signature FROM files WHERE path=? AND "
                                "status NOT IN ('pending','checking')", (path,)).fetchone()
            return r is not None and tuple(r) == tuple(found[1:])

    def add_arrivals(self, found, t):
        """found: [(path, app, gone)]. A second message about the same path starts its wait again."""
        with self.lock, self.db:
            self.db.executemany("INSERT OR REPLACE INTO arrivals (path,app,gone,seen_at,next_at) VALUES (?,?,?,?,?)",
                                [(p, app, gone, t, t) for p, app, gone in found])

    def arrivals_due(self, t):
        with self.lock:
            return self.db.execute("SELECT * FROM arrivals WHERE next_at<=? ORDER BY gone DESC, next_at LIMIT 200", (t,)).fetchall()

    def update_arrival(self, path, **kw):
        with self.lock, self.db:
            self.db.execute(f"UPDATE arrivals SET {','.join(k + '=:' + k for k in kw)} WHERE path=:path", {**kw, "path": path})

    def rename_arrival(self, old, new):
        with self.lock, self.db:
            self.db.execute("UPDATE OR REPLACE arrivals SET path=? WHERE path=?", (new, old))

    def drop_arrival(self, path):
        with self.lock, self.db:
            self.db.execute("DELETE FROM arrivals WHERE path=?", (path,))

    def forget(self, path):
        """Remove the rows of this file, or of everything in this folder, that are no longer on the disk. Returns how many
        rows are left. The log keeps what was found before."""
        with self.lock, self.db:
            rows = self.db.execute("SELECT id, path FROM files WHERE path=? OR path>=? AND path<?",
                                   (path, path + "/", path + "0")).fetchall()              # "0" follows "/"
            gone = [r["id"] for r in rows if not os.path.exists(r["path"])]
            self.db.executemany("DELETE FROM files WHERE id=?", [(i,) for i in gone])
            return len(rows) - len(gone)

    def standing(self, path, found):
        """How the results stand for a video that came in: 'busy', 'changed' (to be checked) or 'current'."""
        with self.lock:
            r = self.db.execute("SELECT * FROM files WHERE path=?", (path,)).fetchone()
            if r is None:
                return "changed"
            if r["status"] == "checking" or self.working_on(path):
                return "busy"
            same = (r["size_bytes"], r["mtime"], r["subs_signature"]) == tuple(found[1:])
            return "current" if same and (r["status"] != "pending" or r["requested_at"]) else "changed"

    def working_on(self, path):
        return self.db.execute("SELECT 1 FROM replacements WHERE path=? AND state!='done'", (path,)).fetchone()

    def move(self, old, new, found):
        """A video was renamed. Its result, its subtitles' and its log go along. found: as for add(), for the new name.
        Subtitles that were not renamed with it make the signature differ, so that it is checked again."""
        def renamed(p):
            for a, b in ((old, new), (os.path.splitext(old)[0] + ".", os.path.splitext(new)[0] + "."),
                         (os.path.dirname(old) + "/", os.path.dirname(new) + "/")):
                if p and p.startswith(a):
                    return b + p[len(a):]
            return p

        with self.lock, self.db:
            r = self.db.execute("SELECT * FROM files WHERE path=?", (old,)).fetchone()
            if (r is None or r["status"] == "checking" or self.working_on(old) or tuple(found[1:3]) != (r["size_bytes"], r["mtime"])
                    or self.db.execute("SELECT 1 FROM files WHERE path=?", (new,)).fetchone()):
                return False
            signature = "|".join(map(renamed, r["subs_signature"].split("|")))
            self.db.execute(f"UPDATE files SET path=?,subs_signature=?,{','.join(c + '=?' for c in NAME)} WHERE id=?",
                            (new, signature, *(found[0][c] for c in NAME), r["id"]))
            for s in self.db.execute("SELECT id, sub_path FROM subtitles WHERE file_id=?", (r["id"],)).fetchall():
                self.db.execute("UPDATE subtitles SET sub_path=? WHERE id=?", (renamed(s["sub_path"]), s["id"]))
            for s in self.db.execute("SELECT id, sub_path, now_path, stamp FROM replacements WHERE path=?", (old,)).fetchall():
                self.db.execute("UPDATE replacements SET path=?,sub_path=?,now_path=?,stamp=? WHERE id=?",
                                (new, renamed(s["sub_path"]), renamed(s["now_path"]), renamed(s["stamp"]), s["id"]))
            self.db.execute("UPDATE checks SET path=? WHERE path=?", (new, old))
            return True

    def add_replacement(self, path, sub_path, action="search", auto=False):
        """Work on a subtitle. Ignored if some is under way for this video, or the subtitle is not in the results.
        'find' is for videos without one; its sub_path is empty."""
        with self.lock, self.db:
            active = [r["path"] for r in self.db.execute("SELECT path FROM replacements WHERE state!='done'")]
            known = self.db.execute("SELECT 1 FROM subtitles s JOIN files f ON f.id=s.file_id WHERE f.path=? AND "
                                    "s.sub_path=? AND NOT s.forced AND f.old_status IS NULL", (path, sub_path)).fetchone()
            if action == "find":
                known = not sub_path and self.db.execute("SELECT 1 FROM files WHERE path=? AND status='could_not_check' AND "
                                                         "reason IN (?,?)", (path, *NONE)).fetchone()
            if not known or path in active or len(active) >= MAX_REPLACEMENTS:
                return False
            self.db.execute("INSERT INTO replacements (path,sub_path,state,requested_at,action,auto) VALUES (?,?,'waiting',?,?,?)",
                            (path, sub_path, now(), action, auto))
            return True

    def replacement(self, state):
        """The oldest one in this state."""
        with self.lock:
            return self.db.execute("SELECT * FROM replacements WHERE state=? AND (state!='waiting' OR path NOT IN (SELECT path "
                                   "FROM files WHERE old_status IS NOT NULL)) ORDER BY id LIMIT 1", (state,)).fetchone()

    def update_replacement(self, rid, then=None, **kw):
        """then: (action, subtitle of the same video) to do next. Added in the same step, so that a restart cannot lose it."""
        if kw.get("state") == "done":
            kw["finished_at"] = now()
        with self.lock, self.db:
            if then:
                self.db.execute("INSERT INTO replacements (path,sub_path,state,requested_at,action,auto) "
                                "SELECT path,?,'waiting',?,?,1 FROM replacements WHERE id=?", (then[1], now(), then[0], rid))
            self.db.execute(f"UPDATE replacements SET {','.join(k + '=:' + k for k in kw)} WHERE id=:id", {**kw, "id": rid})

    def tried(self, path, action):
        """The timing of subtitles that were searched for ('search'), or could not be synced ('sync'), with this video."""
        with self.lock:
            return {t for r in self.db.execute("SELECT seen FROM replacements WHERE path=? AND action=? AND "
                                               "(action='search' OR result='no_fix')", (path, action))
                    for t in json.loads(r["seen"] or "[]")}

    def undo(self, rid):
        with self.lock:
            return self.db.execute("SELECT undo FROM replacements WHERE id=?", (rid,)).fetchone()["undo"]

    def flagged(self):
        """Subtitles that an automatic search could help, with the earlier work on each video. Longest waiting first."""
        with self.lock:
            done = {}
            for r in self.db.execute("SELECT path, sub_path, state, seen, action, result, auto, finished_at "
                                     "FROM replacements"):
                done.setdefault(r["path"], []).append(r)
            return [(r, done.get(r["path"], [])) for r in self.db.execute(
                "SELECT f.path, f.subs_signature, s.sub_path, s.reason FROM subtitles s JOIN files f ON f.id=s.file_id "
                "WHERE f.status='needs_attention' AND s.status='needs_attention' AND s.source='external' AND NOT s.forced "
                "AND lower(s.sub_path) LIKE '%.srt' ORDER BY f.checked_at, s.id")]

    def without_subtitles(self):
        """Videos that have none in English, with the earlier work on each. Those that were never searched for first."""
        with self.lock:
            done = {}
            for r in self.db.execute("SELECT path, state, seen, action, result, auto, finished_at FROM replacements"):
                done.setdefault(r["path"], []).append(r)
            found = [(r, done.get(r["path"], [])) for r in self.db.execute(
                "SELECT path, '' AS sub_path FROM files WHERE status='could_not_check' AND reason IN (?,?) "
                "ORDER BY checked_at, id", NONE)]
            return sorted(found, key=lambda x: max((b["finished_at"] or "" for b in x[1] if b["action"] == "find"), default=""))

    def downloads(self, since):
        """[(time, subtitles downloaded)] of all work that used any, also after a button press. Oldest first."""
        def count(r):
            if r["downloads"] is not None:
                return r["downloads"]
            if r["action"] == "search":           # a row from before they were counted: all it tried, and the old one
                return max(0, len(json.loads(r["seen"] or "[]")) - 1)
            return int(r["result"] == "found")
        with self.lock:
            rows = self.db.execute("SELECT coalesce(finished_at, requested_at) AS at, action, result, seen, downloads FROM "
                                   "replacements WHERE coalesce(finished_at, requested_at)>? ORDER BY at", (since,)).fetchall()
        return [(r["at"], count(r)) for r in rows if count(r)]

    def auto_state(self, waiting, next_at, used):
        with self.lock, self.db:
            self.db.execute("INSERT INTO auto_search (id,waiting,next_at,used) VALUES (1,?,?,?) ON CONFLICT (id) DO UPDATE SET "
                            "waiting=excluded.waiting, next_at=excluded.next_at, used=excluded.used WHERE waiting!=excluded.waiting "
                            "OR next_at IS NOT excluded.next_at OR used IS NOT excluded.used", (waiting, next_at, used))

    def kind(self, path):
        with self.lock:
            r = self.db.execute("SELECT kind FROM files WHERE path=?", (path,)).fetchone()
            return r["kind"] if r else "movie"
