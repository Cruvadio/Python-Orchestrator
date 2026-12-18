"""Local decomposition of bounded requirements. Does not launch workers."""

from pathlib import PurePosixPath
import re

from orchestrator_review import SECRET


MARKER = re.compile(r'^\s*(?:[-*•]|\d+[.)])\s+')
SENSITIVE = re.compile(
    r'\b(?:prod(?:uction)?|deploy\w*|auth\w*|permissions?|credentials?|'
    r'secrets?|passwords?|patients?|webhooks?|tokens?|миграци\w*|'
    r'пациент\w*|парол\w*|токен\w*|авторизаци\w*|доступ\w*|'
    r'выклад\w*|депло\w*|клиник\w*|проде?)\b|https?://|\.env\b', re.I,
)
DEPENDENT = re.compile(
    r'\b(?:then|after|depends on|previous|затем|после|далее|'
    r'зависит|предыдущ\w*|на основе результата)\b', re.I,
)
INVESTIGATE = re.compile(
    r'\b(?:investigat\w*|diagnos\w*|исслед\w*|разбер\w*|выясн\w*|'
    r'архитектур\w*|причин\w*|рефакторинг\w*|refactor\w*)\b', re.I,
)
TEST = re.compile(r'\b(?:тест\w*|tests?|pytest|unit.tests?|регресси\w*)\b',
                  re.I)
FIX = re.compile(r'\b(?:исправ\w*|fix|замени\w*|replace)\b', re.I)
PATH = re.compile(
    r'(?<![\w./-])[\w./-]+\.(?:py|js|ts|tsx|sql|yaml|yml|json|md)\b',
    re.I,
)


def requirements(goal):
    """Keep a shared heading local until each fragment has been checked."""
    lines = [line.strip() for line in goal.splitlines() if line.strip()]
    heading = ''
    if len(lines) > 1 and lines[0].endswith(':'):
        heading = lines.pop(0)[:-1].strip()
    elif len(lines) == 1 and ': ' in lines[0] and '; ' in lines[0]:
        heading, lines[0] = lines[0].split(': ', 1)
    if any(MARKER.match(line) for line in lines):
        parts = []
        for line in lines:
            if MARKER.match(line):
                parts.append(MARKER.sub('', line))
            elif parts:
                parts[-1] += ' ' + line
            else:
                heading += ' ' + line
    else:
        boundary = (r';\s+|(?<=[.!?])\s+(?=[А-ЯA-Z])'
                    r'|,\s+(?=(?i:затем|после этого|then)\b)')
        parts = [piece.strip() for line in lines
                 for piece in re.split(boundary, line) if piece.strip()]
    if not 1 <= len(parts) <= 100:
        raise ValueError('Provide 1–100 requirements')
    return heading.strip(), parts


def match_file(text, files, kind):
    paths = PATH.findall(text)
    if paths:
        found = set()
        for path in paths:
            matches = [f for f in files
                       if f == path or PurePosixPath(f).name == path]
            if len(matches) != 1:
                return None
            found.add(matches[0])
        return found.pop() if len(found) == 1 else None
    if len(files) == 1:
        return files[0]
    candidates = [p for p in files if PurePosixPath(p).stem in text]
    if len(candidates) == 1:
        return candidates[0]
    if kind == 'unit_test':
        tests = [p for p in files if PurePosixPath(p).name.startswith('test_')]
        if len(tests) == 1:
            return tests[0]
    return None


def decompose(goal, files, *, risk, investigation, max_batch):
    heading, parts = requirements(goal)
    groups = []
    active = {}
    seen = set()
    barrier = False
    for i, part in enumerate(parts, 1):
        key = f'step-{i}'
        text = f'{heading}: {part}' if heading else part
        kind = 'other'
        if TEST.search(text) and FIX.search(part):
            kind = 'other'
        elif TEST.search(text):
            kind = 'unit_test'
        elif FIX.search(text):
            kind = 'small_fix'
        file = match_file(text, files, kind)
        reason = None
        if risk == 'high' or investigation:
            reason = 'Высокий риск или требуется исследование.'
        elif SECRET.search(text) or SENSITIVE.search(text):
            reason = 'Чувствительная задача или операция с окружением.'
        elif INVESTIGATE.search(text) or kind == 'other':
            reason = 'Нужен разбор Codex.'
        elif not file:
            reason = 'Нет однозначного разрешённого файла.'
        elif kind == 'unit_test' and not re.search(
            r'(^|/)(tests?/|test_)|_test\.py$', file,
        ):
            reason = 'Не найден тестовый файл.'
        elif len(parts) == 1 and not MARKER.match(goal.strip()):
            reason = 'Нет отдельных критериев для декомпозиции.'
        elif text.casefold() in seen:
            reason = 'Повторяющееся требование.'
        seen.add(text.casefold())
        if DEPENDENT.search(text):
            active.clear()
            barrier = True
        scope = (file, kind)
        group = active.get(scope)
        if reason or not group or len(group['items']) >= max_batch:
            deps = []
            if barrier:
                deps = [g['id'] for g in groups] or ['codex']
            elif file:
                deps = [g['id'] for g in groups if file in g['files']]
            group = {
                'id': f'group-{len(groups)+1}', 'task_type': kind,
                'files': [file] if file else [], 'depends_on': deps,
                'items': [], 'state': 'candidate',
            }
            groups.append(group)
            if reason:
                group.update(state='local', reason=reason)
                active.clear()
            elif deps:
                group.update(state='blocked',
                             reason='Ожидает проверки предшественников.')
            if not reason:
                active[scope] = group
        group['items'].append({
            'id': key, 'goal': '[скрыто]' if SECRET.search(text) else text,
        })
    return groups
