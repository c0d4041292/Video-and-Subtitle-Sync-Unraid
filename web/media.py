"""The media browser: lists folders inside the mounted libraries and asks the checker to check one.

Media is only ever listed here, never opened. A check is requested by leaving a small file in the
data folder, as described in the results format; the checker picks it up and deletes it.
"""
import json
import os
import uuid

CONFIG_DIR = os.environ.get("CONFIG_DIR", "/config")
MAX_WAITING = 100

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


def requests_folder():
    return os.path.join(CONFIG_DIR, "requests")


def waiting():
    """Paths asked for that the checker has not picked up yet."""
    out = []
    try:
        names = os.listdir(requests_folder())
    except FileNotFoundError:
        return out
    for n in names:
        if n.endswith(".json"):
            try:
                with open(os.path.join(requests_folder(), n), encoding="utf-8") as f:
                    out.append(json.load(f)["path"])
            except (OSError, ValueError, KeyError, TypeError):
                pass                              # just picked up, or not ours
    return out


def request_check(path):
    if not isinstance(path, str) or not path:
        raise BrowseError(400, "No file or folder was given.")
    allowed(path)
    if not os.path.isdir(path) and not (is_video(os.path.basename(path)) and os.path.isfile(path)):
        raise BrowseError(404, "That file or folder is no longer there.")
    queue = waiting()
    if path in queue:
        return
    if len(queue) >= MAX_WAITING:
        raise BrowseError(429, "Too many checks are already waiting. Try again once some have started.")
    try:
        os.makedirs(requests_folder(), exist_ok=True)
        target = os.path.join(requests_folder(), uuid.uuid4().hex)
        with open(target + ".tmp", "x", encoding="utf-8") as f:
            json.dump({"path": path}, f)
        os.rename(target + ".tmp", target + ".json")
    except OSError as e:
        raise BrowseError(500, f"The request could not be saved ({e.strerror}).")
