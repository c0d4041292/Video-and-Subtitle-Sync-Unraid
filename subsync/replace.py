"""Work on one subtitle at a time: have Bazarr find another one, or a first one, retime it, or delete it.

Searching happens by itself, one video right after the other until the daily number of downloads is used, and after a
button press. When a search ends without a subtitle that is
in sync, retiming the one that is there comes next. The settings page can turn that around: then a subtitle is retimed
first, and searched for only if that did not work. Deleting only happens after a button press. Media is mounted
read-only here, so Bazarr makes every change. The old subtitle is copied to the data folder first, and unless the result
is better, that copy is uploaded to Bazarr, which puts it back."""
import errno
import hashlib
import json
import logging
import os
import shutil
import tempfile
import time
from datetime import datetime, timedelta

from . import bazarr, config, media, saved
from .bazarr import BazarrError, VideoError
from .check import _ext_tags, externals, judge, stamp, whole
from .retime import retime
from .store import now

log = logging.getLogger("subsync")
TRIES = 3                     # subtitles to try per search; the settings page mentions this
MAX_DOWNLOADS = 1000          # a day
AGAIN_DAYS = 7                # until a video that Bazarr could not work on is tried by itself again
FIND_AGAIN_DAYS = 30          # until a video without subtitles is searched for by itself again, if nothing was found
AUTO_RETRIES = 3              # for a video whose automatic search ran into trouble
AUTO_PAUSE_S, MAX_PAUSE_S = 15 * 60, 12 * 3600    # after trouble with Bazarr or its sites; doubles each time in a row
RETRY_S = 60                  # between attempts to put a subtitle back
FOLDER = os.path.join(config.CONFIG_DIR, "replace-requests")
COPIES = os.path.join(config.CONFIG_DIR, "replaced")


class Stopping(Exception):
    pass


class Refused(Exception):
    """Nothing was changed, and this is why."""


class Replacer:
    """Works through button presses, one at a time. root_of, recheck and look come from the scanner."""

    def __init__(self, store, stop, root_of, recheck, look):
        self.store, self.stop, self.root_of, self.recheck = store, stop, root_of, recheck
        self.look = look
        self.auto_after, self.look_at, self.known, self.troubles = 0.0, float("-inf"), {}, 0
        self.sync_after = 0.0

    def run(self):
        while r := self.store.replacement("working"):       # cut short by a restart
            state = "restoring" if r["undo"] else "waiting"
            self.store.update_replacement(r["id"], state=state)
        waited = RETRY_S
        while not self.stop.wait(2):
            waited += 2
            try:
                self.take_in()
                if waited >= RETRY_S and (r := self.store.replacement("restoring")):
                    waited = 0
                    self.put_back(r, "This was interrupted.")
                elif r := self.store.replacement("waiting"):
                    self.one(r)
                elif time.monotonic() >= self.look_at:
                    self.look_at = time.monotonic() + 30
                    wait = self.automatic()
                    self.look_at = min(self.look_at, time.monotonic() + (wait or 30))
            except Stopping:
                return
            except Exception:                               # a full disk, for example
                log.exception("Trouble with a subtitle replacement")

    def pause(self, seconds):
        if self.stop.wait(seconds):
            raise Stopping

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
                action = d.get("action", "search")
                if action not in ACTIONS or not self.store.add_replacement(
                        os.path.normpath(d["path"]), d["sub_path"] and os.path.normpath(d["sub_path"]), action):
                    log.info("A replacement request was not needed or not possible: %s", d["path"])
            except (OSError, ValueError, KeyError, TypeError):
                log.warning("A replacement request could not be read")
            os.unlink(f)

    def automatic(self):
        """Start the next automatic search, if it is time for one, or a sync if those come first. Syncs need no download, so
        they are not limited. Returns the seconds until there may be more to do, if known."""
        limit, used = daily_downloads(), self.store.downloads(now(timedelta(days=-1)))
        count = sum(n for _, n in used)
        if not limit or not bazarr.connect():
            return self.store.auto_state(0, None, count)
        # One bad video must not hold up the rest.
        flagged = sorted(((troubled(before), n, r, before) for n, (r, before) in enumerate(self.store.flagged())), key=lambda x: x[:2])
        flagged = [(r, before) for bad, _, r, before in flagged if bad < AUTO_RETRIES]
        syncs = [r for r, before in flagged if self.can_sync(r, before)] if sync_first() else []
        first = {r["sub_path"] for r in syncs}
        todo = [(r, "search") for r, before in flagged if r["sub_path"] not in first and self.is_new(r, before)]
        if config.setting("find_missing") is True:          # after the ones that are out of sync
            todo += [(r, "find") for r, before in self.store.without_subtitles() if can_find(before)]
        # A search starts only if all the downloads it may need are left, so that it never goes over the limit.
        need = min(TRIES, limit) if todo and todo[0][1] == "search" else 1
        wait = max(self.auto_after - time.time(), until_room(used, limit - need))
        if todo and wait <= 0:
            r, action = todo.pop(0)
            added = self.store.add_replacement(r["path"], r["sub_path"], action, auto=True)
            self.store.auto_state(len(todo), None, count)
            return 1 if added else None                     # the next one follows as soon as this one is done
        if syncs and self.sync_after <= time.time():      # while no search can start, one after another
            self.store.add_replacement(syncs[0]["path"], syncs[0]["sub_path"], "sync", auto=True)
            self.store.auto_state(len(todo), now(timedelta(seconds=wait)) if todo else None, count)
            return 1
        self.store.auto_state(len(todo), now(timedelta(seconds=wait)) if todo else None, count)
        return 1 if syncs and self.sync_after <= time.time() else max(wait, 1) if todo else None

    def can_sync(self, r, before):
        """Whether to sync this subtitle before searching for another one. One that fits nowhere cannot be synced."""
        if r["reason"] == "no_match" or any(b["state"] != "done" for b in before):
            return False
        old = now(timedelta(days=-AGAIN_DAYS))
        before = [b for b in before if (b["finished_at"] or "") > old if b["result"] == "failed"] + [
            b for b in before if b["action"] == "sync" and b["result"] != "failed"]
        return not before or not any(self.timing_of(r) in json.loads(b["seen"] or "[]") for b in before)

    def is_new(self, r, before):
        """Whether this subtitle has not been searched for before. A file is read again only after it changed."""
        if any(b["state"] != "done" for b in before):
            return False
        # A sync that did not work says nothing about searching: the search before it may have been cut short.
        before = [b for b in before if (b["action"], b["result"]) != ("sync", "no_fix")]
        # What kept Bazarr from working on a video may have been put right since.
        old = now(timedelta(days=-AGAIN_DAYS))
        before = [b for b in before if b["result"] != "failed" or (b["finished_at"] or "") > old]
        if any(b["seen"] is None and b["sub_path"] == r["sub_path"] for b in before):
            return False
        if not before:
            return True
        return not any(self.timing_of(r) in json.loads(b["seen"] or "[]") for b in before)

    def timing_of(self, r):
        key = r["sub_path"]
        if self.known.get(key, ("",))[0] != r["subs_signature"]:
            self.known[key] = r["subs_signature"], timing(key)
        return self.known[key][1]

    def one(self, r):
        self.store.update_replacement(r["id"], state="working", message=None)
        log.info("%s: %s", r["action"], r["sub_path"] or r["path"])
        attempt, again = Attempt(self, r), False
        try:
            result, message = ACTIONS[r["action"]](attempt)
        except Stopping:
            raise                                 # run() sorts it out after the restart
        except Refused as e:
            result, message = "failed", f"{e} Nothing was changed."
        except Exception as e:
            why = str(e) if isinstance(e, BazarrError) else "Something went wrong."
            # A full disk would fail the next search too, and they follow each other closely.
            full = isinstance(e, OSError) and e.errno in (errno.ENOSPC, errno.EDQUOT, errno.EROFS)
            general = full or isinstance(e, BazarrError) and not isinstance(e, VideoError)
            if not isinstance(e, BazarrError):
                log.exception("Trouble with %s", r["sub_path"])
            if self.store.undo(r["id"]):
                self.store.update_replacement(r["id"], state="restoring")
                if general:
                    self.trouble()
                return self.put_back(r, why)
            result, message, again = "failed", f"{why} Nothing was changed.", general
        if again or attempt.throttled:            # nobody could look properly, so it may be searched for again later
            self.trouble(attempt.throttled)
            attempt.seen = []
        elif r["action"] in ("search", "find") and result != "failed":     # a sync can work while the subtitle sites do not
            self.troubles, self.auto_after, self.sync_after = 0, 0.0, 0.0
        self.finish(r, result, message, attempt.now_path, attempt.seen, attempt.result_holds,
                    attempt.next_step(r, result))

    def trouble(self, sites=False):
        """Hold off automatic searches, twice as long each time until a search works again. sites: it is only the subtitle
        sites, which a sync does not need."""
        pause = min(AUTO_PAUSE_S * 2 ** min(self.troubles, 20), MAX_PAUSE_S)
        self.troubles += 1
        self.auto_after = time.time() + pause
        if not sites:
            self.sync_after = self.auto_after
        log.info("Automatic searches pause for %d minutes", pause / 60)

    def put_back(self, r, why):
        """Undo after trouble. If Bazarr cannot do it now, it stays "restoring" and is tried again every minute."""
        d = json.loads(self.store.undo(r["id"]))
        try:
            client = bazarr.connect()
            if not client:
                raise BazarrError("Bazarr is no longer set up.")
            kept = settle(client, r["path"], d, self.pause)
        except BazarrError as e:
            message = (f"{e} The subtitle still has to be put back. This is tried again every minute, and there is a "
                       f"copy in the data folder: {where(d['copy'])}")
            if message != r["message"]:
                log.warning(message)
                self.store.update_replacement(r["id"], message=message)
            return
        what = "The old subtitle was put back." if d["first"] else "The best subtitle found until then was kept."
        self.finish(r, "failed", f"{why} {what}", kept, [])

    def finish(self, r, result, message, now_path=None, seen=(), holds=lambda: False, then=None):
        log.info("%s: %s", os.path.basename(r["path"]), message)
        now_path = now_path or r["sub_path"]
        self.store.update_replacement(r["id"], state="done", result=result, message=message, undo=None,
                                      then=then and (then, now_path), now_path=now_path,
                                      stamp=stamp(now_path) or "", seen=json.dumps(sorted(set(seen))))
        if not holds() and not then:              # what follows ends with a check of its own
            self.recheck(r["path"])


def daily_downloads():
    """Subtitle downloads in 24 hours that automatic searches stay within. The settings page wins over the installer.
    Before this setting there was a number of searches, which could use TRIES downloads each (media.py does the same)."""
    n, searches = config.setting("daily_downloads"), config.setting("auto_searches")
    if type(n) is not int or n < 0:
        n = TRIES * (searches if type(searches) is int and searches >= 0 else config.AUTO_SEARCHES)
    return min(n, MAX_DOWNLOADS)


def until_room(used, most):
    """Seconds until no more than this many downloads are less than a day old. used: [(time, downloads)], oldest first."""
    count, wait = sum(n for _, n in used), 0
    for at, n in used:
        if count <= most:
            break
        count, wait = count - n, seconds_until(at) + 86400
    return wait


def can_find(before):
    """Whether to look by itself for a subtitle for a video that has none."""
    if any(b["state"] != "done" for b in before) or troubled(before) >= AUTO_RETRIES:
        return False
    since = {k: now(timedelta(days=-d)) for k, d in (("failed", AGAIN_DAYS), ("other", FIND_AGAIN_DAYS))}
    return not any(b["action"] == "find" and b["seen"] != "[]" and
                   (b["finished_at"] or "") > since["failed" if b["result"] == "failed" else "other"] for b in before)


def sync_first():
    return config.setting("fix_order") == "sync_first"


def troubled(before):
    return sum(b["auto"] and b["result"] == "failed" and b["seen"] == "[]" for b in before)


class Attempt:
    def __init__(self, owner, r):
        self.owner, self.store, self.id, self.pause = owner, owner.store, r["id"], owner.pause
        self.path, self.old, self.tries = r["path"], r["sub_path"], TRIES
        if r["auto"]:
            self.tries = min(TRIES, daily_downloads() or TRIES)
        self.downloads = 0
        self.now_path, self.seen, self.throttled = self.old, [], False
        self.timing, self.surprise = self.old and timing(self.old), False
        self.out_of_sync = False                  # after a search
        self.before = self.look()
        if self.before and not self.store.is_current(self.path, self.before):
            self.before = None

    def downloaded(self):
        """Bazarr fetched one. Saved at once, so that a restart does not lose count."""
        self.downloads += 1
        self.store.update_replacement(self.id, downloads=self.downloads)

    def tell(self, message):
        self.store.update_replacement(self.id, message=message)

    def open(self):
        """Check that this can be done, and copy the subtitle."""
        client = bazarr.connect()
        if not client:
            raise Refused("Bazarr has not been set up yet.")
        root = self.owner.root_of(self.path)
        if root is None or not os.path.isfile(self.path) or not os.path.isfile(self.old):
            raise Refused("The video or its subtitle is no longer there.")
        self.seen = [self.timing]
        if not self.old.lower().endswith(".srt") or self.old not in english(self.path):
            raise Refused("Only English .srt files next to the video can be changed.")
        item = self.item(client, root)
        sub = client.entry(item, os.path.basename(self.old))
        if not sub:
            raise Refused("Bazarr does not know this subtitle file. Its Scan Disk button may help.")
        self.folder = os.path.join(COPIES, str(self.id))
        os.makedirs(self.folder, exist_ok=True)
        copy = shutil.copyfile(self.old, os.path.join(self.folder, os.path.basename(self.old)))
        self.store.update_replacement(self.id, copy=where(copy))
        return client, item, sub, copy

    def item(self, client, root):
        item = client.find(os.path.relpath(self.path, root), self.store.kind(self.path))
        if not item["profile"]:
            raise Refused("This video has no languages profile in Bazarr, so Bazarr cannot work on its subtitles. "
                          "Choose one for it in Bazarr.")
        return item

    def result_holds(self):
        """Whether the kept result still goes, so that the video needs no new check: the old subtitle is in place, and
        neither the video nor its other subtitles changed."""
        after = self.look()
        if not self.old:                          # there was none, and there still is none
            return bool(self.before) and not self.now_path and self.before == after
        if not self.before or not after or self.surprise or self.now_path != self.old:
            return False
        others = [[s for s in f[3].split("|") if not s.startswith(self.old + ":")] for f in (self.before, after)]
        return bool(self.before[1:3] == after[1:3] and others[0] == others[1] and self.timing
                    and timing(self.old) == self.timing and self.store.still_holds(self.path, self.before, after))

    def next_step(self, r, result):
        """The other way to fix the subtitle that is now in place, or None. Automatic syncs leave the search to
        automatic(), which keeps to the daily limit."""
        if self.out_of_sync and timing(self.now_path) not in self.store.tried(self.path, "sync"):
            return "sync"
        if result == "no_fix" and not r["auto"] and sync_first() and (
                timing(self.now_path) not in self.store.tried(self.path, "search")):
            return "search"
        return None

    def look(self):
        try:
            return self.owner.look(self.path)
        except (OSError, TypeError):              # gone, or no longer in a library
            return None

    def listen(self, copy, why):
        speech = listen(self.path, lambda: self.tell(why))
        old = measure(speech, copy)
        self.surprise = old["status"] == "in_sync"
        return speech, old

    def delete(self):
        copy = os.path.join(COPIES, str(self.id), os.path.basename(self.old))
        extra = ""
        if os.path.exists(self.old) or not os.path.exists(copy):      # else a restart came just after the deletion
            client, item, sub, copy = self.open()
            if not os.path.getsize(copy) == os.path.getsize(self.old):
                raise Refused("A copy could not be saved.")
            before = stamps(self.path)
            # What Bazarr would otherwise download again is what it downloaded last, so that is rejected as well.
            source = client.last_download(item, sub)
            try:
                if source:
                    client.reject(item, sub, source)(self.pause)
                else:
                    client.delete(item, sub)
            except BazarrError:
                if os.path.exists(self.old) and stamps(self.path) == before:
                    raise
            new = changed(self.path, before)
            if new:
                self.downloaded()
                self.now_path = new
                extra = " Bazarr then downloaded a different one, which is being checked now."
            elif os.path.exists(self.old):
                raise Refused("Bazarr did not delete the subtitle.")
        return "deleted", f"The subtitle was deleted. A copy is in the data folder: {where(copy)}.{extra}"

    def sync(self):
        client, item, sub, copy = self.open()
        speech, old = self.listen(copy, "Listening to the video first.")
        if old["status"] == "in_sync":
            return "kept", "The subtitle turned out to be in sync, so nothing was changed."
        self.tell("Working out the right times.")
        text = retime(speech, copy)
        fixed = os.path.join(self.folder, "synced.srt")
        if text:
            with open(fixed, "w", encoding="utf-8") as f:
                f.write(text)
        if not text or measure(speech, fixed)["status"] != "in_sync":
            return "no_fix", "This subtitle could not be synced with the speech, so it was left as it was."
        self.tell("Saving the synced subtitle.")
        undo = dict(item=item, sub=sub, copy=copy, first=True, files=[self.old])
        self.store.update_replacement(self.id, undo=json.dumps(undo))
        self.now_path = settle(client, self.path, dict(undo, copy=fixed), self.pause)
        self.seen.append(timing(self.now_path))
        if measure(speech, self.now_path)["status"] != "in_sync":
            undo["files"] = list({self.old, self.now_path})
            self.now_path = settle(client, self.path, undo, self.pause)
            return "no_fix", "Bazarr changed the synced subtitle while saving it, so the old one was put back."
        return "synced", f"The subtitle was synced with the speech. Before: {old['message'] or 'no clear match.'}"

    def find(self):
        client, root = bazarr.connect(), self.owner.root_of(self.path)
        if not client:
            raise Refused("Bazarr has not been set up yet.")
        if root is None or not os.path.isfile(self.path):
            raise Refused("The video is no longer there.")
        self.seen = ["find"]                      # anything but nothing: the search counts as done
        before = stamps(self.path)
        if before:
            self.now_path = next(iter(before))
            return "found", "This video has an English subtitle by now. It is checked next."
        item = self.item(client, root)
        self.tell("Bazarr is looking for a subtitle.")
        said = client.search(item, client.missing(item))(self.pause)
        new = changed(self.path, before)
        if new:
            self.downloaded()
            self.now_path = new
            return "found", "Bazarr found a subtitle. It is checked next."
        self.throttled = client.throttled(said)
        why = " Its subtitle sites are not answering at the moment." if self.throttled else ""
        return "none", f"Bazarr found no English subtitle for this video.{why}"

    def search(self):
        client, item, sub, copy = self.open()
        if not cues(copy):
            raise Refused("The current subtitle could not be read, so it could not be put back later.")
        # Saved before each change: which subtitle to have in the end, and which files came and went on the way.
        # Listening can take minutes, so it waits until there is something to compare. The exception is a subtitle that
        # changed since it was checked: it may be fine by now.
        speech = old = best = None
        if not self.before:
            speech, old = self.listen(copy, "The files changed since the last check. Listening to the video first.")
            best = old
            if self.surprise:
                return "kept", "The current subtitle turned out to be in sync, so nothing was changed."
        undo = dict(item=item, sub=sub, copy=copy, first=True, files=[self.old])
        self.store.update_replacement(self.id, undo=json.dumps(undo))
        here, tried, said = self.old, 0, ""
        while tried < self.tries:
            self.tell("Bazarr is looking for another subtitle." if not tried else
                      f"Bazarr is looking again. {tried} tried so far.")
            before, entry = stamps(self.path), client.entry(item, os.path.basename(here))
            source = entry and client.source(item, entry)
            if source:
                said = client.reject(item, entry, source)(self.pause)
            elif not tried:                       # not from a provider, so there is nothing to reject
                said = client.search(item, sub)(self.pause)
            else:
                break
            new = changed(self.path, before)
            if not new:
                break
            self.downloaded()
            tried, here = tried + 1, new
            if here not in undo["files"]:
                undo["files"].append(here)
            again = timing(here) in self.seen
            self.seen.append(timing(here))
            if again:                             # one that is known to be no better
                self.store.update_replacement(self.id, undo=json.dumps(undo))
                continue
            found = shutil.copyfile(here, os.path.join(self.folder, f"found {tried}.srt"))
            self.store.update_replacement(self.id, undo=json.dumps(undo))
            if speech is None:
                speech, old = self.listen(copy, "Bazarr found one. Listening to the video to compare them.")
                best = old
                if self.surprise:
                    break
            self.tell("Checking the subtitle that Bazarr found.")
            got = measure(speech, found)
            log.info("Subtitle %d: %s %s", tried, got["status"], got["message"] or "")
            if better(got, best):
                entry = client.entry(item, os.path.basename(here)) or sub
                best = got
                undo.update(sub=entry, copy=found, first=False)
            self.store.update_replacement(self.id, undo=json.dumps(undo))
            if got["status"] == "in_sync":
                break

        self.tell("Finishing up.")
        self.now_path = settle(client, self.path, undo, self.pause)
        self.throttled = not tried and not self.surprise and client.throttled(said)
        if self.surprise:
            return "kept", "The subtitle that was already there turned out to be in sync, so it was put back."
        if best and best["status"] == "in_sync":
            return "replaced", "Bazarr found another subtitle, and it is in sync."
        self.out_of_sync = True
        if best is not old:
            return "replaced", f"Bazarr found a better subtitle, but it is not in sync yet. {best['message']}"
        if tried:
            what = "one other subtitle, but it was" if tried == 1 else f"{tried} other subtitles, but they were"
            return "kept", f"Bazarr found {what} no better. The old one is back in place."
        why = " Its subtitle sites are not answering at the moment." if self.throttled else ""
        return "kept", f"Bazarr found no other subtitle.{why} The old one is still in place."


ACTIONS = {"search": Attempt.search, "find": Attempt.find, "sync": Attempt.sync, "delete": Attempt.delete}


def settle(client, path, undo, pause):
    """Leave exactly one of the files we dealt with: the one that undo["copy"] is a copy of. Returns its path."""
    keep = next((f for f in undo["files"] if same(f, undo["copy"])), None)
    if not keep:
        before = stamps(path)
        with open(undo["copy"], "rb") as f:
            client.upload(undo["item"], undo["sub"], f.read())(pause)
        keep = changed(path, before)
        if not keep:
            raise BazarrError("Bazarr did not save the subtitle.")
    for f in undo["files"]:
        if f != keep and os.path.exists(f):
            entry = client.entry(undo["item"], os.path.basename(f))
            if entry:
                client.delete(undo["item"], entry)
    return keep


def where(copy):
    return os.path.relpath(copy, config.CONFIG_DIR)


def timing(sub):
    """A short code for the times of a subtitle, to recognise it later."""
    try:
        return hashlib.sha1(repr([round(a, 1) for a, _ in cues(sub)]).encode()).hexdigest()[:16]
    except OSError:
        return ""


def seconds_until(t):
    return datetime.fromisoformat(t).timestamp() - time.time()


def better(new, old):
    """In sync, or clearly closer. A subtitle that did not match the speech well is never better."""
    if new["status"] != "needs_attention":
        return new["status"] == "in_sync"
    if new["max_offset_s"] is None or old["reason"] == "no_match":      # does not fit the speech anywhere
        return new["max_offset_s"] is not None
    return old["status"] == "needs_attention" and abs(new["max_offset_s"]) < 0.8 * abs(old["max_offset_s"])


def listen(path, starting):
    """The speech in the whole video. starting() is called if it has to be listened to now."""
    info = media.probe(path)
    audio = media.pick_audio(info.get("streams", []))
    if not audio:
        raise Refused("This video has no English audio track.")
    speech = saved.load(path, audio)
    if speech is None:
        starting()
        with tempfile.TemporaryDirectory(prefix="subsync-") as tmp:
            speech = media.read(path, [], audio, tmp)[0]
        if not whole(path, speech, float(info.get("format", {}).get("duration") or 0)):
            raise Refused("The audio stops well before the end of the file.")
        saved.save(path, audio, speech)
    return speech


def measure(speech, sub):
    return judge(speech, cues(sub), dict(forced=0))


def cues(sub):
    return media.read_external(sub)


def same(a, b):
    """Whether two files hold the same subtitle. Bazarr may tidy up the text while saving, so times are compared."""
    x, y = ({round(t, 1) for t, _ in cues(f)} for f in (a, b))
    return bool(x and y) and len(x & y) >= 0.9 * max(len(x), len(y))


def english(path):
    out = []
    for s in externals(path, False):
        lang, forced = _ext_tags(path, s)
        if not forced and os.path.dirname(s) == os.path.dirname(path) and (
                lang == "en" or lang is None and media.looks_english(s)):
            out.append(s)
    return out


def stamps(path):
    out = {}
    for s in english(path):
        try:
            st = os.stat(s)
            out[s] = (st.st_ino, st.st_size, st.st_mtime_ns)
        except OSError:
            pass
    return out


def changed(path, before):
    """The newest English subtitle that was not there before, or not like this."""
    new = {s: st for s, st in stamps(path).items() if before.get(s) != st}
    return max(new, key=lambda s: new[s][2]) if new else None
