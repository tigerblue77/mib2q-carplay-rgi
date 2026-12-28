#!/usr/bin/env python3
"""Cut the power at every file operation of an install, an upgrade and an uninstall.

The real card scripts run on a synthetic unit (tests/power_cut). One recorded run saves the unit
before each file operation and in the middle of each copy or write. Each state is tried twice: as it
is, and with every file emptied whose data no sync had followed yet, as if only the names had
reached the disk (harsher than the power-safe fs-qnx6). For every distinct state:
  - each system file is present and complete, never a partial copy, and each *.carplay-stock
    backup is the stock file;
  - running the install again succeeds and gives exactly the unit an undisturbed install gives,
    without any file left over from the interrupted run;
  - running the uninstaller instead gives the stock unit back, byte for byte.
An install also has to leave every live file alone until all new files are prepared, switch
with renames and removals only, load our Java only when everything else is in place, and change nothing at all when it cannot finish preparing.
What this cannot show: QNX file system behavior, the real binary patchers and real timing.

  python3 tests/test_install_power_cut.py [-j workers] [-k scenario]
"""
import argparse
import os
import pickle
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from power_cut import record, unit

AMP_512 = 'net/rcc/mnt/efs-persist/SWDL/amp_512'


class Failure(Exception):
    pass


class Runner:
    def __init__(self, base, shell):
        self.unit = unit.Unit(base, shell)
        self.unit.cards('old')
        self.unit.cards('new')

    def run(self, card, action='install', cuts=False, amp_512=True, android_auto=False):
        """Run one card script on the unit as it is; return the recorded cut points."""
        u = self.unit
        wish = u.base / 'card' / card / 'android_auto.txt'
        if android_auto:
            wish.touch()
        elif wish.exists():
            wish.unlink()
        marker = u.base / AMP_512
        shutil.rmtree(u.base / 'net', ignore_errors=True)
        marker.parent.mkdir(parents=True)
        if amp_512:
            marker.touch()
        folder = u.base / 'cuts'
        for tool in record.TOOLS:
            path = u.bin / tool
            if cuts:
                unit.put(path, ('#!/bin/sh\nexec "%s" -I -S "%s" "%s" %s "$@"\n' % (
                    sys.executable, record.__file__, u.base, tool)).encode(), 0o755)
            elif path.exists():
                path.unlink()
        if not cuts:
            unit.put(u.bin / 'sync', b'#!/bin/sh\nexit 0\n', 0o755)
        else:
            folder.mkdir()
            record.saved(str(u.base))
        try:
            done = subprocess.run([u.shell, str(u.base / 'card' / card / 'custom.sh'), action], env=u.env,
                                  stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=300)
            if done.returncode:
                raise Failure('%s %s exits %d:\n%s' % (card, action, done.returncode, done.stdout.decode()[-1500:]))
            return [pickle.loads(p.read_bytes()) for p in sorted(folder.iterdir())] if cuts else []
        finally:
            shutil.rmtree(folder, ignore_errors=True)


def files(state):
    return {p: v for p, v in state.items() if v is not None}


def compare(got, want, what):
    got, want = files(got), files(want)
    odd = ['left over: ' + p for p in sorted(set(got) - set(want))]
    odd += ['missing: ' + p for p in sorted(set(want) - set(got))]
    odd += ['differs: ' + p for p in sorted(set(want) & set(got)) if got[p] != want[p]]
    if odd:
        raise Failure('%s\n    %s' % (what, '\n    '.join(odd[:12])))


def check_live(state, stock, complete):
    """No partial file is live, and every backup is stock."""
    odd = []
    for path in stock:
        if path not in state:
            odd.append('missing: ' + path)
    for path, value in files(state).items():
        if path.endswith('.carplay-stock') and path[:-14] in stock:
            if value[1] != stock[path[:-14]][1]:
                odd.append('backup is not stock: ' + path)
        elif path in complete and value[1] not in complete[path]:
            odd.append('partial or unknown content: ' + path)
    if odd:
        raise Failure('state after the cut\n    ' + '\n    '.join(odd[:12]))


def check_java(state, whole):
    """Our jar is only ever live in a complete installation."""
    if any(unit.JARS + n in state for n in ('carplay_hook.jar', 'carplay_hook_cn.jar')):
        def rest(s):   # the autostart is added first and finds nothing to start until the end
            return {p: v for p, v in live(s).items() if not p.endswith(('/rc.local', '/boot.sh'))}
        if rest(state) not in [rest(s) for s in whole]:
            raise Failure('the CarPlay jar is live in a mixed installation')


def check_android_auto(state):
    """The integrator never names a start script that is not there."""
    names = b'aa_startup.sh' in state['system/etc/eso/production/smartphone_integrator.json'][1]
    if names and not state.get(unit.HOOKS + 'aa_startup.sh', (0, b''))[1]:
        raise Failure('Android Auto cannot start: aa_startup.sh is missing')


def live(state):
    return {p: v for p, v in files(state).items() if '.carplay-' not in p and not p.startswith('persist/')}


def check_switch(name, cuts, end):
    """Between the first and the last change to a live file there are only renames and removals."""
    before, after = live(cuts[0][1]), live(end)
    first = next(i for i, (_, state, _) in enumerate(cuts) if live(state) != before) - 1
    last = max(i for i, (_, state, _) in enumerate(cuts) if live(state) != after)
    # rc_local_manage.sh edits the boot scripts, each with its own rename, as the first step. The
    # pairing reset works in /mnt/persist, between the renames and the Java.
    slow = [what for what, _, _ in cuts[first:last + 1]
            if not re.match(r'(mv|rm|sync)\b', what) and not re.search(r'rc\.local|boot\.sh|/mnt/persist/', what)]
    if slow:
        raise Failure('%s: not only renames during the switch\n    %s' % (name, '\n    '.join(slow[:12])))
    print('%-32s %4d operations prepare, %d switch' % (name, first, last - first + 1), flush=True)


def check_abort(runner, start, name):
    """The last patch refuses its file (an unknown dio_manager.json): nothing may have changed."""
    dio = 'system/etc/eso/production/dio_manager.json'
    state = dict(start)
    for path in (dio, dio + '.carplay-stock'):
        if path in state:
            state[path] = (state[path][0], state[path][1] * 2)
    runner.unit.write(state)
    try:
        runner.run('new')
    except Failure as error:
        if 'NOTHING WAS CHANGED' not in str(error):
            raise
    else:
        raise Failure('%s: the refused file did not stop the install' % name)
    compare(runner.unit.read(), state, '%s that cannot finish preparing' % name)


def check_bad_card(runner, start):
    """One flipped byte in one card file: refused before anything is written."""
    path = runner.unit.base / 'card/new/carplay/root/mnt' / unit.HOOKS / 'libcarplay_hook.so'
    good = path.read_bytes()
    path.write_bytes(good[:-1] + bytes([good[-1] ^ 1]))
    runner.unit.write(start)
    try:
        runner.run('new')
    except Failure as error:
        if 'copy mod/ again' not in str(error):
            raise
    else:
        raise Failure('a damaged card was installed')
    finally:
        path.write_bytes(good)
    compare(runner.unit.read(), start, 'a damaged card')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('-j', type=int, default=os.cpu_count() or 2)
    parser.add_argument('-k', default='')
    args = parser.parse_args()
    shell = next((s for s in map(shutil.which, ('mksh', 'ksh', 'bash')) if s), None)
    if not shell:
        sys.exit('FAIL: this test needs mksh, ksh or bash')

    top = Path(tempfile.mkdtemp())
    try:
        workers = queue.Queue()
        for i in range(args.j):
            workers.put(Runner(top / ('w%d' % i), shell))
        return drive(workers, args)
    finally:
        shutil.rmtree(top)


def drive(workers, args):
    first = workers.get()
    stock = unit.stock_files()

    def end(start, *run, **how):
        first.unit.write(start)
        first.run(*run, **how)
        return first.unit.read()

    installed = end(stock, 'new')
    older = end(stock, 'old')
    wired_amp = end(older, 'new', amp_512=False)
    compare(end(installed, 'new'), installed, 'a second install changes the unit')
    compare(end(older, 'new'), installed, 'an upgrade differs from a new install')
    # A wired install adds only the safe mode line to boot.sh; the wireless one comes later.
    boot = 'system/etc/boot/boot.sh'
    line = b''.join(l for l in installed[boot][1].splitlines(True) if b'carplay_boot_guard' in l)
    no_guard = installed[boot][1].replace(line, b'')
    wired = dict(stock)
    wired[boot] = (stock[boot][0], stock[boot][1].replace(b'startup.sh &\n', b'startup.sh &\n' + line))
    if not line or wired[boot] == stock[boot]:
        raise Failure('no safe mode line in boot.sh')
    compare(end(wired, 'new'), installed, 'a wireless install after a wired one')
    for card, action in (('uninstall', 'install'), ('new', 'uninstall')):
        compare(end(installed, card, action), stock, 'uninstall by the %s card' % card)

    with_aa = end(stock, 'new', android_auto=True)
    aa_mark = 'app/root/android_auto.on'
    if aa_mark in installed or aa_mark not in with_aa:
        raise Failure('Android Auto is not installed exactly when it is asked for')
    aa_off = {p: v for p, v in with_aa.items() if p != aa_mark}
    compare(end(with_aa, 'new'), with_aa, 'a later install loses Android Auto')
    compare(end(aa_off, 'new'), installed, 'an install after Android Auto was turned off')
    for card, action in (('uninstall', 'install'), ('new', 'uninstall')):
        compare(end(with_aa, card, action), stock, 'uninstall of Android Auto by the %s card' % card)

    # Installed by hand earlier: the wrapper is named, there is no backup.
    by_hand = dict(stock)
    for path in ('system/etc/eso/production/smartphone_integrator.json', unit.HOOKS + 'aa_startup.sh'):
        by_hand[path] = with_aa[path]
    by_hand['system/etc/eso/production/smartphone_integrator.json'] = (0o644, unit.SI_JSON.encode().replace(
        b'"exec":"gal"', b'"exec":"aa_startup.sh"').replace(b'/mnt/app/eso/bin/apps"', b'/mnt/app/root/hooks"'))

    check_abort(first, stock, 'install')
    check_abort(first, by_hand, 'install over Android Auto by hand')
    check_abort(first, older, 'upgrade')
    check_bad_card(first, stock)

    # Complete contents a live file may have: before and after each run, the payload template of
    # carplay.env, and the wired smartphone_integrator that is live until the wireless one is.
    complete = {}
    states = [stock, installed, older, wired_amp, with_aa, by_hand]
    for version in ('old', 'new'):
        states.append({p[4:]: (0, d) for p, d in unit.payload_files(version).items()})
    states.append({'app/eso/bin/apps/smartphone_integrator':
                   (0, unit.SI_STOCK.replace(b'\x00\x30\xa0\xe3', b'\x2e\x33\x09\xe0'))})
    complete[boot] = {no_guard}   # between its two edits
    for state in states:
        for path, value in files(state).items():
            if not path.endswith('.carplay-stock'):
                complete.setdefault(path, set()).add(value[1])

    # name: start, card and action, amplifier flashed for 5.1.2, which cut points; with Android Auto
    # only the steps it adds or changes, the others are those of an upgrade
    aa_steps = r'aa_|android_auto|smartphone_integrator\.json|pf\.'
    scenarios = {
        'install': (stock, ('new', 'install'), True, ''),
        'upgrade': (older, ('new', 'install'), True, ''),
        # the same steps as the upgrade except for the two audio files
        'upgrade back to 5.1': (older, ('new', 'install'), False, 'deva-ctrl|Speaker_cal'),
        'Android Auto on': (installed, ('new', 'install'), True, aa_steps),
        'Android Auto off': (aa_off, ('new', 'install'), True, aa_steps),
        'Android Auto by hand': (by_hand, ('new', 'install'), True, aa_steps),
        'uninstall': (installed, ('uninstall', 'install'), True, ''),
        'uninstall Android Auto by hand': (by_hand, ('uninstall', 'install'), True, aa_steps),
        'uninstall with Android Auto': (with_aa, ('uninstall', 'install'), True, aa_steps),
        'uninstall from the install card': (installed, ('new', 'uninstall'), True, ''),
    }
    jobs, total = queue.Queue(), 0
    for name, (start, run, amp_512, only) in scenarios.items():
        if args.k not in name:
            continue
        first.unit.write(start)
        seen = set()
        wish = name == 'Android Auto on'
        cuts = first.run(*run, cuts=True, amp_512=amp_512, android_auto=wish)
        if run == ('new', 'install'):
            check_switch(name, cuts, first.unit.read())
        lost = [(what + ' (unsynced data lost)', {p: (v[0], b'') if p in unsaved else v for p, v in state.items()})
                for what, state, unsaved in cuts if unsaved]
        for what, state in [(what, state) for what, state, _ in cuts] + lost:
            key = hash(frozenset((re.sub(r'\.\d+(?=/|$)', '.PID', p), v) for p, v in state.items()))
            if key not in seen and re.search(only, what):
                seen.add(key)
                jobs.put((name, what, state, amp_512))
        print('%-32s %4d cut points' % (name, len(seen)), flush=True)
        total += len(seen)
    workers.put(first)

    failures = []

    def work():
        runner = workers.get()
        while True:
            try:
                name, what, state, amp_512 = jobs.get_nowait()
            except queue.Empty:
                return
            for check in ('live', 'again', 'remove'):
                try:
                    if check == 'live':
                        check_live(state, stock, complete)
                        check_java(state, (installed, older, wired_amp, with_aa, aa_off))
                        check_android_auto(state)
                        continue
                    runner.unit.write(state)
                    if check == 'again':
                        wish = name == 'Android Auto on' or aa_mark in state
                        runner.run('new', amp_512=amp_512, android_auto=wish)
                        want = with_aa if wish else installed if amp_512 else wired_amp
                        compare(runner.unit.read(), want, 'after installing again')
                    else:
                        runner.run('uninstall')
                        compare(runner.unit.read(), stock, 'after uninstalling')
                except (Failure, subprocess.TimeoutExpired) as error:
                    failures.append('%s, cut before "%s": %s' % (name, what, error))

    threads = [threading.Thread(target=work) for _ in range(args.j)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    for text in failures[:20]:
        print('FAIL: ' + text)
    print('power cut at %d points of install, upgrade and uninstall: %s' % (
        total, '%d failures' % len(failures) if failures else 'PASS'))
    return 1 if failures else 0


if __name__ == '__main__':
    sys.exit(main())
