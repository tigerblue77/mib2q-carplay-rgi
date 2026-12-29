"""Make the lab's firmware files from an unpacked update package that you own.

The package must be unpacked first (7-Zip or similar) and hold an MMX2QC directory:

    MMX2QC/app/<variant>/default/          QNX6 volume, copied as app.img
    MMX2QC/efs-sys/<variant>/default/      QNX6 volume, copied as system.img
    MMX2QC/mifs-stage2/<variant>/default/  QNX image filesystem (ifs2.img) that holds others:
        ifs_hmi                            its ifs/ directory becomes hmi.img
        ifs_coreservices3, ifs_display     the three libraries of the boot image

Files are recognized by their content, not their name. Nothing is downloaded, and the
package is only read. hmi.img is rebuilt with mkqnx6fsimg from the QNX toolchain image,
then read back and compared with its source.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import struct
import tempfile

from tools.qnx_ifs_extract import find_header

from . import profiles
from .disk_guest import EXPECTED
from .fixture import docker
from .profiles import IMAGES, LIBRARIES, LSD_JXE, digest
from .qnx6 import Entry, Qnx6Error, Volume

ROLES = {"app.img": "app", "system.img": "efs-sys", "ifs2": "mifs-stage2"}
PROCESSED_ELF = 0x80000000                        # inode flag of sys/image.h
UUID ="6d686932-716c-4162-8000-000000000000"     # fixed, so that it does not differ between hosts


class Processed(bytes):
    """A program that mkifs changed to run in place: not the original file."""


def original(files):
    """Refuse content that would not be a true copy."""
    changed = sorted(path for path, content in files.items() if isinstance(content, Processed))
    if changed:
        raise ValueError(f"mkifs changed {', '.join(changed[:5])} to run in place, and this tool "
                         "cannot restore them. Extract the image with dumpifs instead")


def ifs_entries(raw, name):
    """Yield (path, mode, content) from an uncompressed QNX image filesystem.

    Content is bytes for a file and the target for a link. The layout is that of
    sys/image.h, as in tools/qnx_ifs_extract.py.
    """
    if raw[:4] == b"LZOZ":
        raise ValueError(f"{name} is LZOZ compressed, which this tool cannot read "
                         "(see docs/reference/MHI2_MU1439_PORT.md)")
    try:
        start = find_header(raw)
    except ValueError:
        raise ValueError(f"{name} holds no uncompressed QNX image filesystem") from None
    image_size, header_and_directory, at = struct.unpack_from("<III", raw, start + 8)
    end = min(header_and_directory, image_size)
    while at + 24 <= end:
        size, _extattr, inode, mode, _gid, _uid, _mtime = struct.unpack_from("<HHIIIII", raw, start + at)
        if size < 24 or not inode:
            break
        if at + size > end:
            raise ValueError(f"{name}: truncated directory")
        record, kind = raw[start + at:start + at + size], stat.S_IFMT(mode)
        at += size
        if kind == stat.S_IFREG:
            offset, length = struct.unpack_from("<II", record, 24)
            if offset + length > image_size:
                raise ValueError(f"{name}: a file leaves the image")
            path, content = record[32:], raw[start + offset:start + offset + length]
            if inode & PROCESSED_ELF:
                content = Processed(content)
        elif kind == stat.S_IFLNK:
            offset, length = struct.unpack_from("<HH", record, 24)
            path = record[28:]
            content = path[offset:offset + length].split(b"\0")[0].decode()
        elif kind == stat.S_IFDIR:
            path, content = record[24:], None
        else:
            continue                                 # devices: the lab has its own
        path = path.split(b"\0")[0].decode()
        if path.startswith("/") or ".." in path.split("/"):
            raise ValueError(f"{name}: unsafe path {path!r}")
        yield path, mode, content


def nested(entries, name):
    """Return the image filesystem `name` stored as a file in another one."""
    found = [content for path, mode, content in entries
             if stat.S_ISREG(mode) and path.rsplit("/", 1)[-1] in (name, name + ".img")]
    if len(found) != 1:
        raise ValueError(f"mifs-stage2 has {len(found)} files called {name}, expected one")
    return list(ifs_entries(found[0], name))


def holds(path, wanted):
    """Is this file a QNX6 volume with all the wanted paths?"""
    try:
        with path.open("rb") as stream:
            volume, missing = Volume(stream), set(wanted)
            for item, _fields, _runs in volume.walk():
                missing.discard(item)
                if not missing:
                    return True
    except Qnx6Error:
        pass
    return False


def find_sources(package, variant=None):
    """Return {role: file} for the three parts of the package."""
    checks = {"app.img": lambda p: holds(p, EXPECTED["app.img"]),
              "system.img": lambda p: holds(p, EXPECTED["system.img"]), "ifs2": is_stage2}
    found = {role: [] for role in ROLES}
    for folder, _dirs, files in os.walk(package):
        parts = [p.lower() for p in Path(folder).relative_to(package).parts]
        for role, name in ROLES.items():
            # .../MMX2QC/<role>/<variant>/default
            if parts[-4:-2] == ["mmx2qc", name] and parts[-1] == "default" and variant in (None, parts[-2]):
                found[role] += [Path(folder) / f for f in sorted(files) if checks[role](Path(folder) / f)]
    for role, paths in found.items():
        folder = f"MMX2QC/{ROLES[role]}/{variant or '*'}/default"
        if not paths:
            raise ValueError(f"No usable file in {folder}. Unpack the whole update package first")
        if len(paths) > 1:
            raise ValueError(f"Several usable files in {folder}: {', '.join(str(p.relative_to(package)) for p in paths)}."
                             " Choose with --variant")
    return {role: paths[0] for role, paths in found.items()}


def is_stage2(path):
    with path.open("rb") as stream:
        head = stream.read(1 << 20)
    return head[:4] == b"LZOZ" or b"imagefs" in head


def check_train(package, train):
    """Compare the package's own release name with the profile. Return False if it has none we know."""
    for path in sorted(package.rglob("metainfo2.txt"), key=lambda p: len(p.parts)):
        match = re.search(r'^\s*release\s*=\s*"?(MHI2[^"\s]*)', path.read_text("latin-1"), re.M | re.I)
        if match:
            if match[1].upper() != train:
                raise ValueError(f"This package is {match[1]}, not {train}")
            return True
    return False


def hmi_tree(entries):
    """Return {path: (mode, content)} for what the unit mounts on /ifs."""
    tree = {}
    for path, mode, content in entries:
        if path.startswith("ifs/"):
            path = path[3:]
            for parent in list(Path(path).parents)[:-1]:
                tree.setdefault(str(parent), (stat.S_IFDIR | 0o755, None))
            tree[path] = (mode, content)
    if not tree:
        raise ValueError("ifs_hmi has no ifs/ directory")
    return tree


def quoted(path):
    if re.fullmatch(r"[\w./+@%,:~$-]+", path, re.ASCII):
        return path
    if re.search(r'["\\\n]', path):
        raise ValueError(f"Cannot write {path!r} in a build file")
    return f'"{path}"'


def build_hmi(tree, work, toolchain):
    """Write hmi.img in `work` with mkqnx6fsimg and check it against `tree`."""
    (work / "files").mkdir()
    lines, size = [], 0
    for number, (path, (mode, content)) in enumerate(sorted(tree.items())):
        perms, name = f"{stat.S_IMODE(mode):04o}", quoted(path[1:])
        if content is None:
            lines.append(f"[type=dir uid=0 gid=0 dperms={perms}] {name}")
        elif stat.S_ISLNK(mode):
            lines.append(f"[type=link uid=0 gid=0] {name}={quoted(content)}")
        else:
            (work / f"files/{number}").write_bytes(content)
            lines.append(f"[uid=0 gid=0 perms={perms}] {name}=/work/files/{number}")
            size += len(content) + 4096
    # Room for the tree, its block maps, the inode table and the 3 % that mkqnx6fsimg reserves.
    sectors = (size + size // 10 + (16 << 20)) // 4096 * 8
    (work / "hmi.build").write_text(f"[num_sectors={sectors} uuid={UUID}]\n" + "\n".join(lines) + "\n")
    docker(work, toolchain, "mkqnx6fsimg hmi.build hmi.img")
    with (work / "hmi.img").open("rb") as stream:
        problems = differences(tree, Volume(stream).snapshot())
    if problems:
        raise ValueError(f"The rebuilt hmi.img differs from ifs_hmi: {', '.join(problems[:5])}")
    return work / "hmi.img"


def differences(tree, snapshot):
    """Paths whose type, permissions or content differ between a tree and a volume."""
    def entry(mode, content):
        if content is None:
            return "dir", stat.S_IMODE(mode), ""
        if stat.S_ISLNK(mode):
            return "link", None, content
        return "file", stat.S_IMODE(mode), hashlib.sha256(content).hexdigest()

    def seen(item: Entry):
        return item.kind, None if item.kind == "link" else item.mode, item.content

    wanted = {path: entry(*value) for path, value in tree.items()}
    now = {path: seen(item) for path, item in snapshot.items() if path != "/"}
    return sorted(p for p in wanted.keys() | now.keys() if wanted.get(p) != now.get(p))


def split(package, name, target, toolchain, variant=None, reference=None):
    """Fill `target` with images/, firmware/ and sources.json; return the latter."""
    spec = json.loads((profiles.PROFILES / f"{name}.json").read_text())
    identified = check_train(package, spec["train"])
    sources = find_sources(package, variant)
    outer = list(ifs_entries(sources["ifs2"].read_bytes(), sources["ifs2"].name))
    inner = {image: {path: content for path, mode, content in nested(outer, image) if stat.S_ISREG(mode)}
             for image in ("ifs_coreservices3", "ifs_display")}
    hmi = hmi_tree(nested(outer, "ifs_hmi"))
    jxe = hmi.get("/lsd.jxe", (0, b""))[1]
    if spec["lsd_jxe_size"] not in (None, len(jxe)):
        raise ValueError(f"lsd.jxe is {len(jxe)} bytes, expected {spec['lsd_jxe_size']} for {spec['train']}")
    files = {LSD_JXE: jxe}
    for library in LIBRARIES:
        _ifs2, image, path = library.split("/", 2)
        if path not in inner[image]:
            raise ValueError(f"{image} has no {path}")
        files[library] = inner[image][path]
    original({**files, **{"ifs_hmi" + path: content for path, (_mode, content) in hmi.items()}})
    if reference:
        with reference.open("rb") as stream:
            problems = differences(hmi, Volume(stream).snapshot())
        if problems:
            raise ValueError(f"{len(problems)} paths of ifs_hmi differ from {reference}: {', '.join(problems[:10])}")
        print(f"ifs_hmi has the same files as {reference}")
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        work, out = Path(tmp) / "work", Path(tmp) / "out"
        work.mkdir()
        (out / "images").mkdir(parents=True)
        for path, content in files.items():
            (out / "firmware" / path).parent.mkdir(parents=True, exist_ok=True)
            (out / "firmware" / path).write_bytes(content)
        shutil.move(build_hmi(hmi, work, toolchain), out / "images/hmi.img")
        for image in ("app.img", "system.img"):
            shutil.copyfile(sources[image], out / "images" / image)
        # hmi.img is rebuilt, so only the other hashes can match someone else's.
        made = {**{n: digest(out / "images" / n) for n in IMAGES}, **{n: digest(out / "firmware" / n) for n in files}}
        wrong = [n for n, pin in (spec["pins"] or {}).items() if n != "hmi.img" and made[n] != pin]
        if wrong:
            raise ValueError(f"Not the files pinned for {spec['train']}: {', '.join(wrong)}")
        record = {"train": spec["train"], "train_named_by_package": identified, "lsd_jxe_size": len(jxe),
                  "ifs2.img": digest(sources["ifs2"]), "files": made}
        (out / "sources.json").write_text(json.dumps(record, indent=2) + "\n")
        out.rename(target)
    return record


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--profile", required=True, choices=profiles.names())
    ap.add_argument("--package", required=True, type=Path, help="unpacked update package (contains MMX2QC/)")
    ap.add_argument("--out", required=True, type=Path, help="new directory for images/ and firmware/")
    ap.add_argument("--variant", help="directory name under MMX2QC/app/, if the package has several")
    ap.add_argument("--compare-hmi", type=Path, help="existing hmi.img of the same firmware to compare with")
    ap.add_argument("--toolchain", default="qnx65-armv7-toolchain:latest")
    args = ap.parse_args()
    target = args.out.expanduser().resolve()
    if target.exists():
        ap.error(f"{target} already exists")
    if not args.package.is_dir():
        ap.error(f"{args.package} is not a directory: unpack the archive first")
    try:
        record = split(args.package.resolve(), args.profile, target, args.toolchain, args.variant, args.compare_hmi)
    except ValueError as error:
        raise SystemExit(f"FAIL: {error}") from None
    print(json.dumps(record, indent=2))
    if not record["train_named_by_package"]:
        print(f"The package does not name its train. Make sure that it is {record['train']}.")
    print(f"Next: lab.sh pin --profile {args.profile} --images {target}/images --firmware {target}/firmware")


if __name__ == "__main__":
    main()
