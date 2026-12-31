"""What Radarr and Sonarr report: videos that came in, were renamed, or are gone.

The page leaves their messages in the data folder. A message only says where to look: what is on the disk decides.
A new video is checked, ahead of the scan, once it and its subtitles have stayed the same for a while, because Tdarr
may still convert it and Bazarr may still be fetching a subtitle. It is looked at again for two weeks, less and less
often, and checked again after every change."""
import json
import logging
import os
import time

from . import config, saved

log = logging.getLogger("subsync")
FOLDER = os.path.join(config.CONFIG_DIR, "arrivals")
WATCH_S = 14 * 86400
GONE_S = 3600                 # a deleted folder can take a while to empty
BUSY_S = 60                   # until the next look while the video is being checked or its subtitle is worked on


class Arrivals:
    """root_of, look, accept and is_video come from the scanner."""

    def __init__(self, store, stop, root_of, look, accept, is_video):
        self.store, self.stop = store, stop
        self.root_of, self.details, self.accept, self.is_video = root_of, look, accept, is_video

    def run(self):
        while not self.stop.wait(2):
            try:
                self.take_in()
                for r in self.store.arrivals_due(time.time()):
                    if self.stop.is_set():
                        return
                    self.one(r)
            except Exception:                     # a full disk, for example
                log.exception("Trouble with what Radarr or Sonarr reported")

    def take_in(self):
        try:
            names = sorted(n for n in os.listdir(FOLDER) if n.endswith(".json"))
        except FileNotFoundError:
            return
        for n in names:
            f = os.path.join(FOLDER, n)
            try:
                with open(f, encoding="utf-8") as h:
                    d = json.load(h)
                new, gone, moved = ([os.path.normpath(p) for p in d["new"]], [os.path.normpath(p) for p in d["gone"]],
                                    [(os.path.normpath(a), os.path.normpath(b)) for a, b in d["moved"]])
                log.info("%s: %s, %d new, %d gone, %d renamed", d["app"], d["event"], len(new), len(gone), len(moved))
                for a, b in moved:
                    self.move(a, b)
                t = time.time()
                self.store.add_arrivals([(p, d["app"], 0) for p in new + [b for _, b in moved]]
                                        + [(p, d["app"], 1) for p in gone + [a for a, _ in moved] if p not in new], t)
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                log.warning("A message from Radarr or Sonarr could not be read")
            os.unlink(f)

    def mounted(self, path):
        """The library that this belongs to, unless it looks empty, which probably means that it is not mounted."""
        root = self.root_of(path)
        try:
            return root if root and os.listdir(root) else None
        except OSError:
            return None

    def move(self, old, new):
        """The same video under another name keeps its result."""
        if self.root_of(old) and self.root_of(new) and os.path.isfile(new) and not os.path.exists(old):
            try:
                if self.store.move(old, new, self.details(new)):
                    saved.move(old, new)
            except OSError:
                pass

    def one(self, r):
        path, t = r["path"], time.time()
        age = t - r["seen_at"]
        if r["gone"]:
            if not self.root_of(path) or self.mounted(path) and not self.store.forget(path) or age > GONE_S:
                return self.store.drop_arrival(path)
            return self.store.update_arrival(path, next_at=t + max(10, age))
        if not self.root_of(path) or age > WATCH_S:           # a skipped library, for example
            return self.store.drop_arrival(path)
        later = t + min(max(config.SETTLE_S, age / 10), 6 * 3600)
        try:
            if not os.path.isfile(path):
                other = self.converted(path)
                if self.mounted(path):
                    self.store.forget(path)
                if not other:
                    return self.store.update_arrival(path, next_at=later)
                self.store.rename_arrival(path, other)
                path = other
            found = self.details(path)
        except OSError:                                       # changing right now
            return self.store.update_arrival(path, next_at=t + BUSY_S)
        signature = json.dumps(found[1:])
        if signature != r["signature"]:
            return self.store.update_arrival(path, signature=signature, changed_at=t, next_at=t + config.SETTLE_S)
        state = self.store.standing(path, found)
        if state == "busy":
            return self.store.update_arrival(path, next_at=t + BUSY_S)
        if state == "changed" and (problem := self.accept(path)):
            log.info("Not checked: %s", problem)
        self.store.update_arrival(path, settled=1, next_at=later)

    def converted(self, path):
        """The same video as another type of file: Tdarr can turn an .mp4 into an .mkv."""
        folder, stem = os.path.dirname(path), os.path.splitext(os.path.basename(path))[0]
        names = sorted(os.listdir(folder)) if os.path.isdir(folder) else []
        return next((os.path.join(folder, n) for n in names if os.path.splitext(n)[0] == stem and self.is_video(n)), None)
