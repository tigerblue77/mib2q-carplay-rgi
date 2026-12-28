"""Reduce lab results to what may leave a private runner.

The firmware is proprietary, so its files, logs, screenshots and even error texts (which
quote file names) stay private. Only the fields below are copied, each checked against its
own pattern. Everything else is dropped, and only its count is published.
"""
import argparse
import json
from pathlib import Path
import re

from . import profiles
from .disk_guest import DRIVERS, TOOLS
from .install_e2e import STAGES

SHA256 = re.compile(r"[0-9a-f]{64}")
COMMIT = re.compile(r"[0-9a-f]{40}")
MODES = ("install-e2e", "power-cuts", "rescue-e2e")
STEPS = ("stock menu", "install", "menu after install", "update", "menu after update", "uninstall",
         "menu after uninstall")
PHASES = ("install", "update", "uninstall")
PACKAGES = ("install", "uninstall", "previous")
CASES = ("damaged JAR", "install cut")
REPLAY = ("writes", "flushes", "disks_checked", "disks_booted")
LIMIT = 1 << 20


class Filter:
    """Copies allowed values and counts the rest."""

    def __init__(self):
        self.dropped = 0

    def take(self, source, target, name, allowed):
        if name in source:
            value = source.pop(name)
            if allowed(value):
                target[name] = value
            else:
                self.dropped += 1

    def leave(self, source):
        self.dropped += len(source)


def number(value):
    return type(value) in (int, float) and 0 <= value < 1 << 40


def boolean(value):
    return type(value) is bool


def one_of(*values):
    return lambda value: isinstance(value, str) and value in values


def matches(pattern):
    return lambda value: isinstance(value, str) and pattern.fullmatch(value) is not None


def objects(value):
    return [dict(v) for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def mapping(value):
    return dict(value) if isinstance(value, dict) else {}


def summarize(result):
    """Return the public part of one result.json."""
    source, public, keep = dict(result), {}, Filter()
    # Read the names directly: this machine has no pins for the European trains.
    trains = [json.loads((profiles.PROFILES / f"{n}.json").read_text())["train"] for n in profiles.names()]
    keep.take(source, public, "mode", one_of(*MODES))
    keep.take(source, public, "train", one_of(*trains))
    if set(public) != {"mode", "train"} or type(source.get("passed")) is not bool:
        raise ValueError("Not a finished install-e2e, power-cuts or rescue-e2e result")
    keep.take(source, public, "passed", boolean)
    keep.take(source, public, "seed", number)
    keep.take(source, public, "pins_source", one_of("repository", "local"))
    keep.take(source, public, "qemu_sha256", matches(SHA256))

    packages, public["packages"] = mapping(source.pop("packages", {})), {}
    for name in PACKAGES:
        keep.take(packages, public["packages"], name, matches(SHA256))
    keep.leave(packages)

    known = one_of(*DRIVERS, *TOOLS)
    commands = source.pop("commands_not_from_firmware", [])
    public["commands_not_from_firmware"] = [c for c in commands if known(c)] if isinstance(commands, list) else []

    if "reached" in source:
        reached = source.pop("reached")
        public["reached"] = [s for s in STAGES.values() if isinstance(reached, list) and s in reached]
    if "steps" in source:
        public["steps"] = [s["step"] for s in objects(source.pop("steps")) if one_of(*STEPS)(s.get("step"))]
    if "phases" in source:
        phases, public["phases"] = mapping(source.pop("phases")), {}
        for name in PHASES:
            if name not in phases:
                continue
            phase, out = mapping(phases.pop(name)), {}
            cuts = objects(phase.pop("kills", []))
            out["kills"] = len(cuts)
            out["kills_leaving_staging_files"] = sum(1 for c in cuts if c.get("staging_files_left"))
            replays, out["replays"] = mapping(phase.pop("replays", {})), {}
            for field in REPLAY:
                keep.take(replays, out["replays"], field, number)
            keep.leave(replays)
            keep.leave(phase)
            public["phases"][name] = out
        keep.leave(phases)
    if "rescued" in source:
        public["rescued"] = [c["case"] for c in objects(source.pop("rescued")) if one_of(*CASES)(c.get("case"))]
    keep.leave(source)
    public["private_fields"] = keep.dropped
    return public


def status(results):
    """One line for a commit status: at most 140 characters, made of known words only."""
    failed = sorted({f"{r['mode']} on {r['train']}" for r in results if not r["passed"]})
    trains = sorted({r["train"] for r in results})
    text = "Failed: " + ", ".join(failed) if failed else f"{len(results)} lab runs passed on {', '.join(trains)}"
    return ("failure" if failed else "success"), text if len(text) <= 140 else text[:139] + "…"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("results", nargs="+", type=Path, help="result.json files")
    ap.add_argument("--commit", required=True, help="full hash of the tested public commit")
    ap.add_argument("--expect", type=int, help="number of results; fewer means that a run died")
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()
    if not COMMIT.fullmatch(args.commit):
        ap.error("--commit must be a full 40-digit hash")
    if args.expect is not None and len(args.results) != args.expect:
        raise SystemExit(f"Expected {args.expect} results, found {len(args.results)}")
    results = []
    for path in args.results:
        if path.is_symlink() or path.stat().st_size > LIMIT:
            raise SystemExit("A result is not a small regular file")
        results.append(summarize(json.loads(path.read_text())))
    state, text = status(results)
    args.out.write_text(json.dumps({"schema": 1, "commit": args.commit, "state": state, "description": text,
                                    "results": results}, indent=2, sort_keys=True) + "\n")
    print(f"{state}: {text}")


if __name__ == "__main__":
    main()
