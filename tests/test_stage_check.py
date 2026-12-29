"""Unit tests for deploy/binpatch/stage_check.py."""
import contextlib
import hashlib
import importlib.util
import io
import tempfile
import unittest
from pathlib import Path

PATH = Path(__file__).resolve().parents[1] / 'deploy/binpatch/stage_check.py'


class StageCheck(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location('stage_check', PATH)
        self.mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.mod)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = Path(folder.name)
        self.file = self.dir / 'live'
        self.staged = self.dir / 'live.carplay-staged'
        self.staged.write_bytes(b'x' * 200000)
        (self.dir / 'origin').write_bytes(b'x' * 200000)
        self.queue = self.dir / 'queue'
        self.queue.write_text('rm /gone\nmv %s origin\n' % self.file)
        self.mod.sync = lambda: None

    def run_main(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = self.mod.main(['stage_check.py'] + [str(a) for a in args])
        return code, out.getvalue()

    def staged_check(self):
        return self.run_main('staged', self.queue, self.dir)

    def test_good(self):
        self.assertEqual(self.staged_check()[0], 0)

    def test_differs_from_origin(self):
        self.staged.write_bytes(b'x' * 199999)
        self.assertEqual(self.staged_check()[0], 1)

    def test_last_entry_wins(self):
        self.staged.write_bytes(b'patched after the copy')
        self.queue.write_text('mv %s origin\nmv %s\n' % (self.file, self.file))
        self.assertEqual(self.staged_check()[0], 0)

    def test_changes_on_disk(self):
        self.mod.sync = lambda: self.staged.write_bytes(b'x' * 199999 + b'y')
        code, out = self.staged_check()
        self.assertEqual(code, 1)
        self.assertIn('CHECKSUM MISMATCH', out)

    def test_missing(self):
        self.staged.unlink()
        self.assertEqual(self.staged_check()[0], 1)

    def test_card(self):
        manifest = self.dir / 'manifest'
        manifest.write_text('%s  origin\n' % hashlib.sha256(b'x' * 200000).hexdigest())
        self.assertEqual(self.run_main('card', manifest, self.dir)[0], 0)
        (self.dir / 'origin').write_bytes(b'')
        self.assertEqual(self.run_main('card', manifest, self.dir)[0], 1)
        manifest.write_text('')
        self.assertEqual(self.run_main('card', manifest, self.dir)[0], 1)


if __name__ == '__main__':
    unittest.main()
