import hashlib
import io
import random
import shutil
import tempfile
import unittest
from pathlib import Path

from . import disk, qnx6
from .engine_build import QEMU_IMG
from .qnx6_fixture import FILE, LINK, image


def reseal(data, offset):
    """Recompute a superblock checksum after an edit."""
    body = bytes(data[offset + 8:offset + 512])
    data[offset + 4:offset + 8] = qnx6.crc32_be(body).to_bytes(4, "little")


class Qnx6Test(unittest.TestCase):
    """The reader and qnx6_fixture were both checked against Linux's own qnx6 driver."""

    def setUp(self):
        rng = random.Random(1)
        self.tree = {
            "/eso/bin/apps/tool": (FILE | 0o755, rng.randbytes(700_123)),        # two indirection levels
            "/etc/pf.conf": (FILE | 0o644, b"block in\n"),
            "/etc/empty": (FILE | 0o600, b""),
            "/etc/" + "a-name-longer-than-27-characters.json": (FILE | 0o644, b"{}"),
            "/sparse": (FILE | 0o644, b"a" * 1024 + bytes(300 * 1024) + b"end"),
            "/link": (LINK | 0o777, b"etc/pf.conf"),
        }
        self.data = bytearray(image(self.tree))
        self.second = len(self.data) - qnx6.SUPERBLOCK_AREA

    def test_contents_modes_links_and_long_names(self):
        for block_size in (1024, 4096):
            snapshot = qnx6.Volume(io.BytesIO(image(self.tree, block_size=block_size))).snapshot()
            for path, (mode, content) in self.tree.items():
                entry = snapshot[path]
                self.assertEqual(entry.mode, mode & 0o7777, path)
                expected = "etc/pf.conf" if entry.kind == "link" else hashlib.sha256(content).hexdigest()
                self.assertEqual(entry.content, expected, path)
            self.assertEqual(snapshot["/eso/bin"].kind, "dir")
            self.assertEqual(len(snapshot), len(self.tree) + 5)

    def test_checksum_is_the_kernel_crc32_be(self):
        self.assertEqual(qnx6.crc32_be(b"123456789"), 0x89a1897f)

    def test_highest_valid_serial_wins(self):
        volume = qnx6.Volume(io.BytesIO(self.data))
        self.assertEqual((volume.super.serial, volume.valid_superblocks), (10, 2))
        self.data[self.second + 8:self.second + 16] = (11).to_bytes(8, "little")
        reseal(self.data, self.second)
        self.assertEqual(qnx6.Volume(io.BytesIO(self.data)).super.serial, 11)
        self.data[self.second + 100] ^= 1                    # torn write of the newer copy
        volume = qnx6.Volume(io.BytesIO(self.data))
        self.assertEqual((volume.super.serial, volume.valid_superblocks), (10, 1))

    def test_first_superblock_lost(self):
        self.data[qnx6.BOOT_BLOCKS:qnx6.BOOT_BLOCKS + 512] = bytes(512)
        volume = qnx6.Volume(io.BytesIO(self.data))
        self.assertEqual(volume.super.serial, 9)
        self.assertIn("/etc/pf.conf", volume.snapshot())
        self.data[self.second:self.second + 512] = bytes(512)
        with self.assertRaisesRegex(qnx6.Qnx6Error, "no valid superblock"):
            qnx6.Volume(io.BytesIO(self.data))

    def test_damaged_trees_are_reported(self):
        # Root node 0 describes the inode table; its first pointer is at 72 + 8.
        pointer = qnx6.BOOT_BLOCKS + qnx6.SUPERBLOCK.size + 8
        table = int.from_bytes(self.data[pointer:pointer + 4], "little")
        inodes = qnx6.BOOT_BLOCKS + qnx6.SUPERBLOCK_AREA + table * 1024
        block = inodes + 128 + 36                            # first block pointer of inode 2
        for value, message in ((0x00ffffff, "outside the filesystem"), (table, "belongs to both")):
            damaged = bytearray(self.data)
            damaged[block:block + 4] = value.to_bytes(4, "little")
            with self.assertRaisesRegex(qnx6.Qnx6Error, message):
                qnx6.Volume(io.BytesIO(damaged)).snapshot()

    def test_cached_hashes_are_not_trusted_for_written_ranges(self):
        cache, stream = {}, io.BytesIO(self.data)
        before = qnx6.Volume(stream).snapshot(cache)
        at = self.data.index(b"block in\n")
        stream.seek(at)
        stream.write(b"BLOCK")
        self.assertEqual(qnx6.Volume(stream).snapshot(cache), before)            # nobody said it changed
        after = qnx6.Volume(stream).snapshot(cache, dirty=[(at, at + 5)])
        self.assertEqual({p for p in after if after[p] != before[p]}, {"/etc/pf.conf"})


class DiskTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.parts = {}
        for name in disk.MOUNTS:
            self.parts[name] = self.root / name
            self.parts[name].write_bytes(image({f"/{name}.txt": (FILE | 0o644, name.encode())}))

    def test_compose_and_read_back(self):
        target = disk.compose(self.root / "disk.img", self.parts)
        copy = disk.clone(target, self.root / "copy.img")
        self.assertEqual(target.read_bytes(), copy.read_bytes())
        with copy.open("rb") as stream:
            table = disk.partitions(stream)
            self.assertEqual(list(table), ["app", "system", "persist"])
            self.assertTrue(all(start % disk.ALIGN == 0 for start, _ in table.values()))
            self.assertEqual(set(disk.snapshots(stream)), {
                "/mnt/app", "/mnt/app/app.txt", "/mnt/system", "/mnt/system/system.txt",
                "/mnt/persist", "/mnt/persist/persist.txt"})
            self.assertEqual(disk.read_file(stream, "/mnt/system/system.txt"), b"system")
        with self.assertRaises(FileExistsError):             # never write over an existing disk
            disk.compose(target, self.parts)

    def test_missing_partition_is_refused(self):
        del self.parts["persist"]
        with self.assertRaisesRegex(ValueError, "Unexpected partitions"):
            disk.compose(self.root / "disk.img", self.parts)

    def test_card_becomes_a_fat_partition(self):
        qemu_img = QEMU_IMG if QEMU_IMG.is_file() else shutil.which("qemu-img")
        if not qemu_img:
            self.skipTest("needs qemu-img (lab.sh build)")
        script = self.root / "sd/mod/custom.sh"
        script.parent.mkdir(parents=True)
        script.write_text("echo installer payload\n")
        self.parts["card"] = disk.card_image(self.root / "card", self.root / "sd", qemu_img)
        target = disk.compose(self.root / "disk.img", self.parts)
        with target.open("rb") as stream:
            start, size = disk.partitions(stream)["card"]
            stream.seek(start)
            boot = stream.read(512)
            self.assertEqual(boot[54:59], b"FAT16")
            self.assertEqual(int.from_bytes(boot[28:32], "little") * 512, start)
            stream.seek(start)
            self.assertIn(b"echo installer payload\n", stream.read(8 << 20))
        self.assertLess(target.stat().st_blocks * 512, 16 << 20)      # sparse despite 512 MB of FAT16


if __name__ == "__main__":
    unittest.main()
