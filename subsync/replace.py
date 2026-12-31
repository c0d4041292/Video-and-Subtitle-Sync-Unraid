"""Have Bazarr find another subtitle, after a button press on the status page.

Media is mounted read-only here, so Bazarr makes every change. The old subtitle is copied to the data folder first.
Unless a better one is found, that copy is uploaded to Bazarr, which puts it back."""
import json
import logging
import os
import shutil
import tempfile

from . import bazarr, config, media
from .bazarr import BazarrError
from .check import _ext_tags, externals, judge

log = logging.getLogger("subsync")
TRIES = 3                     # subtitles to try per button press
RETRY_S = 60                  # between attempts to put a subtitle back
FOLDER = os.path.join(config.CONFIG_DIR, "replace-requests")
COPIES = os.path.join(config.CONFIG_DIR, "replaced")


class Stopping(Exception):
    pass


class Refused(Exception):
    """Nothing was changed, and this is why."""


class Replacer:
    """Works through button presses, one at a time. root_of and recheck come from the scanner."""

    def __init__(self, store, stop, root_of, recheck):
        self.store, self.stop, self.root_of, self.recheck = store, stop, root_of, recheck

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
                if not self.store.add_replacement(os.path.normpath(d["path"]), os.path.normpath(d["sub_path"])):
                    log.info("A replacement request was not needed or not possible: %s", d["path"])
            except (OSError, ValueError, KeyError, TypeError):
                log.warning("A replacement request could not be read")
            os.unlink(f)

    def one(self, r):
        self.store.update_replacement(r["id"], state="working", message="Listening to the video first.")
        log.info("Looking for another subtitle: %s", r["sub_path"])
        try:
            result, message = Attempt(self, r).go()
        except Stopping:
            raise                                 # run() sorts it out after the restart
        except Refused as e:
            result, message = "failed", f"{e} Nothing was changed."
        except Exception as e:
            why = str(e) if isinstance(e, BazarrError) else "Something went wrong."
            if not isinstance(e, BazarrError):
                log.exception("Could not replace %s", r["sub_path"])
            if self.store.undo(r["id"]):
                self.store.update_replacement(r["id"], state="restoring")
                return self.put_back(r, why)
            result, message = "failed", f"{why} Nothing was changed."
        self.finish(r, result, message)

    def put_back(self, r, why):
        """Undo after trouble. If Bazarr cannot do it now, it stays "restoring" and is tried again every minute."""
        d = json.loads(self.store.undo(r["id"]))
        try:
            client = bazarr.connect()
            if not client:
                raise BazarrError("Bazarr is no longer set up.")
            settle(client, r["path"], d, self.pause)
        except BazarrError as e:
            message = (f"{e} The subtitle still has to be put back. This is tried again every minute, and there is a "
                       f"copy in the data folder: {os.path.relpath(d['copy'], config.CONFIG_DIR)}")
            if message != r["message"]:
                log.warning(message)
                self.store.update_replacement(r["id"], message=message)
            return
        what = "The old subtitle was put back." if d["first"] else "The best subtitle found until then was kept."
        self.finish(r, "failed", f"{why} {what}")

    def finish(self, r, result, message):
        log.info("%s: %s", os.path.basename(r["path"]), message)
        self.store.update_replacement(r["id"], state="done", result=result, message=message, undo=None)
        self.recheck(r["path"])


class Attempt:
    def __init__(self, owner, r):
        self.owner, self.store, self.id, self.pause = owner, owner.store, r["id"], owner.pause
        self.path, self.old = r["path"], r["sub_path"]

    def tell(self, message):
        self.store.update_replacement(self.id, message=message)

    def go(self):
        client = bazarr.connect()
        if not client:
            raise Refused("Bazarr has not been set up yet.")
        root = self.owner.root_of(self.path)
        if root is None or not os.path.isfile(self.path) or not os.path.isfile(self.old):
            raise Refused("The video or its subtitle is no longer there.")
        if not self.old.lower().endswith(".srt") or self.old not in english(self.path):
            raise Refused("Only English .srt files next to the video can be replaced.")
        item = client.find(os.path.relpath(self.path, root), self.store.kind(self.path))
        if not item["profile"]:
            raise Refused("This video has no languages profile in Bazarr, so Bazarr will not search for it.")
        sub = client.entry(item, os.path.basename(self.old))
        if not sub:
            raise Refused("Bazarr does not know this subtitle file. Its Scan Disk button may help.")

        folder = os.path.join(COPIES, str(self.id))
        os.makedirs(folder, exist_ok=True)
        copy = shutil.copyfile(self.old, os.path.join(folder, os.path.basename(self.old)))
        if not cues(copy):
            raise Refused("The current subtitle could not be read, so it could not be put back later.")
        speech = listen(self.path)
        old = measure(speech, copy)
        if old["status"] == "in_sync":
            return "kept", "The current subtitle turned out to be in sync, so nothing was changed."

        # Saved before each change: which subtitle to have in the end, and which files came and went on the way.
        best = old
        undo = dict(item=item, sub=sub, copy=copy, first=True, files=[self.old])
        self.store.update_replacement(self.id, undo=json.dumps(undo))
        here, tried, said = self.old, 0, ""
        while tried < TRIES:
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
            tried, here = tried + 1, new
            if here not in undo["files"]:
                undo["files"].append(here)
            found = shutil.copyfile(here, os.path.join(folder, f"found {tried}.srt"))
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
        settle(client, self.path, undo, self.pause)
        if best["status"] == "in_sync":
            return "replaced", "Bazarr found another subtitle, and it is in sync."
        if best is not old:
            return "replaced", f"Bazarr found a better subtitle, but it is not in sync yet. {best['message']}"
        if tried:
            what = "one other subtitle, but it was" if tried == 1 else f"{tried} other subtitles, but they were"
            return "kept", f"Bazarr found {what} no better. The old one is back in place."
        why = " Its subtitle sites are not answering at the moment." if "throttled" in said.lower() else ""
        return "kept", f"Bazarr found no other subtitle.{why} The old one is still in place."


def settle(client, path, undo, pause):
    """Leave exactly one of the files we dealt with: the one that undo["copy"] is a copy of."""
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


def better(new, old):
    """In sync, or clearly closer. A subtitle that did not match the speech well is never better."""
    if new["status"] != "needs_attention":
        return new["status"] == "in_sync"
    return old["status"] == "needs_attention" and abs(new["max_offset_s"]) < 0.8 * abs(old["max_offset_s"])


def listen(path):
    audio = media.pick_audio(media.probe(path).get("streams", []))
    if not audio:
        raise Refused("This video has no English audio track.")
    with tempfile.TemporaryDirectory(prefix="subsync-") as tmp:
        return media.read(path, [], audio, tmp)[0]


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
