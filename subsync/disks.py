"""Which disk of an Unraid server a file is on, so that videos checked at the same time do not compete for one.

Unraid keeps each file of a user share whole on one disk, and its file system names that disk in an extended attribute, which
can also be read from inside a container. Anywhere else there is no such attribute, and the order of the scan is all there is."""
import os
import time

ATTRIBUTE = "system.LOCATION"
KEEP_S = 6 * 3600             # the mover and the like can put a file on another disk
LOOK_S = 2.0                  # per pick; what was found is kept, so that the next one gets further down the list
_known = {}                   # path: (disk, when it was looked up)


def disk_of(path, fresh=False):
    """Its name, such as "disk3" or "cache", or None if that cannot be told."""
    disk, at = _known.get(path, (None, float("-inf")))
    if fresh or time.monotonic() - at > KEEP_S:
        try:
            disk = os.getxattr(path, ATTRIBUTE).decode(errors="replace").strip("\0 \n") or None
        except (OSError, AttributeError):         # not an Unraid share, or not Linux
            disk = None
        _known[path] = disk, time.monotonic()
    return disk


def pick(rows, busy):
    """The first video on a disk that no running check reads from, or None while there is none. busy: the disks in use.

    A video whose disk cannot be told never has to wait."""
    until = time.monotonic() + LOOK_S
    for r in rows:
        if disk_of(r["path"]) not in busy and disk_of(r["path"], fresh=True) not in busy:
            return r
        if time.monotonic() > until:
            break
    return None
