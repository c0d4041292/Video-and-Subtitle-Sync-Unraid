"""The results file. Layout: sync-results-format.md, version 1."""
import os
import sqlite3
import threading
from datetime import datetime, timezone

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
PRAGMA user_version = 1;
"""
# Added after the first release; older results files get them at start.
NEW_COLUMNS = {"kind": "TEXT NOT NULL DEFAULT 'movie'", "library": "TEXT", "series": "TEXT", "season": "INTEGER",
               "episode": "INTEGER", "episode_end": "INTEGER"}
NAME = ["title", *NEW_COLUMNS]
STATE_COLUMNS = {"requested_at": "TEXT", "english_subtitles": "INTEGER", "rules": "INTEGER"}
RULES = 3                                 # version of the checking rules, kept with each result
CHANGED = ("unclear", "jump")             # results that rules newer than the kept ones may improve
SUBTITLE_COLUMNS = {"jump_at_s": "REAL"}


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
        self.lock = threading.RLock()
        self.noted = None
        self.db = sqlite3.connect(os.path.join(folder, "results.db"), timeout=30, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=DELETE")
        self.db.execute("PRAGMA foreign_keys=ON")
        with self.lock, self.db:
            self.db.executescript(SCHEMA)
            for table, columns in (("files", {**NEW_COLUMNS, **STATE_COLUMNS}), ("subtitles", SUBTITLE_COLUMNS)):
                have = {r["name"] for r in self.db.execute(f"PRAGMA table_info({table})")}
                for c, kind in columns.items():
                    if c not in have:
                        self.db.execute(f"ALTER TABLE {table} ADD COLUMN {c} {kind}")
            self.db.execute("UPDATE files SET status='pending' WHERE status='checking'")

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
                    self.db.execute(f"INSERT INTO files (path,size_bytes,mtime,subs_signature,status,{','.join(NAME)}) "
                                    f"VALUES (?,?,?,?,'pending'{',?' * len(NAME)})", (p, size, mtime, sig, *names))
                    continue
                if [r[c] for c in NAME] != names:
                    self.db.execute(f"UPDATE files SET {','.join(c + '=?' for c in NAME)} WHERE id=?", (*names, r["id"]))
                if (r["size_bytes"], r["mtime"], r["subs_signature"]) != (size, mtime, sig) or (
                        r["reason"] in CHANGED and (r["rules"] or 0) < RULES):
                    self.db.execute("UPDATE files SET size_bytes=?,mtime=?,subs_signature=?,status='pending',"
                                    "reason=NULL,message=NULL WHERE id=?", (size, mtime, sig, r["id"]))

    def drop(self, gone):
        """gone(row) decides which rows no longer belong in the results."""
        with self.lock, self.db:
            for r in self.db.execute("SELECT * FROM files").fetchall():
                if gone(r):
                    self.db.execute("DELETE FROM files WHERE id=?", (r["id"],))

    def request(self, paths):
        """Someone asked for these to be checked now, whatever their earlier result."""
        with self.lock, self.db:
            for p in paths:
                self.db.execute("UPDATE files SET requested_at=?, status=CASE status WHEN 'checking' THEN status "
                                "ELSE 'pending' END WHERE path=? AND requested_at IS NULL", (now(), p))

    def request_note(self, problem):
        """Show why a request failed, and take that down again after one that works."""
        with self.lock, self.db:
            if problem or self.noted:
                self.db.execute("UPDATE scan SET message=? WHERE id=1 AND (message IS ? OR ?)",
                                (problem, self.noted, problem is not None))
            self.noted = problem

    def take(self, scanning):
        """The next file to check: requested ones first, then, during a scan, the rest in order."""
        with self.lock, self.db:
            r = self.db.execute("SELECT id, path FROM files WHERE status='pending' AND (requested_at IS NOT NULL OR ?) "
                                "ORDER BY requested_at IS NULL, requested_at, path LIMIT 1", (scanning,)).fetchone()
            if r:
                self.db.execute("UPDATE files SET status='checking' WHERE id=?", (r["id"],))
            return r

    def requested(self):
        with self.lock:
            return self.db.execute("SELECT 1 FROM files WHERE status='pending' AND requested_at IS NOT NULL").fetchone()

    def pending(self):
        with self.lock:
            return self.db.execute("SELECT count(*) FROM files WHERE status='pending'").fetchone()[0]

    def finish(self, fid, cols, rows):
        cols = {"english_subtitles": None, **cols, "checked_at": now(), "rules": RULES, "id": fid}
        with self.lock, self.db:
            self.db.execute("UPDATE files SET duration_s=:duration_s,status=:status,reason=:reason,message=:message,"
                            "checked_at=:checked_at,english_subtitles=:english_subtitles,requested_at=NULL,rules=:rules WHERE id=:id", cols)
            self.db.execute("DELETE FROM subtitles WHERE file_id=?", (fid,))
            for r in rows:
                self.db.execute(f"INSERT INTO subtitles (file_id,{','.join(r)}) VALUES (?{',?' * len(r)})",
                                (fid, *r.values()))
