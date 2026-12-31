"""Keeps what was heard in flagged videos, so that work on their subtitles does not mean listening all over again.

One small file per video, only for full reads, and only while the video needs work. It is a convenience: anything
missing, damaged or out of date just means that the video is listened to again."""
import hashlib
import json
import os
import threading
import zlib

import numpy as np

from . import config

FOLDER = os.path.join(config.CONFIG_DIR, "speech")
LIMIT = 200_000_000           # bytes for all of them together; the ones not used for longest go first
VERSION = 1                   # raise when the speech detector or the way audio is read changes
LEVELS = 15


def _file(path):
    return os.path.join(FOLDER, hashlib.sha1(path.encode("utf-8", "surrogateescape")).hexdigest())


def _about(path, audio):
    st = os.stat(path)
    return [VERSION, st.st_size, st.st_mtime, audio["index"]]


def load(path, audio):
    """The speech values of the whole video, or None."""
    f = _file(path)
    try:
        with open(f, "rb") as h:
            about, n = json.loads(h.readline())
            if about != _about(path, audio):
                return None
            packed = np.frombuffer(zlib.decompress(h.read()), np.uint8)
        os.utime(f)
        speech = np.stack([packed >> 4, packed & 15], 1).reshape(-1)[:n].astype(np.float32) / LEVELS
        return speech if len(speech) == n else None
    except (OSError, ValueError, TypeError, zlib.error):
        return None


def save(path, audio, speech):
    """Rounded to 16 levels, which makes no difference to the comparison and a large one to the size."""
    v = np.round(np.clip(speech, 0, 1) * LEVELS).astype(np.uint8)
    v = np.append(v, np.zeros(len(v) % 2, np.uint8)).reshape(-1, 2)
    f = _file(path)
    try:
        os.makedirs(FOLDER, exist_ok=True)
        part = f"{f}.{threading.get_ident()}.tmp"             # several videos can be checked at once
        with open(part, "wb") as h:
            h.write(json.dumps([_about(path, audio), len(speech)]).encode() + b"\n")
            h.write(zlib.compress((v[:, 0] << 4 | v[:, 1]).tobytes(), 9))
        os.replace(part, f)
        _trim()
    except OSError:
        pass                                      # a full disk, for example


def forget(path):
    try:
        os.unlink(_file(path))
    except OSError:
        pass


def move(old, new):
    try:
        os.replace(_file(old), _file(new))
    except OSError:
        pass


def _trim():
    files = [(e.stat().st_mtime, e.stat().st_size, e.path) for e in os.scandir(FOLDER)]
    total = sum(size for _, size, _ in files)
    for _, size, p in sorted(files):
        if total <= LIMIT:
            break
        os.unlink(p)
        total -= size
