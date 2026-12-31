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


def waiting():
    return [d["path"] for d in left("requests")]


THEMES = ("system", "light", "dark")


def settings():
    """What the person chose on the page. Anything missing or unreadable falls back to the default."""
    try:
        with open(os.path.join(CONFIG_DIR, "settings.json"), encoding="utf-8") as f:
            chosen = json.load(f)
        kind, compact, theme = (chosen.get(k) for k in ("default_check", "compact", "theme"))
    except (OSError, ValueError, AttributeError):
        kind = compact = theme = None
    return {"default_check": kind if kind in CHECK_TYPES else CHECK_TYPES[0], "compact": compact is True,
            "theme": theme if theme in THEMES else THEMES[0]}


def change_settings(default_check, compact, theme):
    if default_check not in CHECK_TYPES:
        raise BrowseError(400, "That is not a kind of check.")
    if not isinstance(compact, bool):
        raise BrowseError(400, "Compact lists can only be on or off.")
    if theme not in THEMES:
        raise BrowseError(400, "Colors can only be system, light or dark.")
    save(os.path.join(CONFIG_DIR, "settings.json"), {"default_check": default_check, "compact": compact, "theme": theme})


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
    if action not in ("search", "sync", "delete"):
        raise BrowseError(400, "That is not something this page can do.")
    if not isinstance(path, str) or not isinstance(sub_path, str) or not path or not sub_path:
        raise BrowseError(400, "No subtitle was given.")
    allowed(path)
    allowed(sub_path)
    if not can_replace():
        raise BrowseError(409, "Bazarr has not been set up yet.")
    if not subtitle or subtitle["forced"] or not sub_path.lower().endswith(".srt"):
        raise BrowseError(404, "That subtitle is not in the results, or cannot be replaced.")
    if subtitle["status"] == "in_sync":
        raise BrowseError(409, "That subtitle is in sync, so it will not be changed.")
    if action != "search" and action != offer:
        raise BrowseError(409, "That is not possible for this subtitle right now. Reload the page.")
    with _replace_lock:                           # so that two quick presses count once
        busy = set(active) | {d["path"] for d in left("replace-requests")}
        if path in busy:
            return
        if len(busy) >= MAX_REPLACING:
            raise BrowseError(429, "Too many subtitles are already waiting. Try again once some have finished.")
        leave("replace-requests", {"path": path, "sub_path": sub_path, "action": action})
