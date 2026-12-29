#!/usr/bin/env python3
"""Check the scripts that a card runs on the unit for what its shell and commands do not have.

  scripts/unit_shell.sh python3 scripts/check_unit_scripts.py

Every script is parsed by the `sh` in PATH, which has to be the unit's version, then searched for
the mistakes that only show when the line runs. Tests on a PC cannot see these: its shell, its
commands and its /tmp accept them. The rules are in docs/LANDMINES.md.
"""
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SI = 'deploy/smartphone_integrator'
NCM = 'deploy/experimental/usb_replug_recovery/bundle_mu1316_p5087/payload'
# What scripts/prepare_install.sh and scripts/pack_rescue.sh put on a card. The other scripts of
# wireless/integration are for development and are not covered.
SCRIPTS = [
    '*_MoreIncredibleBash/mod/*.sh', 'rescue_MoreIncredibleBash/Launcher/*.sh',
    'deploy/binpatch/stock_guard.sh', 'deploy/pf/patch_pf.sh', SI + '/*.sh', NCM + '/*.sh',
    'wireless/integration/installer_wifi.sh', 'wireless/integration/rc_local_manage.sh',
    'wireless/integration/wireless_si_runtime.sh',
]
# rmdir is documented as missing. The others are reported missing on some MIB2 units
# (mib2h-cluster-map, docs/Unit-shell.md) and nothing here needs them.
ABSENT = 'rmdir cmp cut diff mktemp od readlink seq sort stat tr which xargs'.split()
COMMAND = re.compile(r'(?:^|[;&|(`{]|\b(?:then|do|else|if|elif|while|until)\b|!)\s*(?:\w+=\S*\s+)*(%s)(?=\s|$|[;&|)])'
                     % '|'.join(ABSENT))
RULES = [
    (COMMAND, 'command missing on the unit'),
    (re.compile(r'\bmkdir\b[^;&|]*[\s"\'=]/tmp/'), '/tmp holds files only on the unit'),
    (re.compile(r'\$\(\([^)]*\b0[xX]'), "no 0x numbers in the unit's shell, write 16#"),
]
VERSION = 'PD KSH v5.2.14'
BAD = {
    'case in $( )': 'A=$(case x in x) echo 1 ;; esac)',
    'function named like an alias': 'stop() { :; }',
    'missing command': 'if true; then rmdir /mnt/x; fi',
    'missing command in a pipe': 'ls | sort',
    'folder in /tmp': 'mkdir -p "/tmp/lock"',
    'hex number': 'echo $((0x10))',
}
GOOD = '''# rmdir is missing here, sort too
A=$(case x in (x) echo 1 ;; esac)
mkdir -p /ramdisk/lock && rm -rf "$A/sort"
echo "cut the power" $((16#10)) > /tmp/file
'''


def problems(path):
    parsed = subprocess.run(['sh', '-n', str(path)], capture_output=True, text=True)
    found = [parsed.stderr.strip() or 'syntax error'] if parsed.returncode else []
    for number, line in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
        if not line.lstrip().startswith('#'):
            found += ['%d: %s: %s' % (number, why, line.strip()) for rule, why in RULES if rule.search(line)]
    return found


def self_test():
    with tempfile.TemporaryDirectory() as folder:
        sample = Path(folder) / 'sample.sh'
        for name, text in BAD.items():
            sample.write_text(text + '\n')
            if not problems(sample):
                sys.exit('FAIL: self-test: %s not found' % name)
        sample.write_text(GOOD)
        if problems(sample):
            sys.exit('FAIL: self-test: %s' % problems(sample))


def main():
    version = subprocess.run(['sh', '-c', 'echo "$KSH_VERSION"'], capture_output=True, text=True).stdout
    if VERSION not in version:
        sys.exit('FAIL: sh is not %s, run this through scripts/unit_shell.sh' % VERSION)
    self_test()
    paths = []
    for pattern in SCRIPTS:
        matches = sorted(ROOT.glob(pattern))
        if not matches:
            sys.exit('FAIL: no script matches %s' % pattern)
        paths += matches
    failed = 0
    for path in paths:
        for problem in problems(path):
            failed += 1
            print('%s:%s' % (path.relative_to(ROOT), problem))
    if failed:
        sys.exit('FAIL: %d problem(s)' % failed)
    print('%d on-unit scripts checked for %s: PASS' % (len(paths), VERSION))


if __name__ == '__main__':
    main()
