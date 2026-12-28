"""One persistent disk for the guest: the stock partitions, writable, plus the SD card.

The kits map the partitions read-only from guest RAM, so nothing survives a reboot.
Here they are partitions of a single raw image behind an emulated USB disk, like the
partitions of the unit's eMMC. Killing QEMU is then a power cut: writes the guest
still had in memory are gone, completed ones are on the image.
"""
import json
from pathlib import Path
import struct
import subprocess
import tempfile

from .qnx6 import Volume

SECTOR = 512
ALIGN = 1 << 20
# Partition types give each volume a stable QNX name (/dev/hd0t177, ...).
TYPES = {"app": 177, "system": 178, "persist": 179, "card": 6}
MOUNTS = {"app": "/mnt/app", "system": "/mnt/system", "persist": "/mnt/persist"}


def copy_sparse(source, target, offset=0, skip=0, size=None):
    """Copy `size` bytes of the file `source` into the open file `target`, leaving zero blocks as holes."""
    with Path(source).open("rb") as stream:
        stream.seek(skip)
        left = Path(source).stat().st_size - skip if size is None else size
        while left:
            block = stream.read(min(ALIGN, left))
            if not block:
                raise ValueError(f"{source} ends early")
            if block.count(0) != len(block):
                target.seek(offset)
                target.write(block)
            offset += len(block)
            left -= len(block)


def compose(target, parts):
    """Write an MBR disk to the new file `target` from {name: partition image}."""
    if set(parts) - set(TYPES) or not {"app", "system", "persist"} <= set(parts):
        raise ValueError(f"Unexpected partitions {sorted(parts)}")
    table, start = b"", ALIGN
    with Path(target).open("xb") as disk:
        for name in (n for n in TYPES if n in parts):
            size = Path(parts[name]).stat().st_size
            if not size or size % SECTOR:
                raise ValueError(f"{parts[name]} is not a whole number of sectors")
            copy_sparse(parts[name], disk, start)
            if name == "card":           # FAT records how many sectors precede it
                disk.seek(start + 28)
                disk.write(struct.pack("<I", start // SECTOR))
            table += struct.pack("<B3sB3sII", 0, b"\xfe\xff\xff", TYPES[name], b"\xfe\xff\xff",
                                 start // SECTOR, size // SECTOR)
            start += -(-size // ALIGN) * ALIGN
        disk.truncate(start)
        disk.seek(446)
        disk.write(table.ljust(64, b"\0") + b"\x55\xaa")
    return Path(target)


def clone(source, target):
    """Copy a disk image, sparse, to a new file."""
    source = Path(source)
    with Path(target).open("xb") as out:
        copy_sparse(source, out)
        out.truncate(source.stat().st_size)
    return Path(target)


def partitions(stream):
    """Return {name: (byte offset, byte size)} from the partition table."""
    stream.seek(0)
    sector = stream.read(SECTOR)
    if len(sector) != SECTOR or sector[510:] != b"\x55\xaa":
        raise ValueError("The disk has no partition table")
    names, found = {v: k for k, v in TYPES.items()}, {}
    for at in range(446, 510, 16):
        kind, first, count = sector[at + 4], *struct.unpack_from("<II", sector, at + 8)
        if kind:
            found[names[kind]] = (first * SECTOR, count * SECTOR)
    return found


def snapshots(stream, cache=None, dirty=()):
    """Read the three QNX6 partitions of an open disk as {absolute path: Entry}."""
    cache, table, tree = {} if cache is None else cache, partitions(stream), {}
    for name, mount in MOUNTS.items():
        start, size = table[name]
        local = [(a - start, b - start) for a, b in dirty if b > start and a < start + size]
        volume = Volume(stream, start, size)
        for path, entry in volume.snapshot(cache.setdefault(name, {}), local).items():
            tree[mount + path.rstrip("/")] = entry
    return tree


def read_file(stream, path):
    for name, mount in MOUNTS.items():
        if path.startswith(mount + "/"):
            start, size = partitions(stream)[name]
            return Volume(stream, start, size).read(path[len(mount):])
    raise FileNotFoundError(path)


def card_image(target, directory, qemu_img):
    """Pack a directory (an unzipped M.I.B. card) as a FAT16 partition image."""
    source = {"driver": "raw", "file": {"driver": "vvfat", "dir": str(Path(directory).resolve()),
                                        "fat-type": 16, "label": "MIB"}}
    with tempfile.TemporaryDirectory(dir=Path(target).parent) as tmp:
        whole = Path(tmp) / "card.raw"
        subprocess.run([qemu_img, "convert", "-O", "raw", "json:" + json.dumps(source), whole], check=True)
        with whole.open("rb") as stream:
            sector = stream.read(SECTOR)
        first, count = struct.unpack_from("<II", sector, 446 + 8)
        if sector[510:] != b"\x55\xaa" or not first:
            raise ValueError("qemu-img produced no FAT partition")
        with Path(target).open("xb") as out:
            copy_sparse(whole, out, skip=first * SECTOR, size=count * SECTOR)
            out.truncate(count * SECTOR)
    return Path(target)


def _escape(path):
    return str(path).replace(",", ",,")


def device_arguments(disk, log=None):
    """QEMU arguments for the disk. Cache mode `writeback` keeps guest flushes visible.

    With `log`, an existing empty file, QEMU also records every write and flush in it
    (writelog.py). The log's entry count is updated at each entry, so it is right after a kill.
    """
    nodes = ["-blockdev", f"driver=file,node-name=disk-file,filename={_escape(disk)}"]
    if log is None:
        nodes += ["-blockdev", "driver=raw,node-name=disk,file=disk-file"]
    else:
        nodes += ["-blockdev", f"driver=file,node-name=log-file,filename={_escape(log)}",
                  "-blockdev", "driver=raw,node-name=log,file=log-file",
                  "-blockdev", "driver=blklogwrites,node-name=disk,file=disk-file,log=log,"
                               "log-super-update-interval=1"]
    return [*nodes, "-device", "usb-storage,drive=disk,removable=off,serial=MHI2Q-LAB"]
