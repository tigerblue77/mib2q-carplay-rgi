"""Run the real install and uninstall scripts on writable stock partitions.

stock menu, install, menu, update, menu, uninstall, compare every file, menu.

Each step is a separate boot of the same disk image. The host puts one shell script in
guest RAM, waits for its marker on the serial console and then kills QEMU, like the
unit's own reset. After the uninstaller, app and system must hold exactly the stock files.
"""
import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
from zipfile import ZipFile

from . import disk, disk_guest, profiles
from .engine_build import BINARY, QEMU_IMG
from .fixture import digest
from .run import ROOT, guest_command, screendump
from .ui_e2e import scan_serial_log

CARD = "/fs/sda0"
MICROPYTHON = "apps/sbin/beta/micropython"
SUFFIX = ".carplay-stock"
JARS = "/mnt/app/eso/hmi/lsd/jars/"
HOOK = "/mnt/app/root/hooks/libcarplay_hook.so"
# What the uninstaller removes from persist. The rest of persist changes on every boot.
PERSIST_OWNED = ("/mnt/persist/carplay", "/mnt/persist/.carplay",
                 "/mnt/persist/var/app/carplay_")
MENU_MARKERS = (b"MHI2Q_MENU_START", b"Lastmode application is active!")
START = "MHI2Q_STEP_START"
RC = "MHI2Q_STEP_RC"
# How far a boot got, in order. A failed run reports these words, which quote nothing from the firmware.
STAGES = {"MHI2Q_DISK_MOUNTED": "disk step done", "real QNX Screen server is up": "graphics up",
          "starting servicemgr": "services started", "MHI2Q_APP_OK": "app mounted",
          "MHI2Q_SYSTEM_OK": "system mounted", "MHI2Q_PERSIST_OK": "persist mounted",
          "MHI2Q_RAMDISK_OK": "RAM disk writable", "MHI2Q_CARD_OK": "card mounted",
          "MHI2Q_APP_WRITABLE": "app writable", "MHI2Q_SYSTEM_WRITABLE": "system writable",
          RC: "script finished", "MHI2Q_DIO_PRELOAD_PASS": "hook loaded", "MHI2Q_MENU_START": "HMI started",
          "Lastmode application is active!": "HMI active"}
MOUNT_CHECK = """[ -d /mnt/app/eso ] && echo MHI2Q_APP_OK
[ -d /mnt/system/etc ] && echo MHI2Q_SYSTEM_OK
[ -d /mnt/persist/var ] && echo MHI2Q_PERSIST_OK
mkdir /ramdisk/.lab && rm -rf /ramdisk/.lab && echo MHI2Q_RAMDISK_OK
"""
# After a failed script only: could the partitions be remounted read-write at all?
WRITE_CHECK = """for v in app system; do
    mount -uw /mnt/$v && : > /mnt/$v/.lab-write && rm -f /mnt/$v/.lab-write && case $v in
        app) echo MHI2Q_APP_WRITABLE ;; *) echo MHI2Q_SYSTEM_WRITABLE ;; esac
done"""


def e2p_environment(train, car="01 94 53"):
    """Answers of the RCC's EEPROM tool, which the lab does not have.

    Amplifier: external (byte 0xFC). USB coding: iPod (0x104). Car: Audi S5 (0xF1).
    """
    coded = train.encode().hex(" ")
    return {"E2P_READ": f"echo 0x000003a0 {coded} 00", "E2P_AMP_READ": "echo 0x000000fc 02",
            "E2P_USB_READ": "echo 0x00000104 e4", "E2P_CAR_READ": f"echo 0x000000f1 {car}"}


def step_script(command, env=None):
    """Run one command from the card and print its exit code."""
    lines = [f"/proc/boot/mount5 -t dos /dev/hd0t6 {CARD}", "n=0",
             f"while [ ! -e {CARD}/apps ] && [ $n -lt 20 ]; do sleep 1; n=$((n+1)); done",
             f"[ -e {CARD}/apps ] && echo MHI2Q_CARD_OK"]
    lines += [f"export {key}='{value}'" for key, value in (env or {}).items()]
    lines += [f"echo {START}", command, "rc=$?", 'if [ "$rc" != 0 ]; then', WRITE_CHECK, "fi",
              f'echo "{RC} $rc"', "sleep 600"]
    return MOUNT_CHECK + "\n".join(lines) + "\n"


def menu_script(installed):
    """Boot the HMI from disk. `installed` also requires the hook in dio_manager and the JAR in J9.

    With None (after a power cut) the HMI starts with whatever is there, without those checks.
    """
    text = (disk_guest.HERE / "probe.sh").read_text()
    text = disk_guest.replace_once(text, "/mnt/app/armle/bin/pax -rf /dev/shmem/patch.tar\n", "")
    lines = ["CARPLAY_JAR=", f"for jar in {JARS}carplay_hook.jar {JARS}carplay_hook_cn.jar; do",
             '    [ -f "$jar" ] && CARPLAY_JAR=$jar:', "done", "export CARPLAY_JAR", "set menu"]
    if installed:
        lines.append('test -n "$CARPLAY_JAR" || { echo MHI2Q_NO_JAR; exit 1; }')
        text = disk_guest.replace_once(text, "/dev/shmem/libcarplay_hook.so", HOOK)
        text = disk_guest.replace_once(text, "/dev/shmem/carplay_hook.jar:", '"$CARPLAY_JAR"')
    else:
        if installed is False:
            lines.append('test -z "$CARPLAY_JAR" || { echo MHI2Q_JAR_LEFT; exit 1; }')
        # Keep the environment and the menu launch; there is no patch to probe.
        start, end = text.index("LD_PRELOAD=/dev/shmem"), text.index('if test "$1" = menu')
        text = text[:start] + text[end:]
    text = disk_guest.replace_once(text, "/lab/menu.sh", "/lab/disk-menu.sh")
    text = disk_guest.replace_once(text, "    exec ", "    echo MHI2Q_MENU_START\n    exec ")
    return MOUNT_CHECK + "\n".join(lines) + "\n" + text


def package(source, target):
    """Unzip a release archive (mod/ at its root) into the card directory `target`."""
    with ZipFile(source) as archive:
        names = archive.namelist()
        if "mod/custom.sh" not in names or any(n.startswith("/") or ".." in Path(n).parts for n in names):
            raise ValueError(f"{source} is not a CarPlay release archive")
        archive.extractall(target)
    return Path(target)


def build_card(directory, mib, packages):
    """Lay out the card: M.I.B.'s apps/ plus one directory per package."""
    if not (Path(mib) / MICROPYTHON).is_file():
        raise ValueError(f"{mib} has no {MICROPYTHON}; without it the installer skips its patches")
    shutil.copytree(Path(mib) / "apps", Path(directory) / "apps")
    for name, archive in packages.items():
        package(archive, Path(directory) / name)


def compare(stock, now):
    """Return the differences that matter after an uninstall.

    Every app and system path must match in type, mode, owner, size and content.
    Directories that stayed behind empty are listed apart. On persist, only the paths
    CarPlay owns are checked.
    """
    firmware = lambda tree: {p: e for p, e in tree.items() if not p.startswith("/mnt/persist")}
    old, new = firmware(stock), firmware(now)
    extra = set(new) - set(old)
    parents = {str(parent) for path in new if new[path].kind != "dir" for parent in Path(path).parents}
    empty = {p for p in extra if new[p].kind == "dir" and p not in parents}
    changed = sorted(p for p in old.keys() & new.keys() if old[p] != new[p])
    owned = sorted(p for p in now if p.startswith(PERSIST_OWNED) and p not in stock)
    return {"missing": sorted(set(old) - set(new)), "changed": changed, "extra": sorted(extra - empty),
            "left_on_persist": owned, "empty_directories": sorted(empty)}


def clean(difference):
    return not any(value for key, value in difference.items() if key != "empty_directories")


def check_installed(stock, now, payload):
    """Check an installed tree: every backup is the stock file, and the payload arrived whole."""
    problems, backups = [], 0
    for path, entry in now.items():
        if ".carplay-new" in path:
            problems.append(f"{path}: staging file left behind")
        if path.endswith(SUFFIX):
            backups += 1
            original = stock.get(path[:-len(SUFFIX)])
            if original is None or original.content != entry.content:
                problems.append(f"{path}: backup differs from the stock file")
        elif path in stock and stock[path].content != entry.content and not path.startswith("/mnt/persist") \
                and entry.kind == "file" and path + SUFFIX not in now and not path.endswith(("/rc.local", "/boot.sh")):
            problems.append(f"{path}: changed without a backup")
    if not backups:
        problems.append("no stock backup was made")
    for path in (HOOK, JARS + "carplay_hook.jar", JARS + "carplay_hook_cn.jar"):
        if path in now and now[path].content != payload.get(path):
            problems.append(f"{path}: differs from the installer's file")
    if HOOK not in now:
        problems.append(f"{HOOK}: missing")
    if not {JARS + "carplay_hook.jar", JARS + "carplay_hook_cn.jar"} & set(now):
        problems.append("no CarPlay JAR was installed")
    return problems


def payload_hashes(archive):
    prefix = "mod/carplay/root"
    with ZipFile(archive) as z:
        return {n[len(prefix):]: hashlib.sha256(z.read(n)).hexdigest()
                for n in z.namelist() if n.startswith(prefix + "/") and not n.endswith("/")}


class Lab:
    """Boots one disk image again and again."""

    def __init__(self, directory, kit, disk_kit, engine, timeout=600):
        self.directory, self.kit, self.disk_kit = Path(directory), kit, disk_kit
        self.engine, self.timeout = engine, timeout
        self.boots, self.seconds, self.reached = 0, 0.0, []

    def command(self, run, image, monitor, log=None):
        # The app and system partitions are on the disk, and the script replaces patch.tar.
        devices = ["-chardev", "null,id=keypad", "-netdev", "user,id=n0,restrict=on",
                   "-device", "usb-net,netdev=n0", *disk.device_arguments(image, log)]
        command = guest_command(run, self.kit, self.engine, monitor, "virt,mhi2q-ehci=on",
                                self.disk_kit / "disk.ifs", devices)
        keep, skip = [], (str(self.kit / "app.img"), str(self.kit / "system.img"))
        for item in command:
            if item.startswith("loader,") and any(f"file={s.replace(',', ',,')},addr" in item for s in skip):
                keep.pop()                                   # its "-device"
                continue
            keep.append(item.replace("/patch.tar,", "/control.sh,"))
        return keep

    def boot(self, name, script, image, accept, kill_after=None, log=None):
        """Boot, poll accept(trace, run, monitor) until it returns a value, then cut the power.

        With kill_after, the power is cut that many host seconds after the command started,
        whatever the guest is doing, and the result is None. `log` records the disk writes.
        """
        self.boots += 1
        run = self.directory / f"{self.boots:02d}-{name}"
        run.mkdir()
        data = script.encode()
        if len(data) >= disk_guest.CONTROL[1]:
            raise ValueError("The control script does not fit in its guest RAM slot")
        # shmphys maps the whole slot: pad it with newlines, which the shell ignores.
        (run / "control.sh").write_bytes(data.ljust(disk_guest.CONTROL[1], b"\n"))
        with tempfile.TemporaryDirectory(prefix="mhi2q-", dir="/tmp") as control, \
                (run / "host.log").open("wb") as host_log:
            monitor = Path(control) / "qmp"
            process = subprocess.Popen(self.command(run, image, monitor, log), cwd=run,
                                       stdout=host_log, stderr=host_log)
            deadline, started = time.monotonic() + self.timeout, None
            try:
                while True:
                    serial = run / "serial.log"
                    trace = serial.read_bytes() if serial.exists() else b""
                    self.reached = [words for mark, words in STAGES.items() if mark.encode() in trace]
                    result = accept(trace, run, monitor)
                    if started is None and START.encode() in trace:
                        started = time.monotonic()
                    if result is not None:
                        self.seconds = time.monotonic() - (started or time.monotonic())
                        return result
                    if kill_after is not None and started and time.monotonic() - started >= kill_after:
                        return None
                    if process.poll() is not None or b"MHI2Q_CONTROL_RETURNED" in trace:
                        raise RuntimeError(f"The guest stopped early; see {run}")
                    if time.monotonic() > deadline:
                        raise TimeoutError(f"Timed out; see {run}")
                    time.sleep(.05 if kill_after is not None else .25)
            finally:
                if process.poll() is None:
                    process.kill()                           # no clean shutdown, by design
                process.wait()

    def run_step(self, name, command, image, env=None, **options):
        """Run an installer command; return its exit code, or None if kill_after came first."""
        def accept(trace, _run, _monitor):
            found = re.search(rb"^" + RC.encode() + rb" (\d+)\r?\n", trace, re.M)
            return int(found[1]) if found else None
        return self.boot(name, step_script(command, env), image, accept, **options)

    def menu(self, name, image, installed):
        """Require the visible Audi menu and no fatal Java error."""
        markers = MENU_MARKERS + ((b"MHI2Q_J9_PATCH_PASS", b"MHI2Q_DIO_PRELOAD_PASS") if installed else ())

        def accept(trace, run, monitor):
            if b"Unrecoverable HMI Error" in trace:
                raise RuntimeError(f"The HMI asked for a reset; see {run}")
            if not all(m in trace for m in markers) or not screendump(run, monitor):
                return None
            errors = scan_serial_log(trace.decode("utf-8", "replace"))
            if errors:
                raise RuntimeError(f"Java errors behind the menu: {errors}")
            return True
        return self.boot(name, menu_script(installed), image, accept)


def tree_of(image, cache=None):
    with Path(image).open("rb") as stream:
        return disk.snapshots(stream, cache)


def installer(name, action="install"):
    return f"/bin/sh {CARD}/{name}/mod/custom.sh {action}"


def scenario(lab, image, archives, env, tree=tree_of):
    """Yield (step, details) for each finished step; raise AssertionError at the first bad one."""
    lab.menu("stock-menu", image, installed=False)
    stock = tree(image)
    yield "stock menu", {"files": len(stock)}

    def install(step, name):
        code = lab.run_step(step, installer(name), image, env)
        if code:
            raise AssertionError(f"{step}: the installer exited with {code}")
        problems = check_installed(stock, tree(image), payload_hashes(archives[name]))
        if problems:
            raise AssertionError(f"{step}: {problems}")

    first = "previous" if "previous" in archives else "install"
    install("install", first)
    yield "install", {"package": first}
    lab.menu("installed-menu", image, installed=True)
    yield "menu after install", {}
    install("update", "install")
    yield "update", {"from": first}
    lab.menu("updated-menu", image, installed=True)
    yield "menu after update", {}
    code = lab.run_step("uninstall", installer("uninstall", ""), image, env)
    if code:
        raise AssertionError(f"uninstall: the uninstaller exited with {code}")
    difference = compare(stock, tree(image))
    if not clean(difference):
        raise AssertionError(f"uninstall: not back to stock: {json.dumps(difference)}")
    yield "uninstall", {"empty_directories": difference["empty_directories"]}
    lab.menu("restored-menu", image, installed=False)
    yield "menu after uninstall", {}


def common_arguments(ap):
    ap.add_argument("--profile", default=profiles.DEFAULT_PROFILE, choices=profiles.names())
    ap.add_argument("--kit", type=Path, help="default: ~/.local/share/mhi2-carplay/<profile>")
    ap.add_argument("--installer", required=True, type=Path, help="install_*.zip under test")
    ap.add_argument("--uninstaller", required=True, type=Path, help="uninstall_*.zip under test")
    ap.add_argument("--mib", required=True, type=Path, help="unzipped M.I.B. card, for its micropython")
    ap.add_argument("--qemu", help="explicit QEMU executable override")
    ap.add_argument("--out", type=Path, default=ROOT / "build/mhi2q-lab")
    ap.add_argument("--timeout", type=int, default=900, help="host seconds per boot")


def prepare(args, prefix, archives, extend_card=None):
    """Check the kits and build the first disk; return (lab, stock disk image, report header, env)."""
    engine = shutil.which(args.qemu or str(BINARY))
    if not engine or not Path(QEMU_IMG).is_file():
        raise SystemExit("Missing lab engine. Run tests/carplay_lab/mhi2q/lab.sh build first")
    kit = (args.kit or profiles.DATA / args.profile).expanduser().resolve()
    profile, folder, manifest = disk_guest.load(kit, args.profile)
    args.out.mkdir(parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix=prefix + "-", dir=args.out)).resolve()
    print(f"{profile.train} {prefix}: {directory}", flush=True)
    with tempfile.TemporaryDirectory(dir=directory) as tmp:
        build_card(tmp, args.mib, archives)
        if extend_card:
            extend_card(tmp)
        card = disk.card_image(directory / "card.img", tmp, str(QEMU_IMG))
    image = disk_guest.stock_disk(directory / "stock.img", kit, folder, card)
    card.unlink()
    header = {"mode": prefix, "train": profile.train, "pins_source": profile.pins_source,
              "qemu_sha256": digest(Path(engine)),
              "packages": {name: digest(path) for name, path in archives.items()},
              "commands_not_from_firmware": sorted(k for k, v in manifest["sources"].items() if v != "firmware")}
    lab = Lab(directory, kit, folder, str(Path(engine).resolve()), args.timeout)
    return lab, image, header, e2p_environment(profile.train)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    common_arguments(ap)
    ap.add_argument("--previous", type=Path, help="older install_*.zip to update from")
    args = ap.parse_args()
    archives = {"install": args.installer, "uninstall": args.uninstaller}
    if args.previous:
        archives["previous"] = args.previous
    lab, image, report, env = prepare(args, "install-e2e", archives)
    report.update(passed=False, steps=[])
    try:
        for step, details in scenario(lab, image, archives, env):
            report["steps"].append({"step": step, **details})
            print(f"PASS {step}", flush=True)
        report["passed"] = True
    except (AssertionError, RuntimeError, TimeoutError, ValueError) as error:
        report.update(error=str(error), reached=lab.reached)
    (lab.directory / "result.json").write_text(json.dumps(report, indent=2) + "\n")
    if not report["passed"]:
        raise SystemExit(f"FAIL: {report['error']}")


if __name__ == "__main__":
    main()
