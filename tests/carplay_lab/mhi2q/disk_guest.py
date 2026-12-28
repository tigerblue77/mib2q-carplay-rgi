"""Build the disk kit: a boot image that mounts writable stock partitions, and their first disk.

It extends a prepared kit. The guest boots the same kernel, graphics and services,
but mounts /mnt/app, /mnt/system and /mnt/persist from the disk in disk.py, and then
runs the shell script that the host puts in guest RAM for that boot (install_e2e.py).
"""
import argparse
import json
from pathlib import Path
import re
import shutil
import tempfile
from zipfile import ZipFile

from . import disk, profiles
from .fixture import HERE, checked, digest, docker, validate
from .qnx6 import Volume

SDK = "/opt/qnx650/target/qnx6/armle-v7"
CONTROL = (0xd1000000, 65536)
PERSIST_SECTORS = 131072                 # 64 MiB
# Storage drivers that must be in the boot image: the partitions are behind them.
DRIVERS = {"devb-umass": "sbin", "devu-ehci.so": "lib/dll", "fs-dos.so": "lib/dll"}
# Commands the installer, the uninstaller and the rescue card call. The car has most of
# them in its own boot images, which the lab does not have. Those missing from the kit come
# from the SDK and are listed in the manifest: the lab cannot prove that the car has them.
TOOLS = ("awk", "cat", "chmod", "cp", "cut", "find", "grep", "head", "ls", "mkdir", "mount", "mv",
         "printf", "rm", "sed", "slay", "sleep", "sync", "tee", "tr", "uname", "wc")

# What each kit image must hold at its root, as mounted on /mnt/app, /ifs and /mnt/system.
EXPECTED = {"app.img": ("/eso/hmi/lsd/jars", "/eso/bin/apps/dio_manager"),
            "hmi.img": ("/lsd.jxe", "/jre/bin/j9"), "system.img": ("/etc/eso/production",)}

HMI_MOUNT = """/proc/boot/shmphys2 0xc0000000 {hmi} /hmi.img &
waitfor /dev/shmem/hmi.img 20
/proc/boot/shmphys4 {control:#x} {control_size} /control.sh &
waitfor /dev/shmem/control.sh 10
/proc/boot/devb-loopback loopback ro,denyno,fd=/dev/shmem/hmi.img,seek blk cache=2m &
waitfor /dev/lo0 25
/proc/boot/mount -t qnx6 /dev/lo0 /ifs
waitfor /ifs/lsd.jxe 15
"""
# The unit mounts app and system read-only; the installer remounts them itself.
# By default (sync=mandatory) fs-qnx6 refuses read-write mounts with EROFS when the disk
# cannot flush its cache. `optional` flushes when the disk can, and mounts it either way.
DISK_MOUNT = """/proc/boot/io-usb -d ehci ioport=0x090d0000,irq=44,int_thresh=1 &
waitfor /dev/io-usb 10
/lab/disk/devb-umass cam pnp blk cache=2m disk name=hd &
waitfor /dev/hd0t177 60
/proc/boot/mount2 -t qnx6 -o ro,sync=optional /dev/hd0t177 /mnt/app
/proc/boot/mount3 -t qnx6 -o ro,sync=optional /dev/hd0t178 /mnt/system
/proc/boot/mount4 -t qnx6 -o sync=optional /dev/hd0t179 /mnt/persist
display_msg MHI2Q_DISK_MOUNTED
"""
# As on the unit, /ramdisk is a QNX4 disk in RAM, empty at each boot. The installer locks there.
# The USB disk is already hd0.
RAMDISK = """/proc/boot/devb-ram ram capacity=16384 blk cache=512k,noatime &
waitfor /dev/hd1t77 15
/proc/boot/mount4 -t qnx4 /dev/hd1t77 /ramdisk
/proc/boot/mkdir -p /ramdisk/var/run
"""
LINKS = """procmgr_symlink /proc/boot/sh /bin/sh
procmgr_symlink /mnt/app/armle /armle
procmgr_symlink /mnt/app/armle/sbin /sbin
procmgr_symlink /mnt/system/etc /etc
procmgr_symlink /dev/shmem /tmp
procmgr_symlink / /net/mmx
"""


def replace_once(text, old, new):
    if text.count(old) != 1:
        raise ValueError(f"Expected exactly one {old.splitlines()[0]!r} in the boot recipe")
    return text.replace(old, new)


def boot_script(hmi_size):
    """The menu profile's boot, with the RAM partitions replaced by the disk."""
    services = (HERE / "services.boot").read_text()
    start = services.index('display_msg "--- starting io-usb')
    end = services.index('display_msg "--- mounting devnp-ecmplus')
    services = services[:start] + services[end:]                     # io-usb already runs
    start = services.index("/proc/boot/devb-ram ")
    end = services.index('display_msg "--- starting broker ---"')
    services = services[:start] + RAMDISK + services[end:]           # persist is on the disk
    head = HMI_MOUNT.format(hmi=hmi_size, control=CONTROL[0], control_size=CONTROL[1])
    return ((HERE / "console.boot").read_text() + head + DISK_MOUNT + LINKS + services
            + "/proc/boot/sh /dev/shmem/control.sh\ndisplay_msg MHI2Q_CONTROL_RETURNED\n")


def menu_script():
    """The kit's J9 command line, with the hook JAR taken from where the installer put it."""
    return replace_once((HERE / "menu.sh").read_text(),
                        "-Xbootclasspath:/dev/shmem/carplay_hook.jar:", '-Xbootclasspath:"$CARPLAY_JAR"')


def check_images(images):
    """Refuse images that are not the three QNX6 volumes the boot script expects."""
    for name, paths in EXPECTED.items():
        with (images / name).open("rb") as stream:
            found = {path for path, _fields, _runs in Volume(stream).walk()}
        missing = [path for path in paths if path not in found]
        if missing:
            raise ValueError(f"{name} has no {', '.join(missing)}: it is not the volume the lab needs")


def stock_files(images):
    """Return {basename: bytes} for the drivers, and the set of tools, in the stock volumes."""
    drivers, tools = {}, set()
    with (images / "app.img").open("rb") as stream:
        volume = Volume(stream)
        for path, fields, runs in volume.walk():
            name = path.rsplit("/", 1)[1]
            if name in DRIVERS and runs and name not in drivers:
                drivers[name] = volume.data(runs)
            if path.startswith(("/armle/bin/", "/armle/usr/bin/")) and name in TOOLS:
                tools.add(name)
    return drivers, tools


def build(bsp, kit, name, target, toolchain):
    profile = validate(kit, name)
    pins = profiles.bsp_pins()
    check_images(kit)
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        work, out = Path(tmp) / "work", Path(tmp) / "out"
        work.mkdir()
        out.mkdir()
        with ZipFile(bsp) as archive:
            for item, member in (("boot.build", "boot.build"), ("startup-virt", "guest/startup-virt"),
                                 ("libstartup.a", "guest/libstartup.a")):
                (work / item).write_bytes(archive.read("mhi2q-qemu/out/" + member))
                checked(work / item, pins[item])
        shutil.copyfile(kit / "menu.ifs", work / "base.ifs")
        docker(work, toolchain, "dumpifs base.ifs > offsets")
        data = (work / "base.ifs").read_bytes()
        entries = {path: (int(offset, 16), int(size, 16)) for offset, size, path in re.findall(
            r"^\s*([0-9a-f]+)\s+([0-9a-f]+)\s+(\S+)$", (work / "offsets").read_text(), re.M)}
        header, body = (work / "boot.build").read_text().split("[+script] .script = {", 1)

        def extract(guest):
            relative = guest.lstrip("/")
            offset, size = entries[relative]
            dest = work / "files" / relative
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data[offset:offset + size])
            dest.chmod(0o755)
            return f"[data=copy] {guest}=/work/files/{relative}"

        mapping = re.sub(r"^(/[^=\s]+)=.+$", lambda m: extract(m[1]), body.split("\n}\n", 1)[1], flags=re.M)
        extras = [extract("/" + n) for n in entries if n.startswith("lab/") and entries[n][1]]
        extras.append("[data=copy] /proc/boot/shmphys4=/work/files/proc/boot/shmphys")

        # Prefer the firmware's own drivers and commands; fill the gaps from the SDK.
        drivers, tools = stock_files(kit)
        sources = {}
        (work / "disk").mkdir()
        (work / "tools").mkdir()
        for driver, folder in DRIVERS.items():
            if driver in drivers:
                (work / "disk" / driver).write_bytes(drivers[driver])
            else:
                docker(work, toolchain, f"cp {SDK}/{folder}/{driver} disk/{driver}")
            sources[driver] = "firmware" if driver in drivers else "sdk"
            guest = "/lab/disk/" if driver == "devb-umass" else "/proc/boot/"
            extras.append(f"[data=copy perms=0755] {guest}{driver}=/work/disk/{driver}")
        for tool in TOOLS:
            if tool in tools or "proc/boot/" + tool in entries:
                sources[tool] = "firmware"
                continue
            docker(work, toolchain, f"cp {SDK}/bin/{tool} tools/ 2>/dev/null || "
                                    f"cp {SDK}/usr/bin/{tool} tools/ 2>/dev/null || true")
            if not (work / "tools" / tool).is_file():
                sources[tool] = "missing"
                continue
            sources[tool] = "sdk"
            extras.append(f"[data=copy perms=0755] /usr/bin/{tool}=/work/tools/{tool}")

        (work / "disk-menu.sh").write_text(menu_script())
        extras.append("/lab/disk-menu.sh=/work/disk-menu.sh")
        (work / "disk.build").write_text(header + "[+script] .script = {\n" + boot_script((kit / "hmi.img").stat().st_size)
                                         + "}\n" + mapping + "\n" + "\n".join(extras) + "\n")
        # The same seeds the menu profile copies on every boot, but only once here.
        seeds = "".join(f"var/fw/{n}=/work/files/proc/boot/{n}\n" for n in ("persistence.sqlite", "persistence_rcc.sqlite"))
        (work / "persist.build").write_text(f"[num_sectors={PERSIST_SECTORS}]\n{seeds}")
        docker(work, toolchain, "mkifs disk.build disk.ifs && mkqnx6fsimg persist.build persist.img")
        shutil.copyfile(work / "disk.ifs", out / "disk.ifs")
        shutil.copyfile(work / "persist.img", out / "persist.img")
        manifest = {"schema": 1, "profile": profile.name, "train": profile.train, "kit_recipe": digest(kit / "manifest.json"),
                    "sources": sources, "files": {n: digest(out / n) for n in ("disk.ifs", "persist.img")}}
        (out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
        out.rename(target)
    return manifest


def load(kit, name):
    """Validate a kit and its disk kit; return (profile, disk kit directory, manifest)."""
    profile, folder = validate(kit, name), kit.with_name(kit.name + "-disk")
    if not folder.is_dir():
        raise ValueError(f"No disk kit in {folder}. Run lab.sh disk-prepare --profile {name}")
    manifest = json.loads((folder / "manifest.json").read_text())
    if manifest["kit_recipe"] != digest(kit / "manifest.json"):
        raise ValueError(f"{folder} was built from another kit; remove it and run disk-prepare again")
    for item, value in manifest["files"].items():
        checked(folder / item, value)
    return profile, folder, manifest


def stock_disk(target, kit, folder, card):
    """Compose the disk of a unit that never had the mod."""
    return disk.compose(target, {"app": kit / "app.img", "system": kit / "system.img",
                                 "persist": folder / "persist.img", "card": card})


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--profile", default=profiles.DEFAULT_PROFILE, choices=profiles.names())
    ap.add_argument("--kit", type=Path, help="default: ~/.local/share/mhi2-carplay/<profile>")
    ap.add_argument("--bsp", required=True, type=Path, help="original mhi2q-qemu.zip")
    ap.add_argument("--toolchain", default="qnx65-armv7-toolchain:latest")
    args = ap.parse_args()
    kit = (args.kit or profiles.DATA / args.profile).expanduser().resolve()
    target = kit.with_name(kit.name + "-disk")
    if target.exists():
        ap.error(f"{target} already exists")
    print(json.dumps(build(args.bsp, kit, args.profile, target, args.toolchain), indent=2))


if __name__ == "__main__":
    main()
