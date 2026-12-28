#!/usr/bin/env python3
"""What the installer does with Android Auto, on the synthetic unit of the power-cut test.

Off unless asked for, the integrator entry, the firewall port, a wired-only unit and a unit whose
integrator file is not the known one. The power cuts are in test_install_power_cut.py.
"""
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from power_cut import unit
from test_install_power_cut import Runner, files

CFG = 'system/etc/eso/production/smartphone_integrator.json'
PORT = b'pass in quick on $wlan_if proto tcp from any to ($wlan_if) port 5277 '
MARK = 'app/root/android_auto.on'
PF = ['system/etc/' + n for n in ('pf.conf', 'pf.ecm0.conf', 'pf.mlan0.conf', 'pf.ppp0.conf')]


def android_auto(state):
    return sorted(p.rsplit('/', 1)[1] for p in files(state) if 'aa_' in p or p == MARK)


class AndroidAuto(unittest.TestCase):
    def setUp(self):
        self.top = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.top)
        shell = next(s for s in map(shutil.which, ('mksh', 'ksh', 'bash')) if s)
        self.runner = Runner(Path(self.top) / 'u', shell)
        self.stock = unit.stock_files()

    def install(self, start, **how):
        self.runner.unit.write(start)
        self.runner.run('new', **how)
        return self.runner.unit.read()

    def test_off_by_default(self):
        state = self.install(self.stock)
        self.assertEqual(android_auto(state), [])
        self.assertIn(b'"exec":"gal"', state[CFG][1])
        self.assertFalse([p for p in PF if b'5277' in state[p][1]])

    def test_on(self):
        plain = self.install(self.stock)
        state = self.install(self.stock, android_auto=True)
        self.assertEqual(android_auto(state),
                         ['aa_startup.sh', 'android_auto.on', 'libaa_cluster_hook.so', 'libaa_wireless.so'])
        self.assertEqual(state[unit.HOOKS + 'aa_startup.sh'][0], 0o755)
        # only two values differ from the entry without it
        self.assertEqual(state[CFG][1].replace(b'"exec":"aa_startup.sh"', b'"exec":"gal"')
                         .replace(b'"path":"@UNIT@/mnt/app/root/hooks",', b'"path":"@UNIT@/mnt/app/eso/bin/apps",', 1),
                         plain[CFG][1])
        for path in PF:
            lines = state[path][1].splitlines(True)
            self.assertEqual(len([x for x in lines if x.startswith(PORT)]), 1, path)
            self.assertEqual(b''.join(x for x in lines if not x.startswith(PORT)), plain[path][1])

    def test_wired_only(self):
        (self.runner.unit.base / 'card/new/carplay/wireless/manifest.json').unlink()
        (self.runner.unit.base / 'card/new/carplay/manifest.sha256').unlink()
        state = self.install(self.stock, android_auto=True)
        self.assertEqual(android_auto(state), ['aa_startup.sh', 'android_auto.on', 'libaa_cluster_hook.so'])
        self.assertFalse([p for p in PF if b'5277' in state[p][1]])

    def test_unknown_entry_stays_stock(self):
        plain = self.install(self.stock)
        for old, new in ((b'"exec":"gal"', b'"exec":"other"'), (b'/mnt/app/eso/bin/apps"', b'/other"'),
                         (b'"gal":{', b'"gal2":{')):
            start = dict(self.stock)
            start[CFG] = (start[CFG][0], start[CFG][1].replace(old, new))
            self.assertNotEqual(start[CFG], self.stock[CFG])
            state = self.install(start, android_auto=True)
            self.assertEqual(android_auto(state), [])
            self.assertEqual(state[CFG][1], plain[CFG][1].replace(old, new))
            self.assertIn(unit.JARS + 'carplay_hook.jar', state)   # CarPlay is installed all the same

    def test_installed_by_hand_before(self):
        """The integrator already names the wrapper, live only or in the backup too."""
        by_hand = dict(self.stock)
        by_hand[CFG] = (0o644, self.stock[CFG][1].replace(b'"exec":"gal"', b'"exec":"aa_startup.sh"')
                        .replace(b'/mnt/app/eso/bin/apps"', b'/mnt/app/root/hooks"'))
        by_hand[unit.HOOKS + 'aa_startup.sh'] = (0o755, b'#!/bin/sh\n')
        backed_up = dict(by_hand)
        backed_up[CFG + '.carplay-stock'] = by_hand[CFG]
        off = self.install(self.stock)
        on = self.install(self.stock, android_auto=True)
        for start in (by_hand, backed_up):
            self.assertEqual(files(self.install(start)), files(off))
            self.assertEqual(files(self.install(start, android_auto=True)), files(on))
            for card, action in (('uninstall', 'install'), ('new', 'uninstall')):
                self.runner.unit.write(start)
                self.runner.run(card, action)
                self.assertEqual(files(self.runner.unit.read()), files(self.stock))

    def test_wrapper_stays_while_it_is_named(self):
        start = dict(self.stock)
        start[CFG] = (0o644, self.stock[CFG][1].replace(b'"exec":"gal"', b'"exec":"aa_startup.sh"')
                      .replace(b'/mnt/app/eso/bin/apps"', b'/other"'))
        wrapper = unit.HOOKS + 'aa_startup.sh'
        start[wrapper] = (0o755, b'#!/bin/sh\n')
        self.assertIn(wrapper, self.install(start))
        for card, action in (('uninstall', 'install'), ('new', 'uninstall')):
            self.runner.unit.write(start)
            self.runner.run(card, action)
            self.assertIn(wrapper, self.runner.unit.read())

    def test_uninstall_removes_the_owner_switches(self):
        start = self.install(self.stock, android_auto=True)
        start['app/root/aa_cluster.off'] = (0o644, b'')
        start['persist/carplay/aa_wireless.on'] = (0o644, b'')
        for card, action in (('uninstall', 'install'), ('new', 'uninstall')):
            self.runner.unit.write(start)
            self.runner.run(card, action)
            self.assertEqual(files(self.runner.unit.read()), files(self.stock))


if __name__ == '__main__':
    unittest.main()
