#!/usr/bin/env python3
"""Merge the raw results of coverage.sh into one line coverage per source file.

The same file is built many times, with different flags and by different tests, so the
unit is the source line: it is covered if any build of it ran.
"""
import collections
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
import zipfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
# What runs on the unit. Left out: third-party code, tests, lab programs, and tables, which
# have no line to run.
SHIPPED = ("hook/", "maneuver_render/", "altscreen_render/", "common/", "apac_decoder/",
           "wireless/", "java_patch/", "java_patch_cn/")
EXCLUDED = re.compile(r"/(vendor|tests?|bench|probes?|reference|tools|driver_re)/|(^|/)test_|"
                      r"_(test|probe|tables|macos|stub|trace)\.|_qemu|qemu_|_fake_|stb_image")


def shipped(path):
    return path.startswith(SHIPPED) and not EXCLUDED.search(path)


def native(work, llvm, lines):
    raw = sorted(map(str, (work / "raw").glob("*.profraw")))
    if not raw:
        return
    profile = work / "native.profdata"
    subprocess.run([f"{llvm}/llvm-profdata", "merge", "-sparse", "--failure-mode=all",
                    "-o", profile, *raw], check=True)
    # One export per binary: llvm-cov refuses to mix architectures, and a library without
    # coverage data must not hide the others.
    for binary in sorted((work / "objects").iterdir()):
        result = subprocess.run([f"{llvm}/llvm-cov", "export", "-format=lcov", "-skip-functions",
                                 f"-instr-profile={profile}", binary],
                                capture_output=True, text=True, errors="replace")
        if result.returncode:
            continue
        name = None
        for row in result.stdout.splitlines():
            if row.startswith("SF:"):
                path = os.path.realpath(ROOT / row[3:])
                name = os.path.relpath(path, ROOT)
            elif row.startswith("DA:") and name and shipped(name):
                line, count = row[3:].split(",")[:2]
                lines[name][int(line)] |= int(count) > 0


def java(work, lines, sources):
    record = work / "java.exec"
    if not record.exists():
        return
    # The dump holds one file per version of a class, and the report takes one version each.
    # Classes built from a source that java_patch_cn changes have other line numbers.
    patched = {p.stem for p in (ROOT / "java_patch_cn").glob("*.patch")}
    with zipfile.ZipFile(ROOT / "build/carplay_hook_cn.jar") as jar:
        chinese = {jar.read(n) for n in jar.namelist()
                   if re.split(r"[$.]", n.rsplit("/", 1)[-1])[0] in patched}
    versions = collections.defaultdict(list)
    for path in sorted((work / "classes").rglob("*.class")):
        if path.read_bytes() not in chinese:
            versions[re.sub(r"\.[0-9a-f]{16}\.class$", "", str(path))].append(path)
    by_name = {}
    for source in sources:
        if source.endswith(".java"):
            by_name[source.split("/", 1)[1]] = source
    for number in range(max(map(len, versions.values()), default=0)):
        chosen = work / f"classes-{number}"
        shutil.rmtree(chosen, ignore_errors=True)
        chosen.mkdir()
        for paths in versions.values():
            if number < len(paths):
                (chosen / paths[number].name).write_bytes(paths[number].read_bytes())
        report = work / f"java-{number}.xml"
        subprocess.run(["java", "-jar", work.parent / "cli.jar", "report", record, "--classfiles",
                        chosen, "--xml", report, "--quiet"], check=True)
        for package in ET.parse(report).getroot().iter("package"):
            for file in package.iter("sourcefile"):
                name = by_name.get(f"{package.get('name')}/{file.get('name')}")
                for line in file.iter("line") if name else ():
                    lines[name][int(line.get("nr"))] |= int(line.get("ci")) > 0


def main():
    out = pathlib.Path(sys.argv[1])
    listed = subprocess.run(["git", "ls-files"], cwd=ROOT, check=True, capture_output=True,
                            text=True).stdout.split("\n")
    sources = [p for p in listed if p.endswith((".c", ".cpp", ".cc", ".java")) and shipped(p)]
    lines = collections.defaultdict(lambda: collections.defaultdict(bool))
    native(out / "work", os.environ["LLVM_BIN"], lines)
    java(out / "work", lines, sources)

    groups = collections.defaultdict(lambda: [0, 0, 0, 0])
    for name in sources:
        group = groups["/".join(name.split("/")[:2]) if name.startswith(("hook/", "wireless/"))
                       else name.split("/")[0]]
        group[0] += 1
        if name in lines:
            group[1] += 1
            group[2] += sum(lines[name].values())
            group[3] += len(lines[name])
    absent = [name for name in sources if name not in lines]

    report = ["| Code | Files | Reached by a test | Lines run | Of the lines in these files |",
              "| --- | --- | --- | --- | --- |"]
    for name, (files, seen, run, total) in sorted(groups.items()):
        share = f"{100 * run / total:.0f}%" if total else "-"
        report.append(f"| `{name}` | {files} | {seen} | {run} / {total} | {share} |")
    report += ["", f"{len(absent)} source files that no host test compiles or loads:", ""]
    report += [f"- `{name}`" for name in absent]
    report += ["", "Lowest coverage among the others:", ""]
    ranked = sorted((sum(v.values()) / len(v), k) for k, v in lines.items() if v and k in sources)
    report += [f"- `{name}`: {100 * share:.0f}%" for share, name in ranked[:15]]
    (out / "summary.md").write_text("\n".join(report) + "\n")
    (out / "lines.json").write_text(json.dumps(
        {name: {"run": sorted(n for n, hit in value.items() if hit),
                "not_run": sorted(n for n, hit in value.items() if not hit)}
         for name, value in sorted(lines.items())}))
    print("\n".join(report))


if __name__ == "__main__":
    main()
