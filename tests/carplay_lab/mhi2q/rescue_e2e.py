"""Run the CarPlay part of the rescue card on units that a broken install would leave.

First a finished install whose JAR is then damaged, then installs cut at random moments.
The card's own Launcher/stuff.sh must remove the JARs and restore the USB Lua, touch
nothing else, and bring back the Audi menu. A new install must then succeed.
"""
import argparse
import json
from pathlib import Path
import random

from . import disk
from .install_e2e import (CARD, HOOK, JARS, ROOT, SUFFIX, check_installed, common_arguments,
                          installer, payload_hashes, prepare, tree_of)

STUFF = ROOT / "rescue_MoreIncredibleBash/Launcher/stuff.sh"
REMOVED = tuple(JARS + name for name in ("carplay_hook.jar", "carplay_hook_cn.jar",
                                         "._carplay_hook.jar", "._carplay_hook_cn.jar"))
LUA = "/mnt/system/etc/usblauncher_otg.lua"
# stuff.sh runs on the RCC and reaches the MMX through /net/mmx and `on`. The lab has only the
# MMX: /net/mmx is a link to / there, and this `on` runs the command in place.
ON = """#!/bin/sh
[ "$1 $2" = "-f mmx" ] || exit 1
shift 2
exec "$@"
"""
BASICS = "TEE=tee\nLOG=/dev/shmem/rescue.log\n"
# The second argument is the card. An empty one skips M.I.B.'s own tools at the end of the script.
RESCUE = f"""mkdir -p /dev/shmem/bin
cp {CARD}/rescue/on /dev/shmem/bin/on
chmod 755 /dev/shmem/bin/on
PATH=/dev/shmem/bin:/proc/boot:/bin:/usr/bin:/mnt/app/armle/bin /bin/sh {CARD}/rescue/stuff.sh - /dev/shmem/none"""
BREAK_JAR = f"""mount -uw /mnt/app
for jar in {JARS}carplay_hook.jar {JARS}carplay_hook_cn.jar; do [ -f $jar ] && echo damaged > $jar; done
sync"""


def add_rescue(card):
    """Put the script under test and the lab's stand-ins on the card."""
    for name, text in (("rescue/stuff.sh", STUFF.read_text()), ("rescue/on", ON), ("config/BASICS", BASICS)):
        path = Path(card) / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(text)


def check_rescued(before, now):
    """The JARs are gone, the Lua equals its backup, and nothing else changed on app and system."""
    expected = {p: e for p, e in before.items() if p not in REMOVED and not p.startswith("/mnt/persist")}
    now = {p: e for p, e in now.items() if not p.startswith("/mnt/persist")}
    problems = [f"{p}: still there" for p in REMOVED if p in now]
    if LUA + SUFFIX in before:
        if now.get(LUA) is None or now[LUA].content != before[LUA + SUFFIX].content:
            problems.append(f"{LUA}: not restored")
        expected.pop(LUA, None)
        now.pop(LUA, None)
    problems += [f"{p}: changed" for p in sorted(expected.keys() | (now.keys() - set(REMOVED)))
                 if expected.get(p) != now.get(p)]
    return problems


def rescue_and_reinstall(lab, name, image, env, stock, payload):
    before = tree_of(image)
    code = lab.run_step(name + "-rescue", RESCUE, image)
    if code:
        raise AssertionError(f"{name}: the rescue script exited with {code}")
    problems = check_rescued(before, tree_of(image))
    if problems:
        raise AssertionError(f"{name}: after the rescue: {problems}")
    lab.menu(name + "-rescued-menu", image, installed=False)
    code = lab.run_step(name + "-reinstall", installer("install"), image, env)
    problems = [f"exit code {code}"] if code else check_installed(stock, tree_of(image), payload)
    if problems:
        raise AssertionError(f"{name}: installing again after the rescue: {problems}")
    lab.menu(name + "-reinstalled-menu", image, installed=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    common_arguments(ap)
    ap.add_argument("--kills", type=int, default=3, help="interrupted installs to rescue")
    ap.add_argument("--seed", type=int, help="repeat an earlier run")
    args = ap.parse_args()
    if args.kills < 0:
        ap.error("--kills must be positive")
    seed = random.SystemRandom().randrange(1 << 32) if args.seed is None else args.seed
    rng = random.Random(seed)
    archives = {"install": args.installer, "uninstall": args.uninstaller}
    lab, start, report, env = prepare(args, "rescue-e2e", archives, add_rescue)
    print(f"seed {seed}", flush=True)
    report.update(seed=seed, passed=False, rescued=[])
    payload = payload_hashes(args.installer)
    try:
        stock = tree_of(start)
        image = disk.clone(start, lab.directory / "damaged.img")
        code = lab.run_step("install", installer("install"), image, env)
        if code:
            raise AssertionError(f"the installer exited with {code}")
        length = lab.seconds
        if lab.run_step("damage", BREAK_JAR, image):
            raise AssertionError("the JAR could not be damaged")
        rescue_and_reinstall(lab, "damaged", image, env, stock, payload)
        report["rescued"].append({"case": "damaged JAR"})
        image.unlink()
        for number in range(args.kills):
            name, delay = f"cut{number}", round(rng.uniform(0, length), 2)
            image = disk.clone(start, lab.directory / f"{name}.img")
            lab.run_step(name, installer("install"), image, env, kill_after=delay)
            hook = HOOK in tree_of(image)
            rescue_and_reinstall(lab, name, image, env, stock, payload)
            report["rescued"].append({"case": "install cut", "after_seconds": delay, "hook_was_installed": hook})
            image.unlink()
        report["passed"] = True
    except (AssertionError, RuntimeError, TimeoutError, ValueError) as error:
        report.update(error=str(error), reached=lab.reached)
    (lab.directory / "result.json").write_text(json.dumps(report, indent=2) + "\n")
    if not report["passed"]:
        raise SystemExit(f"FAIL (seed {seed}): {report['error']}")
    print(f"PASS rescue: {len(report['rescued'])} units")


if __name__ == "__main__":
    main()
