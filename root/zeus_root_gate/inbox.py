"""Handing one record to root: a file appears in the folder whole, or not at all (contract §8b).

Root's runner starts as soon as the inbox holds anything and takes every entry, also one with a temporary name. So the
record is written to a file without a name (O_TMPFILE) in the same folder and then linked under its name: root can never
take half a record, and a kill at any moment leaves nothing behind.
"""
import os

from zeus_root import canon
from zeus_root.take import ENTRY_LIMIT

from .refusal import Refused

WAITING_MAX = 20               # root empties the inbox at every start; more than 50 would pause everything


def put(folder, name, record):
    """Write record as folder/name (the gate's account, 600, one link). False when that name is there already."""
    data = canon.canonical(record)
    if len(data) > ENTRY_LIMIT:                 # root would quarantine it and wake the owner
        raise Refused("size")
    d = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        if len(os.listdir(d)) >= WAITING_MAX:
            raise Refused("waiting")
        fd = os.open(".", os.O_TMPFILE | os.O_WRONLY | os.O_CLOEXEC, 0o600, dir_fd=d)
        try:
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view):]
            try:
                os.link("/proc/self/fd/%d" % fd, name, dst_dir_fd=d, follow_symlinks=True)
            except FileExistsError:
                return False
        finally:
            os.close(fd)
    finally:
        os.close(d)
    return True
