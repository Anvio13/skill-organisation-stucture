"""Read-only skill validation. No imports, execution or link traversal in skill folders."""
import ast
import hashlib
import os
import re
import stat
from pathlib import Path, PurePosixPath
from urllib.parse import unquote

NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
SECRET = re.compile(
    r"(?i)(?:\b(?:password|passwd|пароль|токен|token|access[_-]?key|api[_-]?key|secret)"
    r"""[ \t"']*[:=][ \t"']*\S+|-----BEGIN [\w ]*PRIVATE KEY|"""
    r"(?:sk-|gh[pousr]_|github_pat_|AKIA)[A-Za-z0-9_-]{12,}|bearer\s+\S{6,}|"
    r"\b\d{7,12}:[a-zA-Z0-9_-]{25,}|\b[A-Z]{2}\d{7}\b|"
    r"\b[\w.+-]+@[\w.-]+\.[a-z]{2,}\b|(?:\+375|\+7)[ ()-]*\d(?:[ ()-]*\d){8,}|"
    r"(?:(?<![a-z])[a-z]:[\\/]|\\\\[^\\\s]+\\|/(?:Users|home)/[^/\s]+/))")
SENSITIVE = re.compile(r"(?i)(?:паспорт|passport|клиент|customer|client|договор|анкета|заявител|invoice|выписка|скан\b|личные[-_ ]данные)")
TEXT = {".md", ".txt", ".json", ".yaml", ".yml", ".py", ".sh", ".js", ".ps1", ".ts",
        ".html", ".toml", ".css", ".xml", ".csv", ".svg", ".sql"}
BLOCKED = {".key", ".pfx", ".p12", ".pem", ".env", ".exe", ".dll", ".zip", ".rar",
           ".7z", ".session", ".db", ".sqlite", ".sqlite3", ".lnk"}
LIMIT = 16 * 1024 * 1024


def plain(path):
    """Refuse symlinks, Windows junctions and reparse points, even when broken."""
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise ValueError(f"{path.name}: ссылка или точка перенаправления")
    if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
        raise ValueError(f"{path.name}: специальный файл")
    return info


def parts_ok(path):
    for p in [*reversed(path.parents), path]:
        if p != Path(p.anchor):
            plain(p)


def fingerprint(files):
    h = hashlib.sha256()
    for path in sorted(files):
        h.update(path.encode("utf-8") + b"\0" + hashlib.sha256(files[path]).digest())
    return h.hexdigest()


def read_tree(directory):
    files = {}
    seen = set()
    size = 0

    def walk(folder, depth):
        nonlocal size
        if depth > 16:
            raise ValueError("Слишком глубокая вложенность")
        for p in sorted(folder.iterdir()):
            rel = p.relative_to(directory).as_posix()
            info = plain(p)
            if p.name in {".DS_Store", "Thumbs.db"} and stat.S_ISREG(info.st_mode):
                continue
            if (p.name.startswith(".") or p.name.endswith((" ", "."))
                    or re.fullmatch(r"(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\..*)?", p.name, re.I)
                    or re.search(r'[<>:"\\|?*#%\x00-\x1f]', p.name)
                    or rel.casefold() in seen or len(seen) >= 500):
                raise ValueError(f"{rel}: проверьте имя, дубли или число файлов")
            seen.add(rel.casefold())
            if depth == 0 and p.name not in {"SKILL.md", "agents", "references", "scripts", "assets"}:
                raise ValueError(f"{rel}: посторонний объект в корне навыка")
            if stat.S_ISDIR(info.st_mode):
                walk(p, depth + 1)
            else:
                if info.st_nlink > 1 or info.st_size + size > LIMIT:
                    raise ValueError(f"{rel}: жёсткая ссылка или превышен лимит пакета")
                with p.open("rb") as src:
                    data = src.read(LIMIT - size + 1)
                size += len(data)
                if size > LIMIT or len(data) != info.st_size or plain(p).st_mtime_ns != info.st_mtime_ns:
                    raise ValueError(f"{rel}: файл изменился во время чтения")
                files[rel] = data
    parts_ok(directory)
    walk(directory, 0)
    return files


def description_of(text, name):
    lines = text.splitlines()
    if len(lines) > 300 or not lines or lines[0].strip() != "---" or "---" not in lines[1:]:
        raise ValueError("SKILL.md: нужен YAML-заголовок и не более 300 строк")
    header = lines[1:lines.index("---", 1)]
    values = {}
    for i, line in enumerate(header):
        match = re.match(r"^(name|description):\s*(.*?)\s*$", line)
        if not match:
            continue
        key, value = match.groups()
        if key in values:
            raise ValueError(f"SKILL.md: повтор поля {key}")
        if value in ("|", ">", "|-", ">-"):
            chunks = []
            for part in header[i + 1:]:
                if part.strip() and not part.startswith(" "):
                    break
                chunks.append(part.strip())
            value = " ".join(chunks)
        elif value.startswith(("'", '"')):
            try:
                value = ast.literal_eval(value)
            except (ValueError, SyntaxError):
                raise ValueError(f"SKILL.md: неверные кавычки {key}") from None
        elif value.startswith(("#", "[", "{", "!", "&", "*")) or value in {"null", "~"}:
            raise ValueError(f"SKILL.md: требуется текстовое поле {key}")
        if not isinstance(value, str):
            raise ValueError(f"SKILL.md: требуется строка {key}")
        values[key] = value.strip()
    if values.get("name") != name or not values.get("description"):
        raise ValueError("SKILL.md: проверьте совпадение name с папкой и наличие description")
    return " ".join(values["description"].split())


def links(rel, text, files):
    targets = re.findall(r"""\]\(\s*(<[^>\n]*>|[^)\n]+)\)|^\s*\[[^\]]+\]:\s*(\S+)|(?:href|src)\s*=\s*['"]([^'"]+)['"]""",
                         text, re.I | re.M)
    for group in targets:
        target = next(x for x in group if x).strip()
        target = re.split(r"""\s+["']""", target)[0].strip("<>")
        path = unquote(target.split("#", 1)[0].split("?", 1)[0]).replace("\\", "/")
        if not path:
            continue
        local = os.path.normpath(str(PurePosixPath(rel).parent / path)).replace("\\", "/")
        if (path.startswith("/") or ":" in path or local == ".." or local.startswith("../")
                or (local not in files and not any(p.startswith(local + "/") for p in files))):
            raise ValueError(f"{rel}: внешняя либо отсутствующая ссылка")


def validate(name, files, reviewed):
    if not NAME.fullmatch(name) or len(name) > 64 or "SKILL.md" not in files:
        raise ValueError("Неверное имя каталога или отсутствует SKILL.md")
    if name.split(".")[0] in {"con", "aux", "prn", "nul", *(f"com{i}" for i in range(10)),
                              *(f"lpt{i}" for i in range(10))}:
        raise ValueError("Зарезервированное имя Windows")
    for rel, data in files.items():
        p = PurePosixPath(rel)
        if (p.is_absolute() or ".." in p.parts or "\\" in rel or ":" in rel
                or p.suffix.lower() in BLOCKED or SECRET.search(rel)):
            raise ValueError(f"{rel}: передача запрещена")
        text = None
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            pass
        if SECRET.search(data.decode("utf-8", "ignore")):
            raise ValueError(f"{rel}: возможный секрет, личные данные или локальный путь")
        if text is not None and re.search(r"(?i)\b(?:https?|file|ftp)://", text):
            raise ValueError(f"{rel}: ссылка вне пакета")
        if text is not None and p.suffix.lower() in {".md", ".html", ".svg"}:
            links(rel, text, files)
        if rel == "SKILL.md":
            if text is None or "\0" in text:
                raise ValueError("SKILL.md: требуется UTF-8")
            description = description_of(text, name)
        if (text is None or "\0" in text or p.suffix.lower() not in TEXT
                or p.suffix.lower() in {".csv", ".xml", ".html"}
                or SENSITIVE.search(rel) or (text and SENSITIVE.search(text))):
            checksum = hashlib.sha256(data).hexdigest()
            if reviewed.get(f"{name}/{rel}") != checksum:
                raise ValueError(f"{rel}: нужна проверка содержимого владельцем, SHA256 {checksum}")
    return description
