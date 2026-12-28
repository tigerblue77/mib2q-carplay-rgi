#!/usr/bin/env python3
"""Stands in for QEMU in the host tests: it reads the lab's real command line and disk.

It recognizes the control script, changes the QNX6 volumes as the installer would, and
prints the markers of a healthy boot. It proves the host side only, not the guest.
"""
import json
from pathlib import Path
import re
import socket
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from tests.carplay_lab.mhi2q import disk, qnx6_fixture, writelog  # noqa: E402
from tests.carplay_lab.mhi2q.qnx6 import Volume  # noqa: E402

HOOK = "/root/hooks/libcarplay_hook.so"
JAR = "/eso/hmi/lsd/jars/carplay_hook.jar"
CONFIG = "/etc/pf.conf"
# The volumes have no empty directory, so a stock JAR keeps the JAR directory after a removal.
STOCK = {"app": {"/eso/bin/apps/dio_manager": b"dio", "/eso/hmi/lsd/jars/stock.jar": b"jar"},
         "system": {CONFIG: b"stock"}, "persist": {"/var/fw/db": b"1"}}
INSTALLED = {"app": {**STOCK["app"], HOOK: b"hook", JAR: b"jar"},
             "system": {CONFIG: b"patched", CONFIG + ".carplay-stock": b"stock"}}


def volume(files, serial=10):
    return qnx6_fixture.image({p: (qnx6_fixture.FILE | 0o644, c) for p, c in files.items()}, blocks=512, serial=serial)


def option(name, arguments):
    values = [re.search(rf"(?:^|,){name}=([^,]*)", a) for a in arguments]
    return [v[1] for v in values if v]


def write(image, change):
    """Replace files on the app and system volumes. `change(name, files)` returns the new files."""
    with open(image, "r+b") as stream:
        for name in ("app", "system"):
            start, size = disk.partitions(stream)[name]
            unit = Volume(stream, start, size)
            files = {p: unit.data(runs) for p, fields, runs in unit.walk() if fields[7] & 0o170000 == qnx6_fixture.FILE}
            stream.seek(start)
            stream.write(volume(change(name, files), unit.super.serial + 1))


def step(script, image):
    if "/uninstall/mod/custom.sh" in script:
        write(image, lambda name, _files: STOCK[name])
    elif "/mod/custom.sh install" in script:
        write(image, lambda name, _files: INSTALLED[name])
    elif "rescue/stuff.sh" in script:
        write(image, lambda _name, files: {p: c for p, c in files.items() if p != JAR})
    elif "echo damaged" in script:
        write(image, lambda _name, files: {p: b"damaged" if p == JAR else c for p, c in files.items()})
    else:
        raise SystemExit("unknown script")


def record(image, log):
    """Log one harmless write, the first sector of the app volume as it already is, and a flush.

    The fixture volumes are not copy-on-write, so logging the real change would only show that
    a torn fixture is unreadable. test_power_cuts.py covers the replay of real write orders.
    """
    with open(image, "rb") as stream:
        start = disk.partitions(stream)["app"][0]
        stream.seek(start)
        data = stream.read(writelog.SECTOR)
    entries = ((start // writelog.SECTOR, 1, 0, 0), data), ((0, 0, writelog.FLUSH, 0), b"")
    with open(log, "wb") as stream:
        header = writelog.SUPER.pack(writelog.MAGIC, writelog.VERSION, len(entries), writelog.SECTOR)
        stream.write(header.ljust(writelog.SECTOR, b"\0"))
        for entry, content in entries:
            stream.write(writelog.ENTRY.pack(*entry).ljust(writelog.SECTOR, b"\0") + content)


def serve_screen(path):
    """Answer QMP with a picture that has bright labels where the menu has them."""
    server = socket.socket(socket.AF_UNIX)
    server.bind(path)
    server.listen()
    while True:
        client, _ = server.accept()
        with client, client.makefile("rwb") as stream:
            stream.write(b'{"QMP": {}}\n')
            stream.flush()
            for line in stream:
                request = json.loads(line)
                if request["execute"] == "screendump":
                    Path(request["arguments"]["filename"]).write_bytes(b"P6\n1024 480\n255\n" + b"\xff" * (1024 * 480 * 3))
                stream.write(b'{"return": {}}\n')
                stream.flush()


def main():
    arguments = sys.argv[1:]
    script = Path(next(a for a in arguments if "control.sh" in a).split("file=")[1].split(",")[0]).read_text()
    image = next(f for a in arguments if "node-name=disk-file" in a for f in option("filename", [a]))
    log = next((f for a in arguments if "node-name=log-file" in a for f in option("filename", [a])), None)
    if log and not Path(log).exists():
        raise SystemExit("the write log must exist")
    with open("serial.log", "w") as serial:
        def say(*lines):
            serial.write("".join(line + "\n" for line in lines))
            serial.flush()
        say("MHI2Q_DISK_MOUNTED", "MHI2Q_APP_OK")
        if "MHI2Q_MENU_START" in script:
            say("MHI2Q_J9_PATCH_PASS", "MHI2Q_DIO_PRELOAD_PASS", "MHI2Q_MENU_START", "Lastmode application is active!")
            serve_screen(next(a for a in arguments if a.startswith("unix:"))[5:].split(",")[0])
        say("MHI2Q_STEP_START")
        time.sleep(.4)
        step(script, image)
        if log:
            record(image, log)
        say("MHI2Q_STEP_RC 0")
        time.sleep(60)


if __name__ == "__main__":
    main()
