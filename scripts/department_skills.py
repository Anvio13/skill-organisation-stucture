#!/usr/bin/env python3
"""Bind a reviewed project to its departmental registry using a trusted local profile."""
from __future__ import annotations

import argparse
import base64
import html
import json
import os
from pathlib import Path
import re
import sys
import time
import uuid
from datetime import datetime, timezone
from urllib.parse import quote

import department_store as store
import skill_package as package

START = "<!-- department-skills:start -->"
END = "<!-- department-skills:end -->"
SOURCES = {".agents/skills", "НАВЫКИ-ЧЕРНОВИКИ"}
ERRORS = (OSError, ValueError, KeyError, TypeError)


def check(ok, text):
    if not ok:
        raise ValueError(text)


def absolute(value):
    path = Path(value)
    check(path.is_absolute() and ".." not in path.parts and path != path.parent,
          f"Нужен абсолютный путь без .. для {value}")
    return path


def label(value):
    check(isinstance(value, str) and 0 < len(value.strip()) <= 160
          and not package.SECRET.search(value) and "\n" not in value and "\r" not in value,
          "Проверьте краткие обезличенные поля проекта, автора, роли и изменения")
    return value.strip()


def exists(path):
    try:
        package.plain(path)
        return True
    except FileNotFoundError:
        return False


def write_json(path, data):
    store._atomic(path, (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode())


class Profile:
    def __init__(self, path):
        self.config = absolute(path)
        package.parts_ok(self.config)
        config = json.loads(self.config.read_text(encoding="utf-8-sig"))
        allowed = {"department", "project", "project_id", "role", "author", "sources",
                   "exclude", "reviewed", "legacy_project"}
        check(isinstance(config, dict) and not set(config) - allowed, "Неизвестные поля настройки")
        self.department = absolute(config["department"])
        self.project = absolute(config["project"])
        self.root = self.department / "Библиотека" / "department-skills"
        check(self.project.parent == self.department / "Проекты" or
              (config.get("legacy_project") is True and self.project.is_relative_to(self.department)
               and self.project != self.department and not self.project.is_relative_to(self.root.parent)),
              "Не подтверждена привязка проекта к отделу")
        check(not self.config.is_relative_to(self.department)
              and not str(self.config).startswith(("\\\\", "//")),
              "Настройка и очередь должны находиться вне отдела на локальном диске")
        if os.name == "nt":
            import ctypes
            check(ctypes.windll.kernel32.GetDriveTypeW(str(self.config.anchor)) == 3,
                  "Для очереди требуется локальный фиксированный диск")
        self.meta = {k: label(config[k]) for k in ("author", "role")}
        self.meta["project"] = label(config["project_id"])
        self.sources = config["sources"]
        check(isinstance(self.sources, list) and self.sources and set(self.sources) <= SOURCES
              and len(self.sources) == len(set(self.sources)), "Проверьте перечень рабочих папок")
        self.exclude = config.get("exclude", [])
        self.reviewed = config.get("reviewed", {})
        check(isinstance(self.exclude, list) and all(isinstance(s, str) and s for s in self.exclude)
              and isinstance(self.reviewed, dict), "Проверьте exclude и reviewed")
        self.home = self.config.with_name(self.config.name + ".local")
        self.state = self.home / "state.json"
        self.binding = [str(self.project), str(self.root), self.meta["project"], sorted(self.sources)]

    def read(self):
        if exists(self.home) and exists(self.state):
            state = json.loads(self.state.read_bytes())
            check(state["binding"] == self.binding, "Привязка изменилась. Проверьте прежнюю очередь")
            return state
        return dict(binding=self.binding, pending={}, last={})

    def scan(self, errors, settle):
        package.parts_ok(self.project)
        work = {}
        for folder in self.sources:
            source = self.project / folder
            try:
                package.parts_ok(source)
            except FileNotFoundError:
                continue
            for child in sorted(source.iterdir()):
                name = child.name
                if name in self.exclude or name in (".DS_Store", "Thumbs.db", "README.md"):
                    continue
                if name in work:
                    errors.append(f"{name}: два рабочих каталога, нужна сверка")
                    work[name] = None
                else:
                    work[name] = child
        first = {}
        for name, child in work.items():
            if child is None:
                continue
            try:
                files = package.read_tree(child)
                desc = package.validate(name, files, self.reviewed)
                first[name] = (child, files, desc)
            except ERRORS as exc:
                errors.append(f"{name}: {exc}")
        if first and settle:
            time.sleep(settle)
        result = {}
        for name, (child, files, desc) in first.items():
            try:
                check(package.read_tree(child) == files, "пакет меняется, повторите после сохранения")
                result[name] = (child, files, desc)
            except ERRORS as exc:
                errors.append(f"{name}: {exc}")
        return result

    def report(self):
        errors = []
        work = self.scan(errors, 0)
        state = self.read()
        result = dict(valid=list(work), errors=errors,
                      pending={k: len(v) for k, v in state["pending"].items()}, last=state["last"])
        try:
            package.parts_ok(self.root)
            result["catalog"] = store.catalog(self.root)
            check(exists(self.root / "README.md"), "Реестр отдела не найден")
        except ERRORS as exc:
            errors.append(str(exc))
        return result

    def baseline(self):
        """Learn the shared head before editing. Never change server or project files."""
        self.home.mkdir(mode=0o700, exist_ok=True)
        with store._locked(self.home):
            state = self.read()
            check(not state["pending"], "Сначала проверьте очередь")
            package.parts_ok(self.root)
            snapshot = store._State(self.root)
            errors, matched = [], {}
            for name, (_, files, _) in self.scan(errors, 0).items():
                key = snapshot.heads.get(name)
                if not key:
                    errors.append(f"{name}: нет рабочей редакции отдела")
                    continue
                record = snapshot.records[key]
                if (record["project"] != self.meta["project"]
                        or record["files"] != store._manifest(files)):
                    errors.append(f"{name}: расходится пакет или проект, нужна сверка")
                    continue
                snapshot.verify(key)
                matched[name] = dict(status="unchanged", revision=key, latest=key,
                                     approved=snapshot.approved.get(name), number=record["number"],
                                     path=str(self.root / "versions" / key / name),
                                     digest=package.fingerprint(files))
            if matched:
                state["last"].update(matched)
                write_json(self.state, state)
            return dict(errors=errors, matched=matched)

    def enqueue(self, state, work, change, resolve):
        pending, last = state["pending"], state["last"]
        if resolve:
            name, base = resolve
            check(name in work and not pending.get(name), "Сначала проверьте пакет и разберите очередь")
            package.parts_ok(self.root)
            row = next((r for r in store.catalog(self.root) if r["name"] == name), None)
            check(row and row["latest"] == base and row["project"] == self.meta["project"],
                  "Неверная исходная редакция или другой проект")
            work = {name: work[name]}
        for name, (_, files, desc) in work.items():
            digest = package.fingerprint(files)
            prev = (pending.get(name) or [last.get(name, {})])[-1]
            if not resolve and prev.get("digest") == digest:
                continue
            meta = dict(self.meta, event=uuid.uuid4().hex, description=desc, change=change)
            item = dict(digest=digest, meta=meta, data={k: base64.b64encode(v).decode("ascii")
                                                       for k, v in files.items()})
            if resolve:
                item["base"] = resolve[1]
            pending.setdefault(name, []).append(item)
        if pending:
            write_json(self.state, state)

    def flush(self, state, errors, results):
        pending, last = state["pending"], state["last"]
        for name in list(pending):
            while pending.get(name):
                item = pending[name][0]
                try:
                    files = {k: base64.b64decode(v, validate=True) for k, v in item["data"].items()}
                    check(name not in self.exclude, "навык исключён из передачи, проверьте очередь")
                    check(package.fingerprint(files) == item["digest"], "изменён снимок в очереди")
                    desc = package.validate(name, files, self.reviewed)
                    meta = item["meta"]
                    check(meta["project"] == self.meta["project"] and desc == meta["description"],
                          "изменён адресат или описание пакета")
                    for key in ("role", "author", "change"):
                        label(meta[key])
                    prev = last.get(name, {})
                    base = item.get("base", prev.get("revision"))
                    package.parts_ok(self.root)
                    result = store.save(self.root, name, files, meta, base)
                except ERRORS as exc:
                    errors.append(f"{name}: {exc}")
                    break
                last[name] = dict(result, digest=item["digest"])
                results[name] = result
                pending[name].pop(0)
                if not pending[name]:
                    del pending[name]
                write_json(self.state, state)

    def project_index(self, work, last, catalog):
        path = self.project / "НАВЫКИ.md"
        with store._locked(self.project):
            if exists(path):
                old = path.read_bytes()
            else:
                template = Path(__file__).absolute().parents[1] / "templates" / "project" / path.name
                old = template.read_bytes()
            content = old.decode("utf-8")
            check(content.count(START) == content.count(END) == 1 and content.index(START) < content.index(END),
                  "НАВЫКИ.md: несовместимые метки. Сохраните местные записи и объедините шаблон")
            head, tail = content.split(START)[0], content.split(END)[1]
            def link(target):
                return quote(Path(os.path.relpath(target, self.project)).as_posix(), safe="/.-_")
            lines = ["", f"[Реестр отдела и история]({link(self.root / 'README.md')})", "",
                     "| Навык | Назначение | Рабочая редакция | Статус | Утверждена |",
                     "|---|---|---|---|---|"]
            for name, (folder, files, desc) in sorted(work.items()):
                entry = last[name]
                row = catalog[name]
                revision = entry["revision"]
                approved = row["approved"]
                def ref(key):
                    if not key:
                        return "—"
                    target = self.root / "versions" / key / name / "SKILL.md"
                    return f"[{key}]({link(target)})"
                status = ("Конфликт" if entry["status"] == "conflict" else
                          "Утверждена" if approved == revision else
                          "Есть новая редакция" if row["latest"] != revision else "Черновик")
                desc = re.sub(r"([\\|\[\]*_\x60])", r"\\\1", html.escape(desc))
                lines.append(f"| [{name}]({link(folder / 'SKILL.md')}) | {desc} | "
                             f"{ref(revision)} | {status} | {ref(approved)} |")
            newline = "\r\n" if "\r\n" in content else "\n"
            data = (head + START + newline.join(lines + [""]) + END + tail).encode()
            if data != old or not exists(path):
                for folder, files, _ in work.values():
                    check(package.read_tree(folder) == files, "Пакет изменился, повторите сверку")
                check(not exists(path) or path.read_bytes() == old, "Реестр проекта изменён параллельно")
                store._atomic(path, data)

    def sync(self, change="Автосохранение", settle=0.25, resolve=None, verify=True):
        self.home.mkdir(mode=0o700, exist_ok=True)
        with store._locked(self.home):
            state = self.read()
            errors, results = [], {}
            work = None
            try:
                work = self.scan(errors, settle)
                self.enqueue(state, work, label(change), resolve)
            except ERRORS as exc:
                errors.append(str(exc))
            self.flush(state, errors, results)
            try:
                package.parts_ok(self.root)
                if verify and work is not None:
                    with store._locked(self.root):
                        snapshot = store._State(self.root)
                        for name in work:
                            previous = state["last"].get(name)
                            if previous:
                                snapshot.verify(previous["revision"])
                                active = snapshot.approved.get(name)
                                if active and active != previous["revision"]:
                                    snapshot.verify(active)
                        snapshot.publish()
                        catalog = {row["name"]: row for row in snapshot.rows()}
                else:
                    catalog = {row["name"]: row for row in store.catalog(self.root)}
                check(exists(self.root / "README.md"), "Нет реестра. Ответственный должен выполнить rebuild")
                if work is not None and not errors and not state["pending"]:
                    for name in work:
                        check(name in catalog, f"{name}: редакция отсутствует в библиотеке")
                        check(state["last"].get(name, {}).get("digest") == package.fingerprint(work[name][1]),
                              f"{name}: пакет изменился, выполните sync перед обновлением карты")
                    self.project_index(work, state["last"], catalog)
            except ERRORS as exc:
                errors.append(f"Сверка реестров: {exc}")
            for name in work or {}:
                entry = state["last"].get(name, {})
                if entry.get("status") == "conflict":
                    errors.append(f"{name}: конфликт, обе редакции сохранены для сверки")
            report = dict(checked_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                          errors=errors, results=results, pending={k: len(v) for k, v in state["pending"].items()})
            write_json(self.home / "last-run.json", report)
            return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    ops = parser.add_subparsers(dest="op", required=True)
    ops.add_parser("status")
    ops.add_parser("baseline")
    ops.add_parser("rebuild")
    ops.add_parser("sync").add_argument("--change", default="Автосохранение")
    ops.add_parser("watch").add_argument("--interval", type=int, default=30)
    for operation in ("approve", "resolve"):
        op = ops.add_parser(operation)
        op.add_argument("name")
        op.add_argument("revision")
    ops.choices["approve"].add_argument("--owner", required=True)
    args = parser.parse_args()
    while True:
        try:
            profile = Profile(args.config)
            if args.op == "status":
                report = profile.report()
            elif args.op == "baseline":
                report = profile.baseline()
            elif args.op in {"sync", "watch"}:
                report = profile.sync(getattr(args, "change", "Автосохранение"),
                                      1 if args.op == "watch" else 0.25, verify=args.op == "sync")
            elif args.op == "resolve":
                report = profile.sync("Сверка конфликта", resolve=(args.name, args.revision))
            else:
                package.parts_ok(profile.root)
                report = (dict(catalog=store.rebuild(profile.root)) if args.op == "rebuild" else
                          store.approve(profile.root, args.name, args.revision, label(args.owner)))
        except ERRORS as exc:
            report = dict(errors=[str(exc)])
        print(json.dumps(report, ensure_ascii=False, indent=2), flush=True)
        if args.op != "watch":
            return 2 if report.get("errors") or report.get("pending") else 0
        time.sleep(max(args.interval, 5))


if __name__ == "__main__":
    if sys.stdout and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="backslashreplace")
    raise SystemExit(main())
