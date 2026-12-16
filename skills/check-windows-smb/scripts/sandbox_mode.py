"""Change one existing Windows sandbox value. Python 3.11+, standard library."""
import argparse
import os
from pathlib import Path
import re
import sys
import tempfile
import tomllib
from uuid import uuid4


def change(data, old, new):
    # Reject ambiguous formats, including lookalike assignments in multiline strings.
    source = data.decode("utf-8-sig")
    config = tomllib.loads(source)
    windows = config.get("windows")
    if not isinstance(windows, dict) or windows.get("sandbox") != old:
        raise ValueError(f'Expected [windows] sandbox = "{old}". Check the active profile.')
    header = re.search(rb"(?m)^[ \t]*\[windows\][ \t]*(?:#[^\n]*)?\r?$", data)
    if not header:
        raise ValueError("Expected a separate [windows] section.")
    rest = data[header.end():]
    section = re.split(rb"(?m)^[ \t]*\[", rest, maxsplit=1)[0]
    line = rb'(?m)^[ \t]*sandbox[ \t]*=[ \t]*"(' + old.encode() + rb')"[ \t]*(?:#[^\n]*)?\r?$'
    matches = list(re.finditer(line, section))
    if len(matches) != 1:
        raise ValueError('Expected exactly one plain sandbox = "..." line.')
    start, end = matches[0].span(1)
    updated = data[:header.end() + start] + new.encode() + data[header.end() + end:]
    windows["sandbox"] = new
    if tomllib.loads(updated.decode("utf-8-sig")) != config:
        raise ValueError("Unexpected configuration change.")
    return updated


def run(path, action):
    if path.is_symlink() or not path.is_file():
        raise ValueError("Expected an existing regular config.toml.")
    original = path.read_bytes()
    old, new = ("unelevated", "elevated") if action == "rollback" else ("elevated", "unelevated")
    updated = change(original, old, new)
    if action == "check":
        return "Eligible syntax only. No changes. Verify policy and active sandbox separately."
    backup = path.with_name(f"config.toml.before-{action}-{uuid4().hex}.bak")
    with backup.open("xb") as file:
        file.write(original)
    if backup.read_bytes() != original:
        raise ValueError("Backup verification failed.")
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
        temp = Path(file.name)
    try:
        temp.write_bytes(updated)
        if temp.read_bytes() != updated or path.read_bytes() != original:
            raise ValueError("File changed during update. Check your backup.")
        os.replace(temp, path)
        if path.read_bytes() != updated:
            raise ValueError("Verify config.toml and backup.")
    finally:
        temp.unlink(missing_ok=True)
    return f"windows.sandbox = {new}. Backup: {backup.name}. Restart and test."


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["check", "apply", "rollback"], nargs="?", default="check")
    args = parser.parse_args()
    if sys.platform != "win32":
        raise ValueError("Run on Windows as the employee.")
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    import ctypes
    if not home.is_absolute() or ctypes.windll.kernel32.GetDriveTypeW(home.resolve().anchor) != 3:
        raise ValueError("Verify the local Codex home with IT.")
    print(run(home / "config.toml", args.action))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError) as error:
        sys.exit(f"Stopped. {error}" if type(error) is ValueError else "Stopped. Check file access and TOML syntax locally.")
