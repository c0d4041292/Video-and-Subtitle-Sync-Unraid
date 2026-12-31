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


def now(plus=None):
    t = datetime.now(timezone.utc)
    return (t + plus if plus else t).strftime("%Y-%m-%dT%H:%M:%SZ")


class Store:
    def __init__(self, folder):
        os.makedirs(folder, exist_ok=True)
        self.lock = threading.RLock()
        self.db = sqlite3.connect(os.path.join(folder, "results.db"), timeout=30, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=DELETE")
        self.db.execute("PRAGMA foreign_keys=ON")
        with self.lock, self.db:
            self.db.executescript(SCHEMA)
            have = {r["name"] for r in self.db.execute("PRAGMA table_info(files)")}
            for c, kind in NEW_COLUMNS.items():
                if c not in have:
                    self.db.execute(f"ALTER TABLE files ADD COLUMN {c} {kind}")
            self.db.execute("UPDATE files SET status='pending' WHERE status='checking'")

    def scan(self, **kw):
        kw["heartbeat_at"] = now()
        with self.lock, self.db:
            self.db.execute(f"UPDATE scan SET {', '.join(k + '=:' + k for k in kw)} WHERE id=1", kw)

    def sync_list(self, found, keep_missing):
        """found: {path: (name columns, size, mtime, signature)}. Changed files go back to pending."""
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
                if (r["size_bytes"], r["mtime"], r["subs_signature"]) != (size, mtime, sig):
                    self.db.execute("UPDATE files SET size_bytes=?,mtime=?,subs_signature=?,status='pending',"
                                    "reason=NULL,message=NULL WHERE id=?", (size, mtime, sig, r["id"]))
            for p, r in old.items():
                if p not in found and not keep_missing(p):
                    self.db.execute("DELETE FROM files WHERE id=?", (r["id"],))

    def pending(self):
        with self.lock:
            return self.db.execute("SELECT id, path FROM files WHERE status='pending' ORDER BY path").fetchall()

    def start(self, fid):
        with self.lock, self.db:
            self.db.execute("UPDATE files SET status='checking' WHERE id=?", (fid,))

    def finish(self, fid, cols, rows):
        cols = dict(cols, checked_at=now(), id=fid)
        with self.lock, self.db:
            self.db.execute("UPDATE files SET duration_s=:duration_s,status=:status,reason=:reason,message=:message,"
                            "checked_at=:checked_at WHERE id=:id", cols)
            self.db.execute("DELETE FROM subtitles WHERE file_id=?", (fid,))
            for r in rows:
                self.db.execute(f"INSERT INTO subtitles (file_id,{','.join(r)}) VALUES (?{',?' * len(r)})",
                                (fid, *r.values()))
