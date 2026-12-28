import contextlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import tempfile
import textwrap
from types import SimpleNamespace
import unittest
from unittest import mock
from zipfile import ZipFile

from . import disk, disk_guest, fake_unit, install_e2e
from .install_e2e import HOOK, JARS, SUFFIX
from .qnx6 import Entry
from .qnx6_fixture import FILE, image

CONFIG = "/mnt/system/etc/pf.conf"


def file(content, mode=0o644):
    return Entry("file", mode, 0, 0, len(content), install_e2e.hashlib.sha256(content).hexdigest())


FOLDER = Entry("dir", 0o755, 0, 0, 0, None)
STOCK = {"/mnt/app/root": FOLDER, "/mnt/system/etc": FOLDER, CONFIG: file(b"stock"),
         "/mnt/persist/var/fw/db": file(b"1")}
PAYLOAD = {HOOK: b"hook", JARS + "carplay_hook.jar": b"jar"}


def release(path, payload=PAYLOAD):
    with ZipFile(path, "w") as z:
        z.writestr("mod/custom.sh", "")
        for name, content in payload.items():
            z.writestr("mod/carplay/root" + name, content)
    return path


def installed():
    tree = dict(STOCK)
    tree.update({name: file(content) for name, content in PAYLOAD.items()})
    tree.update({CONFIG: file(b"patched"), CONFIG + SUFFIX: file(b"stock")})
    return tree


class CompareTest(unittest.TestCase):
    def test_identical_tree_is_clean_and_persist_may_change(self):
        now = {**STOCK, "/mnt/persist/var/fw/db": file(b"2"), "/mnt/persist/var/log/x": file(b"")}
        self.assertTrue(install_e2e.clean(install_e2e.compare(STOCK, now)))

    def test_every_kind_of_difference_fails(self):
        cases = {"changed content": {CONFIG: file(b"other")}, "changed mode": {CONFIG: file(b"stock", 0o755)},
                 "extra file": {"/mnt/app/new/file": file(b"")}, "persist": {"/mnt/persist/carplay/env": file(b"")}}
        for name, change in cases.items():
            self.assertFalse(install_e2e.clean(install_e2e.compare(STOCK, {**STOCK, **change})), name)
        less = {p: e for p, e in STOCK.items() if p != CONFIG}
        self.assertEqual(install_e2e.compare(STOCK, less)["missing"], [CONFIG])

    def test_empty_directories_are_only_reported(self):
        now = {**STOCK, "/mnt/app/root/hooks": FOLDER}
        difference = install_e2e.compare(STOCK, now)
        self.assertEqual(difference["empty_directories"], ["/mnt/app/root/hooks"])
        self.assertTrue(install_e2e.clean(difference))

    def test_installed_tree(self):
        payload = {n: install_e2e.hashlib.sha256(c).hexdigest() for n, c in PAYLOAD.items()}
        self.assertEqual(install_e2e.check_installed(STOCK, installed(), payload), [])
        for change, text in (({CONFIG + SUFFIX: file(b"patched")}, "backup differs"),
                             ({HOOK: file(b"torn")}, "differs from the installer"),
                             ({CONFIG + ".carplay-new.12": file(b"")}, "staging file"),
                             ({"/mnt/system/etc/mcd.conf": file(b"x")}, None)):
            problems = install_e2e.check_installed(STOCK, {**installed(), **change}, payload)
            if text:
                self.assertIn(text, " ".join(problems))
        unprotected = {p: e for p, e in installed().items() if not p.endswith(SUFFIX)}
        self.assertIn("changed without a backup",
                      " ".join(install_e2e.check_installed(STOCK, unprotected, payload)))


class ScriptTest(unittest.TestCase):
    def test_scripts_parse_and_name_the_installed_files(self):
        shell = shutil.which("mksh") or shutil.which("ksh") or "sh"
        env = install_e2e.e2p_environment("MHI2Q_ER_AUG22_P5092")
        step = install_e2e.step_script(install_e2e.installer("install"), env)
        for script in (step, install_e2e.menu_script(True), install_e2e.menu_script(False), disk_guest.menu_script()):
            subprocess.run([shell, "-n"], input=script.encode(), check=True)
        self.assertIn(HOOK, install_e2e.menu_script(True))
        self.assertNotIn("patch.tar", install_e2e.menu_script(True))
        self.assertNotIn("HmiProbe", install_e2e.menu_script(False))

    def test_the_installers_own_parser_reads_the_train(self):
        guard = install_e2e.ROOT / "deploy/binpatch/stock_guard.sh"
        text = guard.read_text()
        functions = text[text.index("e2p_bytes() {"):text.index("\n}\n", text.index("read_train() {")) + 3]
        with tempfile.TemporaryDirectory() as tmp:
            for train in ("MHI2Q_ER_AUG22_P5092", "MHI2Q_US_AUG22_P5087"):
                env = dict(os.environ, STOCK_TMP=tmp, **install_e2e.e2p_environment(train))
                shell = shutil.which("mksh") or shutil.which("bash")
                out = subprocess.run([shell, "-c", functions + 'read_train; echo "$TRAIN"'], env=env,
                                     capture_output=True, text=True, check=True).stdout
                self.assertEqual(out.strip(), train)

    def test_boot_script_mounts_the_disk_and_seeds_nothing_twice(self):
        script = disk_guest.boot_script(72163328)
        self.assertEqual(script.count("/proc/boot/io-usb "), 1)
        self.assertEqual(script.count("devb-ram ram"), 1)
        self.assertLess(script.index("/dev/hd0t177 60"), script.index("/dev/hd1t77 /ramdisk"))
        self.assertLess(script.index("/dev/hd1t77 /ramdisk"), script.index("control.sh\ndisplay_msg"))
        self.assertEqual(script.count("sync=optional /dev/hd0t17"), 3)
        self.assertNotIn("0x80000000", script)
        self.assertLess(script.index("hd0t179"), script.index("servicemgr"))


class LabTest(unittest.TestCase):
    """A stand-in for QEMU checks how the host drives a boot."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def lab(self, body, timeout=20):
        engine = self.root / "engine"
        engine.write_text("#!/usr/bin/env python3\nimport sys, time\nserial = open('serial.log', 'w')\n"
                          "script = open('control.sh').read()\n" + textwrap.dedent(body))
        engine.chmod(0o755)
        return install_e2e.Lab(self.root, self.root / "kit", self.root / "kit-disk", str(engine), timeout)

    def test_exit_code_is_read_from_a_complete_line(self):
        lab = self.lab("""
            assert 'custom.sh' in script and script.endswith('\\n')
            serial.write('MHI2Q_STEP_RC 1'); serial.flush(); time.sleep(1)
            serial.write('3\\n'); serial.flush(); time.sleep(60)
            """)
        self.assertEqual(lab.run_step("x", install_e2e.installer("install"), self.root / "disk.img"), 13)

    def test_early_exit_and_timeout_fail(self):
        with self.assertRaisesRegex(RuntimeError, "stopped early"):
            self.lab("").run_step("a", "true", self.root / "disk.img")
        lab = self.lab("time.sleep(60)", timeout=1)
        lab.boots = 5
        with self.assertRaises(TimeoutError):
            lab.run_step("b", "true", self.root / "disk.img")

    def test_only_the_hmi_volume_is_mapped_from_ram(self):
        command = self.lab("").command(self.root, self.root / "d,isk.img", self.root / "qmp")
        text = " ".join(map(str, command))
        self.assertNotIn("app.img", text)
        self.assertNotIn("system.img", text)
        self.assertIn("control.sh,addr=0xd1000000", text)
        self.assertIn("hmi.img,addr=0xc0000000", text)
        self.assertIn("mhi2q-ehci=on", text)
        self.assertEqual(command.count("-device"), sum(str(c).startswith(("loader,", "usb-")) for c in command))


class FakeLab:
    def __init__(self, trees, codes=None):
        self.trees, self.codes, self.log = iter(trees), codes or {}, []

    def menu(self, name, image, installed):
        self.log.append((name, installed))

    def run_step(self, name, command, image, env):
        self.log.append((name, command))
        return self.codes.get(name, 0)


class ScenarioTest(unittest.TestCase):
    def run_scenario(self, trees, codes=None, names=("install", "uninstall")):
        with tempfile.TemporaryDirectory() as tmp:
            archives = {name: release(Path(tmp) / f"{name}.zip") for name in names}
            lab = FakeLab(trees, codes)
            steps = [s for s, _ in install_e2e.scenario(lab, None, archives, {}, lambda _image: next(lab.trees))]
        return lab, steps

    def test_full_cycle(self):
        lab, steps = self.run_scenario([STOCK, installed(), installed(), STOCK],
                                       names=("install", "uninstall", "previous"))
        self.assertEqual(steps[-1], "menu after uninstall")
        self.assertEqual([v for n, v in lab.log if n.endswith("menu")], [False, True, True, False])
        self.assertIn("/previous/", dict(lab.log)["install"])
        self.assertIn("/install/", dict(lab.log)["update"])

    def test_failures_stop_the_cycle(self):
        with self.assertRaisesRegex(AssertionError, "exited with 1"):
            self.run_scenario([STOCK], {"install": 1})
        left = {**STOCK, "/mnt/app/root/hooks/x": file(b"")}
        with self.assertRaisesRegex(AssertionError, "not back to stock"):
            self.run_scenario([STOCK, installed(), installed(), left])


class WholeRun:
    """Runs a command's main() from its command line, with fake_unit.py in place of QEMU."""

    def __init__(self, test):
        tmp = tempfile.TemporaryDirectory()
        test.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.kit, self.folder = self.root / "kit", self.root / "kit-disk"
        for path in (self.kit, self.folder, (self.root / "mib" / install_e2e.MICROPYTHON).parent):
            path.mkdir(parents=True)
        (self.root / "mib" / install_e2e.MICROPYTHON).write_bytes(b"mp")
        for path, name in ((self.kit / "app.img", "app"), (self.kit / "system.img", "system"),
                           (self.folder / "persist.img", "persist")):
            path.write_bytes(fake_unit.volume(fake_unit.STOCK[name]))
        release(self.root / "install.zip", {HOOK: b"hook", JARS + "carplay_hook.jar": b"jar"})
        release(self.root / "uninstall.zip", {})

    def run(self, module, *options):
        """Return the result.json of the run, and the SystemExit message if it failed."""
        profile = SimpleNamespace(name="mu1329-p5092", train="MHI2Q_ER_AUG22_P5092", pins_source="local")
        manifest = {"sources": {"devb-umass": "firmware", "awk": "sdk"}}

        def card(target, directory, _qemu_img):
            self.card = sorted(str(p.relative_to(directory)) for p in Path(directory).rglob("*") if p.is_file())
            Path(target).write_bytes(bytes(1 << 20))
            return Path(target)
        engine = Path(fake_unit.__file__)
        out = Path(tempfile.mkdtemp(dir=self.root))
        argv = [module.__name__, "--profile", profile.name, "--installer", str(self.root / "install.zip"),
                "--uninstaller", str(self.root / "uninstall.zip"), "--mib", str(self.root / "mib"),
                "--qemu", str(engine), "--out", str(out), "--timeout", "30", *options]
        message = None
        with mock.patch("sys.argv", argv), mock.patch.object(install_e2e, "QEMU_IMG", engine), \
                mock.patch.object(disk, "card_image", card), contextlib.redirect_stdout(io.StringIO()), \
                mock.patch.object(disk_guest, "load", lambda _kit, _name: (profile, self.folder, manifest)), \
                mock.patch.object(install_e2e.profiles, "DATA", self.root):
            (self.root / profile.name).exists() or (self.root / profile.name).symlink_to(self.kit)
            try:
                module.main()
            except SystemExit as error:
                message = str(error)
        (result,) = out.glob("*/result.json")
        return json.loads(result.read_text()), message


class MainTest(unittest.TestCase):
    def test_whole_run(self):
        run = WholeRun(self)
        result, message = run.run(install_e2e)
        self.assertIsNone(message)
        self.assertTrue(result["passed"])
        self.assertEqual(len(result["steps"]), 7)
        self.assertEqual(result["commands_not_from_firmware"], ["awk"])
        self.assertIn("install/mod/custom.sh", run.card)

    def test_a_failed_run_says_how_far_the_guest_got(self):
        run = WholeRun(self)
        release(run.root / "install.zip", {HOOK: b"another build", JARS + "carplay_hook.jar": b"jar"})
        result, message = run.run(install_e2e)
        self.assertIn("differs from the installer", message)
        self.assertFalse(result["passed"])
        self.assertEqual(result["reached"], ["disk step done", "app mounted", "script finished"])


class DiskKitTest(unittest.TestCase):
    """Builds the disk kit with a stand-in for the QNX tools in Docker."""

    def test_build(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            kit = root / "kit"
            kit.mkdir()
            tree = {"/eso/hmi/lsd/jars/a.jar": b"", "/eso/bin/apps/dio_manager": b"", "/armle/bin/awk": b"awk",
                    "/armle/sbin/devb-umass": b"stock driver"}
            (kit / "app.img").write_bytes(fake_unit.volume(tree))
            (kit / "hmi.img").write_bytes(fake_unit.volume({"/lsd.jxe": b"", "/jre/bin/j9": b""}))
            (kit / "system.img").write_bytes(fake_unit.volume({"/etc/eso/production/a.json": b""}))
            (kit / "manifest.json").write_text("{}")
            files = {"proc/boot/shmphys": b"shm", "proc/boot/cp": b"cp", "lab/probe.jar": b"jar",
                     "proc/boot/persistence.sqlite": b"p", "proc/boot/persistence_rcc.sqlite": b"r"}
            (kit / "menu.ifs").write_bytes(b"".join(files.values()))
            boot = "[image=x]\n[+script] .script = {\nold\n}\n" + "".join(
                f"/{n}=donor/{n}\n" for n in files if n.startswith("proc"))
            with ZipFile(root / "bsp.zip", "w") as z:
                for member in ("boot.build", "guest/startup-virt", "guest/libstartup.a"):
                    z.writestr("mhi2q-qemu/out/" + member, boot if member == "boot.build" else "")
            built = {}

            def docker(work, _image, command):
                if "dumpifs" in command:
                    at, lines = 0, ["  Offset     Size  Name"]
                    for name, data in files.items():
                        lines.append(f"{at:8x} {len(data):8x} {name}")
                        at += len(data)
                    (work / "offsets").write_text("\n".join(lines) + "\n")
                elif "mkifs" in command:
                    built["disk"], built["persist"] = ((work / n).read_text() for n in ("disk.build", "persist.build"))
                    for source in re.findall(r"=(/work/\S+)$", built["disk"] + built["persist"], re.M):
                        self.assertTrue((work / source[6:]).is_file(), source)
                    (work / "disk.ifs").write_bytes(b"ifs")
                    (work / "persist.img").write_bytes(b"persist")
                else:                                        # one file copied from the SDK
                    name = command.split()[1].rsplit("/", 1)[1]
                    if name != "slay":
                        (work / ("disk" if name in disk_guest.DRIVERS else "tools") / name).write_bytes(b"sdk")
            profile = SimpleNamespace(name="mu1316", train="T")
            with mock.patch.object(disk_guest, "docker", docker), mock.patch.object(disk_guest, "checked"), \
                    mock.patch.object(disk_guest, "validate", lambda _kit, _name: profile):
                manifest = disk_guest.build(root / "bsp.zip", kit, "mu1316", root / "kit-disk", "image")
                self.assertEqual(disk_guest.load(kit, "mu1316")[2], manifest)
                sources = manifest["sources"]
                self.assertEqual([sources[n] for n in ("devb-umass", "awk", "cp", "sed", "slay")],
                                 ["firmware", "firmware", "firmware", "sdk", "missing"])
                self.assertIn("/dev/hd0t177", built["disk"])
                (kit / "hmi.img").write_bytes(fake_unit.volume({"/ifs/lsd.jxe": b""}))
                with self.assertRaisesRegex(ValueError, "hmi.img has no /lsd.jxe"):
                    disk_guest.build(root / "bsp.zip", kit, "mu1316", root / "other", "image")


class CardTest(unittest.TestCase):
    def test_card_layout_and_disk(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mib = root / "mib"
            (mib / install_e2e.MICROPYTHON).parent.mkdir(parents=True)
            archives = {"install": release(root / "i.zip")}
            (root / "card").mkdir()
            with self.assertRaisesRegex(ValueError, "micropython"):
                install_e2e.build_card(root / "card", mib, archives)
            (mib / install_e2e.MICROPYTHON).write_bytes(b"mp")
            install_e2e.build_card(root / "card", mib, archives)
            self.assertTrue((root / "card/install/mod/custom.sh").is_file())
            self.assertTrue((root / "card" / install_e2e.MICROPYTHON).is_file())
            with ZipFile(root / "bad.zip", "w") as z:
                z.writestr("mod/custom.sh", "")
                z.writestr("../evil", "")
            with self.assertRaises(ValueError):
                install_e2e.package(root / "bad.zip", root / "x")

            kit, folder = root / "kit", root / "kit-disk"
            kit.mkdir()
            folder.mkdir()
            volume = image({"/etc/pf.conf": (FILE | 0o644, b"stock")})
            for path in (kit / "app.img", kit / "system.img", folder / "persist.img", root / "card.img"):
                path.write_bytes(volume)
            target = disk_guest.stock_disk(root / "disk.img", kit, folder, root / "card.img")
            self.assertEqual(install_e2e.tree_of(target)[CONFIG], file(b"stock"))
            with target.open("rb") as stream:
                self.assertEqual(sorted(disk.partitions(stream)), ["app", "card", "persist", "system"])
                stream.seek(446 + 8)
                self.assertEqual(struct.unpack("<I", stream.read(4))[0], 2048)


if __name__ == "__main__":
    unittest.main()
