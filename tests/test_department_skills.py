"""Two local profiles and a synthetic share. No connection to a company machine."""
from pathlib import Path
import tempfile
import hashlib
import json
import os
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from department_skills import Profile
import department_store as store
import skill_package as package


class ProjectTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.temp = Path(tmp.name).resolve()
        dept = self.temp / "Оформление"
        self.project = dept / "Проекты" / "Тест А"
        self.config = self.temp / "pc-1.json"
        self.info = dict(project=str(self.project), department=str(dept), project_id="pilot-a",
                         sources=[".agents/skills", "НАВЫКИ-ЧЕРНОВИКИ"], author="pilot", role="автор")
        self.profile = self.create_profile()
        self.root = self.profile.root
        self.root.mkdir(parents=True)
        self.index = self.project / "НАВЫКИ.md"
        self.skill = self.project / ".agents" / "skills" / "form-600"
        self.ref = self.skill / "references" / "list.md"
        self.ref.parent.mkdir(parents=True)
        self.ref.write_bytes(b"first")
        self.md = self.skill / "SKILL.md"
        self.md.write_bytes(b"---\nname: form-600\ndescription: Check form\n---\n[Files](references/list.md)")
        self.script = self.skill / "scripts" / "sample.py"
        self.script.parent.mkdir()
        self.script.write_bytes(b"raise RuntimeError('Do not execute')\n")

    def create_profile(self):
        self.config.write_text(json.dumps(self.info), encoding="utf-8")
        return Profile(self.config)

    def sync(self, profile=None, success=True, **kwargs):
        report = (profile or self.profile).sync(settle=0, **kwargs)
        self.assertEqual(not report["errors"], success, report)
        return report

    def test_inventory_read_only_then_repeat_and_rollback(self):
        report = self.profile.report()
        self.assertEqual(report["valid"], ["form-600"])
        self.assertFalse(self.profile.home.exists())
        self.assertEqual(list(self.root.iterdir()), [])
        first = self.sync()["results"]["form-600"]
        self.assertEqual((Path(first["path"]) / "references" / "list.md").read_bytes(), b"first")
        self.assertEqual((Path(first["path"]) / "scripts" / "sample.py").read_bytes(), self.script.read_bytes())
        store.approve(self.root, "form-600", first["revision"], "owner")
        self.index.write_bytes(b"team notes\n" + self.index.read_bytes() + b"\nend")
        self.ref.write_bytes(b"second")
        second = self.sync()["results"]["form-600"]
        self.assertEqual(second["approved"], first["revision"])
        self.assertNotEqual(first["revision"], second["revision"])
        prev = self.index.read_bytes()
        self.assertIn(b"team notes", prev)
        self.assertTrue(prev.endswith(b"end"))
        self.assertIn(second["revision"].encode(), prev)
        self.assertIn(first["revision"].encode(), prev)
        self.assertEqual(self.sync()["results"], {})
        self.assertEqual(len(store.catalog(self.root)), 1)
        self.assertEqual(len(list((self.root / "versions").iterdir())), 2)
        self.assertEqual(self.index.read_bytes(), prev)
        self.assertEqual((self.root / "README.md").read_text(encoding="utf-8").count("| form-600 |"), 1)

    def test_queue_keeps_each_snapshot_without_creating_offline_root(self):
        disconnected = self.root.with_name("disconnected")
        self.root.rename(disconnected)
        self.sync(success=False)
        self.ref.write_bytes(b"second")
        self.assertEqual(self.sync(success=False)["pending"], {"form-600": 2})
        self.assertFalse(self.root.exists())
        disconnected.rename(self.root)
        self.assertFalse(self.sync()["pending"])
        versions = sorted((self.root / "versions").iterdir())
        self.assertEqual([(p / "form-600" / "references" / "list.md").read_bytes() for p in versions],
                         [b"first", b"second"])

    def test_conflict_after_another_workstation(self):
        self.sync()
        self.config = self.temp / "pc-2.json"
        other = self.create_profile()
        self.sync(other)
        self.ref.write_bytes(b"pc1")
        rev = self.sync()["results"]["form-600"]["revision"]
        self.ref.write_bytes(b"pc2")
        report = self.sync(other, success=False)
        self.assertEqual(report["results"]["form-600"]["status"], "conflict")
        self.assertEqual(store.catalog(self.root)[0]["latest"], rev)
        self.ref.write_bytes(b"merged")
        self.sync(other, resolve=("form-600", rev))
        self.assertNotEqual(store.catalog(self.root)[0]["latest"], rev)

    def test_block_secret_and_missing_link(self):
        for bad in (b"api_key = testing", b"[bad](../../outside.md)", b"[bad](missing.md)",
                    b"https://example.org", b"[bad](%2e%2e/%2e%2e/path)", b"ZZ1234567"):
            self.ref.write_bytes(bad)
            report = self.sync(success=False)
            self.assertFalse(report["pending"])
            self.assertFalse((self.root / "versions").exists())
            self.assertIn("list.md", str(report["errors"]))
            self.assertNotIn("testing", str(report))

    def test_binding_and_file_validation(self):
        for bad in (b"---\nname: foo\ndescription: X\n---", b"---\nname: form-600\n---",
                    self.md.read_bytes() + b"\n" * 301):
            self.md.write_bytes(bad)
            self.sync(success=False)
        self.info["department"] = str(self.temp / "another")
        with self.assertRaises(ValueError):
            self.create_profile()

    def test_reject_outside_link(self):
        try:
            (self.skill / "references" / "outside.md").symlink_to(self.config)
        except OSError:
            self.skipTest("Account cannot create symlinks")
        self.sync(success=False)
        self.assertFalse((self.root / "versions").exists())

    def test_manual_review_bound_to_bytes(self):
        asset = self.skill / "assets" / "sample.bin"
        asset.parent.mkdir()
        asset.write_bytes(b"\0\xff")
        self.sync(success=False)
        self.info["reviewed"] = {"form-600/assets/sample.bin": hashlib.sha256(asset.read_bytes()).hexdigest()}
        profile = self.create_profile()
        self.sync(profile)
        asset.write_bytes(b"\0\xff2")
        self.sync(profile, success=False)

    def test_exclusion_and_duplicate_roots(self):
        self.info["exclude"] = ["form-600"]
        self.assertEqual(self.create_profile().report()["valid"], [])
        (self.project / "НАВЫКИ-ЧЕРНОВИКИ" / "form-600").mkdir(parents=True)
        self.sync(success=False)
        self.assertFalse((self.root / "versions").exists())

    def test_denial_and_changed_binding(self):
        with patch.object(store, "save", side_effect=PermissionError("Test denied")):
            report = self.sync(success=False)
            self.assertIn("Test denied", str(report["errors"]))
            self.assertTrue(report["pending"])
        self.info["project_id"] = "elsewhere"
        with self.assertRaises(ValueError):
            self.create_profile().sync(settle=0)
        self.sync()

    def test_bad_index_and_server_tamper(self):
        self.index.write_bytes(b"keep notes")
        self.sync(success=False)
        self.assertEqual(self.index.read_bytes(), b"keep notes")
        self.index.unlink()
        self.sync()
        copy = next((self.root / "versions").glob("*/form-600/SKILL.md"))
        copy.write_bytes(b"tampered")
        self.sync(success=False)

    def test_no_blind_overwrite_or_duplicate_revisions(self):
        self.sync()
        self.ref.write_bytes(b"new")
        with patch.object(store._State, "publish", side_effect=OSError("interrupted")):
            self.sync(success=False)
        self.sync()
        self.assertEqual(len(list((self.root / "versions").iterdir())), 2)

    def test_removed_source_cannot_flush_its_queue(self):
        with patch.object(store, "save", side_effect=PermissionError("Test denied")):
            self.sync(success=False)
        self.info["sources"] = ["НАВЫКИ-ЧЕРНОВИКИ"]
        with self.assertRaises(ValueError):
            self.create_profile().sync(settle=0)
        self.assertFalse((self.root / "versions").exists())

    def test_damaged_approved_copy_detected_during_new_save(self):
        first = self.sync()["results"]["form-600"]
        store.approve(self.root, "form-600", first["revision"], "owner")
        self.ref.write_bytes(b"second")
        self.sync()
        (Path(first["path"]) / "SKILL.md").write_bytes(b"modified")
        self.ref.write_bytes(b"third")
        self.sync(success=False)
        self.assertEqual(len(list((self.root / "versions").iterdir())), 2)

    def test_resolution_does_not_confirm_an_unrelated_change(self):
        other = self.skill.parent / "other"
        other.mkdir()
        doc = other / "SKILL.md"
        doc.write_bytes(b"---\nname: other\ndescription: Check this\n---")
        result = self.sync()["results"]
        store.approve(self.root, "other", result["other"]["revision"], "owner")
        doc.write_bytes(doc.read_bytes() + b"\nA new process")
        report = self.sync(success=False, resolve=("form-600", result["form-600"]["revision"]))
        self.assertIn("sync", str(report["errors"]))
        self.sync()
        self.assertIn("Черновик", self.index.read_text(encoding="utf-8"))

    def test_baseline_sets_base_without_shared_writes(self):
        self.sync()
        files = lambda: {p: (p.stat().st_mtime_ns, p.read_bytes())
                         for p in self.profile.department.rglob("*") if p.is_file()}
        before = files()
        self.config = self.temp / "pc-2.json"
        second = self.create_profile()
        self.assertIn("form-600", second.baseline()["matched"])
        self.assertEqual(before, files())
        self.ref.write_bytes(b"from-pc-2")
        self.assertTrue(second.baseline()["errors"])
        self.assertEqual(self.sync(second)["results"]["form-600"]["status"], "saved")
