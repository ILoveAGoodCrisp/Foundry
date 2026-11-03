"""Stage the Blender-free dependency closure, retaining comments and provenance.

This is an initial extraction, not a second place to edit native patch profiles.
Refresh from the existing Foundry modules until the shared-runtime migration lands.
Refuse to overwrite edited staged files. --check reports source/staging drift;
--check-staged validates the pinned standalone snapshot without refreshing it.
"""
import argparse
import ast
import hashlib
import json
from pathlib import Path

APP = Path(__file__).resolve().parents[1]
SOURCE = APP.parent / 'blender/addons/io_scene_foundry'
MANIFEST = APP / 'packaging/source-manifest.json'
SEEDS = tuple(p.stem for p in SOURCE.glob('mantini*.py')) + (
    'remote_mantini', 'reach_remote', 'remote_camera', 'remote_quick', 'project', 'project_config', 'tools.mantini_help',
    'game_runtime_patches', 'object_snapshot_patch')


def digest(data):
    return hashlib.sha256(data).hexdigest()


def qualified(name):
    if name == 'tools.mantini_help':
        return 'mantini_core.mantini_help'
    package = 'mantini_core' if name.startswith('mantini_') or name == 'remote_mantini' else 'foundry_runtime'
    return package + '.' + name


def resolve(name, node):
    parent = name.split('.')[:-1]
    base = parent[:len(parent) - node.level + 1]
    return base + (node.module.split('.') if node.module else [])


def collect():
    pending, modules = list(SEEDS), {}
    while pending:
        name = pending.pop()
        if name in modules:
            continue
        path = SOURCE.joinpath(*name.split('.')).with_suffix('.py')
        source = path.read_text(encoding='utf-8-sig')
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                names = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or '']
                if any(n.split('.')[0] in {'bpy', 'gpu', 'blf', 'mathutils'} for n in names):
                    raise ValueError(f'Blender dependency in {name}')
            if isinstance(node, ast.ImportFrom) and node.level:
                target = resolve(name, node)
                deps = ['.'.join(target)] if node.module else ['.'.join(target + [a.name]) for a in node.names]
                for dep in deps:
                    if not SOURCE.joinpath(*dep.split('.')).with_suffix('.py').is_file():
                        raise ValueError(f'Unresolved source dependency: {name} -> {dep}')
                    pending.append(dep)
        modules[name] = (path, source, tree)
    return modules


def transform(name, source, tree):
    # AST columns are UTF-8 byte offsets. Replace imports from the end to retain
    # every other byte, including patch constants, comments and documentation.
    raw = source.encode('utf-8')
    lines = raw.splitlines(keepends=True)
    offsets, pos = [], 0
    for line in lines:
        offsets.append(pos)
        pos += len(line)
    edits = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom) or not node.level:
            continue
        target = resolve(name, node)
        aliases = lambda a: a.name + (' as ' + a.asname if a.asname else '')
        if node.module:
            statement = f'from {qualified(".".join(target))} import ' + ', '.join(map(aliases, node.names))
        else:
            statements = []
            for alias in node.names:
                dest = qualified('.'.join(target + [alias.name]))
                parent, leaf = dest.rsplit('.', 1)
                statements.append(f'from {parent} import {leaf}' + (' as ' + alias.asname if alias.asname else ''))
            statement = '; '.join(statements)
        edits.append((offsets[node.lineno-1] + node.col_offset,
                      offsets[node.end_lineno-1] + node.end_col_offset, statement.encode()))
    for start, end, replacement in sorted(edits, reverse=True):
        raw = raw[:start] + replacement + raw[end:]
    ast.parse(raw)
    return raw


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    checks = parser.add_mutually_exclusive_group()
    checks.add_argument('--check', action='store_true')
    checks.add_argument('--check-staged', action='store_true')
    args = parser.parse_args()
    previous = json.loads(MANIFEST.read_text()) if MANIFEST.exists() else {}
    if args.check_staged:
        if not previous:
            raise SystemExit('Extract the standalone runtime before packaging')
        for relative, record in previous.items():
            path = APP / relative
            if not path.is_file() or digest(path.read_bytes()) != record['staged_sha256']:
                raise SystemExit(f'Extracted snapshot changed: {relative}; reconcile and refresh it before building')
        print(f'{len(previous)} pinned Blender-independent modules verified.')
        return
    manifest, staged = {}, {}
    for name, (path, source, tree) in sorted(collect().items()):
        relative = 'src/' + qualified(name).replace('.', '/') + '.py'
        output = APP / relative
        data = transform(name, source, tree)
        manifest[relative] = {'source': path.relative_to(APP.parent).as_posix(),
                             'source_sha256': digest(path.read_bytes()), 'staged_sha256': digest(data)}
        if output.exists() and output.read_bytes() != data:
            if digest(output.read_bytes()) != previous.get(relative, {}).get('staged_sha256'):
                raise ValueError(f'Locally edited extracted file: {relative}; reconcile before refreshing')
        staged[output] = data
    if args.check:
        if previous != manifest or any(not p.exists() or p.read_bytes() != b for p, b in staged.items()):
            raise SystemExit('Extracted source drift; run packaging/extract.py and review the changes')
    else:
        for path, data in staged.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        for package in ('mantini_core', 'foundry_runtime', 'foundry_runtime/tags'):
            path = APP / 'src' / package / '__init__.py'
            if not path.exists():
                path.write_text('"""Blender-independent Mantini source extraction."""\n')
        MANIFEST.write_text(json.dumps(manifest, indent=2) + '\n')
    print(f'{len(manifest)} Blender-independent modules {"verified" if args.check else "extracted"}.')


if __name__ == '__main__':
    main()
