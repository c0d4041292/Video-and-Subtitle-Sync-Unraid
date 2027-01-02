"""python -m subsync            scan forever (what the container runs)
python -m subsync check FILE  check one video and print the result, saving nothing
python -m subsync trial [--size N] NAME...  limit scans to 20 random videos plus the names given;
                              with --size, make a new list of N videos that have no result yet
python -m subsync bazarr-check  try the address and key for Bazarr"""
import argparse
import json
import logging
import os
import random
import signal
import sys
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import timedelta

from . import bazarr, config, disks, media
from .arrivals import Arrivals
from .check import check, externals, signature
from .names import describe
from .replace import Replacer
from .store import ORDERS, Store, known_paths, now

log = logging.getLogger("subsync")
VIDEO = {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".ts", ".m2ts", ".wmv", ".webm"}
EXTRAS = {"extras", "featurettes", "trailers", "behind the scenes", "deleted scenes", "interviews", "scenes",
          "shorts", "other", "sample", "samples"}
EXTRA_END = ("-trailer", "-sample", "-featurette", "-behindthescenes", "-deleted", "-interview", "-scene",
             "-short", "-other", ".sample")
stop = threading.Event()


def wanted():
    """Lines of only.txt, if the person made one: check just the videos whose path contains a line."""
    try:
        with open(os.path.join(config.CONFIG_DIR, "only.txt"), encoding="utf-8-sig") as f:
            return [x.strip().lower() for x in f if x.strip()]
    except FileNotFoundError:
        return None


def is_video(name):
    stem, ext = os.path.splitext(name)
    return ext.lower() in VIDEO and not name.startswith(".") and not stem.lower().endswith(EXTRA_END)


def roots():
    return [r for r in config.MEDIA_PATHS if os.path.basename(r.rstrip("/")).lower() not in config.SKIP_LIBRARIES]


def walk(top, root, errors):
    """Yields (path, whether it is the only video in its folder)."""
    for d, dirs, names in os.walk(top, onerror=errors.append):
        # At the top level a name like "Extras" is a show, not bonus material.
        dirs[:] = sorted(x for x in dirs if not x.startswith(".") and (d == root or x.lower() not in EXTRAS))
        videos = [n for n in sorted(names) if is_video(n)]
        for n in videos:
            yield os.path.join(d, n), len(videos) == 1


def details(path, root, alone):
    st = os.stat(path)
    return describe(path, root), st.st_size, st.st_mtime, signature(externals(path, alone))


def look(path):
    folder = os.path.dirname(path)
    return details(path, root_of(path), sum(is_video(n) for n in os.listdir(folder)) == 1)


def list_videos(known=()):
    """known: videos with a result, which stay included when only.txt limits the scan, so that changes are noticed.

    Returns ({path: details}, every video seen, folders that could not be trusted, message)."""
    found, seen, bad, only = {}, set(), [], wanted()
    for root in roots():
        errors, before = [], len(seen)
        for p, alone in walk(root, root, errors):
            seen.add(p)
            if only is not None and p not in known and not any(x in p.lower() for x in only):
                continue
            try:
                d = details(p, root, alone)
            except OSError:
                continue
            if time.time() - d[2] >= config.SETTLE_S:       # newer ones may still be copying; the next scan takes them
                found[p] = d
        if errors or len(seen) == before:
            bad.append(root)
    msg = None
    if bad:
        msg = "No videos could be read in " + ", ".join(bad) + ". Check the media folder setting."
    return found, seen, bad, msg


def trial(names, size=None):
    """Write only.txt: random picks spread over the media folders, each from a different movie or show, plus names.

    With a size, a new list is made from videos that have no result yet. Without one, an existing list is kept."""
    target = os.path.join(config.CONFIG_DIR, "only.txt")
    fresh, lines = size is not None, []
    if fresh or not wanted():
        size = size or 20
        done = known_paths(config.CONFIG_DIR) if fresh else set()
        picks = [picker(root, done) for root in roots()]
        while picks and len(lines) < size:        # one from each folder in turn, until enough or none are left
            for p in list(picks):
                got = next(p, None)
                if got is None:
                    picks.remove(p)
                elif len(lines) < size:
                    lines.append(got)
    with open(target, "w" if fresh else "a", encoding="utf-8") as f:
        f.writelines(x + "\n" for x in lines + names)
    print(open(target, encoding="utf-8").read(), end="")
    print("Restart the container to scan only these. Delete only.txt and restart to scan everything.")


def picker(root, done):
    dirs = [e.path for e in os.scandir(root) if e.is_dir()] if os.path.isdir(root) else []
    random.shuffle(dirs)
    for d in dirs:
        videos = [p for p, _ in walk(d, root, []) if p not in done]
        if videos:
            yield random.choice(videos)


def reporter(store, fid):
    last = 0.0

    def report(duration, fraction, kind, why=None, compared=None):
        nonlocal last
        # Often enough to see it move, seldom enough not to keep the disk busy. The first and last always count.
        if time.time() - last >= 2 or fraction is None or fraction == 1.0 and not compared:
            last = time.time()
            store.progress(fid, duration, fraction, kind, why, compared)
    return report


def default_check():
    return "quick" if config.setting("default_check") == "quick" else "full"


def at_once():
    """How many videos to check at the same time. The settings page wins over WORKERS from the installer."""
    n = config.setting("videos_at_once")
    return min(n, config.MAX_WORKERS) if type(n) is int and n >= 1 else config.WORKERS


def scan_order():
    chosen = config.setting("scan_order")
    return chosen if isinstance(chosen, str) and chosen in ORDERS else "path"


def runtimes(store, missing):
    """For the orders by runtime: look up those of waiting videos, folder by folder, from the start of each file.

    missing: videos that were not there, so that they are not tried over and over. Videos are checked meanwhile."""
    got, saved = {}, time.time()
    for p in store.without_runtime() if scan_order().startswith("runtime") else ():
        if stop.is_set() or not scan_order().startswith("runtime"):
            break
        if p in missing:
            continue
        try:
            got[p] = media.runtime(p)
        except OSError:
            missing.add(p)
        if time.time() - saved > 5:
            store.set_runtimes(got)
            got, saved = {}, time.time()
    store.set_runtimes(got)


def one(store, fid, path, kind="full"):
    t = time.time()
    try:
        folder = os.path.dirname(path)
        alone = sum(is_video(n) for n in os.listdir(folder)) == 1
        cols, rows = check(path, externals(path, alone), reporter(store, fid), kind == "quick")
    except Exception as e:                        # one bad file must not end the scan
        if stop.is_set():
            return                                # shutting down; it stays unfinished and is retried
        root = root_of(path)
        if not os.path.exists(path) and root and os.path.isdir(root) and os.listdir(root):
            log.info("Gone since it was found, so taken off the list: %s", path)
            store.drop(lambda r: r["id"] == fid)  # replaced by another version, for example; the next scan finds that
            return
        log.exception("Could not check %s", path)
        cols, rows = dict(duration_s=None, status="could_not_check", reason="read_error",
                          message=f"The file could not be read: {str(e)[:200]}"), []
    store.finish(fid, cols, rows)
    log.info("%s: %s %s (%s, %.0f s)", os.path.basename(path), cols["status"], cols["message"] or "",
             cols.get("check_type", "full"), time.time() - t)


def work(store, scanning):
    """Check everything that is waiting. Requests that arrive meanwhile are taken next.

    When fewer videos at once are chosen meanwhile, the ones that are running are finished first. Several at once
    are always on different disks, so fewer run while the waiting videos are on fewer disks."""
    running = {}                                  # and the disk that each one reads from
    with ThreadPoolExecutor(config.MAX_WORKERS) as ex:
        while True:
            while len(running) < at_once() and not stop.is_set():
                busy = {d for d in running.values() if d}
                r = store.take(scanning, default_check(), scan_order(), (lambda rows: disks.pick(rows, busy)) if busy else None)
                if not r:
                    break
                disk = disks.disk_of(r["path"], fresh=True)
                if disk:
                    log.info("Checking %s on %s", os.path.basename(r["path"]), disk)
                running[ex.submit(one, store, r["id"], r["path"], r["check_type"])] = disk
            if not running:
                return
            for f in wait(running, timeout=2, return_when=FIRST_COMPLETED).done:
                del running[f]
                f.result()


def scan(store):
    store.scan(state="listing", started_at=now(), finished_at=None, next_scan_at=None, message=None)
    found, seen, bad, msg = list_videos(known_paths(config.CONFIG_DIR))
    if msg:
        log.warning(msg)
    store.add(found)
    active = tuple(r.rstrip("/") + "/" for r in roots())
    # A folder that looks empty is probably not mounted, so its earlier results are kept.
    unsure = tuple(b.rstrip("/") + "/" for b in bad)

    def gone(r):
        p = r["path"]
        if not p.startswith(active):
            return True
        if p.startswith(unsure) or r["requested_at"]:
            return False
        # One that Radarr or Sonarr reported while the folders were being listed is there all the same.
        return p not in seen and not os.path.isfile(p) or p not in found and r["checked_at"] is None
    store.drop(gone)
    log.info("%d videos found, %d to check, %d at a time", len(found), store.pending(), at_once())
    store.scan(state="checking", message=msg)
    work(store, True)


def requests(store):
    """Take in "check this now" files from the status page. Returns True if there was one."""
    folder, got = os.path.join(config.CONFIG_DIR, "requests"), False
    try:
        names = sorted(n for n in os.listdir(folder) if n.endswith(".json"))
    except FileNotFoundError:
        return False
    for n in names:
        f = os.path.join(folder, n)
        try:
            with open(f, encoding="utf-8") as h:
                asked = json.load(h)
            path, kind = os.path.normpath(asked["path"]), asked.get("type")
            problem = accept(store, path, kind if kind in ("quick", "full") else None)
        except (OSError, ValueError, KeyError, TypeError) as e:
            path, problem = n, f"A check request could not be read: {type(e).__name__}."
        log.info("Requested: %s %s", path, problem or "")
        store.request_note(problem)
        os.unlink(f)
        got = True
    return got


def root_of(path):
    return next((r for r in roots() if (path + "/").startswith(r.rstrip("/") + "/")), None)


def accept(store, path, kind=None):
    """kind: 'quick', 'full' or None for the default. Returns what is wrong, or None."""
    root = root_of(path)
    real = os.path.realpath(path)
    if root is None or not (real + "/").startswith(os.path.realpath(root).rstrip("/") + "/"):
        return f"{path} is not in a media folder that is being checked."
    if os.path.isfile(path):
        folder = os.path.dirname(path)
        videos = [(path, sum(is_video(n) for n in os.listdir(folder)) == 1)] if is_video(path) else []
    else:
        videos = list(walk(path, root, []))
    found = {}
    for p, alone in videos:
        try:
            found[p] = details(p, root, alone)
        except OSError:
            continue
    if not found:
        return f"No videos to check were found in {path}."
    store.add(found)
    store.request(found, kind or default_check())


def main():
    logging.basicConfig(level="INFO", format="%(asctime)s %(message)s")
    if sys.argv[1:2] == ["check"] and len(sys.argv) == 3:
        path = os.path.abspath(sys.argv[2])
        cols, rows = check(path, externals(path, False))
        print(json.dumps(dict(cols, subtitles=rows), indent=2))
        return
    if sys.argv[1:2] == ["trial"]:
        args = argparse.ArgumentParser(prog="subsync trial")
        args.add_argument("--size", type=int)
        args.add_argument("names", nargs="*")
        args = args.parse_args(sys.argv[2:])
        return trial(args.names, args.size)
    if sys.argv[1:] == ["bazarr-check"]:
        return bazarr.check_setup()
    if len(sys.argv) > 1:
        raise SystemExit(__doc__)
    for s in (signal.SIGTERM, signal.SIGINT):
        signal.signal(s, lambda *_: stop.set())
    store = Store(config.CONFIG_DIR)

    def beat():
        while not stop.wait(30):
            store.scan()
    threading.Thread(target=beat, daemon=True).start()

    def watch():
        while not stop.wait(2):
            try:
                requests(store)
            except Exception:                     # a full disk, for example; try again shortly
                log.exception("Could not take in check requests")
    threading.Thread(target=watch, daemon=True).start()
    threading.Thread(target=Replacer(store, stop, root_of, lambda p: accept(store, p), look).run, daemon=True).start()
    threading.Thread(target=Arrivals(store, stop, root_of, look, lambda p: accept(store, p), is_video).run, daemon=True).start()

    def lengths():
        missing = set()
        while not stop.wait(5):
            try:
                runtimes(store, missing)
            except Exception:
                log.exception("Could not look up runtimes")
    threading.Thread(target=lengths, daemon=True).start()

    def loop():
        while not stop.is_set():
            scan(store)
            again = config.SCAN_INTERVAL_H * 3600
            due = time.time() + again if again else float("inf")
            done = dict(state="idle", next_scan_at=now(timedelta(seconds=again)) if again else None)
            store.scan(finished_at=now(), **done)
            log.info("Scan finished")
            while time.time() < due and not stop.wait(2):
                if store.requested():
                    store.scan(state="checking")
                    work(store, False)
                    store.scan(**done)
    worker = threading.Thread(target=loop, daemon=True)
    worker.start()
    while worker.is_alive() and not stop.wait(1):
        pass
    if not stop.is_set():
        raise SystemExit("The scan stopped unexpectedly; see the log above.")
    log.info("Stopping")
    os._exit(0)                                   # unfinished movies are picked up again at the next start


if __name__ == "__main__":
    main()
