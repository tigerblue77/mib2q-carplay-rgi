import contextlib
import io
import json
from pathlib import Path
import re
import stat
import struct
import tempfile
import unittest
from unittest import mock

from . import qnx6_fixture, split
from .profiles import LIBRARIES, LSD_JXE

FILE, DIR, LINK = stat.S_IFREG, stat.S_IFDIR, stat.S_IFLNK
TRAIN = "MHI2Q_ER_AUG22_P5152"                       # its lsd.jxe size is not known yet
HMI = {"ifs": (DIR | 0o755, None), "ifs/lsd.jxe": (FILE | 0o644, b"jxe" * 3000), "ifs/jre/bin/j9": (FILE | 0o755, b"j9"),
       "ifs/jre/lib": (LINK | 0o777, "bin"), "ifs/empty": (DIR | 0o700, None), "proc/boot/other": (FILE | 0o644, b"x")}


def ifs(files, prefix=b"startup code", flag=0):
    """A raw image filesystem: header, directory, then the file contents."""
    records, data, names = [], b"", list(files.items())
    lengths = [((24 + {FILE: 8, LINK: 4, DIR: 0}[stat.S_IFMT(m)] + len(p.encode()) + 1
                 + (len(c) + 1 if stat.S_ISLNK(m) else 0)) + 3) & ~3 for p, (m, c) in names]
    base = 92 + sum(lengths) + 4
    for inode, ((path, (mode, content)), length) in enumerate(zip(names, lengths), 1):
        name, extra = path.encode() + b"\0", b""
        if stat.S_ISREG(mode):
            extra = struct.pack("<II", base + len(data), len(content))
            data += content
        elif stat.S_ISLNK(mode):
            extra = struct.pack("<HH", len(name), len(content))
            name += content.encode() + b"\0"
        records.append((struct.pack("<HHIIIII", length, 0, inode | flag, mode, 0, 0, 0) + extra + name).ljust(length, b"\0"))
    directory = b"".join(records) + bytes(4)
    header = b"imagefs\0" + struct.pack("<III", base + len(data), 92 + len(directory), 92)
    return prefix + header.ljust(92, b"\0") + directory + data


def volume(*paths):
    return qnx6_fixture.image({p: (FILE | 0o644, b"stock") for p in paths})


def mkqnx6fsimg(work, _image, command):
    """Stands in for the QNX tool: it reads the build file that split.py wrote."""
    assert command == "mkqnx6fsimg hmi.build hmi.img"
    lines = (work / "hmi.build").read_text().splitlines()
    assert int(re.match(r"\[num_sectors=(\d+) ", lines[0])[1]) % 8 == 0
    tree = {}
    for line in lines[1:]:
        attributes, name, source = re.fullmatch(r"\[(.*?)\] (\"[^\"]+\"|[^=]+)(?:=(.+))?", line).groups()
        path, perms = "/" + name.strip('"'), re.search(r"perms=(\d+)", attributes)
        if "type=dir" in attributes:
            tree[path] = (DIR | int(perms[1], 8), b"")
        elif "type=link" in attributes:
            tree[path] = (LINK | 0o777, source.encode())
        else:
            tree[path] = (FILE | int(perms[1], 8), (work / source.removeprefix("/work/")).read_bytes())
    (work / "hmi.img").write_bytes(qnx6_fixture.image(tree))


class SplitTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.package, self.out = self.root / "package", self.root / "out"
        self.stage2 = {"ifs_hmi.img": (FILE | 0o644, ifs(HMI))}
        for library in LIBRARIES:
            _, image, path = library.split("/", 2)
            old = self.stage2.get(image + ".img", (0, {}))[1]
            self.stage2[image + ".img"] = (FILE | 0o644, {**old, path: (FILE | 0o755, path.encode())})
        self.stage2 = {n: (m, c if isinstance(c, bytes) else ifs(c)) for n, (m, c) in self.stage2.items()}
        self.put("app/10/default/app.img", volume("/eso/hmi/lsd/jars/a.jar", "/eso/bin/apps/dio_manager"))
        self.put("efs-sys/10/default/system.img", volume("/etc/eso/production/a.json"))
        self.put("mifs-stage2/10/default/ifs2.img", ifs(self.stage2))
        self.put("mifs-stage2/10/default/readme.txt", b"no image")
        self.release(TRAIN)

    def put(self, name, data):
        path = self.package / "MMX2QC" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def release(self, name):
        (self.package / "metainfo2.txt").write_text(f'[common]\nrelease = "{name}"\n')

    def run_split(self, *options, tool=mkqnx6fsimg):
        argv = ["split", "--profile", "mu1329-p5152", "--package", str(self.package), "--out", str(self.out), *options]
        output = io.StringIO()
        with mock.patch("sys.argv", argv), mock.patch.object(split, "docker", tool), contextlib.redirect_stdout(output):
            split.main()
        return output.getvalue()

    def fails(self, message, *options, **more):
        with self.assertRaisesRegex(SystemExit, message):
            self.run_split(*options, **more)
        self.assertFalse(self.out.exists())
        self.assertEqual([p.name for p in self.root.iterdir()], ["package"])

    def test_makes_what_pin_and_prepare_read(self):
        self.run_split()
        record = json.loads((self.out / "sources.json").read_text())
        self.assertTrue(record["train_named_by_package"])
        self.assertEqual((self.out / "firmware" / LSD_JXE).read_bytes(), HMI["ifs/lsd.jxe"][1])
        for library in LIBRARIES:
            self.assertEqual((self.out / "firmware" / library).read_bytes(), library.split("/", 2)[2].encode())
        for name in ("app", "system"):
            source = next(self.package.rglob(name + ".img"))
            self.assertEqual((self.out / f"images/{name}.img").read_bytes(), source.read_bytes())
        split.profiles.pin("mu1329-p5152", self.out / "images", self.out / "firmware", self.root / "data")
        with (self.out / "images/hmi.img").open("rb") as stream:
            tree = split.Volume(stream).snapshot()
        self.assertEqual(set(tree), {"/", "/lsd.jxe", "/jre", "/jre/bin", "/jre/bin/j9", "/jre/lib", "/empty"})
        self.assertEqual((tree["/jre/bin/j9"].mode, tree["/jre/lib"].content, tree["/empty"].mode), (0o755, "bin", 0o700))

    def test_compare_with_an_existing_hmi_image(self):
        self.run_split()
        old = self.root / "old.img"
        (self.out / "images/hmi.img").rename(old)
        split.shutil.rmtree(self.out)
        self.assertIn("same files", self.run_split("--compare-hmi", str(old)))
        split.shutil.rmtree(self.out)
        old.write_bytes(volume("/lsd.jxe"))
        with self.assertRaisesRegex(SystemExit, "paths of ifs_hmi differ"):
            self.run_split("--compare-hmi", str(old))

    def test_another_train_is_refused(self):
        self.release("MHI2Q_US_AUG22_P5087")
        self.fails("is MHI2Q_US_AUG22_P5087, not " + TRAIN)

    def test_an_unnamed_train_is_reported(self):
        self.release("something")
        self.assertIn("does not name its train", self.run_split())

    def test_pinned_and_known_values_are_checked(self):
        self.release("")
        with self.assertRaisesRegex(SystemExit, "lsd.jxe is 9000 bytes, expected 60608471"):
            self.run_split("--profile", "mu1329-p5092")

    def test_two_variants_need_a_choice(self):
        self.put("app/20/default/app.img", volume("/eso/hmi/lsd/jars/a.jar", "/eso/bin/apps/dio_manager", "/b"))
        self.fails("Choose with --variant")
        self.run_split("--variant", "10")

    def test_missing_or_foreign_parts(self):
        self.put("app/10/default/app.img", b"not a volume" * 10000)
        self.fails("No usable file in MMX2QC/app")

    def test_compressed_images_are_named(self):
        self.put("mifs-stage2/10/default/ifs2.img", b"LZOZ".ljust(4096, b"\0"))
        self.fails("LZOZ compressed")
        self.stage2["ifs_hmi.img"] = (FILE | 0o644, b"compressed")
        self.put("mifs-stage2/10/default/ifs2.img", ifs(self.stage2))
        self.fails("ifs_hmi holds no uncompressed")

    def test_damaged_directories_are_refused(self):
        for bad, message in (({"../x": (FILE | 0o644, b"")}, "unsafe path"), ({"/x": (FILE | 0o644, b"")}, "unsafe path")):
            with self.assertRaisesRegex(ValueError, message):
                list(split.ifs_entries(ifs(bad), "x"))
        raw = bytearray(ifs({"a": (FILE | 0o644, b"abc")}))
        struct.pack_into("<I", raw, len(b"startup code") + 92 + 28, 1 << 30)
        with self.assertRaisesRegex(ValueError, "leaves the image"):
            list(split.ifs_entries(bytes(raw), "x"))

    def test_programs_changed_by_mkifs_are_refused(self):
        self.stage2["ifs_hmi.img"] = (FILE | 0o644, ifs(HMI, flag=split.PROCESSED_ELF))
        self.put("mifs-stage2/10/default/ifs2.img", ifs(self.stage2))
        self.fails("mkifs changed .*/lsd.jxe")

    def test_a_bad_rebuild_is_refused(self):
        def loses_a_file(work, image, command):
            text = (work / "hmi.build").read_text()
            (work / "hmi.build").write_text("".join(x for x in text.splitlines(True) if "jre/bin/j9" not in x))
            mkqnx6fsimg(work, image, command)
        self.fails("differs from ifs_hmi: /jre/bin/j9", tool=loses_a_file)


if __name__ == "__main__":
    unittest.main()
