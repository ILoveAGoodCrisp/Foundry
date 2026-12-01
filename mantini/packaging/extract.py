"""Stage the Blender-free dependency closure, retaining comments and provenance.

Shared modules follow the current Foundry package layout. Standalone adapters
keep their narrower runtime and tag APIs. Refuse to overwrite local edits.
"""
import argparse
import ast
import hashlib
import json
from pathlib import Path

APP = Path(__file__).resolve().parents[1]
SOURCE = APP.parent / 'blender/addons/io_scene_foundry'
MANIFEST = APP / 'packaging/source-manifest.json'
# Standalone entry points and modules consumed directly by its adapters and UI.
SEEDS = tuple('mantini.' + p.stem for p in sorted((SOURCE / 'mantini').glob('*.py'))
              if p.name != '__init__.py') + (
    'build_metadata', 'project', 'project_config', 'tools.mantini_help',
    'game.build_version', 'game.camera_sync_native', 'game.corinth_remote_patch_data',
    'game.game_patch_data', 'game.game_runtime_patches', 'game.halo2_remote_patch',
    'game.halo2_remote_patch_data', 'game.halo3_remote_command', 'game.halo3_remote_patch',
    'game.halo3_remote_patch_data', 'game.mouse_capture', 'game.mouse_patch_data',
    'game.object_imposter_native', 'game.odst_remote_patch_data',
    'game.object_snapshot_patch', 'game.reach_remote', 'game.remote_camera',
    'game.remote_quick', 'game.scenario_live',
    'tags.metadata', 'tags.scenario_markers', 'tags.scenario_objects', 'tags.scenario_resources',
)

# Foundry's live viewport, Sapien integration and scenario editor extend these
# modules. Keep the native installers with the standalone process adapter
# because they must use the same bootstrap interface.
ADAPTERS = {
    'game.game_runtime_patches', 'game.halo2_remote_patch', 'game.halo3_remote_patch',
    'game.mouse_capture', 'game.reach_model',
    'game.reach_remote', 'game.reach_remote_patch', 'game.remote_quick',
    'mantini.mantini_live', 'mantini.mantini_spatial_native',
    'tags.backend', 'tags.model', 'tags.scenario_objects', 'tags.scenario_resources',
}


def digest(data):
    return hashlib.sha256(data).hexdigest()


def read_source(path):
    return path.read_text(encoding='utf-8-sig').encode('utf-8')


def qualified(name):
    if name == 'tools.mantini_help':
        return 'mantini_core.mantini_help'
    group, _, member = name.partition('.')
    if group in {'game', 'mantini'}:
        package = 'foundry_runtime' if group == 'game' else 'mantini_core'
        return f'{package}.{member}' if member else package
    return 'foundry_runtime.' + name


def source_path(name):
    return SOURCE.joinpath(*name.split('.')).with_suffix('.py')


def resolve(name, node):
    parent = name.split('.')[:-node.level]
    return '.'.join(parent + (node.module.split('.') if node.module else []))


def dependencies(name, node):
    target = resolve(name, node)
    if node.module and source_path(target).is_file():
        return (target,)
    return tuple('.'.join(part for part in (target, alias.name) if part) for alias in node.names)


def collect():
    pending, modules = list(SEEDS), {}
    while pending:
        name = pending.pop()
        if name in modules:
            continue
        path = source_path(name)
        if not path.is_file():
            raise ValueError(f'Unresolved source module: {name}')
        if name in ADAPTERS:
            modules[name] = (path, None, None)
            continue
        source = read_source(path)
        tree = ast.parse(source, filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                names = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or '']
                if any(n.split('.')[0] in {'bpy', 'gpu', 'blf', 'mathutils'} for n in names):
                    raise ValueError(f'Blender dependency in {name}')
            if isinstance(node, ast.ImportFrom) and node.level:
                for dep in dependencies(name, node):
                    if not source_path(dep).is_file():
                        raise ValueError(f'Unresolved source dependency: {name} -> {dep}')
                    pending.append(dep)
        modules[name] = (path, source, tree)
    return modules


def transform(name, source, tree):
    # AST columns are UTF-8 byte offsets. Replace imports from the end to retain
    # every other byte, including patch constants, comments and documentation.
    raw = source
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
        if node.module and source_path(target).is_file():
            aliases = ', '.join(a.name + (' as ' + a.asname if a.asname else '') for a in node.names)
            statement = f'from {qualified(target)} import {aliases}'
        else:
            statements = []
            for dep, alias in zip(dependencies(name, node), node.names):
                parent, leaf = qualified(dep).rsplit('.', 1)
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
            if not path.is_file() or digest(read_source(path)) != record['staged_sha256']:
                raise SystemExit(f'Runtime module changed: {relative}; reconcile and refresh it before building')
        print(f'{len(previous)} pinned Blender-independent modules verified.')
        return
    manifest, staged = {}, {}
    for name, (path, source, tree) in sorted(collect().items()):
        relative = 'src/' + qualified(name).replace('.', '/') + '.py'
        output = APP / relative
        prior = previous.get(relative, {})
        record = {'source': path.relative_to(APP.parent).as_posix()}
        if name in ADAPTERS:
            if not output.is_file() or digest(read_source(output)) != prior.get('staged_sha256'):
                raise SystemExit(f'Mantini adapter changed: {relative}; review the change and update its staged checksum')
            manifest[relative] = {**record, 'standalone': True, 'staged_sha256': prior['staged_sha256']}
            continue
        data = transform(name, source, tree)
        manifest[relative] = {**record, 'source_sha256': digest(source), 'staged_sha256': digest(data)}
        if output.exists() and read_source(output) != data:
            if digest(read_source(output)) != prior.get('staged_sha256'):
                raise ValueError(f'Locally edited extracted file: {relative}; reconcile before refreshing')
        staged[output] = data
    if args.check:
        if previous != manifest or any(not p.exists() or read_source(p) != b for p, b in staged.items()):
            raise SystemExit('Extracted source drift; run packaging/extract.py and review the changes')
    else:
        for path, data in staged.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            if not path.exists() or read_source(path) != data:
                path.write_bytes(data)
        for package in ('mantini_core', 'foundry_runtime', 'foundry_runtime/tags'):
            path = APP / 'src' / package / '__init__.py'
            if not path.exists():
                path.write_text('"""Blender-independent Mantini source extraction."""\n')
        MANIFEST.write_text(json.dumps(manifest, indent=2) + '\n')
    print(f'{len(staged)} shared modules {"verified" if args.check else "refreshed"}, {len(ADAPTERS)} standalone adapters verified.')


if __name__ == '__main__':
    main()
