"""python -m subsync            scan forever (what the container runs)
python -m subsync check FILE  check one video and print the result, saving nothing
python -m subsync trial NAME...  limit scans to about 20 random videos plus the names given"""
import json
import logging
import os
import random
import signal
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

from . import config
from .check import check, externals, signature
from .names import describe
from .store import Store, now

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


def list_movies():
    """Returns ({path: details}, folders that could not be trusted, message)."""
    found, bad, only = {}, [], wanted()
    for root in config.MEDIA_PATHS:
        errors, videos_seen = [], 0
        for d, dirs, names in os.walk(root, onerror=errors.append):
            # At the top level a name like "Extras" is a show, not bonus material.
            dirs[:] = sorted(x for x in dirs if not x.startswith(".") and (d == root or x.lower() not in EXTRAS))
            videos = [n for n in sorted(names) if os.path.splitext(n)[1].lower() in VIDEO and not n.startswith(".")
                      and not os.path.splitext(n)[0].lower().endswith(EXTRA_END)]
            videos_seen += len(videos)
            for n in videos:
                p = os.path.join(d, n)
                if only is not None and not any(x in p.lower() for x in only):
                    continue
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                if time.time() - st.st_mtime < config.SETTLE_S:
                    continue                      # may still be copying; the next scan takes it
                sig = signature(externals(p, len(videos) == 1))
                found[p] = (describe(p, root), st.st_size, st.st_mtime, sig)
        if errors or not videos_seen:
            bad.append(root)
    msg = None
    if bad:
        msg = "No videos could be read in " + ", ".join(bad) + ". Check the media folder setting."
    return found, bad, msg


def trial(names):
    """Write only.txt: random picks from every media folder, each from a different movie or show, plus names."""
    target = os.path.join(config.CONFIG_DIR, "only.txt")
    lines = []
    if not wanted():
        share = -(-20 // len(config.MEDIA_PATHS))
        for root in config.MEDIA_PATHS:
            dirs = [e.path for e in os.scandir(root) if e.is_dir()] if os.path.isdir(root) else []
            random.shuffle(dirs)
            picked = 0
            for d in dirs:
                videos = [os.path.join(a, n) for a, sub, names_ in os.walk(d) for n in names_
                          if os.path.splitext(n)[1].lower() in VIDEO
                          and os.path.basename(a).lower() not in EXTRAS
                          and not os.path.splitext(n)[0].lower().endswith(EXTRA_END)]
                if videos:
                    lines.append(random.choice(videos))
                    picked += 1
                if picked == share:
                    break
    with open(target, "a", encoding="utf-8") as f:
        f.writelines(x + "\n" for x in lines + names)
    print(open(target, encoding="utf-8").read(), end="")
    print("Restart the container to scan only these. Delete only.txt and restart to scan everything.")


def one(store, fid, path):
    if stop.is_set():
        return
    store.start(fid)
    t = time.time()
    try:
        folder = os.path.dirname(path)
        alone = sum(os.path.splitext(n)[1].lower() in VIDEO for n in os.listdir(folder)) == 1
        cols, rows = check(path, externals(path, alone))
    except Exception as e:                        # one bad file must not end the scan
        if stop.is_set():
            return                                # shutting down; it stays unfinished and is retried
        log.exception("Could not check %s", path)
        cols, rows = dict(duration_s=None, status="could_not_check", reason="read_error",
                          message=f"The file could not be read: {str(e)[:200]}"), []
    store.finish(fid, cols, rows)
    log.info("%s: %s %s (%.0f s)", os.path.basename(path), cols["status"], cols["message"] or "", time.time() - t)


def scan(store):
    store.scan(state="listing", started_at=now(), finished_at=None, next_scan_at=None, message=None)
    found, bad, msg = list_movies()
    if msg:
        log.warning(msg)
    # A folder that looks empty is probably not mounted, so its earlier results are kept.
    store.sync_list(found, lambda p: any(p.startswith(b.rstrip("/") + "/") for b in bad))
    todo = [r for r in store.pending() if r["path"] in found]
    log.info("%d videos found, %d to check, %d at a time", len(found), len(todo), config.WORKERS)
    store.scan(state="checking", message=msg)
    with ThreadPoolExecutor(config.WORKERS) as ex:
        list(ex.map(lambda r: one(store, r["id"], r["path"]), todo))


def main():
    logging.basicConfig(level="INFO", format="%(asctime)s %(message)s")
    if sys.argv[1:2] == ["check"] and len(sys.argv) == 3:
        path = os.path.abspath(sys.argv[2])
        cols, rows = check(path, externals(path, False))
        print(json.dumps(dict(cols, subtitles=rows), indent=2))
        return
    if sys.argv[1:2] == ["trial"]:
        return trial(sys.argv[2:])
    if len(sys.argv) > 1:
        raise SystemExit(__doc__)
    for s in (signal.SIGTERM, signal.SIGINT):
        signal.signal(s, lambda *_: stop.set())
    store = Store(config.CONFIG_DIR)

    def beat():
        while not stop.wait(30):
            store.scan()
    threading.Thread(target=beat, daemon=True).start()

    def loop():
        while not stop.is_set():
            scan(store)
            again = config.SCAN_INTERVAL_H * 3600
            store.scan(state="idle", finished_at=now(), next_scan_at=now(timedelta(seconds=again)) if again else None)
            log.info("Scan finished")
            stop.wait(again or None)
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
