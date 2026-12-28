"""Cut the power during an install, an update or an uninstall, then check the unit still works.

Two kinds of cuts, both from a printed seed:

* kills: QEMU is killed at a random moment of the script. Completed writes stay.
* replays: one full run is recorded write by write. The host rebuilds disks on which
  unflushed writes were lost, reordered or torn, and checks every file on each of them.

After every kill, and for a sample of the replays, the Audi menu must appear and the
interrupted script must succeed when run again.
"""
import argparse
import json
from pathlib import Path
import random
import re

from . import disk, writelog
from .install_e2e import (HOOK, SUFFIX, check_installed, clean, common_arguments, compare, installer,
                          payload_hashes, prepare, tree_of)
from .qnx6 import Qnx6Error

STAGING = re.compile(r"\.carplay-(new|chk|tmp)(\.|$)|\.tmp\.\d+$")
# Written by the first install step, then again with the audio profile.
REWRITTEN = (HOOK.rsplit("/", 1)[0] + "/carplay.env",)


def damage(stock, before, after, now):
    """List what a cut broke. Every file must be as before or as after the script.

    A patched firmware file must also still have its stock backup, or nothing could restore it.
    """
    problems = []
    for path in sorted(before.keys() | after.keys() | now.keys()):
        if path.startswith("/mnt/persist"):
            continue
        entry, good = now.get(path), (before.get(path), after.get(path))
        if entry is None:
            if None not in good:
                problems.append(f"{path}: missing")
        elif STAGING.search(path) or path in REWRITTEN:
            continue
        elif good == (None, None):
            problems.append(f"{path}: neither before nor after has this path")
        elif (entry.kind, entry.content) not in [(e.kind, e.content) for e in good if e]:
            problems.append(f"{path}: torn or mixed content ({entry.size} bytes)")
        original, backup = stock.get(path), now.get(path + SUFFIX)
        if entry and original and entry.content != original.content and path + SUFFIX in before.keys() | after.keys() \
                and (backup is None or backup.content != original.content):
            problems.append(f"{path}: patched without its stock backup")
    return problems


def staging_files(tree):
    return sorted(path for path in tree if STAGING.search(path))


class Phase:
    """One script to interrupt: the disk it starts from and what it must lead to."""

    def __init__(self, name, command, start, stock, before, payload):
        self.name, self.command, self.start = name, command, start
        self.stock, self.before, self.after, self.payload = stock, before, None, payload

    def finished(self, tree):
        """Problems in the tree after a complete run."""
        if self.payload is None:
            difference = compare(self.stock, tree)
            return [] if clean(difference) else [f"not back to stock: {json.dumps(difference)}"]
        return check_installed(self.stock, tree, self.payload)


def recover(lab, name, phase, image, env):
    """After a cut: the menu, then the same script again. Return the staging files left behind."""
    lab.menu(name + "-menu", image, installed=None)
    code = lab.run_step(name + "-again", phase.command, image, env)
    if code:
        raise AssertionError(f"{name}: running the script again exited with {code}")
    tree = tree_of(image)
    left = staging_files(tree)
    problems = phase.finished({p: e for p, e in tree.items() if p not in left})
    if problems:
        raise AssertionError(f"{name}: after running the script again: {problems}")
    return left


def record(lab, phase, env):
    """Run the script once without a cut, recording its writes; return (final disk, log)."""
    image, log = lab.directory / f"{phase.name}-full.img", lab.directory / f"{phase.name}.log"
    disk.clone(phase.start, image)
    log.touch()
    code = lab.run_step(f"{phase.name}-full", phase.command, image, env, log=log)
    if code:
        raise AssertionError(f"{phase.name}: the uninterrupted run exited with {code}")
    phase.after = tree_of(image)
    problems = phase.finished(phase.after)
    if problems:
        raise AssertionError(f"{phase.name}: the uninterrupted run failed: {problems}")
    return image, log


def kills(lab, phase, env, count, rng):
    """Kill QEMU at random moments. The recorded run gives the length of the script."""
    results, length = [], lab.seconds
    for number in range(count):
        name, delay = f"{phase.name}-kill{number}", round(rng.uniform(0, length), 2)
        image = disk.clone(phase.start, lab.directory / f"{name}.img")
        code = lab.run_step(name, phase.command, image, env, kill_after=delay)
        problems = damage(phase.stock, phase.before, phase.after, tree_of(image))
        if problems:
            raise AssertionError(f"{name}: killed after {delay} s: {problems}")
        left = recover(lab, name, phase, image, env)
        results.append({"after_seconds": delay, "finished_first": code is not None, "staging_files_left": left})
        image.unlink()                                       # kept only when something failed
    return results


def replays(lab, phase, env, log, count, boots, rng):
    """Check rebuilt disks on the host, and boot an even sample of them."""
    image = disk.clone(phase.start, lab.directory / f"{phase.name}-replay.img")
    with log.open("rb") as log_stream, image.open("r+b") as stream:
        entries = writelog.read(log_stream)
        table = disk.partitions(stream)
        firmware = [(table[n][0], table[n][0] + table[n][1]) for n in ("app", "system")]
        first = next((i for i, e in enumerate(entries) if e.size and
                      any(a <= e.offset < b for a, b in firmware)), None)
        if first is None:
            raise AssertionError(f"{phase.name}: the script wrote nothing to app or system")
        cache = {}
        disk.snapshots(stream, cache)
        replay = writelog.Replay(stream, log_stream, entries)
        chosen = {round((i + .5) * count / boots) for i in range(boots)} if boots else set()
        for number, cut in enumerate(writelog.cuts(entries, count, rng, first)):
            name = f"{phase.name}-replay{number}"
            with replay.after(cut) as dirty:
                try:
                    problems = damage(phase.stock, phase.before, phase.after, disk.snapshots(stream, cache, dirty))
                except Qnx6Error as error:
                    problems = [f"unreadable volume: {error}"]
                broken = disk.clone(image, lab.directory / f"{name}.img") if problems or number in chosen else None
            if problems:
                raise AssertionError(f"{name}: cut after write {cut.at} of {len(entries)}, "
                                     f"disk kept as {broken}: {problems}")
            if broken:
                recover(lab, name, phase, broken, env)
                broken.unlink()
    image.unlink()
    return {"writes": sum(1 for e in entries if e.size), "flushes": sum(1 for e in entries if e.flags & writelog.FLUSH),
            "disks_checked": count, "disks_booted": len(chosen)}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    common_arguments(ap)
    ap.add_argument("--phase", choices=("install", "update", "uninstall", "all"), default="all")
    ap.add_argument("--previous", type=Path, help="older install_*.zip for the update phase (default: the same one)")
    ap.add_argument("--seed", type=int, help="repeat an earlier run")
    ap.add_argument("--kills", type=int, default=5, help="per phase")
    ap.add_argument("--replays", type=int, default=300, help="rebuilt disks per phase")
    ap.add_argument("--boots", type=int, default=3, help="rebuilt disks to boot, per phase")
    args = ap.parse_args()
    if min(args.kills, args.replays, args.boots) < 0 or args.boots > args.replays:
        ap.error("--kills, --replays and --boots must be positive, with at most as many boots as replays")
    seed = random.SystemRandom().randrange(1 << 32) if args.seed is None else args.seed
    archives = {"install": args.installer, "uninstall": args.uninstaller, "previous": args.previous or args.installer}
    lab, image, report, env = prepare(args, "power-cuts", archives)
    print(f"seed {seed}", flush=True)
    report.update(seed=seed, passed=False, phases={})
    try:
        stock = tree_of(image)
        start, before = image, stock
        for name, package in (("install", "previous"), ("update", "install"), ("uninstall", "uninstall")):
            payload = None if name == "uninstall" else payload_hashes(archives[package])
            phase = Phase(name, installer(package, "" if name == "uninstall" else "install"), start, stock, before, payload)
            final, log = record(lab, phase, env)
            if args.phase in (name, "all"):
                rng = random.Random(f"{seed}-{name}")
                done = report["phases"][name] = {"kills": kills(lab, phase, env, args.kills, rng)}
                done["replays"] = replays(lab, phase, env, log, args.replays, args.boots, rng)
                print(f"PASS {name}: {args.kills} kills, {json.dumps(done['replays'])}", flush=True)
            log.unlink()
            if args.phase == name:
                break
            start, before = final, phase.after
        report["passed"] = True
    except (AssertionError, RuntimeError, TimeoutError, ValueError) as error:
        report.update(error=str(error), reached=lab.reached)
    (lab.directory / "result.json").write_text(json.dumps(report, indent=2) + "\n")
    if not report["passed"]:
        raise SystemExit(f"FAIL (seed {seed}): {report['error']}")


if __name__ == "__main__":
    main()
