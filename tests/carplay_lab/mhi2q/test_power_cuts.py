import io
from pathlib import Path
import random
import subprocess
import tempfile
import unittest
import unittest.mock

from . import disk, power_cuts, writelog
from .engine_build import QEMU_IMG
from .qnx6 import Volume, merge
from .qnx6_fixture import FILE, image
from .test_install_e2e import CONFIG, STOCK, SUFFIX, WholeRun, file, installed
from .writelog import DISCARD, FLUSH, FUA, SECTOR


def make_log(items, sector=SECTOR):
    """Build a log from (byte offset, data, flags) items; a flush has no data."""
    out = bytearray(writelog.SUPER.pack(writelog.MAGIC, writelog.VERSION, len(items), sector).ljust(sector, b"\0"))
    for offset, data, flags in items:
        out += writelog.ENTRY.pack(offset // sector, len(data) // sector, flags, 0).ljust(sector, b"\0")
        out += b"" if flags & DISCARD else data
    return io.BytesIO(bytes(out))


def block(letter, count=1):
    return letter.encode() * SECTOR * count


class MainTest(unittest.TestCase):
    def test_whole_run(self):
        result, message = WholeRun(self).run(power_cuts, "--seed", "7", "--kills", "1", "--replays", "4", "--boots", "1")
        self.assertIsNone(message)
        self.assertTrue(result["passed"])
        self.assertEqual(list(result["phases"]), ["install", "update", "uninstall"])
        for phase in result["phases"].values():
            self.assertEqual(phase["replays"], {"writes": 1, "flushes": 1, "disks_checked": 4, "disks_booted": 1})


class WriteLogTest(unittest.TestCase):
    def setUp(self):
        self.items = [(0, block("a", 4), 0), (0, b"", FLUSH), (512, block("b"), 0), (1024, block("c"), FUA),
                      (512, block("d", 3), 0), (0, b"", FLUSH), (0, block("e", 2), 0)]
        self.log = make_log(self.items)
        self.entries = writelog.read(self.log)
        self.start = b"." * 2048

    def disk_after(self, cut):
        stream = io.BytesIO(self.start)
        with writelog.Replay(stream, self.log, self.entries).after(cut) as dirty:
            data = stream.getvalue()
        for at in range(0, len(data), SECTOR):               # every change is announced
            if data[at:at + SECTOR] != self.start[at:at + SECTOR]:
                self.assertTrue(any(a <= at < b for a, b in dirty))
        return data

    def test_log_sectors_and_bad_logs(self):
        self.assertEqual([(e.offset, e.size, e.flags) for e in self.entries],
                         [(o, len(d), f) for o, d, f in self.items])
        big = writelog.read(make_log([(8192, bytes(4096), 0), (0, b"", FLUSH)], sector=4096))
        self.assertEqual((big[0].offset, big[0].size, big[1].flags), (8192, 4096, FLUSH))
        with self.assertRaises(ValueError):
            writelog.read(io.BytesIO(bytes(512)))
        with self.assertRaisesRegex(ValueError, "ends early"):
            writelog.read(io.BytesIO(self.log.getvalue()[:1024 + 2048]))

    def test_lost_torn_and_restored_writes(self):
        cut = writelog.Cut(at=4, durable=2, kept=(3,), torn=SECTOR)         # b lost, c kept, d half done
        self.assertEqual(self.disk_after(cut), block("a") + block("d") + block("c") + block("a"))
        stream = io.BytesIO(self.start)
        replay = writelog.Replay(stream, self.log, self.entries)
        with replay.after(cut):
            pass
        self.assertEqual(stream.getvalue(), block("a", 4))                  # only the flushed part stays
        with self.assertRaises(ValueError):
            replay.advance(1)

    def test_cuts_respect_flushes_and_fua(self):
        seen = set()
        for cut in writelog.cuts(self.entries, 500, random.Random(3)):
            flushes = [i + 1 for i, e in enumerate(self.entries[:cut.at]) if e.flags & FLUSH]
            self.assertEqual(cut.durable, flushes[-1] if flushes else 0)
            self.assertTrue(all(cut.durable <= i < cut.at for i in cut.kept))
            self.assertTrue(not cut.durable <= 3 < cut.at or 3 in cut.kept)  # FUA is never lost
            self.assertEqual(cut.torn % SECTOR, 0)
            seen.add(cut)
        self.assertGreater(len(seen), 12)
        again = list(writelog.cuts(self.entries, 500, random.Random(3)))
        self.assertEqual(set(again), seen)                                  # the seed is enough to repeat

    def test_without_flushes_only_the_last_writes_are_at_risk(self):
        entries = writelog.read(make_log([(0, block("a"), 0)] * 400))
        for cut in writelog.cuts(entries, 50, random.Random(1), first=300, window=10):
            self.assertEqual(cut.durable, cut.at - 10)

    @unittest.skipUnless(QEMU_IMG.is_file(), "lab engine is not built")
    def test_log_written_by_the_lab_engine(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "disk").write_bytes(bytes(1 << 20))
            (root / "log").touch()
            options = "driver=blklogwrites,file.driver=file,file.filename={0}/disk,log.driver=file," \
                      "log.filename={0}/log,log-super-update-interval=1".format(root)
            subprocess.run([QEMU_IMG, "bench", "-w", "-c", "50", "-d", "4", "-s", "4096", "--pattern=7",
                            "--flush-interval=10", "--image-opts", options], check=True, stdout=subprocess.DEVNULL)
            with (root / "log").open("rb") as log:
                entries = writelog.read(log)
                self.assertEqual(sum(1 for e in entries if e.size), 50)
                self.assertTrue(any(e.flags & FLUSH for e in entries))
                stream = io.BytesIO(bytes(1 << 20))
                writelog.Replay(stream, log, entries).advance(len(entries))
            self.assertEqual(stream.getvalue(), (root / "disk").read_bytes())


class DamageTest(unittest.TestCase):
    def damage(self, now, before=STOCK, after=None):
        return power_cuts.damage(STOCK, before, installed() if after is None else after, now)

    def test_any_mix_of_whole_files_is_accepted(self):
        now = {**STOCK, CONFIG + SUFFIX: file(b"stock"), CONFIG + ".carplay-new.123": file(b"par"),
               CONFIG + SUFFIX + ".tmp.9": file(b"")}
        self.assertEqual(self.damage(now), [])
        self.assertEqual(self.damage(installed()), [])
        self.assertEqual(self.damage(STOCK, before=installed(), after=STOCK), [])

    def test_broken_states_are_named(self):
        gone = {p: e for p, e in STOCK.items() if p != CONFIG}
        unprotected = {p: e for p, e in installed().items() if not p.endswith(SUFFIX)}
        for now, text in ((gone, "missing"), ({**installed(), CONFIG: file(b"pat")}, "torn or mixed"),
                          ({**STOCK, "/mnt/app/x": file(b"")}, "neither before nor after"),
                          (unprotected, "without its stock backup"),
                          ({**installed(), CONFIG + SUFFIX: file(b"sto")}, "torn or mixed")):
            self.assertIn(text, " ".join(self.damage(now)))

    def test_cached_hashes_survive_only_outside_written_ranges(self):
        data = bytearray(image({"/a": (FILE | 0o644, b"a" * 5000), "/b": (FILE | 0o644, b"b" * 5000)}))
        cache = {}
        Volume(io.BytesIO(data)).snapshot(cache)
        at = data.index(b"b" * 1024)
        data[at] = 0
        fresh = Volume(io.BytesIO(data)).snapshot({})
        ranges = [(at + 512, at + 600), (at, at + 512), (0, 1)]
        self.assertEqual(Volume(io.BytesIO(data)).snapshot(cache, ranges), fresh)
        self.assertNotEqual(Volume(io.BytesIO(data)).snapshot(cache, [(at + 1024 * 8, at + 1024 * 9)]), fresh)
        self.assertEqual(merge(ranges), [[0, 1], [at, at + 600]])


class ReplayPhaseTest(unittest.TestCase):
    """Replays over a real disk image with small QNX6 volumes."""

    def run_replays(self, writes):
        """`writes(app partition offset, stock volume, patched volume)` gives the log items."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stock = image({"/etc/pf.conf": (FILE | 0o644, b"s" * 3000)})
            patched = image({"/etc/pf.conf": (FILE | 0o644, b"p" * 3000)}, serial=11)
            for name in ("app", "system", "persist"):
                (root / name).write_bytes(stock)
            start = disk.compose(root / "start.img", {n: root / n for n in ("app", "system", "persist")})
            with start.open("rb") as stream:
                before, offset = disk.snapshots(stream), disk.partitions(stream)["app"][0]
            log = root / "log"
            log.write_bytes(make_log(writes(offset, stock, patched)).getvalue())
            phase = power_cuts.Phase("install", "", start, before, before, {})
            phase.after = {**before, "/mnt/app/etc/pf.conf": file(b"p" * 3000)}

            class Lab:
                directory, menus, commands = root, [], []

                def menu(self, name, image, installed):
                    self.menus.append(name)

                def run_step(self, name, command, image, env):
                    return 0
            phase.finished = lambda tree: []
            lab = Lab()
            return power_cuts.replays(lab, phase, {}, log, 60, 2, random.Random(5)), lab

    def test_one_flushed_transaction_is_safe(self):
        def writes(offset, _stock, patched):
            return [(offset, patched, FUA), (0, b"", FLUSH)]
        # The whole volume in one write can still tear, so allow only untorn cuts here.
        with unittest.mock.patch.object(power_cuts.writelog, "cuts", lambda e, n, r, first: iter(
                [writelog.Cut(k, k if k == 2 else 0, (0,) if k == 1 else (), 0) for k in (0, 1, 2)])):
            result, lab = self.run_replays(writes)
        self.assertEqual((result["writes"], result["flushes"]), (1, 1))

    def test_overwriting_a_file_in_place_is_caught(self):
        def writes(offset, stock, patched):
            changed = [at for at in range(0, len(stock), SECTOR) if stock[at:at + SECTOR] != patched[at:at + SECTOR]]
            return [(offset + at, patched[at:at + SECTOR], 0) for at in changed]
        with self.assertRaisesRegex(AssertionError, "torn or mixed content|unreadable volume"):
            self.run_replays(writes)


class KillTest(unittest.TestCase):
    def test_kill_comes_after_the_command_started(self):
        from .test_install_e2e import LabTest
        helper = LabTest()
        helper.setUp()
        self.addCleanup(helper.doCleanups)
        lab = helper.lab("""
            time.sleep(1); serial.write('MHI2Q_STEP_START\\n'); serial.flush(); time.sleep(60)
            """)
        self.assertIsNone(lab.run_step("kill", "true", helper.root / "disk.img", kill_after=.5))

    def test_log_is_part_of_the_disk_chain(self):
        plain, logged = disk.device_arguments("d"), disk.device_arguments("d", "w,l")
        self.assertNotIn("blklogwrites", " ".join(plain))
        self.assertIn("filename=w,,l", " ".join(logged))
        self.assertEqual(plain[-2:], logged[-2:])


if __name__ == "__main__":
    unittest.main()
