import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from . import rescue_e2e
from .rescue_e2e import LUA, REMOVED, SUFFIX
from .test_install_e2e import WholeRun, file, installed

SHELL = shutil.which("mksh") or shutil.which("ksh") or "sh"


class MainTest(unittest.TestCase):
    def test_whole_run(self):
        run = WholeRun(self)
        result, message = run.run(rescue_e2e, "--seed", "7", "--kills", "1")
        self.assertIsNone(message)
        self.assertTrue(result["passed"])
        self.assertEqual([c["case"] for c in result["rescued"]], ["damaged JAR", "install cut"])
        self.assertIn("rescue/stuff.sh", run.card)


class StuffScriptTest(unittest.TestCase):
    """The card's script tries several ways to reach the MMX. Each must be enough alone.

    The JARs have three ways: /net/mmx, the plain path and `on`. The Lua has no plain path.
    Here `on` always runs a plain `sync`, which the /net/mmx way of the Lua may ask for.
    """

    def run_script(self, working, backup=b"stock"):
        """Run stuff.sh with its absolute paths moved into a directory; return the unit's files."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            unit = {"net": root / "net/mmx", "direct": root, "on": root / "remote"}
            for base in {root / "net/mmx", root, root / "remote"}:
                (base / "mnt/app/eso/hmi/lsd/jars").mkdir(parents=True)
                (base / "mnt/system/etc").mkdir(parents=True)
            base = unit[working]
            for name in (*REMOVED, REMOVED[0].replace("carplay_hook", "xTcpKeyPanel")):
                (base / name[1:]).write_bytes(b"jar")
            (base / LUA[1:]).write_bytes(b"patched")
            if backup is not None:
                (base / (LUA + SUFFIX)[1:]).write_bytes(backup)
            tools = root / "bin"
            tools.mkdir()
            for name, body in (("mount", "exit 0"), ("on", 'shift 2; [ "$*" = sync ] && exit 0; [ "$1 $2" = "/bin/sh -c" ] || exit 1\n'
                                                     'exec sh -c "$(echo "$3" | sed "s#%s/mnt#%s/remote/mnt#g")"'
                                                     % (root, root))):
                (tools / name).write_text(f"#!/bin/sh\n{body}\n")
                (tools / name).chmod(0o755)
            basics = root / "net/mmx/fs/sda0/config/BASICS"
            basics.parent.mkdir(parents=True)
            basics.write_text(f"TEE=tee\nLOG={root}/log\n")
            script = rescue_e2e.STUFF.read_text()
            script = script.replace("/net/mmx", "@NET@").replace("=/mnt/", f"={root}/mnt/")
            script = script.replace("@NET@$CP", f"{root}/net/mmx${{X}}$CP").replace("@NET@", f"{root}/net/mmx")
            script = script.replace("/mnt/app;", f"{root}/mnt/app;")
            # /net/mmx$CPJ joins two absolute paths: strip the root from the second one.
            script = script.replace("${X}$CPJ", "${CPJ#%s}" % root).replace("${X}$CPL", "${CPL#%s}" % root)
            script = script.replace("${X}$CPT", "${CPT#%s}" % root)
            result = subprocess.run([SHELL, "-c", script, "stuff.sh", "-", f"{root}/none"], cwd=root,
                                    env={**os.environ, "PATH": f"{tools}:{os.environ['PATH']}"},
                                    stdin=subprocess.DEVNULL, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            return {"/" + str(p.relative_to(base)): p.read_bytes() for p in base.glob("mnt/**/*") if p.is_file()}

    def test_each_route_alone_is_enough(self):
        for route in ("net", "direct", "on"):
            with self.subTest(route):
                left = self.run_script(route)
                self.assertEqual(set(left), {REMOVED[0].replace("carplay_hook", "xTcpKeyPanel"), LUA, LUA + SUFFIX})
                self.assertEqual((left[LUA], left[LUA + SUFFIX]),
                                 (b"patched" if route == "direct" else b"stock", b"stock"))

    def test_without_a_backup_the_lua_is_left_alone(self):
        for route in ("net", "direct", "on"):
            with self.subTest(route):
                self.assertEqual(self.run_script(route, backup=None)[LUA], b"patched")


class RescueCheckTest(unittest.TestCase):
    def setUp(self):
        self.before = {**installed(), LUA: file(b"patched"), LUA + SUFFIX: file(b"stock")}
        self.good = {**self.before, LUA: file(b"stock")}
        self.good.pop(REMOVED[0])

    def test_good_and_bad_results(self):
        self.assertEqual(rescue_e2e.check_rescued(self.before, self.good), [])
        for change, text in (({REMOVED[0]: file(b"jar")}, "still there"), ({LUA: file(b"patched")}, "not restored"),
                             ({"/mnt/app/x": file(b"")}, "/mnt/app/x: changed"),
                             ({LUA + SUFFIX: file(b"")}, "changed")):
            self.assertIn(text, " ".join(rescue_e2e.check_rescued(self.before, {**self.good, **change})))

    def test_lab_scripts_parse_and_go_on_the_card(self):
        for script in (rescue_e2e.RESCUE, rescue_e2e.BREAK_JAR, rescue_e2e.ON):
            subprocess.run([SHELL, "-n"], input=script.encode(), check=True)
        with tempfile.TemporaryDirectory() as tmp:
            rescue_e2e.add_rescue(tmp)
            self.assertEqual((Path(tmp) / "rescue/stuff.sh").read_bytes(), rescue_e2e.STUFF.read_bytes())
            self.assertTrue((Path(tmp) / "config/BASICS").is_file())


if __name__ == "__main__":
    unittest.main()
