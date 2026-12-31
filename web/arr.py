"""Reads the messages that Radarr and Sonarr send to a webhook. Only where to look is taken from them."""
PATH = "/api/webhook"
MAX_BYTES = 16 * 1024 * 1024  # renaming a long show sends one large message


def _dict(x):
    return x if isinstance(x, dict) else {}


def _list(x):
    return [d for d in x if isinstance(d, dict)] if isinstance(x, list) else []


def _full(path):
    return path if isinstance(path, str) and path.startswith("/") and "\0" not in path else None


def read_message(body):
    """Returns (app, event, new, gone, moved), or None if it is not from either app. new and gone are lists of paths, and
    moved is a list of (old, new)."""
    body = _dict(body)
    app = "radarr" if _dict(body.get("movie")) else "sonarr" if _dict(body.get("series")) else None
    event = body.get("eventType")
    if not app or not isinstance(event, str):
        return None
    owner = _dict(body.get("movie") or body.get("series"))
    folder = _full(owner.get("folderPath")) or _full(owner.get("path"))

    def where(f):
        relative = f.get("relativePath")
        return _full(f.get("path")) or (_full(f"{folder}/{relative}") if folder and isinstance(relative, str) and relative else None)

    files = [where(f) for f in _list([body.get("movieFile"), body.get("episodeFile")]) + _list(body.get("episodeFiles"))]
    kind, new, gone, moved = event.lower(), [], [], []
    if kind == "download":
        new = files
        gone = [where(f) for f in _list(body.get("deletedFiles"))]
    elif kind == "rename":
        for f in _list(body.get("renamedMovieFiles")) + _list(body.get("renamedEpisodeFiles")):
            old, now = _full(f.get("previousPath")), where(f)
            if old and now and old != now:
                moved.append((old, now))
            else:
                new.append(now)
    elif kind in ("moviefiledelete", "episodefiledelete"):
        gone = files
    elif kind in ("moviedelete", "seriesdelete"):
        gone = [folder]
    new = list(dict.fromkeys(p for p in new if p))
    return app, event[:40], new, [p for p in dict.fromkeys(gone) if p and p not in new], moved
