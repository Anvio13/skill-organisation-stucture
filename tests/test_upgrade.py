"""Read-only planning, recovery and migration tests. Never use a real profile."""
import contextlib
import io
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import upgrade


class UpgradeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name).resolve()
        self.source = base / "release"
        self.dest = base / "target"
        self.backup = base / "backup"
        self.dest.mkdir()
        self.source.mkdir()
        for folder in upgrade.TREES:
            (self.source / folder).mkdir()
        for name in (upgrade.LEGACY, "scripts/upgrade.py", "templates/project/AGENTS.md",
                     "templates/global/AGENTS.md", "templates/project/НАВЫКИ.md",
                     "skills/initialize-company-project/SKILL.md"):
            path = self.source / name
            path.parent.mkdir(exist_ok=True, parents=True)
            shutil.copyfile(ROOT / name, path)
        (self.source / "VERSION").write_bytes(b"0.3.0\n")
        override = patch.object(upgrade, "ROOT", self.source)
        override.start()
        self.addCleanup(override.stop)
        self.call("manifest", "--apply")
        self.lib = ["library", "--root", self.dest]
        self.project = ["project", "--root", self.dest]
        self.agents = self.dest / "AGENTS.md"
        self.skills = self.dest / "skills"
        self.pc = ["pc", "--agents", self.agents, "--skills", self.skills]
        self.apply = ["--apply", "--backup", self.backup]
        self.undo = ["rollback", "--backup", self.backup]

    def call(self, *args, code=0):
        log = io.StringIO()
        with contextlib.redirect_stdout(log), contextlib.redirect_stderr(log):
            actual = upgrade.main(list(map(str, args)))
        self.assertEqual(code, actual, log.getvalue())
        return log.getvalue()

    def test_library_legacy_crlf_and_rollback(self):
        for version in ("0.1.0", "0.2.0", "0.2.1", "0.2.2"):
            with self.subTest(version=version):
                path = self.dest / "VERSION"
                original = (version + "\r\n").encode()
                path.write_bytes(original)
                self.call(*self.lib)
                self.assertEqual([path], [p for p in self.dest.rglob("*") if p.is_file()])
                self.call(*self.lib, *self.apply)
                self.assertEqual(path.read_bytes(), b"0.3.0\n")
                self.assertIn("записи 0", self.call(*self.lib))
                self.call(*self.undo, "--apply")
                self.assertEqual(path.read_bytes(), original)
                self.assertFalse((self.dest / upgrade.MANIFEST).exists())
                self.assertIn("записи 0", self.call(*self.undo))
                shutil.rmtree(self.backup)

    def test_pc_local_instructions_repeated_and_conflict(self):
        raw = "Local team\r\nМои правила".encode()
        self.agents.write_bytes(raw)
        self.call(*self.pc, *self.apply)
        merged = self.agents.read_bytes()
        self.assertTrue(merged.startswith(raw))
        self.assertEqual(merged.count(upgrade.START.encode()), 1)
        self.assertIn("записи 0", self.call(*self.pc))
        self.agents.write_bytes(merged.replace(b"sha256=", b"sha256=x"))
        self.call(*self.pc, *self.apply, code=2)
        self.call(*self.undo, "--apply", code=2)
        self.assertTrue((self.skills / "initialize-company-project/SKILL.md").exists())
        self.agents.write_bytes(merged)
        self.call(*self.undo, "--apply")
        self.assertEqual(self.agents.read_bytes(), raw)

    def test_project_keeps_notes_and_current_template_without_duplicate(self):
        original = (self.source / "templates/project/AGENTS.md").read_bytes()
        self.agents.write_bytes(original)
        index = self.dest / "НАВЫКИ.md"
        index.write_text("Notes", encoding="utf-8")
        self.call(*self.project, *self.apply)
        self.assertEqual(self.agents.read_bytes().count(original.strip()), 1)
        self.assertIn("записи 0", self.call(*self.project))
        self.assertEqual(index.read_text(encoding="utf-8"), "Notes")

    def test_foreign_skill_does_not_change_any_files(self):
        local = self.skills / "initialize-company-project" / "SKILL.md"
        local.parent.mkdir(parents=True)
        local.write_bytes(b"local edits")
        self.call(*self.pc, *self.apply, code=2)
        self.assertFalse(self.agents.exists())
        self.assertFalse(self.backup.exists())
        self.assertEqual(local.read_bytes(), b"local edits")

    def test_manifest_corruption_and_override(self):
        (self.dest / "AGENTS.override.md").write_bytes(b"custom")
        self.call(*self.project, *self.apply, code=2)
        (self.source / "VERSION").write_bytes(b"0.4.0")
        self.call("manifest", code=2)
        self.call(*self.lib, *self.apply, code=2)
        self.assertFalse(self.agents.exists())

    def test_symlink_and_missing_root(self):
        missing = self.dest / "missing"
        self.call("project", "--root", missing, *self.apply, code=2)
        self.assertFalse(missing.exists())
        try:
            self.skills.symlink_to(self.source, target_is_directory=True)
        except OSError as error:
            self.skipTest(str(error))
        self.call(*self.pc, *self.apply, code=2)
        self.assertFalse(self.agents.exists())

    def test_partial_run_can_undo(self):
        real_replace = upgrade.replace

        def fail(path, old, new):
            if path.name == "НАВЫКИ.md":
                raise OSError("test interruption")
            real_replace(path, old, new)

        with patch.object(upgrade, "replace", fail):
            self.call(*self.project, *self.apply, code=2)
        self.assertTrue(self.agents.exists())
        self.call(*self.undo, "--apply")
        self.assertFalse(self.agents.exists())

    def test_original_skills_from_git_if_available(self):
        if not (ROOT / ".git").exists() or not shutil.which("git"):
            self.skipTest("local Git history unavailable")
        key = "skills/initialize-company-project/SKILL.md"
        for commit in ("dd7b127", "e6a5539", "971c5b4", "758d129"):
            result = subprocess.run(["git", "show", f"{commit}:{key}"], cwd=ROOT, capture_output=True)
            if result.returncode:
                self.skipTest("historical version not available in a shallow clone")
            old = result.stdout.replace(b"\n", b"\r\n")
            profile = subprocess.check_output(
                ["git", "show", f"{commit}:templates/global/AGENTS.md"], cwd=ROOT, stderr=subprocess.PIPE)
            original = b"My settings\r\n" + profile.replace(b"\n", b"\r\n") + b"\r\nLocal notes"
            self.agents.write_bytes(original)
            local = self.dest / key
            local.parent.mkdir(parents=True, exist_ok=True)
            local.write_bytes(old)
            self.call(*self.pc, *self.apply)
            self.assertTrue(self.agents.read_bytes().startswith(b"My settings"))
            self.assertTrue(self.agents.read_bytes().endswith(b"Local notes"))
            self.assertEqual(self.agents.read_bytes().count(upgrade.START.encode()), 1)
            self.assertEqual(upgrade.canonical(local.read_bytes()),
                             upgrade.canonical((self.source / key).read_bytes()))
            self.call(*self.undo, "--apply")
            self.assertEqual(local.read_bytes(), old)
            self.assertEqual(self.agents.read_bytes(), original)
            shutil.rmtree(self.backup)


if __name__ == "__main__":
    unittest.main()
