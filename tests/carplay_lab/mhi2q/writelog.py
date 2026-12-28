"""Rebuild the disks that a power cut could leave, from QEMU's write log.

The log (blklogwrites, the format of Linux's dm-log-writes) holds every write and flush
in the order they completed. A cut keeps what was flushed. Each later write may be on
the disk, missing, or half there, in any combination. That covers lost and reordered writes.
"""
from contextlib import contextmanager
import struct
from typing import NamedTuple

MAGIC, VERSION = 0x6a736677736872, 1
FLUSH, FUA, DISCARD, MARK = 1, 2, 4, 8
SECTOR = 512
SUPER = struct.Struct("<QQQI")
ENTRY = struct.Struct("<QQQQ")


class Write(NamedTuple):
    offset: int                  # on the disk, bytes
    size: int
    flags: int
    data: int                    # offset of the contents in the log


class Cut(NamedTuple):
    """The disk after a cut: writes[:durable], then `kept`, then the first part of `torn`."""
    at: int                      # entries completed before the cut
    durable: int
    kept: tuple
    torn: int                    # bytes of entry `at` that reached the disk


def read(log):
    """Return the entries of an open log."""
    log.seek(0)
    magic, version, count, sector = SUPER.unpack(log.read(SUPER.size))
    if magic != MAGIC or version != VERSION or sector < SECTOR or sector & (sector - 1):
        raise ValueError("Not a write log")
    entries, at = [], sector
    for _ in range(count):
        log.seek(at)
        header = log.read(ENTRY.size)
        if len(header) != ENTRY.size:
            raise ValueError("The write log ends early")
        first, sectors, flags, _length = ENTRY.unpack(header)
        size = sectors * sector
        entries.append(Write(first * sector, size, flags, at + sector))
        at += sector + (0 if flags & DISCARD else size)
    return entries


def _writes(entry):
    return entry.size and not entry.flags & (DISCARD | MARK)


def cuts(entries, count, rng, first=0, window=256):
    """Yield `count` random cuts after entry `first`, in log order.

    Without flushes in the log nothing bounds how far back a write can be lost. The disk
    is then assumed to have finished all but the last `window` writes.
    """
    flushed, last = [0], 0
    for index, entry in enumerate(entries):
        if entry.flags & FLUSH:
            last = index + 1
        flushed.append(last)                                 # a flush does not cover its own data
    for at in sorted(rng.randint(first, len(entries)) for _ in range(count)):
        durable = max(flushed[at], at - window)
        pending = [i for i in range(durable, at) if _writes(entries[i])]
        optional = [i for i in pending if not entries[i].flags & FUA]
        style = rng.randrange(4)
        if style == 0 or not optional:                       # a plain cut: nothing lost
            lost = set()
        elif style == 1:                                     # one write reordered past the cut
            lost = {rng.choice(optional)}
        else:
            chance = .5 if style == 2 else .05
            lost = {i for i in optional if rng.random() < chance}
        torn = 0
        if at < len(entries) and _writes(entries[at]) and rng.random() < .5:
            torn = rng.randrange(0, entries[at].size, SECTOR)
        yield Cut(at, durable, tuple(i for i in pending if i not in lost), torn)


class Replay:
    """Turns a copy of the disk as it was before the log into the disk after each cut."""

    def __init__(self, disk, log, entries):
        self.disk, self.log, self.entries, self.done, self.dirty = disk, log, entries, 0, []

    def _apply(self, entry, size=None):
        size = entry.size if size is None else size
        self.log.seek(entry.data)
        data = self.log.read(size)
        if len(data) != size:
            raise ValueError("The write log ends early")
        self.disk.seek(entry.offset)
        self.disk.write(data)

    def advance(self, durable):
        """Make entries[:durable] permanent."""
        if durable < self.done:
            raise ValueError("Cuts must come in log order")
        for entry in self.entries[self.done:durable]:
            if _writes(entry):
                self._apply(entry)
                self.dirty.append((entry.offset, entry.offset + entry.size))
        self.done = durable

    @contextmanager
    def after(self, cut):
        """Hold the disk in the state of `cut`; yield the byte ranges that differ from the start."""
        self.advance(cut.durable)
        changes = [(self.entries[i], self.entries[i].size) for i in cut.kept]
        if cut.torn:
            changes.append((self.entries[cut.at], cut.torn))
        saved = []
        try:
            for entry, size in changes:
                self.disk.seek(entry.offset)
                saved.append((entry.offset, self.disk.read(size)))
                self._apply(entry, size)
            self.disk.flush()
            yield self.dirty + [(offset, offset + len(old)) for offset, old in saved]
        finally:
            for offset, old in reversed(saved):
                self.disk.seek(offset)
                self.disk.write(old)
            self.disk.flush()
