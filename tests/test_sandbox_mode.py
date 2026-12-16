"""Only synthetic configuration files in a temporary directory."""
from pathlib import Path
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/check-windows-smb/scripts"))
import sandbox_mode

ORIGINAL = ('# пример\r\nsandbox_mode = "workspace-write"\r\n[windows] # test\r\n'
            '  sandbox  =  "elevated" # keep\r\n[other]\r\nsandbox = "elevated"').encode()


class ModeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "config.toml"

    def test_roundtrip(self):
        self.path.write_bytes(ORIGINAL)
        sandbox_mode.run(self.path, "check")
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])
        self.assertEqual(self.path.read_bytes(), ORIGINAL)
        sandbox_mode.run(self.path, "apply")
        changed = ORIGINAL.replace(b'"elevated"', b'"unelevated"', 1)
        self.assertEqual(self.path.read_bytes(), changed)
        with self.assertRaises(ValueError):
            sandbox_mode.run(self.path, "apply")
        self.path.write_bytes(changed + b"\r\n# later")
        sandbox_mode.run(self.path, "rollback")
        self.assertEqual(self.path.read_bytes(), ORIGINAL + b"\r\n# later")
        self.assertCountEqual([p.read_bytes() for p in self.path.parent.glob("*.bak")],
                              [ORIGINAL, changed + b"\r\n# later"])

    def test_refuse_ambiguous_or_missing(self):
        with self.assertRaises(ValueError):
            sandbox_mode.run(self.path, "apply")
        for data in (b"", b"[other]\nsandbox = \"elevated\"", b"[windows]\n",
                     b'[windows]\nsandbox = "mxc"', b'[windows]\nsandbox = "unelevated"',
                     b'[windows]\nsandbox = "elevated"\n[windows]', b'[windows',
                     b"x = '''\n[windows]\nsandbox = \"elevated\"\n'''\n" + ORIGINAL):
            self.path.write_bytes(data)
            with self.assertRaises(ValueError):
                sandbox_mode.run(self.path, "apply")
            self.assertEqual(self.path.read_bytes(), data)
            self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    @unittest.skipUnless(sys.platform == "win32", "Windows CLI only")
    def test_windows_profile(self):
        self.path.write_bytes(ORIGINAL)
        env = dict(os.environ, CODEX_HOME=str(self.path.parent))
        for action in ("check", "apply", "rollback"):
            subprocess.run([sys.executable, sandbox_mode.__file__, action], env=env, check=True)
            expected = ORIGINAL.replace(b'"elevated"', b'"unelevated"', 1) if action == "apply" else ORIGINAL
            self.assertEqual(self.path.read_bytes(), expected)

    def test_locked_file(self):
        self.path.write_bytes(ORIGINAL)
        with patch.object(sandbox_mode.os, "replace", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                sandbox_mode.run(self.path, "apply")
        self.assertEqual(self.path.read_bytes(), ORIGINAL)
        self.assertEqual(len(list(self.path.parent.iterdir())), 2)


if __name__ == "__main__":
    unittest.main()
