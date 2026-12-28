"""Strict, read-only QNX6 (power-safe) filesystem reader for the lab.

It answers two questions about a disk image without booting it: is the filesystem
consistent, and what exactly does it contain? The on-disk format follows the Linux
driver (Documentation/filesystems/qnx6.rst, fs/qnx6). A QNX6 volume keeps two
superblocks, each describing a complete snapshot. After a power cut the system
continues from the valid one with the highest serial, and so does this reader.
"""
import bisect
from dataclasses import dataclass
import hashlib
import stat
import struct
import zlib

MAGIC = 0x68191122
BOOT_BLOCKS = 0x2000
SUPERBLOCK_AREA = 0x1000
SUPERBLOCK = struct.Struct("<IIQIIIHH16sIIIIII")
NODE = struct.Struct("<Q16IBB6x")
INODE = struct.Struct("<QIIIIIIHH16IBB26x")
ROOT_INODE = 1
HOLE = 0xffffffff
SHORT_NAME_MAX = 27
MAX_LEVELS = 5


class Qnx6Error(ValueError):
    """The volume is not a consistent QNX6 filesystem."""


# crc32_be(): polynomial 0x04c11db7, most significant bit first, seed 0, no final
# inversion. zlib's CRC is the bit-reflected variant, so reflect input and output.
_REVERSE = bytes(int(f"{i:08b}"[::-1], 2) for i in range(256))


def crc32_be(data):
    reflected = zlib.crc32(data.translate(_REVERSE), 0xffffffff) ^ 0xffffffff
    return int(f"{reflected:032b}"[::-1], 2)


@dataclass(frozen=True)
class Entry:
    """What uninstall has to restore. Times are left out: any copy changes them."""
    kind: str                # "file", "dir", "link" or "special"
    mode: int
    uid: int
    gid: int
    size: int = 0
    content: str = ""        # SHA-256 of a file, target of a link


@dataclass(frozen=True)
class _Super:
    offset: int
    serial: int
    block_size: int
    inodes: int
    blocks: int
    nodes: tuple             # (size, pointers, levels) for inodes, bitmap, long names


def merge(ranges):
    """Sort (start, end) ranges and join those that touch."""
    merged = []
    for start, end in sorted(ranges):
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return merged


class Volume:
    """One filesystem inside `stream`, which only needs seek() and read()."""

    def __init__(self, stream, offset=0, size=None):
        self.stream = stream
        self.offset = offset
        if size is None:
            stream.seek(0, 2)
            size = stream.tell() - offset
        self.size = size
        supers = self._superblocks()
        if not supers:
            raise Qnx6Error("no valid superblock")
        self.valid_superblocks = len(supers)
        self.super = max(supers, key=lambda s: s.serial)
        self.block_size = self.super.block_size
        self._pointers = self.block_size // 4
        self._used = {}                  # block -> owner, to detect cross-linked files
        self._inode_runs = self._runs("inode table", *self.super.nodes[0])
        self._name_runs = self._runs("long names", *self.super.nodes[2])

    def _read(self, offset, length):
        if offset < 0 or offset + length > self.size:
            raise Qnx6Error(f"read outside the volume at {offset}")
        self.stream.seek(self.offset + offset)
        data = self.stream.read(length)
        if len(data) != length:
            raise Qnx6Error(f"short read at {offset}")
        return data

    def _superblocks(self):
        found, candidates = [], [BOOT_BLOCKS]
        head = self._read(BOOT_BLOCKS, 512)
        blocks, block_size = struct.unpack_from("<I", head, 60)[0], struct.unpack_from("<I", head, 48)[0]
        candidates.append(BOOT_BLOCKS + SUPERBLOCK_AREA + blocks * block_size)
        # When the first copy is damaged its geometry is unusable; the second one
        # sits after the last block, at the end of a volume that fills its partition.
        for size in (512, 1024, 2048, 4096):
            candidates.append(self.size // size * size - SUPERBLOCK_AREA)
        for offset in dict.fromkeys(candidates):
            if not BOOT_BLOCKS <= offset <= self.size - 512:
                continue
            raw = self._read(offset, 512)
            fields = SUPERBLOCK.unpack_from(raw)
            magic, checksum, serial, block_size, inodes, blocks = (
                fields[0], fields[1], fields[2], fields[9], fields[10], fields[12])
            if magic != MAGIC or checksum != crc32_be(raw[8:512]):
                continue
            if block_size not in (512, 1024, 2048, 4096):
                continue
            if offset not in (BOOT_BLOCKS, BOOT_BLOCKS + SUPERBLOCK_AREA + blocks * block_size):
                continue
            nodes = []
            for index in range(3):
                node = NODE.unpack_from(raw, SUPERBLOCK.size + index * NODE.size)
                nodes.append((node[0], node[1:17], node[17]))
            found.append(_Super(offset, serial, block_size, inodes, blocks, tuple(nodes)))
        return found

    def _block_offset(self, block, owner):
        if block >= self.super.blocks:
            raise Qnx6Error(f"{owner}: block {block} is outside the filesystem")
        previous = self._used.setdefault(block, owner)
        if previous != owner:
            raise Qnx6Error(f"block {block} belongs to both {previous} and {owner}")
        return BOOT_BLOCKS + SUPERBLOCK_AREA + block * self.block_size

    def _runs(self, owner, size, pointers, levels):
        """Return [(volume offset or None for a hole, length)] covering `size` bytes."""
        if levels > MAX_LEVELS:
            raise Qnx6Error(f"{owner}: {levels} indirection levels")
        remaining = -(-size // self.block_size)
        if remaining > 16 * self._pointers ** levels:
            raise Qnx6Error(f"{owner}: size {size} does not fit its block tree")
        runs = []

        def add(offset, length):
            if runs:
                last, count = runs[-1]
                if (offset is None and last is None) or (None not in (offset, last) and last + count == offset):
                    runs[-1] = (last, count + length)
                    return
            runs.append((offset, length))

        def walk(blocks, level):
            nonlocal remaining
            for block in blocks:
                if remaining <= 0:
                    return
                covered = min(remaining, self._pointers ** level)
                if block == HOLE:
                    add(None, covered * self.block_size)
                    remaining -= covered
                    continue
                offset = self._block_offset(block, owner)
                if level:
                    walk(struct.unpack(f"<{self._pointers}I", self._read(offset, self.block_size)), level - 1)
                else:
                    add(offset, self.block_size)
                    remaining -= 1

        walk(pointers, levels)
        if runs:                         # trim the tail of the last block
            offset, length = runs[-1]
            runs[-1] = (offset, length - (-size % self.block_size))
        return tuple(runs)

    def _slice(self, runs, start, length):
        out = bytearray()
        for offset, size in runs:
            if start < size and length:
                part = min(size - start, length)
                out += bytes(part) if offset is None else self._read(offset + start, part)
                length -= part
                start = 0
            else:
                start -= min(start, size)
        if length:
            raise Qnx6Error("metadata ends early")
        return bytes(out)

    def _chunks(self, runs):
        for offset, size in runs:
            for start in range(0, size, 1 << 20):
                part = min(size - start, 1 << 20)
                yield bytes(part) if offset is None else self._read(offset + start, part)

    def data(self, runs):
        """Return the bytes of a file yielded by walk()."""
        return b"".join(self._chunks(runs))

    def _inode(self, number):
        if not 1 <= number <= self.super.inodes:
            raise Qnx6Error(f"inode {number} does not exist")
        return INODE.unpack(self._slice(self._inode_runs, (number - 1) * INODE.size, INODE.size))

    def _names(self, data, path):
        for at in range(0, len(data) - 31, 32):
            number, length = struct.unpack_from("<IB", data, at)
            if not number or not length:
                continue
            if length <= SHORT_NAME_MAX:
                name = data[at + 5:at + 5 + length]
            else:
                index = struct.unpack_from("<I", data, at + 8)[0]
                raw = self._slice(self._name_runs, index * self.block_size, 512)
                size = struct.unpack_from("<H", raw)[0]
                if not SHORT_NAME_MAX < size <= 510:
                    raise Qnx6Error(f"{path}: bad long name")
                name = raw[2:2 + size]
            if b"/" in name or b"\0" in name:
                raise Qnx6Error(f"{path}: bad name {name!r}")
            yield number, name.decode("utf-8", "surrogateescape")

    def walk(self):
        """Yield (path, inode fields, runs) for everything reachable from the root."""
        pending, seen_dirs = [("/", ROOT_INODE)], set()
        while pending:
            path, number = pending.pop()
            fields = self._inode(number)
            size, mode, pointers, levels = fields[0], fields[7], fields[9:25], fields[25]
            kind = stat.S_IFMT(mode)
            if kind not in (stat.S_IFREG, stat.S_IFDIR, stat.S_IFLNK):
                yield path, fields, ()
                continue
            runs = self._runs(f"inode {number}", size, pointers, levels)
            yield path, fields, runs
            if kind == stat.S_IFDIR:
                if number in seen_dirs:
                    raise Qnx6Error(f"{path}: directory loop")
                seen_dirs.add(number)
                names = set()
                for child, name in self._names(self.data(runs), path):
                    if name in names:
                        raise Qnx6Error(f"{path}: duplicate entry {name}")
                    names.add(name)
                    if name not in (".", ".."):
                        pending.append((path.rstrip("/") + "/" + name, child))
            elif not stat.S_ISREG(mode) and not stat.S_ISLNK(mode):
                raise Qnx6Error(f"{path}: unknown inode type {mode:o}")

    def read(self, path):
        for item, fields, runs in self.walk():
            if item == path and stat.S_ISREG(fields[7]):
                return self.data(runs)
        raise FileNotFoundError(path)

    def snapshot(self, cache=None, dirty=()):
        """Return {path: Entry}. Walking also checks the whole block tree.

        `cache` keeps hashes between images that share a base. A cached hash is used
        only for a file with the same blocks, none of which is in `dirty`, a list of
        (start, end) byte ranges of the volume that may have been written.
        """
        cache = {} if cache is None else cache
        tree, dirty = {}, merge(dirty)
        starts = [start for start, _ in dirty]

        def written(offset, end):
            at = bisect.bisect_left(starts, end) - 1       # last range that starts before `end`
            return at >= 0 and dirty[at][1] > offset

        for path, fields, runs in self.walk():
            size, uid, gid, mode = fields[0], fields[1], fields[2], fields[7]
            kind, content = "special", ""
            if stat.S_ISDIR(mode):
                kind, size = "dir", 0
            elif stat.S_ISLNK(mode):
                kind = "link"
                content = self.data(runs).decode("utf-8", "surrogateescape")
            elif stat.S_ISREG(mode):
                kind = "file"
                touched = any(offset is not None and written(offset, offset + length) for offset, length in runs)
                content = None if touched else cache.get((size, runs))
                if content is None:
                    h = hashlib.sha256()
                    for chunk in self._chunks(runs):
                        h.update(chunk)
                    content = h.hexdigest()
                    if not touched:
                        cache[(size, runs)] = content
            tree[path] = Entry(kind, stat.S_IMODE(mode), uid, gid, size, content)
        return tree
