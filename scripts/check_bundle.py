#!/usr/bin/env python3
"""Проверка локальных ссылок и базового формата skills; без изменения файлов."""
from pathlib import Path
import re,sys
from urllib.parse import unquote
root=Path(__file__).resolve().parents[1]
errors=[]; count=0
for p in root.rglob('*.md'):
    if '.git' in p.parts: continue
    for target in re.findall(r'\]\(([^)]+)\)',p.read_text(encoding='utf-8')):
        target=unquote(target.strip().strip('<>').split('#',1)[0])
        if not target or '://' in target or target.startswith('mailto:'): continue
        count+=1
        if Path(target).is_absolute(): errors.append(f'{p.relative_to(root)}: абсолютная ссылка {target}')
        elif not (p.parent/target).exists(): errors.append(f'{p.relative_to(root)}: нет ссылки {target}')
for p in (root/'skills').glob('*/SKILL.md'):
    s=p.read_text(encoding='utf-8'); lines=s.splitlines()
    if len(lines)>300: errors.append(f'{p}: больше 300 строк')
    if not s.startswith('---\n') or '\n---\n' not in s[4:]: errors.append(f'{p}: отсутствует frontmatter'); continue
    front=s.split('---',2)[1]
    m=re.search(r'^name:\s*(.+)$',front,re.M)
    if not m or m.group(1).strip()!=p.parent.name: errors.append(f'{p}: неверное имя')
    if not re.search(r'^description:\s*\S',front,re.M): errors.append(f'{p}: нет описания')
print(f'Ссылок проверено: {count}; навыков: {len(list((root/"skills").glob("*/SKILL.md")))}; ошибок: {len(errors)}')
for e in errors: print(e)
raise SystemExit(bool(errors))
