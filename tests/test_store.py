"""Portable store tests. Local filesystem only; no real client or SMB credentials."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import department_store as store


class DepartmentStore(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "department-skills"
        self.root.mkdir()
        self.files = {
            "SKILL.md": b"---\nname: sample\ndescription: Check | details\n---\n",
            "references/ref.md": b"one",
            "scripts/tool.py": b"raise AssertionError()\n",
        }
        self.meta = dict(project="TEST", author="Tester", role="Editor", change="Example")
        self.registry = self.root / "README.md"

    def save(self, data=b"one", base=None, **extra):
        packet = {**self.files, "references/ref.md": data}
        return store.save(self.root, "sample", packet, {**self.meta, **extra}, base)

    def test_attachment_history_and_rollback(self):
        first = self.save(event="a")
        self.assertEqual(first["status"], "saved")
        self.assertIsNone(first["approved"])
        head1 = first["revision"]
        store.approve(self.root, "sample", head1, "Owner")
        second = self.save(b"two", head1, event="b")
        head2 = second["revision"]
        self.assertEqual(second["approved"], head1)
        self.assertNotEqual(head1, head2)
        self.assertEqual(self.save(b"two")["status"], "unchanged")
        self.assertEqual(self.save(event="a")["latest"], head2)
        self.assertEqual(len(list((self.root / "versions").iterdir())), 2)
        self.assertEqual((Path(first["path"]) / "references/ref.md").read_bytes(), b"one")
        self.assertEqual((Path(second["path"]) / "references/ref.md").read_bytes(), b"two")
        text = self.registry.read_text(encoding="utf-8")
        self.assertEqual(text.count("| sample |"), 1)
        self.assertIn("Черновик", text)
        self.assertIn(r"Check \| details", text)
        for key in (head1, head2):
            self.assertIn(f"(versions/{key}/sample/SKILL.md)", text)
        store.approve(self.root, "sample", head2, "Owner")
        self.assertIn("Утверждена", self.registry.read_text(encoding="utf-8"))
        for _ in range(2):
            store.approve(self.root, "sample", head1, "Owner")
        self.assertEqual(len(list((self.root / "approvals").iterdir())), 3)
        expected = self.registry.read_bytes()
        self.registry.unlink()
        row, = store.rebuild(self.root)
        self.assertEqual((row["approved"], row["latest"]), (head1, head2))
        self.assertEqual(self.registry.read_bytes(), expected)

    def test_rename_detected(self):
        head = self.save()["revision"]
        self.files["references/new.md"] = self.files.pop("references/ref.md")
        result = store.save(self.root, "sample", self.files, self.meta, head)
        self.assertEqual(result["status"], "saved")
        self.assertEqual(result["number"], 2)

    def test_repair_after_index_failure(self):
        previous = self.save()["revision"]
        original = self.registry.read_bytes()
        with mock.patch.object(store.os, "replace", side_effect=PermissionError("read only")):
            with self.assertRaises(PermissionError):
                self.save(b"two", previous, event="delayed")
        self.assertEqual(original, self.registry.read_bytes())
        replay = self.save(b"two", previous, event="delayed")
        self.assertEqual(replay["status"], "unchanged")
        self.assertEqual(len(list((self.root / "versions").iterdir())), 2)
        self.assertIn(replay["revision"], self.registry.read_text(encoding="utf-8"))
        with self.assertRaises(ValueError):
            self.save(b"other", previous, event="delayed")

    def test_bad_copy_not_published(self):
        self.save()
        old = self.registry.read_bytes()
        write = store._write

        def bad_copy(path, data):
            write(path, b"wrong" if path.name == "ref.md" else data)

        with mock.patch.object(store, "_write", side_effect=bad_copy):
            with self.assertRaises(ValueError):
                self.save(b"next")
        self.assertEqual(old, self.registry.read_bytes())
        self.assertEqual(len(list((self.root / "versions").iterdir())), 1)

    def test_race_and_conflicting_replay(self):
        base = self.save()["revision"]
        with ThreadPoolExecutor(2) as pool:
            outcomes = list(pool.map(lambda value: self.save(value, base), (b"B", b"C")))
        self.assertEqual(sorted(r["status"] for r in outcomes), ["conflict", "saved"])
        current, = [r for r in outcomes if r["status"] == "saved"]
        variant, = [r for r in outcomes if r["status"] == "conflict"]
        data = (Path(variant["path"]) / "references/ref.md").read_bytes()
        replay = self.save(data, base)
        self.assertEqual(replay["revision"], variant["revision"])
        self.assertEqual(replay["latest"], current["revision"])
        self.assertEqual(store.catalog(self.root)[0]["conflicts"], [variant["revision"]])
        with self.assertRaises(ValueError):
            store.approve(self.root, "sample", variant["revision"], "Owner")
        self.assertEqual(self.save(b"other", current["revision"], project="OTHER")["status"],
                         "conflict")

    def test_interprocess_lock_timeout_and_release_after_exit(self):
        code = ("from pathlib import Path; import sys; import department_store as d; "
                "d.LOCK_TIMEOUT = 0.1; d.rebuild(Path(sys.argv[1]))")
        with store._locked(self.root):
            proc = subprocess.run([sys.executable, "-B", "-c", code, str(self.root)],
                                  cwd=SCRIPTS, capture_output=True, timeout=10)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn(b"TimeoutError", proc.stderr)
        self.assertEqual(store.rebuild(self.root), [])

    def test_missing_root_and_read_only_catalog(self):
        self.assertEqual(store.catalog(self.root), [])
        self.assertEqual(list(self.root.iterdir()), [])
        self.root.rmdir()
        with self.assertRaises(FileNotFoundError):
            self.save()
        self.assertFalse(self.root.exists())

    def test_invalid_or_tampered_content(self):
        for name in ("../escape", "/absolute", "a\\b", "C:/bad", "NUL.txt", "a:stream",
                     "skill.md"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                store.save(self.root, "sample", {**self.files, name: b"bad"}, self.meta, None)
        first = self.save()
        path = Path(first["path"]) / "references/ref.md"
        path.write_bytes(b"tampered")
        with self.assertRaises(ValueError):
            self.save()
        with self.assertRaises(ValueError):
            store.approve(self.root, "sample", first["revision"], "Owner")
        with self.assertRaises(ValueError):
            store.rebuild(self.root)

    @unittest.skipIf(os.name == "nt", "Windows symlinks require a privileged test host")
    def test_redirected_versions_rejected(self):
        (self.root / "versions").symlink_to(self.root.parent, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.save()


if __name__ == "__main__":
    unittest.main()
