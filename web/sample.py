"""Made-up results in the checker's format, shown only at /?sample=1.

Every title is invented, including the shows. Nothing here comes from a real library.
"""
import sqlite3
from datetime import datetime, timedelta, timezone

SCHEMA = """
PRAGMA user_version = 1;
CREATE TABLE scan (
  id INTEGER PRIMARY KEY CHECK (id = 1), state TEXT NOT NULL, started_at TEXT,
  finished_at TEXT, heartbeat_at TEXT, next_scan_at TEXT, message TEXT);
CREATE TABLE files (
  id INTEGER PRIMARY KEY, path TEXT NOT NULL UNIQUE, title TEXT NOT NULL,
  size_bytes INTEGER NOT NULL, mtime REAL NOT NULL, subs_signature TEXT NOT NULL,
  duration_s REAL, status TEXT NOT NULL, reason TEXT, message TEXT, checked_at TEXT,
  kind TEXT NOT NULL DEFAULT 'movie', series TEXT, season INTEGER, episode INTEGER,
  episode_end INTEGER, library TEXT, requested_at TEXT,
  check_started_at TEXT, progress REAL, progress_at TEXT, check_type TEXT);
CREATE TABLE subtitles (
  id INTEGER PRIMARY KEY, file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
  source TEXT NOT NULL, stream_index INTEGER, sub_path TEXT, codec TEXT, language TEXT,
  title TEXT, forced INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL, reason TEXT,
  message TEXT, offset_s REAL, drift_s REAL, max_offset_s REAL, confidence REAL,
  confidence_level TEXT);
"""

# title, reason, message, offset, drift, worst offset, confidence, level
ATTENTION = [
    ("The Lantern Coast (2011)", "offset", "Subtitles appear 2.4 seconds late throughout.", 2.4, 0.0, 2.4, 0.96, "high"),
    ("Nine Winters (1998)", "drift", "Subtitles start in sync and are 5.8 seconds late by the end.", 2.9, 5.8, 5.8, 0.91, "high"),
    ("Paper Harbor (2006)", "offset", "Subtitles appear 1.1 seconds early throughout.", -1.1, 0.1, -1.2, 0.88, "high"),
    ("A Quiet Meridian (2019)", "jump", "Subtitles fall 14 seconds behind partway through, which suggests a different cut.", 0.2, 14.0, 14.0, 0.74, "medium"),
    ("Orchard Street, 4 A.M. (2014)", "drift", "Subtitles are 3.6 seconds early by the end.", -1.7, -3.6, -3.6, 0.83, "high"),
    ("Salt and Copper (1987)", "offset", "Subtitles appear 0.7 seconds late throughout.", 0.7, 0.0, 0.8, 0.52, "medium"),
    ("The Cartographer's Daughter: An Unabridged Account of the Northern Survey (2003)", "offset", "Subtitles appear 4.3 seconds early throughout.", -4.3, 0.0, -4.3, 0.94, "high"),
    ("The Ninth Ferry (2009)", "no_match", "The subtitles do not fit the speech anywhere. They run on for 10 min 29 s after the video ends, so they were made for another version or film.", None, None, None, 0.0, "low"),
    ("Halfway to Verona (2022)", "offset", "Subtitles may be 0.6 seconds early. The match was weak.", -0.6, 0.0, -0.6, 0.31, "low"),
]
FAILED = [
    ("Glass Weather (1974)", "no_subtitles", "This movie has no subtitles to check."),
    ("Quiet Harbour (1931)", "unclear", "The subtitles did not match the audio reliably. They may belong to another movie."),
    ("Ember Lane (2017)", "unsupported_subtitle", "The only subtitles are pictures, which cannot be read yet."),
    ("Low Tide Radio (1992)", "read_error", "The file could not be read all the way through."),
]


def build():
    now = datetime.now(timezone.utc)

    def ago(**kw):
        return (now - timedelta(**kw)).strftime("%Y-%m-%dT%H:%M:%SZ")

    # One connection per request, used and closed by the request's own thread.
    db = sqlite3.connect(":memory:")
    db.executescript(SCHEMA)
    db.execute("INSERT INTO scan VALUES (1, 'checking', ?, NULL, ?, NULL, NULL)",
               (ago(hours=9, minutes=20), ago(seconds=12)))

    def add(title, status, reason=None, message=None, checked=None):
        return db.execute(
            "INSERT INTO files (path, title, size_bytes, mtime, subs_signature, duration_s, "
            "status, reason, message, checked_at) VALUES (?,?,0,0,'',?,?,?,?,?)",
            (f"/media/movies/{title}/{title}.mkv", title, 6600 if checked else None,
             status, reason, message, checked)).lastrowid

    def subtitle(file_id, status, reason, message, language="eng", source="external",
                 path=None, codec="subrip", numbers=(None,) * 5):
        db.execute(
            "INSERT INTO subtitles (file_id, source, stream_index, sub_path, codec, language, "
            "status, reason, message, offset_s, drift_s, max_offset_s, confidence, "
            "confidence_level) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (file_id, source, 2 if source == "embedded" else None, path, codec, language,
             status, reason, message, *numbers))

    for n, (title, reason, message, *numbers) in enumerate(ATTENTION):
        fid = add(title, "needs_attention", reason, message, ago(minutes=17 + 53 * n))
        subtitle(fid, "needs_attention", reason, message, numbers=numbers,
                 path=f"/media/movies/{title}/{title}.en.srt")
        if n % 3 == 1:
            subtitle(fid, "in_sync", None, None, "spa", "embedded",
                     numbers=(0.05, 0.0, 0.1, 0.93, "high"))
    for n, (title, reason, message) in enumerate(FAILED):
        fid = add(title, "could_not_check", reason, message, ago(minutes=31 + 71 * n))
        if reason == "unclear":
            subtitle(fid, "could_not_check", reason, message,
                     path=f"/media/movies/{title}/{title}.en.srt",
                     numbers=(7.9, None, None, 0.12, "low"))
        elif reason == "unsupported_subtitle":
            subtitle(fid, "could_not_check", reason, message, source="embedded",
                     codec="hdmv_pgs_subtitle")
    for n in range(146):
        fid = add(f"Sample Movie {n + 1:03}", "in_sync", checked=ago(hours=1, minutes=n))
        subtitle(fid, "in_sync", None, None, source="embedded",
                 numbers=((n % 5 - 2) / 10, 0.0, (n % 5 - 2) / 10, 0.95, "high"))
    for title, language in (("Lanterns over Gion (2011)", "jpn"), ("Le Dernier Phare (1987)", "fre")):
        add(title, "foreign_language", "no_english_audio",
            f"This video has no English audio track. Its audio is marked as: {language}.", ago(minutes=52))
    for title, tracks in (("Clockwork Orchard (2004)", 2), ("The Salt Road (1996)", 3)):
        fid = add(title, "extra_subtitles", "multiple_subtitles",
                  f"This video has {tracks} English subtitles. Their timing is fine.", ago(minutes=44))
        for n in range(tracks):
            subtitle(fid, "in_sync", None, None, source="external" if n else "embedded",
                     path=f"/media/movies/{title}/{title}.en{n}.srt" if n else None,
                     numbers=(n / 10, 0.0, n / 10, 0.94, "high"))
    for title, progress in (("Sample Movie 147", 0.43), ("Sample Movie 148", None)):
        db.execute("UPDATE files SET duration_s = 6600, check_started_at = ?, progress = ?, progress_at = ? "
                   "WHERE id = ?", (ago(seconds=95), progress, ago(seconds=2) if progress else None,
                                    add(title, "checking")))
    for n in range(90):
        add(f"Sample Movie {n + 149:03}", "pending")
    db.execute("UPDATE files SET library = 'Movies', check_type = CASE WHEN id % 3 THEN 'quick' ELSE 'full' END")

    def episode(library, series, season, number, status, reason=None, message=None,
                numbers=(None,) * 5):
        name = series.split(" (")[0]
        title = f"{name} S{season:02}E{number:02}" if season is not None else f"{name} - {number}"
        folder = f"/tv/{library}/{series}" + (f"/Season {season:02}" if season is not None else "")
        checked = ago(minutes=5 + number) if status not in ("pending", "checking") else None
        fid = add(title, status, reason, message, checked)
        db.execute("UPDATE files SET path = ?, kind = 'episode', series = ?, season = ?, "
                   "episode = ?, library = ? WHERE id = ?",
                   (f"{folder}/{title}.mkv", series, season, number, library, fid))
        if status == "in_sync":
            numbers = (0.1, 0.0, 0.1, 0.94, "high")
        if numbers[0] is not None:
            subtitle(fid, status, reason, message, source="embedded", numbers=numbers)

    show = "Harbor Division (2015)"
    for season in (1, 2, 3):
        for n in range(1, 13):
            if season == 2 and n <= 9:
                late = 1.8 + n / 10
                episode("TVShows", show, season, n, "needs_attention", "offset",
                        f"The subtitles are {late:.1f} seconds late.",
                        (late, 0.0, late, 0.8 + n / 60, "high"))
            else:
                episode("TVShows", show, season, n, "in_sync")
    episode("TVShows", "The Tin Orchard (2021)", 1, 4, "needs_attention", "drift",
            "The subtitles are 4.1 seconds early by the end.", (-2.0, -4.1, -4.1, 0.9, "high"))
    for n in range(5, 60):
        episode("TVShows", "The Tin Orchard (2021)", 1, n, "pending")
    for n in range(1, 41):
        if n in (12, 13, 14):
            episode("Anime", "Skyglass Couriers", None, n, "could_not_check", "no_subtitles",
                    "This episode has no subtitles.")
        else:
            episode("Anime", "Skyglass Couriers", None, n, "in_sync" if n < 20 else "pending")
    db.commit()
    return db
