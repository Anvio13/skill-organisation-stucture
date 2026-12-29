#!/usr/bin/env python3
"""Upgrade a single reviewed target. A plan is read-only unless --apply is given."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).absolute().parents[1]
MANIFEST = "scripts/manifest.json"
LEGACY = "scripts/legacy_hashes.json"
TREES = {"departments", "docs", "skills", "standards", "templates", "scripts"}
SUFFIXES = {".md", ".py", ".ps1", ".json", ".txt", ".yml", ".yaml", ".toml", ".sh"}
START = "<!-- company-agent-operations:"
END = "<!-- /company-agent-operations -->"


def require(ok, message):
    if not ok:
        raise ValueError(message)


def digest(data):
    return hashlib.sha256(data).hexdigest() if data is not None else None


def canonical(data):
    return data.replace(b"\r\n", b"\n")


def json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode()


def guard(path, directory=False):
    """Refuse symlinks, including dangling ones, and Windows junctions."""
    require(path.is_absolute() and ".." not in path.parts, f"Нужен абсолютный путь без .. — {path}")
    for part in (*reversed(path.parents), path):
        try:
            info = part.lstat()
        except FileNotFoundError:
            return False
        linked = stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400
        require(not linked, f"Ссылка или reparse point — {part}")
        if part != path or directory:
            require(stat.S_ISDIR(info.st_mode), f"Ожидался каталог — {part}")
        else:
            require(stat.S_ISREG(info.st_mode), f"Ожидался файл — {part}")
    return True


def read(path):
    return path.read_bytes() if guard(path) else None


def existing(path):
    require(guard(path, True), f"Недоступен корень — {path}")
    require(path.parent != path, f"Корень диска запрещён — {path}")
    return path


def separate(a, b):
    require(not (a.is_relative_to(b) or b.is_relative_to(a)),
            f"Пути должны быть раздельными — {a}, {b}")


def allowed(key):
    path = Path(key)
    if (path.anchor or not path.parts or path.as_posix() != key or ":" in key
            or "\\" in key or any(p.startswith(".") or p == "__pycache__" for p in path.parts)):
        return False
    if len(path.parts) == 1:
        return key == "VERSION" or path.suffix == ".md"
    return path.parts[0] in TREES and path.suffix in SUFFIXES and key != MANIFEST


def manifest_bytes():
    index = {}
    for folder in [ROOT, *(ROOT / name for name in sorted(TREES))]:
        existing(folder)
        for file in folder.iterdir() if folder == ROOT else folder.rglob("*"):
            key = file.relative_to(ROOT).as_posix()
            if allowed(key):
                index[key] = digest(canonical(read(file)))
    return json_bytes(index)


def make_manifest(apply):
    data = manifest_bytes()
    index = json.loads(data)
    path = ROOT / MANIFEST
    old = read(path)
    if apply:
        replace(path, old, data)
    else:
        require(old is not None and json.loads(old) == index, "Состав выпуска изменился")
    print(f"Файлов в выпуске — {len(index)}")


def release():
    listing = read(ROOT / MANIFEST)
    require(listing, "Нет манифеста выпуска")
    files = {MANIFEST: listing}
    for key, expected in json.loads(listing).items():
        require(allowed(key), f"Недопустимый путь — {key}")
        data = read(ROOT / key)
        require(data is not None and digest(canonical(data)) == expected,
                f"Файл выпуска отсутствует или изменён — {key}")
        files[key] = data
    for key in ["VERSION", LEGACY, "scripts/upgrade.py", "templates/global/AGENTS.md",
                "templates/project/AGENTS.md", "templates/project/НАВЫКИ.md"]:
        require(key in files, f"Неполный выпуск — {key}")
    return files


def instructions(old, template, known, version):
    """Keep local text byte-for-byte, replacing only an intact corporate block."""
    data = canonical(template).decode("utf-8-sig").rstrip() + "\n"
    block = f"{START}{version} sha256={digest(data.encode())} -->\n{data}{END}\n"
    raw = old or b""
    text = raw.decode("utf-8")
    require("\x00" not in text, "AGENTS должен быть в UTF-8")
    nl = "\r\n" if "\r\n" in text else "\n"
    rendered = block.replace("\n", nl)
    if START in text or END in text:
        require(text.count(START) == text.count(END) == 1, "Повреждены метки AGENTS")
        before, _, tail = text.partition(START)
        managed, _, after = tail.partition(END)
        header, _, body = managed.replace("\r\n", "\n").partition("\n")
        match = re.fullmatch(r"([0-9.]+) sha256=([0-9a-f]{64}) -->", header)
        require(match and digest(body.encode()) == match[2], "Управляемый блок AGENTS изменён вручную")
        require(match[1] == version or digest(body.encode()) in known, "Неизвестный выпуск AGENTS")
        return (before + rendered.rstrip() + after).encode()
    lf = canonical(raw).removeprefix(b"\xef\xbb\xbf")
    if digest(lf) in known or lf.rstrip() == data.encode().rstrip():
        return rendered.encode()
    # Replace an intact old template embedded between local rules without
    # editing those rules. Unknown or partially edited text is retained.
    lines = raw.splitlines(keepends=True)
    for start, line in enumerate(lines):
        if line.startswith(b"# "):
            chunk = hashlib.sha256()
            for end in range(start, min(start + 100, len(lines))):
                chunk.update(canonical(lines[end]))
                if chunk.hexdigest() in known:
                    return b"".join(lines[:start] + [rendered.encode()] + lines[end+1:])
    if raw:
        print("ПРОВЕРИТЬ совместимость локальных инструкций с новым блоком AGENTS")
    return raw + ((nl * 2 if raw else "") + rendered).encode()


def plan(args, files):
    history = json.loads(files[LEGACY])
    version = files["VERSION"].decode().strip()
    print(f"Выпуск {version} · {args.mode}")
    targets = []
    changes = []
    conflicts = []
    if args.mode == "pc":
        agents, skills = args.agents, args.skills
        existing(agents.parent)
        require(agents.name in {"AGENTS.md", "AGENTS.override.md"}, "Проверьте имя файла инструкций")
        guard(skills, True)
        if skills.anchor.startswith("\\\\"):
            existing(skills)
        separate(agents, skills)
        targets.extend([agents, skills])
        kind = "global"
    else:
        root = existing(args.root)
        targets.append(root)
        if args.mode == "project":
            agents = root / "AGENTS.md"
            kind = "project"
    for target in targets:
        separate(target, ROOT)

    def put(path, data, source=None, keep=False):
        old = read(path)
        if callable(data):
            data = data(old)
        if keep and old is not None:
            print("СОХРАНИТЬ существующий реестр, проверить метки", path)
            return
        if old is not None and canonical(old) == canonical(data):
            return
        if old is not None and source:
            known = history.get(source, {}).get(digest(canonical(old)))
            if not known:
                conflicts.append(str(path))
                return
            print("ОБНОВИТЬ", "/".join(known), path)
        else:
            print("ДОБАВИТЬ" if old is None else "ОБЪЕДИНИТЬ", path)
        changes.append((path, old, data))

    if args.mode == "library":
        for key in sorted(files, key=lambda k: (k == "VERSION", k == MANIFEST, k)):
            put(root / key, files[key], key)
        skills = root / "skills"
    else:
        if agents.name == "AGENTS.md" and read(agents.with_name("AGENTS.override.md")):
            raise ValueError("Активен AGENTS.override.md. Проверьте приоритет инструкций")
        source = f"templates/{kind}/AGENTS.md"
        put(agents, lambda old: instructions(old, files[source], history[source], version))
        if args.mode == "project":
            put(root / "НАВЫКИ.md", files["templates/project/НАВЫКИ.md"], keep=True)
        else:
            for key, data in files.items():
                parts = Path(key).parts
                if len(parts) >= 3 and parts[0] == "skills":
                    path = skills.joinpath(*parts[1:])
                    if len(parts) == 3 and parts[2] == "SKILL.md":
                        if guard(path.parent, True) and read(path) is None and any(path.parent.iterdir()):
                            conflicts.append(str(path.parent))
                            continue
                    put(path, data, key)
    if args.mode != "project" and read(skills / "check-windows-smb" / "SKILL.md") is not None:
        print("ПРОВЕРИТЬ старый check-windows-smb из 0.2.0. Отдельно согласуйте вывод из использования.")
    if conflicts:
        raise ValueError("Локальные изменения или неизвестная версия, нужно сравнение — " + ", ".join(conflicts))
    return targets, changes


def replace(path, old, data):
    require(read(path) == old, f"Файл изменился после проверки — {path}")
    if data is None:
        path.unlink()
    elif old is None:
        path.parent.mkdir(parents=True, exist_ok=True)
        guard(path, False)
        with path.open("xb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
    else:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
            temporary = Path(out.name)
            try:
                out.write(data)
                out.flush()
                os.fsync(out.fileno())
            except BaseException:
                out.close()
                temporary.unlink(missing_ok=True)
                raise
        try:
            if os.name != "nt":
                temporary.chmod(stat.S_IMODE(path.stat().st_mode) & 0o777)
            require(read(path) == old, f"Конфликт записи — {path}")
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
    require(read(path) == data, f"Не подтверждена запись — {path}")


def backup(folder, targets, changes):
    require(folder, "Для --apply нужен --backup с новым путём")
    for path in [*targets, ROOT]:
        separate(folder, path)
    existing(folder.parent)
    require(not guard(folder, True), "Резервная папка уже существует")
    folder.mkdir(mode=0o700)
    entries = []
    for i, (path, old, new) in enumerate(changes):
        if old is not None:
            replace(folder / f"{i}.bak", None, old)
        entries.append(dict(path=str(path), before=digest(old), after=digest(new)))
    journal = dict(targets=list(map(str, targets)), files=entries)
    replace(folder / "journal.json", None, json_bytes(journal))
    print("Журнал для отката", folder / "journal.json")


def rollback(folder):
    existing(folder)
    journal = json.loads(read(folder / "journal.json") or "{}")
    targets = [Path(t) for t in journal["targets"]]
    for path in targets:
        separate(folder, path)
        separate(ROOT, path)
    changes = []
    for i, row in enumerate(journal["files"]):
        path = Path(row["path"])
        require(any(path.is_relative_to(t) for t in targets), f"Путь за границами задачи — {path}")
        have = read(path)
        if digest(have) == row["before"]:
            continue
        require(digest(have) == row["after"], f"Файл изменён после обновления — {path}")
        old = read(folder / f"{i}.bak")
        require(digest(old) == row["before"], f"Испорчена резервная копия — {path}")
        print("ВОССТАНОВИТЬ" if old is not None else "УБРАТЬ СОЗДАННЫЙ ФАЙЛ", path)
        changes.append((path, have, old))
    return targets, list(reversed(changes))


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    modes = cli.add_subparsers(dest="mode", required=True)
    for mode in ("library", "project", "pc", "rollback", "manifest"):
        cmd = modes.add_parser(mode)
        cmd.add_argument("--apply", action="store_true")
        if mode != "manifest":
            cmd.add_argument("--backup", required=mode == "rollback", type=Path)
        if mode in ("library", "project"):
            cmd.add_argument("--root", required=True, type=Path)
        elif mode == "pc":
            cmd.add_argument("--agents", required=True, type=Path)
            cmd.add_argument("--skills", required=True, type=Path)
    args = cli.parse_args(argv)
    try:
        if args.mode == "manifest":
            make_manifest(args.apply)
            return 0
        if args.mode == "rollback":
            targets, changes = rollback(args.backup)
        else:
            targets, changes = plan(args, release())
        if changes and args.apply:
            if args.mode != "rollback":
                backup(args.backup, targets, changes)
            for path, old, new in changes:
                if args.mode in {"library", "project"}:
                    existing(args.root)
                if args.mode == "pc":
                    existing(args.agents.parent)
                replace(path, old, new)
        print("Проверено изменений" if args.apply else "План без записи", len(changes))
        return 0
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f"СТОП — {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
