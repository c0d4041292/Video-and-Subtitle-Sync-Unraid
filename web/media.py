"""The media browser: lists folders inside the mounted libraries and asks the checker to check one.

Media is only ever listed here, never opened. A check, or a search for another subtitle, is requested by
leaving a small file in the data folder, as described in the results format; the checker picks it up and deletes it.
"""
import json
import os
import threading
import time
import uuid

CONFIG_DIR = os.environ.get("CONFIG_DIR", "/config")
MAX_WAITING = 100
MAX_ARRIVALS = 5000
MAX_REPLACING = 10
CHECK_TYPES = ("full", "quick")

# The same rules as the checker, so that nothing is offered that it would ignore (tests compare them).
VIDEO = {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".ts", ".m2ts", ".wmv", ".webm"}
EXTRAS = {"extras", "featurettes", "trailers", "behind the scenes", "deleted scenes", "interviews", "scenes",
          "shorts", "other", "sample", "samples"}
EXTRA_END = ("-trailer", "-sample", "-featurette", "-behindthescenes", "-deleted", "-interview", "-scene",
             "-short", "-other", ".sample")


class BrowseError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def library_name(root):
    return "Movies" if root == "/movies" else os.path.basename(root) or root


def roots():
    skip = {x.strip().lower() for x in os.environ.get("SKIP_LIBRARIES", "").split(",") if x.strip()}
    paths = [p.rstrip("/") for p in os.environ.get("MEDIA_PATHS", "/movies").split(":") if p.strip("/")]
    return [p for p in paths if library_name(p).lower() not in skip]


def inside(path, root):
    return path == root or path.startswith(root + "/")


def allowed(path):
    """The library that holds this path. Refuses anything outside, also by way of a link."""
    if "\0" not in path and os.path.normpath(path) == path:
        for root in roots():
            if inside(path, root) and inside(os.path.realpath(path), os.path.realpath(root)):
                return root
    raise BrowseError(403, "That folder is not part of your media libraries.")


def is_video(name):
    stem, ext = os.path.splitext(name)
    return ext.lower() in VIDEO and not name.startswith(".") and not stem.lower().endswith(EXTRA_END)


def listing(path):
    if not path:
        return [{"name": library_name(p), "path": p, "folder": True, "library": True} for p in roots()]
    root = allowed(path)
    folders, videos = [], []
    try:
        with os.scandir(path) as found:
            for e in found:
                if e.name.startswith("."):
                    continue
                if e.is_symlink():
                    try:
                        allowed(e.path)
                    except BrowseError:
                        continue
                if e.is_dir():
                    if path == root or e.name.lower() not in EXTRAS:
                        folders.append(e.name)
                elif is_video(e.name):
                    videos.append(e.name)
    except (FileNotFoundError, NotADirectoryError):
        raise BrowseError(404, "This folder is no longer there.")
    except OSError as e:
        raise BrowseError(500, f"This folder could not be read ({e.strerror}).")
    return [{"name": n, "path": f"{path}/{n}", "folder": is_folder}
            for names, is_folder in ((folders, True), (videos, False)) for n in sorted(names, key=str.lower)]


def left(kind):
    """Requests of one kind that the checker has not picked up yet."""
    folder, out = os.path.join(CONFIG_DIR, kind), []
    try:
        names = os.listdir(folder)
    except FileNotFoundError:
        return out
    for n in names:
        if n.endswith(".json"):
            try:
                with open(os.path.join(folder, n), encoding="utf-8") as f:
                    d = json.load(f)
                d["path"]
                out.append(d)
            except (OSError, ValueError, KeyError, TypeError):
                pass                              # just picked up, or not ours
    return out


def save(target, content):
    """Write a small JSON file in one step, so that the checker never reads half of one."""
    draft = os.path.join(os.path.dirname(target), uuid.uuid4().hex + ".tmp")
    try:
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(draft, "x", encoding="utf-8") as f:
            json.dump(content, f)
        os.replace(draft, target)
    except OSError as e:
        raise BrowseError(500, f"That could not be saved ({e.strerror}).")


def leave(kind, request):
    # The time comes first in the name, so that the checker can take them in order.
    save(os.path.join(CONFIG_DIR, kind, f"{time.time_ns()}-{uuid.uuid4().hex[:8]}.json"), request)


def arrived(app, event, new, gone, moved):
    """Pass on what Radarr or Sonarr reported. Returns what is wrong, or None.

    Paths are only compared here: the checker looks at the disk, and ignores anything that is not in a library."""
    mounted = [p.rstrip("/") for p in os.environ.get("MEDIA_PATHS", "/movies").split(":") if p.strip("/")]
    paths = new + gone + [p for pair in moved for p in pair]
    strange = next((p for p in paths if not any(inside(os.path.normpath(p), m) for m in mounted)), None)
    if paths and not strange:
        folder = os.path.join(CONFIG_DIR, "arrivals")
        if os.path.isdir(folder) and len(os.listdir(folder)) >= MAX_ARRIVALS:
            raise BrowseError(503, "Too many messages are waiting.")
        leave("arrivals", {"app": app, "event": event, "new": new, "gone": gone, "moved": moved})
    problem = strange and f"It reported a video at {strange[:300]}, but this app has no such folder."
    with _settings_lock:
        save(os.path.join(CONFIG_DIR, "connections.json"),
             connections() | {app: {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "event": event, "problem": problem}})
    return problem


def connections():
    """When Radarr and Sonarr were last heard from: {app: {"at", "event", "problem"}}."""
    try:
        with open(os.path.join(CONFIG_DIR, "connections.json"), encoding="utf-8") as f:
            d = json.load(f)
        return {k: v for k, v in d.items() if isinstance(v, dict)}
    except (OSError, ValueError, AttributeError):
        return {}


def failures_at():
    """When the failures were last downloaded, or None."""
    try:
        with open(os.path.join(CONFIG_DIR, "failures-downloaded.json"), encoding="utf-8") as f:
            at = json.load(f)["at"]
        time.strptime(at, "%Y-%m-%dT%H:%M:%SZ")
        return at
    except (OSError, ValueError, KeyError, TypeError):
        return None


def failures_downloaded(at):
    save(os.path.join(CONFIG_DIR, "failures-downloaded.json"), {"at": at})


def waiting():
    return [d["path"] for d in left("requests")]


# What can be chosen on the page: name -> (default, whether a value is allowed).
MAX_AT_ONCE = 4


MAX_DOWNLOADS = 1000
TRIES = 3                     # downloads that one search can use, as in the checker


def whole(text, otherwise, least=1):
    try:
        return max(least, int(text))
    except (TypeError, ValueError):
        return otherwise


SCAN_ORDERS = ("path", "added_new", "added_old", "size_big", "size_small", "runtime_short", "runtime_long")
SETTINGS = {
    "default_check": (CHECK_TYPES[0], lambda v: v in CHECK_TYPES),
    "compact": (False, lambda v: isinstance(v, bool)),
    "theme": ("system", lambda v: v in ("system", "light", "dark")),
    "videos_at_once": (min(whole(os.environ.get("WORKERS"), 1), MAX_AT_ONCE), lambda v: type(v) is int and 1 <= v <= MAX_AT_ONCE),
    "scan_order": ("path", lambda v: v in SCAN_ORDERS),
    "fix_order": ("search_first", lambda v: v in ("search_first", "sync_first")),
    "find_missing": (False, lambda v: isinstance(v, bool)),
    "daily_downloads": (min(TRIES * whole(os.environ.get("AUTO_SEARCHES"), 0, 0), MAX_DOWNLOADS), lambda v: type(v) is int and 0 <= v <= MAX_DOWNLOADS),
}
_settings_lock = threading.Lock()


def saved_settings():
    try:
        with open(os.path.join(CONFIG_DIR, "settings.json"), encoding="utf-8") as f:
            chosen = json.load(f)
    except (OSError, ValueError):
        chosen = None
    if not isinstance(chosen, dict):
        return {}
    searches = chosen.get("auto_searches")        # from before downloads were counted instead
    if type(searches) is int and searches >= 0:
        chosen = {"daily_downloads": min(TRIES * searches, MAX_DOWNLOADS), **chosen}
    return {k: v for k, v in chosen.items() if k in SETTINGS and SETTINGS[k][1](v)}


def settings():
    """What the person chose on the page. Anything missing or unusable falls back to the default."""
    return {k: default for k, (default, _) in SETTINGS.items()} | saved_settings()


def change_setting(name, value):
    """Only what was chosen here is saved, so that the rest can still come from the install command."""
    if not isinstance(name, str) or name not in SETTINGS or not SETTINGS[name][1](value):
        raise BrowseError(400, "That is not something that can be chosen here.")
    with _settings_lock:
        save(os.path.join(CONFIG_DIR, "settings.json"), saved_settings() | {name: value})


def request_check(path, check_type):
    if not isinstance(path, str) or not path:
        raise BrowseError(400, "No file or folder was given.")
    if check_type not in CHECK_TYPES:
        raise BrowseError(400, "That is not a kind of check.")
    allowed(path)
    if not os.path.isdir(path) and not (is_video(os.path.basename(path)) and os.path.isfile(path)):
        raise BrowseError(404, "That file or folder is no longer there.")
    queue = left("requests")
    if any(d["path"] == path and d.get("type") == check_type for d in queue):
        return
    if len(queue) >= MAX_WAITING:
        raise BrowseError(429, "Too many checks are already waiting. Try again once some have started.")
    leave("requests", {"path": path, "type": check_type})


# ---- Having Bazarr find another subtitle, or save or delete one ----

_replace_lock = threading.Lock()


def can_replace():
    """Whether Bazarr was set up. Its address and key are never sent to the page."""
    return bool(os.environ.get("BAZARR_URL")) and os.path.exists(os.path.join(CONFIG_DIR, "bazarr-key"))


def request_replacement(path, sub_path, action, subtitle, active, offer):
    """subtitle: its row in the results, or None. active: videos the checker is already doing this for.
    offer: 'sync' or 'delete' if the page offers that for this subtitle, else None."""
    if action not in ("search", "find", "sync", "delete"):
        raise BrowseError(400, "That is not something this page can do.")
    if not isinstance(path, str) or not isinstance(sub_path, str) or not path or bool(sub_path) == (action == "find"):
        raise BrowseError(400, "No subtitle was given.")
    allowed(path)
    if sub_path:
        allowed(sub_path)
    if not can_replace():
        raise BrowseError(409, "Bazarr has not been set up yet.")
    if action == "find":
        if not subtitle:
            raise BrowseError(409, "This video has subtitles by now, or was not checked yet. Reload the page.")
    elif not subtitle or subtitle["forced"] or not sub_path.lower().endswith(".srt"):
        raise BrowseError(404, "That subtitle is not in the results, or cannot be replaced.")
    if subtitle["recheck"]:
        raise BrowseError(409, "This video is waiting to be checked again after an update. Its subtitles can be changed after that.")
    if subtitle["status"] == "in_sync":
        raise BrowseError(409, "That subtitle is in sync, so it will not be changed.")
    if action in ("sync", "delete") and action != offer:
        raise BrowseError(409, "That is not possible for this subtitle right now. Reload the page.")
    with _replace_lock:                           # so that two quick presses count once
        busy = set(active) | {d["path"] for d in left("replace-requests")}
        if path in busy:
            return
        if len(busy) >= MAX_REPLACING:
            raise BrowseError(429, "Too many subtitles are already waiting. Try again once some have finished.")
        leave("replace-requests", {"path": path, "sub_path": sub_path, "action": action})
