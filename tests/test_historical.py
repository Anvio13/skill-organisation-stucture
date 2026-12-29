"""Migrate real historical Git trees in isolation. Never run their code."""
import contextlib
import io
import json
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import upgrade

HISTORY = {
    "0.1.0": "dd7b1271c7dcf13879fcf80ec635d7a127e04a51",
    "0.2.0": "e6a5539b07bc8e3b7f2abcc6b57ca84d8bd24683",
    "0.2.1": "971c5b460fc4e2829e3d35a2088bfa4fd8e081ad",
    "0.2.2": "758d129709635b7c38ab795e2232521e19514bef",
}


def snapshot(directory):
    return {p.relative_to(directory): p.read_bytes() for p in directory.rglob("*") if p.is_file()}


@unittest.skipUnless((ROOT / ".git").exists() and shutil.which("git"), "no Git history")
class HistoricalUpgrade(unittest.TestCase):
    def call(self, *args):
        log = io.StringIO()
        with contextlib.redirect_stdout(log), contextlib.redirect_stderr(log):
            actual = upgrade.main(list(map(str, args)))
        self.assertEqual(0, actual, log.getvalue())
        return log.getvalue()

    def legacy(self, commit, dest, hashes):
        if subprocess.run(["git", "cat-file", "-e", commit + "^{commit}"],
                          cwd=ROOT, capture_output=True).returncode:
            self.skipTest(f"shallow checkout, missing {commit}")
        blob = subprocess.check_output(["git", "archive", "--format=tar", commit], cwd=ROOT)
        with tarfile.open(fileobj=io.BytesIO(blob), mode="r:") as archive:
            for entry in archive:
                if (entry.isdir() or entry.name in {".gitignore", ".github/workflows/windows-smb.yml"}
                        or entry.name.startswith("tests/")):
                    continue
                self.assertTrue(entry.isreg())
                self.assertTrue(upgrade.allowed(entry.name), entry.name)
                self.assertIn(entry.name, hashes)
                self.assertLess(entry.size, 2_000_000)
                item = dest / entry.name
                self.assertTrue(item.resolve().is_relative_to(dest))
                data = upgrade.canonical(archive.extractfile(entry).read())
                self.assertIn(upgrade.digest(data), hashes[entry.name])
                item.parent.mkdir(parents=True, exist_ok=True)
                with item.open("xb") as out:
                    out.write(data.replace(b"\n", b"\r\n"))

    def cycle(self, tmp, target, args, check):
        before = snapshot(target)
        backup = tmp / ("backup-" + args[0])
        self.call(*args)
        self.assertEqual(before, snapshot(target))
        self.call(*args, "--apply", "--backup", backup)
        check()
        self.assertIn("План без записи 0", self.call(*args))
        self.call("rollback", "--backup", backup, "--apply")
        self.assertEqual(before, snapshot(target))

    def test_four_historical_deployments(self):
        # Developer trees can be tested before writing a release manifest.
        # When present, the real release manifest must pass validation.
        manifest = upgrade.ROOT / upgrade.MANIFEST
        if not manifest.exists():
            index = upgrade.manifest_bytes()
            read = upgrade.read
            stub = patch.object(upgrade, "read", lambda p: index if p == manifest else read(p))
            stub.start()
            self.addCleanup(stub.stop)
        release = upgrade.release()
        hashes = json.loads(release[upgrade.LEGACY])

        for version, commit in HISTORY.items():
            with self.subTest(version=version), tempfile.TemporaryDirectory() as work:
                tmp = Path(work).resolve()
                lib, project, profile = (tmp / name for name in ("library", "project", "profile"))
                for folder in (lib, project, profile):
                    folder.mkdir()
                self.legacy(commit, lib, hashes)
                self.assertEqual(version, (lib / "VERSION").read_text().strip())
                skills = profile / ".agents" / "skills"
                pc = profile / "AGENTS.md"
                proj = project / "AGENTS.md"
                for agents, role in [(proj, "project"), (pc, "global")]:
                    legacy = (lib / "templates" / role / "AGENTS.md").read_bytes()
                    agents.write_bytes(b"Local rules\r\n" + legacy + b"\r\nNotes")
                if version != "0.1.0":
                    shutil.copytree(lib / "skills", skills)

                def check_library():
                    for key, data in release.items():
                        self.assertEqual(upgrade.canonical(data), upgrade.canonical((lib / key).read_bytes()))

                def check_rules(path):
                    text = path.read_bytes()
                    self.assertTrue(text.startswith(b"Local rules"))
                    self.assertTrue(text.endswith(b"Notes"))
                    self.assertEqual(1, text.count(upgrade.START.encode()))

                def check_pc():
                    check_rules(pc)
                    for key, data in release.items():
                        if key.startswith("skills/") and key.endswith("/SKILL.md"):
                            installed = skills / key.removeprefix("skills/")
                            self.assertEqual(upgrade.canonical(data), upgrade.canonical(installed.read_bytes()))

                def check_project():
                    check_rules(proj)
                    self.assertTrue((project / "НАВЫКИ.md").is_file())

                self.cycle(tmp, lib, ["library", "--root", lib], check_library)
                self.cycle(tmp, project, ["project", "--root", project], check_project)
                self.cycle(tmp, profile, ["pc", "--agents", pc, "--skills", skills], check_pc)


if __name__ == "__main__":
    unittest.main()
