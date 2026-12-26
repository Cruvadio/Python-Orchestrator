"""Audit MCP instructions and rehearse a reversible two-file update locally."""

import argparse
import asyncio
import json
import os
import re
from difflib import unified_diff
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory

from fastmcp import Client

from orchestrator_mcp import create_server

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / 'instructions'
FILES = ('AGENTS.md', 'skills/python-orchestrator-delegation/SKILL.md')
SECTION = '## Automatic coding delegation through python-orchestrator'
CALL = re.compile(r'`([a-z_]+)\(([^()]*)\)`')


def digest(data):
    return sha256(data).hexdigest()


def signatures(skill):
    return [(name, tuple(args.split(', ')) if args else ())
            for name, args in CALL.findall(skill)]


async def schemas():
    """List tools only, in an unconfigured server with disposable storage."""
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        config = root / 'settings.json'
        config.write_bytes(b'{"allow_cloud": false, "repositories": {}}')
        async with Client(create_server(config, root / 'jobs')) as client:
            return {t.name: t.inputSchema for t in await client.list_tools()}


def validate(skill, tools):
    calls = signatures(skill)
    if not calls:
        raise ValueError('Missing tool signatures')
    for name, args in calls:
        schema = tools.get(name)
        if (not schema or len(set(args)) != len(args)
                or set(args) - schema['properties'].keys()
                or set(schema.get('required', [])) - set(args)):
            raise ValueError(f'Incompatible tool signature: {name}')
    return {name: tools[name] for name, _ in calls}


def replace_section(original, section):
    """Preserve unrelated bytes, BOM, heading order and line endings."""
    text = original.decode('utf-8-sig')
    matches = list(re.finditer(
        rf'^{re.escape(SECTION)}[ \t]*\r?\n', text, re.MULTILINE))
    if len(matches) != 1:
        raise ValueError('Expected exactly one delegation section')
    heading, = matches
    boundary = re.compile(r'^#{1,2}[ \t]', re.MULTILINE).search(
        text, heading.end())
    end = boundary.start() if boundary else len(text)
    newline = '\r\n' if heading[0].endswith('\r\n') else '\n'
    replacement = section.strip().replace('\n', newline)
    if not replacement.startswith(SECTION + newline):
        raise ValueError('Unexpected section template')
    end = len(text[:end].rstrip('\r\n'))
    codec = 'utf-8-sig' if original.startswith(b'\xef\xbb\xbf') else 'utf-8'
    return (text[:heading.start()] + replacement + text[end:]).encode(codec)


def read_pair(home):
    pair = {}
    for key in FILES:
        path = home / key
        if path.resolve(strict=True) != path or not path.is_file():
            raise ValueError(f'Unexpected file or redirect: {key}')
        pair[key] = path.read_bytes()
    return pair


def candidate(original):
    section = (SOURCE / 'AGENTS.section.md').read_text(encoding='utf-8')
    skill = SOURCE / 'python-orchestrator-delegation/SKILL.md'
    return {FILES[0]: replace_section(original[FILES[0]], section),
            FILES[1]: skill.read_bytes()}


def hashes(pair):
    return {name: digest(data) for name, data in pair.items()}


def replace_one(path, before, after):
    with NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        staged = Path(tmp.name)
        tmp.write(after)
    try:
        if path.resolve(strict=True) != path or path.read_bytes() != before:
            raise ValueError('File changed during update')
        os.replace(staged, path)
    finally:
        staged.unlink(missing_ok=True)


def change(home, before, after):
    current = read_pair(home)
    if current == after:
        return
    if current != before:
        raise ValueError('Instructions changed. Prepare and review again.')
    written = []
    try:
        for name in FILES:
            if before[name] != after[name]:
                replace_one(home / name, before[name], after[name])
                written.append(name)
        if read_pair(home) != after:
            raise ValueError('Verification failed')
    except (OSError, ValueError):
        for name in reversed(written):
            replace_one(home / name, after[name], before[name])
        raise


def snapshot(folder, data):
    for name, content in data.items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open('xb') as stream:
            stream.write(content)


def prepare(home, bundle, tools):
    before = read_pair(home)
    after = candidate(before)
    used = validate(after[FILES[1]].decode(), tools)
    bundle.mkdir(parents=True, exist_ok=False)
    snapshot(bundle / 'original', before)
    snapshot(bundle / 'proposed', after)
    diff = []
    for name in FILES:
        diff.extend(unified_diff(
            before[name].decode().splitlines(), after[name].decode().splitlines(),
            f'original/{name}', f'proposed/{name}', lineterm=''))
    (bundle / 'changes.diff').write_text('\n'.join(diff) + '\n', encoding='utf-8')
    with TemporaryDirectory() as tmp:
        copy = Path(tmp).resolve()
        snapshot(copy, before)
        change(copy, before, after)
        change(copy, after, before)
        if read_pair(copy) != before:
            raise ValueError('Rehearsal failed')
    manifest = {
        'original': hashes(before), 'proposed': hashes(after),
        'tools': len(tools), 'schemas': used, 'rehearsal': 'passed',
        'server_sha256': digest((ROOT / 'orchestrator_mcp.py').read_bytes()),
    }
    raw = json.dumps(manifest, indent=2, sort_keys=True).encode()
    (bundle / 'manifest.json').write_bytes(raw)
    return digest(raw)


def apply_bundle(home, bundle, expected, restore=False):
    raw = (bundle / 'manifest.json').read_bytes()
    if digest(raw) != expected:
        raise ValueError('Manifest changed')
    manifest = json.loads(raw)
    before = read_pair(bundle / 'original')
    after = read_pair(bundle / 'proposed')
    if (hashes(before) != manifest['original']
            or hashes(after) != manifest['proposed']):
        raise ValueError('Snapshot changed')
    if restore:
        change(home, after, before)
    else:
        if digest((ROOT / 'orchestrator_mcp.py').read_bytes()) != manifest['server_sha256']:
            raise ValueError('Server changed. Prepare and review again.')
        if candidate(before) != after:
            raise ValueError('Templates changed')
        active = validate(after[FILES[1]].decode(), asyncio.run(schemas()))
        if active != manifest['schemas']:
            raise ValueError('Server schemas changed')
        change(home, before, after)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['prepare', 'install', 'restore'])
    parser.add_argument('bundle', type=Path)
    parser.add_argument('--digest')
    args = parser.parse_args()
    home = (Path.home() / '.codex').resolve()
    bundle = args.bundle.resolve()
    if not bundle.is_relative_to(ROOT / '.orchestrator'):
        parser.error('Use a private directory under .orchestrator')
    if args.action == 'prepare':
        print('Manifest SHA-256', prepare(home, bundle, asyncio.run(schemas())))
    elif args.digest:
        apply_bundle(home, bundle, args.digest, args.action == 'restore')
    else:
        parser.error('Pass the reviewed manifest SHA-256 via --digest')
    print('On disk', hashes(read_pair(home)))


if __name__ == '__main__':
    main()
