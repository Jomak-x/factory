from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase

from factory.gitops import git


CHECK = Path(__file__).resolve().parents[1] / "integrations/omnigent/native/check_upgrade.py"


class NativeUpgradeTests(TestCase):
    def test_ordered_patches_and_diagnostics_leave_the_source_checkout_alone(self):
        with TemporaryDirectory() as scratch:
            root = Path(scratch)
            source, overlay = root / "upstream", root / "overlays"
            source.mkdir()
            overlay.mkdir()
            git(source, "init", "--initial-branch=main")
            content = source / "host.txt"
            content.write_text("Header\nupstream\nFooter\n")
            git(source, "add", "host.txt")
            git(source, "commit", "-m", "Upstream")
            upstream = git(source, "rev-parse", "HEAD")
            for name, label in (("upstream.patch", "backend overlay"), ("chat-ui.patch", "native overlay")):
                content.write_text(f"Header\n{label}\nFooter\n")
                (overlay / name).write_text(git(source, "diff", "--", "host.txt") + "\n")
                git(source, "commit", "-am", label)
            expected = git(source, "rev-parse", "HEAD^{tree}")
            content.write_text("Operator's staged edit\n")
            git(source, "add", "host.txt")
            content.write_text("Operator's unstaged edit\n")
            before = [git(source, *args) for args in (
                ("status", "--short"), ("diff", "--cached"), ("rev-parse", "HEAD"), ("count-objects", "-v"),
            )]
            command = [sys.executable, "-B", str(CHECK), str(source), upstream, "--overlay", str(overlay)]
            passed = subprocess.run(command, capture_output=True, text=True, timeout=15)
            self.assertEqual(passed.returncode, 0, passed.stderr)
            self.assertIn(f"Patched tree {expected}", passed.stdout)

            # The second patch now expects the original file, so it rejects the first patch's output.
            (overlay / "chat-ui.patch").write_text((overlay / "upstream.patch").read_text())
            failed = subprocess.run(command, capture_output=True, text=True, timeout=15)
            self.assertEqual(failed.returncode, 1)
            self.assertIn("Checking chat-ui.patch", failed.stdout)
            self.assertIn("host.txt", failed.stderr)
            self.assertEqual(content.read_text(), "Operator's unstaged edit\n")
            self.assertEqual(before, [git(source, *args) for args in (
                ("status", "--short"), ("diff", "--cached"), ("rev-parse", "HEAD"), ("count-objects", "-v"),
            )])
