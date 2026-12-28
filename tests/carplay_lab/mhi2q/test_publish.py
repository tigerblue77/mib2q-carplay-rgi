import contextlib
import io
import json
from pathlib import Path
import re
import tempfile
import unittest
import unittest.mock

from . import publish

HASH = "a" * 64
SECRET = "/mnt/app/eso/secret"
CUTS = {
    "mode": "power-cuts", "train": "MHI2Q_ER_AUG22_P5092", "pins_source": "local", "qemu_sha256": HASH, "seed": 7,
    "passed": False, "error": SECRET, "reached": ["app mounted", SECRET, "disk step done"], "packages": {"install": HASH, SECRET: HASH},
    "commands_not_from_firmware": ["awk", SECRET],
    "phases": {"install": {"kills": [{"after_seconds": 1.5, "finished_first": False, "staging_files_left": [SECRET]}],
                           "replays": {"writes": 10, "flushes": 2, "disks_checked": 300, "disks_booted": 3,
                                       "note": SECRET}, "extra": SECRET}, SECRET: {}},
}
INSTALL = {"mode": "install-e2e", "train": "MHI2Q_US_AUG22_P5087", "passed": True, "packages": {},
           "steps": [{"step": "install", "package": "previous"}, {"step": SECRET}, {"step": "uninstall",
                                                                                  "empty_directories": [SECRET]}]}


class PublishTest(unittest.TestCase):
    def test_only_known_values_leave(self):
        public = publish.summarize(CUTS)
        self.assertNotIn("secret", json.dumps(public))
        self.assertEqual(public["phases"]["install"], {
            "kills": 1, "kills_leaving_staging_files": 1,
            "replays": {"writes": 10, "flushes": 2, "disks_checked": 300, "disks_booted": 3}})
        self.assertEqual((public["packages"], public["commands_not_from_firmware"]), ({"install": HASH}, ["awk"]))
        self.assertEqual(public["reached"], ["disk step done", "app mounted"])
        self.assertGreaterEqual(public["private_fields"], 4)
        public = publish.summarize(INSTALL)
        self.assertEqual(public["steps"], ["install", "uninstall"])
        self.assertNotIn("secret", json.dumps(public))

    def test_a_secret_in_any_field_is_dropped_or_refused(self):
        for field in [*CUTS, "steps", "rescued"]:
            for value in (SECRET, [SECRET], {SECRET: SECRET}, [{"step": SECRET, "case": SECRET}], [[SECRET]], None):
                try:
                    public = publish.summarize({**CUTS, field: value})
                except ValueError as error:
                    self.assertNotIn("secret", str(error))
                    continue
                self.assertNotIn("secret", json.dumps(public), (field, value))

    def test_status_text(self):
        good, bad = publish.summarize(INSTALL), publish.summarize(CUTS)
        self.assertEqual(publish.status([good]), ("success", "1 lab runs passed on MHI2Q_US_AUG22_P5087"))
        self.assertEqual(publish.status([good, bad]), ("failure", "Failed: power-cuts on MHI2Q_ER_AUG22_P5092"))
        many = [{"mode": m * 9, "train": "T" * 30, "passed": False} for m in "abcdef"]
        self.assertLessEqual(len(publish.status(many)[1]), 140)

    def test_command_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            source, out = Path(tmp) / "1.json", Path(tmp) / "public.json"
            source.write_text(json.dumps(INSTALL))

            def run(*extra):
                with unittest.mock.patch("sys.argv", ["publish", "--commit", "b" * 40, "--out", str(out), *extra,
                                                      str(source)]), contextlib.redirect_stdout(io.StringIO()):
                    publish.main()
            run("--expect", "1")
            self.assertEqual(json.loads(out.read_text())["state"], "success")
            with self.assertRaisesRegex(SystemExit, "Expected 3"):
                run("--expect", "3")

    def test_workflow_keeps_firmware_and_secrets_apart(self):
        text = (Path(publish.__file__).parent / "private-runner/lab.yml").read_text()
        lab, public = text.split("\n  publish:\n")
        self.assertNotIn("secrets.", lab)
        self.assertNotIn("pull_request", text)
        self.assertNotIn("self-hosted", public)
        self.assertIn("merge-base --is-ancestor", lab)
        for action in re.findall(r"uses: (\S+)", text):
            self.assertRegex(action, r"@[0-9a-f]{40}$")
        for script in re.findall(r"run: \|\n((?: {10}.*\n?)+)", text):
            self.assertNotIn("${{", script)                  # values reach the shell through env only


if __name__ == "__main__":
    unittest.main()
