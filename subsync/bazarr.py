"""A small client for Bazarr's API. Written against Bazarr 1.6.2.

Bazarr answers most requests before the work is done: it queues a job, and the job list says how it went."""
import http.client
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from . import config

KEY_FILE = os.path.join(config.CONFIG_DIR, "bazarr-key")
QUEUE_S = 30 * 60             # longest wait for one Bazarr job, including its place in the queue
DELETED, SYNCED = 0, 5        # kinds of history entry that do not say where a subtitle came from
LOST_S = 45                   # a job that is not in the list for this long has finished and been forgotten


class BazarrError(Exception):
    """A message that can be shown to the person. Never holds the key or the address."""


class KeyRefused(BazarrError):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):          # the key must not follow a redirect to somewhere else
        return None


def connect():
    """The client, or None if Bazarr has not been set up."""
    url = os.environ.get("BAZARR_URL", "").strip().rstrip("/")
    try:
        with open(KEY_FILE, encoding="utf-8") as f:
            key = f.read().strip()
    except FileNotFoundError:
        key = ""
    return Bazarr(url, key) if url and key else None


class Bazarr:
    def __init__(self, url, key):
        self.url, self.key = url, key
        self.open = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect()).open

    def call(self, method, path, params=(), file=None, timeout=120):
        q = urllib.parse.urlencode(params)
        body, headers = None, {"X-API-KEY": self.key, "Accept": "application/json"}
        if file:
            mark = uuid.uuid4().hex
            body = (f'--{mark}\r\nContent-Disposition: form-data; name="file"; filename="{file[0]}"\r\n'
                    "Content-Type: application/octet-stream\r\n\r\n").encode() + file[1] + f"\r\n--{mark}--\r\n".encode()
            headers["Content-Type"] = f"multipart/form-data; boundary={mark}"
        try:
            req = urllib.request.Request(f"{self.url}/api/{path}" + ("?" + q if q else ""), body, headers, method=method)
            with self.open(req, timeout=timeout) as r:
                raw = r.read()
        except urllib.error.HTTPError as e:
            if e.code == 401:
                raise KeyRefused("Bazarr did not accept the API key.")
            raise BazarrError(f"Bazarr answered with an error (code {e.code}).")
        except (OSError, ValueError, http.client.HTTPException):
            raise BazarrError("Bazarr could not be reached.")
        try:
            return json.loads(raw) if raw.strip() else None
        except ValueError:
            raise BazarrError("The address given for Bazarr answers, but not like Bazarr.")

    def version(self):
        got = self.call("GET", "system/status", timeout=15)
        try:
            return got["data"]["bazarr_version"]
        except (TypeError, KeyError):
            raise BazarrError("The address given for Bazarr answers, but not like Bazarr.")

    def find(self, rel, kind):
        """The movie or episode whose file ends in rel, the path inside its library.

        Bazarr may have the library under another name than we do, so only the end can be compared."""
        end = "/" + rel
        for look in ((self._movies, self._episodes) if kind == "movie" else (self._episodes, self._movies)):
            hits = look(end)
            if len(hits) > 1:
                raise BazarrError("Bazarr has more than one video with this name.")
            if hits:
                return hits[0]
        raise BazarrError("Bazarr does not have this video in its list.")

    def _movies(self, end):
        return [dict(kind="movies", ids={"radarrid": m["radarrId"]}, title=m["title"], profile=m["profileId"])
                for m in self.call("GET", "movies")["data"] if (m["path"] or "").endswith(end)]

    def _episodes(self, end):
        show, out = end.split("/")[1], []
        for s in self.call("GET", "series")["data"]:
            if os.path.basename((s["path"] or "").rstrip("/")) == show:
                out += [dict(kind="episodes", ids={"seriesid": s["sonarrSeriesId"], "episodeid": e["sonarrEpisodeId"]},
                             title=s["title"], profile=s["profileId"])
                        for e in self.call("GET", "episodes", [("seriesid[]", s["sonarrSeriesId"])])["data"]
                        if (e["path"] or "").endswith(end)]
        return out

    def entry(self, item, name):
        """Bazarr's current record of the subtitle file with this name, next to the video."""
        kind, ids = item["kind"], item["ids"]
        params = [("radarrid[]", ids["radarrid"])] if kind == "movies" else [("episodeid[]", ids["episodeid"])]
        for found in self.call("GET", kind, params)["data"]:
            for s in found["subtitles"]:
                if os.path.basename(s["path"] or "") == name:
                    return {k: s[k] for k in ("path", "code2", "forced", "hi")}
        return None

    def source(self, item, sub):
        """Where Bazarr got this subtitle, or None if it was put there in another way or is rejected already."""
        which = {k: v for k, v in item["ids"].items() if k != "seriesid"}
        for h in self.call("GET", item["kind"] + "/history", which)["data"]:
            if h.get("subtitles_path") == sub["path"] and h["action"] not in (DELETED, SYNCED):
                if h.get("provider") and h.get("subs_id") and not h["blacklisted"]:
                    return {"provider": h["provider"], "subs_id": h["subs_id"]}
                return None                       # uploaded by hand, for example
        return None

    def last_download(self, item, sub):
        """The newest download for this place that is not rejected yet, even if another file replaced it since."""
        which = {k: v for k, v in item["ids"].items() if k != "seriesid"}
        for h in self.call("GET", item["kind"] + "/history", which)["data"]:
            if h.get("subtitles_path") == sub["path"] and h.get("provider") and h.get("subs_id") and not h["blacklisted"]:
                return {"provider": h["provider"], "subs_id": h["subs_id"]}
        return None

    def reject(self, item, sub, source):
        """Bazarr deletes the subtitle, never takes it again, and looks for another. Returns the job."""
        return self._job(lambda n: re.match("Download(ing|ed) missing subtitles for ", n) and item["title"] in n,
                         "POST", item["kind"] + "/blacklist",
                         {**item["ids"], **source, "language": sub["code2"], "subtitles_path": sub["path"]})

    def search(self, item, sub):
        """Look for a subtitle without rejecting the current one, which is overwritten if one is found."""
        return self._job(lambda n: n == "Searching subtitles" or re.match("Search(ing|ed) ", n) and item["title"] in n,
                         "PATCH", item["kind"] + "/subtitles", {**item["ids"], **_flags(sub)})

    def upload(self, item, sub, content):
        name = f"subsync-{uuid.uuid4().hex}.srt"
        return self._job(lambda n: name in n, "POST", item["kind"] + "/subtitles",
                         {**item["ids"], **_flags(sub)}, (name, content))

    def delete(self, item, sub):
        self.call("DELETE", item["kind"] + "/subtitles", {**item["ids"], **_flags(sub), "path": sub["path"]})

    def jobs(self):
        return self.call("GET", "system/jobs")["data"]

    def _job(self, mine, *request):
        last = max((j["job_id"] for j in self.jobs()), default=0)
        self.call(*request)
        return lambda pause: self._wait(mine, last, pause)

    def _wait(self, mine, last, pause):
        """Returns what the job last said. pause(seconds) sleeps, and raises when it is time to stop."""
        started = seen = time.monotonic()
        said, trouble = "", 0
        while time.monotonic() - started < QUEUE_S:
            try:
                job = next((j for j in self.jobs() if j["job_id"] > last and mine(j["job_name"] or "")), None)
                trouble = 0
            except BazarrError:
                trouble += 1
                if trouble > 30:
                    raise
                pause(4)
                continue
            if job:
                seen, said = time.monotonic(), job["progress_message"] or said
                if job["status"] in ("completed", "failed", "canceled"):
                    return said
            elif time.monotonic() - seen > LOST_S:
                return said
            pause(2)
        raise BazarrError("Bazarr took too long to search.")


def _flags(sub):
    return {"language": sub["code2"], "forced": str(bool(sub["forced"])).lower(), "hi": str(bool(sub["hi"])).lower()}


def check_setup():
    """What the installer runs to try the address and key. Ends with code 3 if only the key is wrong."""
    client = connect()
    if not client:
        raise SystemExit("Bazarr is not set up.")
    try:
        print(f"Connected to Bazarr {client.version()}.")
    except KeyRefused as e:
        print(e)
        raise SystemExit(3)
    except BazarrError as e:
        raise SystemExit(str(e))
