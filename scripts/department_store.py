"""Append-only department skill snapshots. Supply validated, non-sensitive bytes only.

The server enforces permissions. README.md is a replaceable projection, never
the source of an approval. Run rebuild() after an interrupted publication.
"""
from __future__ import annotations

import errno
import hashlib
import html
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
import threading
import time
import unicodedata
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone

_LOCK = threading.RLock()
LOCK_TIMEOUT = 15.0
_ID = re.compile(r"[0-9]{10}-[a-f0-9]{16}")
_NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_RESERVED = re.compile(r"(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\..*)?", re.I)


def _utc():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _checksum(data):
    return hashlib.sha256(data).hexdigest()


def _json(obj):
    return (json.dumps(obj, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode()


def _plain(path, *, missing=False, folder=False):
    """Reject links, Windows junctions and unexpected file types."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        if missing:
            return False
        raise
    if (getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or not (stat.S_ISDIR if folder else stat.S_ISREG)(info.st_mode)):
        raise ValueError(f"Недопустимый тип объекта или ссылка: {path}")
    return True


def _directory(path):
    path.mkdir(exist_ok=True)  # No parents=True: never recreate an absent network root.
    _plain(path, folder=True)


@contextmanager
def _locked(root):
    """Kernel byte-range lock. A dead worker leaves no stale lock to delete."""
    _plain(root, folder=True)
    file = root / ".department-skills.lock"
    until = time.monotonic() + LOCK_TIMEOUT
    if not _LOCK.acquire(timeout=LOCK_TIMEOUT):
        raise TimeoutError("Реестр занят другим потоком")
    try:
        _plain(file, missing=True)
        with file.open("a+b") as handle:
            handle.seek(0)
            while True:
                try:
                    if os.name == "nt":
                        import msvcrt
                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl
                        fcntl.lockf(handle, fcntl.LOCK_EX | fcntl.LOCK_NB, 1)
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                        raise
                    if time.monotonic() >= until:
                        raise TimeoutError(f"Реестр занят: {file}") from exc
                    time.sleep(0.1)
            yield  # File close releases the range lock even on exceptions.
    finally:
        _LOCK.release()


def _valid_name(name):
    if not _NAME.fullmatch(name) or _RESERVED.fullmatch(name):
        raise ValueError("Недопустимое имя навыка")
    return name


def _key(key):
    key = unicodedata.normalize("NFC", key)
    for part in key.split("/"):
        if (not part or part.endswith((" ", ".")) or _RESERVED.fullmatch(part)
                or re.search(r'[\x00-\x1f\\:*?"<>|]', part)):
            raise ValueError(f"Небезопасный путь в пакете: {key}")
    return key


def _manifest(files):
    result, seen = {}, set()
    for path, data in files.items():
        key = _key(path)
        if key.casefold() in seen:
            raise ValueError(f"Повтор пути: {key}")
        seen.add(key.casefold())
        result[key] = _checksum(data)
    if "SKILL.md" not in result:
        raise ValueError("Отсутствует SKILL.md")
    return result


def _verify(directory, record):
    """Reread the whole published packet, including unexpected entries."""
    name = _valid_name(record["name"])
    _plain(directory, folder=True)
    if {p.name for p in directory.iterdir()} != {"manifest.json", name}:
        raise ValueError(f"Нарушена структура редакции: {directory}")
    meta = directory / "manifest.json"
    _plain(meta)
    if json.loads(meta.read_bytes()) != record:
        raise ValueError(f"Расходятся метаданные: {meta}")
    package = directory / name
    actual = {}

    def visit(folder):
        _plain(folder, folder=True)
        for obj in folder.iterdir():
            if stat.S_ISDIR(obj.lstat().st_mode):
                visit(obj)
            else:
                _plain(obj)
                key = _key(obj.relative_to(package).as_posix())
                if key in actual:
                    raise ValueError(f"Повтор пути: {key}")
                actual[key] = _checksum(obj.read_bytes())

    visit(package)
    if actual != record["files"] or "SKILL.md" not in actual:
        raise ValueError(f"Изменён состав или содержимое пакета: {directory}")


def _write(path, data):
    with path.open("xb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


def _atomic(path, data):
    temp = path.with_name(".pending-" + uuid.uuid4().hex)
    _plain(path, missing=True)
    try:
        _write(temp, data)
        if temp.read_bytes() != data:
            raise OSError(f"Ошибка записи: {temp}")
        os.replace(temp, path)
        if path.read_bytes() != data:
            raise OSError(f"Результат не подтверждён: {path}")
    finally:
        temp.unlink(missing_ok=True)


def _append(root, record, files):
    dest = root / "versions"
    _directory(dest)
    temp = Path(tempfile.mkdtemp(dir=dest, prefix=".pending-"))
    try:
        for path, data in files.items():
            obj = temp / record["name"] / _key(path)
            obj.parent.mkdir(parents=True, exist_ok=True)
            _write(obj, data)
        _write(temp / "manifest.json", _json(record))
        _verify(temp, record)
        temp.rename(dest / record["revision"])
    except BaseException:
        shutil.rmtree(temp, ignore_errors=True)
        raise


def _entries(folder):
    if _plain(folder, folder=True, missing=True):
        for path in sorted(folder.iterdir()):
            if path.name.startswith(".pending-") or path.name in (".DS_Store", "Thumbs.db"):
                continue
            if not _ID.fullmatch(path.name):
                raise ValueError(f"Посторонняя запись в библиотеке: {path}")
            yield path


def _new_id(records):
    sequence = max((int(key[:10]) for key in records), default=0) + 1
    return f"{sequence:010d}-{uuid.uuid4().hex[:16]}"


class _State:
    def __init__(self, root):
        _plain(root, folder=True)
        self.root = root
        self.records, self.heads, self.decisions, self.approved = {}, {}, {}, {}
        self.conflicts = {}
        for folder in _entries(root / "versions"):
            _plain(folder, folder=True)
            path = folder / "manifest.json"
            _plain(path)
            record = json.loads(path.read_bytes())
            key = folder.name
            name = _valid_name(record["name"])
            if record["revision"] != key:
                raise ValueError(f"Не совпадает идентификатор: {path}")
            if record["status"] == "saved" and record["base"] == self.heads.get(name):
                self.heads[name] = key
            elif record["status"] == "conflict" and name in self.heads:
                self.conflicts.setdefault(name, []).append(key)
            else:
                raise ValueError(f"Нарушена цепочка редакций: {path}")
            self.records[key] = record
        for path in _entries(root / "approvals"):
            _plain(path)
            decision = json.loads(path.read_bytes())
            key = decision["revision"]
            item = self.records.get(key)
            if (not item or item["status"] != "saved" or item["name"] != decision["name"]
                    or _checksum(_json(item)) != decision["manifest_sha256"]):
                raise ValueError(f"Нельзя подтвердить решение: {path}")
            self.decisions[path.name] = decision
            self.approved[item["name"]] = key

    def rows(self):
        for name, head in sorted(self.heads.items()):
            item = self.records[head]
            yield dict(name=name, latest=head, approved=self.approved.get(name),
                       conflicts=self.conflicts.get(name, []),
                       **{field: item[field] for field in
                          ("project", "role", "date", "description", "author", "change")})

    def verify(self, key):
        _verify(self.root / "versions" / key, self.records[key])

    def render(self):
        lines = [
            "# Навыки отдела", "",
            "Реестр формируется автоматически. Решения об утверждении хранятся отдельно.", "",
            "| Навык | Назначение | Проект | Роль | Дата UTC | Последняя редакция | Статус | Утверждена |",
            "|---|---|---|---|---|---|---|---|",
        ]

        def link(key):
            if key is None:
                return "—"
            item = self.records[key]
            return f"[№{item['number']}](versions/{key}/{item['name']}/SKILL.md)"

        def cell(text):
            return re.sub(r"([\\|\[\]*_\x60])", r"\\\1", html.escape(" ".join(text.split())))

        for row in self.rows():
            last, active = row["latest"], row["approved"]
            fields = [cell(row[k]) for k in ("name", "description", "project", "role")]
            fields.extend([row["date"][:10], link(last),
                           "Утверждена" if active == last else "Черновик", link(active)])
            lines.append("| " + " | ".join(fields) + " |")
        lines.extend(["", "## История редакций", ""])
        for key, item in reversed(self.records.items()):
            status = " · конфликт, требуется сверка" if item["status"] == "conflict" else ""
            lines.append(f"- {item['name']} {link(key)} · {item['date']} · "
                         f"{cell(item['author'])} · {cell(item['change'])}{status}")
        lines.extend(["", "## Решения владельца", ""])
        for decision in reversed(self.decisions.values()):
            lines.append(f"- {decision['name']} {link(decision['revision'])} · "
                         f"{decision['date']} · {cell(decision['owner'])}")
        return ("\n".join(lines) + "\n").encode()

    def publish(self):
        toc = self.root / "README.md"
        data = self.render()
        if not _plain(toc, missing=True) or toc.read_bytes() != data:
            _atomic(toc, data)
        if toc.read_bytes() != data:
            raise OSError(f"Не подтверждён реестр: {toc}")

    def result(self, revision, status):
        item = self.records[revision]
        name = item["name"]
        self.verify(revision)
        self.publish()
        return dict(status=status, revision=revision, latest=self.heads[name],
                    approved=self.approved.get(name), number=item["number"],
                    path=str(self.root / "versions" / revision / name))


def _description(files):
    for line in files["SKILL.md"].decode("utf-8-sig").splitlines():
        if line.startswith("description:"):
            return line.split(":", 1)[1].strip().strip("\"'")
    return ""


def save(root: Path, name: str, files: dict[str, bytes], meta: dict, base: str | None) -> dict:
    """Compare-and-append. A stale base produces a separate, inactive snapshot."""
    root = Path(root)
    _valid_name(name)
    hashes = _manifest(files)
    event = meta.get("event")
    details = {key: meta.get(key) or "—" for key in ("project", "role", "author", "change")}
    details["description"] = meta.get("description") or _description(files)
    if not all(isinstance(v, str) and v.strip() for v in details.values()) or not meta.get("project"):
        raise ValueError("Проверьте проект, назначение и сведения о редакции")
    with _locked(root):
        state = _State(root)
        head = state.heads.get(name)
        active = state.approved.get(name)
        if active and active != head:
            state.verify(active)
        history = [r for r in state.records.values() if r["name"] == name]
        if event:
            for item in history:
                if item["event"] == event:
                    if item["files"] != hashes or item["project"] != details["project"]:
                        raise ValueError("Один идентификатор события у разных снимков")
                    return state.result(item["revision"], "conflict" if item["status"] == "conflict"
                                        else "unchanged")
        if head and state.records[head]["files"] == hashes:
            return state.result(head, "unchanged")
        if head:
            state.verify(head)
        if not head and base is not None:
            raise ValueError("Исходная редакция отсутствует. Проверьте корень библиотеки")
        conflict = head != base or bool(head and state.records[head]["project"] != details["project"])
        if conflict:
            for item in reversed(history):
                if (item["status"] == "conflict" and item["files"] == hashes
                        and item["base"] == base and item["project"] == details["project"]):
                    return state.result(item["revision"], "conflict")
        record = dict(details, revision=_new_id(state.records), files=hashes, base=base,
                      status="conflict" if conflict else "saved", date=_utc(), name=name,
                      event=event, number=len(history) + 1)
        _append(root, record, files)
        published = _State(root)
        if published.records.get(record["revision"]) != record:
            raise OSError("Не подтверждена публикация редакции")
        return published.result(record["revision"], record["status"])


def approve(root: Path, name: str, revision: str, owner: str) -> dict:
    """Append an owner decision. Rollback means approving an earlier revision."""
    root = Path(root)
    if not owner.strip():
        raise ValueError("Нужен владелец решения")
    with _locked(root):
        state = _State(root)
        item = state.records.get(revision)
        if not item or item["name"] != name or item["status"] != "saved":
            raise ValueError("Утверждать можно только известную редакцию без конфликта")
        state.verify(revision)
        if state.approved.get(name) != revision:
            folder = root / "approvals"
            _directory(folder)
            decision = dict(name=name, revision=revision, owner=owner, date=_utc(),
                            manifest_sha256=_checksum(_json(item)))
            _atomic(folder / _new_id(state.decisions), _json(decision))
            state = _State(root)
            if state.approved.get(name) != revision:
                raise OSError("Не подтверждено решение об утверждении")
        return state.result(revision, "approved")


def catalog(root: Path) -> list[dict]:
    """Read metadata without creating files. Not a validation of installed skills."""
    return list(_State(Path(root)).rows())


def rebuild(root: Path) -> list[dict]:
    """Verify every retained packet before repairing the generated registry."""
    root = Path(root)
    with _locked(root):
        state = _State(root)
        for key in state.records:
            state.verify(key)
        state.publish()
        return list(state.rows())
