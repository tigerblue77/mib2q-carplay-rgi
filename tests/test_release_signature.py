"""scripts/release_signature.py with real ssh-keygen keys."""
import hashlib
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

TOOL = Path(__file__).resolve().parents[1] / 'scripts/release_signature.py'


@unittest.skipUnless(shutil.which('ssh-keygen'), 'needs ssh-keygen')
class ReleaseSignature(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = Path(folder.name)
        self.mod = self.dir / 'mod'
        (self.mod / 'carplay/root').mkdir(parents=True)
        (self.mod / 'custom.sh').write_text('#!/bin/sh\n')
        (self.mod / 'carplay/root/file').write_bytes(bytes(range(256)))
        (self.mod / 'carplay/build_info.txt').write_text('commit=abc\n')
        self.manifest()
        self.signers = self.dir / 'allowed_signers'
        self.signers.write_text('# comment\n')
        self.key = self.new_key('key')
        self.allow(self.key)

    def new_key(self, name):
        path = self.dir / name
        subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', path], check=True)
        return path

    def allow(self, key, namespace='mib2q-carplay-release'):
        public = ' '.join(key.with_name(key.name + '.pub').read_text().split()[:2])
        with self.signers.open('a') as fp:
            fp.write('release namespaces="%s" %s\n' % (namespace, public))

    def manifest(self):
        path = self.mod / 'carplay/manifest.sha256'
        path.unlink(missing_ok=True)
        path.write_text(''.join('%s  %s\n' % (hashlib.sha256(p.read_bytes()).hexdigest(),
                                              p.relative_to(self.mod).as_posix())
                                for p in sorted(self.mod.rglob('*')) if p.is_file()))

    def run_tool(self, *args):
        return subprocess.run([sys.executable, TOOL, '--signers', self.signers, *args],
                              capture_output=True, text=True, check=False)

    def sign(self, key=None):
        return self.run_tool('sign', self.mod, key or self.key)

    def zip(self, extra=()):
        path = self.dir / 'install.zip'
        with zipfile.ZipFile(path, 'w') as package:
            for file in sorted(self.mod.rglob('*')):
                package.write(file, file.relative_to(self.dir))
            for name in extra:
                package.writestr(name, 'x')
        return path

    def refused(self, result, why):
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn(why, result.stderr)

    def test_signed_package(self):
        self.assertEqual(self.sign().returncode, 0)
        self.assertEqual(self.run_tool('verify', self.mod).returncode, 0)
        result = self.run_tool('verify', self.zip())
        self.assertEqual((result.returncode, result.stdout), (0, 'OK, signed release: 3 files\n'), result.stderr)
        self.assertEqual(self.sign().returncode, 0, 'signing again')

    def test_a_second_key_can_replace_the_first(self):
        other = self.new_key('other')
        self.refused(self.sign(other), 'not signed by a key')
        self.allow(other)
        self.assertEqual(self.sign(other).returncode, 0)

    def test_a_signature_made_for_something_else(self):
        self.signers.write_text('')
        self.allow(self.key, namespace='git')
        self.refused(self.sign(), 'not signed by a key')

    def test_changes_after_the_signature(self):
        self.sign()
        self.refused(self.run_tool('verify', self.zip(['mod/carplay/more'])), 'not in the manifest')
        self.refused(self.run_tool('verify', self.zip(['other/file'])), 'unexpected file')
        file = self.mod / 'carplay/root/file'
        file.write_bytes(b'changed')
        self.refused(self.run_tool('verify', self.zip()), 'changed file carplay/root/file')
        self.manifest()
        self.refused(self.run_tool('verify', self.zip()), 'not signed by a key')
        file.unlink()
        self.sign()
        self.refused(self.run_tool('verify', self.mod), 'missing file')
        (self.mod / 'carplay/manifest.sha256.sig').unlink()
        self.refused(self.run_tool('verify', self.mod), 'no signature')

    def test_uncommitted_changes_are_not_signed(self):
        (self.mod / 'carplay/build_info.txt').write_text('commit=abc (dirty)\n')
        self.manifest()
        self.refused(self.sign(), 'uncommitted')
        self.assertFalse((self.mod / 'carplay/manifest.sha256.sig').exists())


if __name__ == '__main__':
    unittest.main()
