"""Compile snapshots and merge only Reach compiler-owned fields.

Native Save is used exclusively on a disposable, resource-free scenario. The
author's tag is replaced atomically after source and tag hash validation.
"""
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from .backend import read_only_tags
from .scenario import ScenarioDocument
from .scenario_ai import block, value
from .scenario_resources import _copy_field, _commit_files
from .scenario_save_history import current

PAYLOADS = {'script string data', 'scripts', 'globals', 'references', 'source files', 'hs syntax datums', 'hs unit seats'}
INTEGER_TYPES = {'short integer', 'long integer', 'short block index', 'long block index'}
LINK_BLOCKS = {'squads', 'orders', 'triggers', 'ai objectives'}


class InvalidCompilation(ValueError):
    """Sapien did not produce working compiled scripts."""


def compiled_field(row, field):
    return (field.type_name in INTEGER_TYPES and 'script index' in field.clean_name.casefold()
            or row.name == 'script_fragment_block' and field.clean_name in {'script name', 'compile state'})


def transfer(source, destination):
    """Match saved row namespaces; ignore every native editor/cache mutation."""
    for original in source.fields():
        if not original.clean_name:continue
        if source.name == 'scenario_struct_definition':
            if original.clean_name in PAYLOADS:
                target = destination.field(original.clean_name)
                if target is None:raise ValueError('Compiler output uses a different script layout')
                _copy_field(original, target)
                continue
            if original.clean_name.casefold() not in LINK_BLOCKS:continue
        target = destination.field(original.clean_name)
        if target is None:
            if compiled_field(source, original):raise ValueError('Compiler output uses a different script binding layout')
            continue
        if original.clean_name in {'name', 'script source'} and original.value != target.value:
            raise ValueError('Sapien changed a script binding identity while compiling; compiled output was not saved')
        elif compiled_field(source, original):
            _copy_field(original, target)
        elif original.type_name == 'struct':
            transfer(original.as_struct(), target.as_struct())
        elif original.type_name in {'block', 'array'}:
            # Resources were intentionally removed from the temporary scenario.
            if source.name == 'scenario_struct_definition' and original.clean_name == 'scenario resources':
                continue
            a = original.as_block() if original.type_name == 'block' else original.as_array()
            b = target.as_block() if target.type_name == 'block' else target.as_array()
            if len(a or ()) != len(b or ()):
                raise ValueError(f'Sapien changed {original.clean_name} while compiling; compiled output was not saved')
            for before, after in zip(a or (), b or ()):
                transfer(before, after)


def validate_payload(root):
    if not block(root, 'scripts') or not block(root, 'hs syntax datums'):
        raise InvalidCompilation('Sapien did not produce a compiled script tree')


def validate(root):
    validate_payload(root)
    def visit(row):
        if row.name == 'script_fragment_block' and value(row, 'script source', '').strip():
            if value(row, 'compile state') != 'success':
                raise InvalidCompilation('An AI task condition did not compile successfully')
        for field in row.fields():
            if field.type_name == 'struct':visit(field.as_struct())
            elif field.type_name in {'block', 'array'}:
                if row.name == 'scenario_struct_definition' and field.clean_name.casefold() not in LINK_BLOCKS:continue
                for child in (field.as_block() if field.type_name == 'block' else field.as_array()) or ():visit(child)
    visit(root)


@dataclass
class Snapshot:
    path: Path
    root: Path
    data: bytes
    inputs: dict
    sources: dict
    resources: dict

    def check(self):
        for path, stamp in self.inputs.items():
            if not path.is_file() or sha256(path.read_bytes()).hexdigest() != stamp:
                raise ValueError(f'{path.name} changed since compilation started. Compile again before saving compiled scripts.')
        # New/deleted sources also invalidate an otherwise matching snapshot.
        folder = self.root.parent / 'data' / self.path.relative_to(self.root).parent / 'scripts'
        current = {p.resolve() for p in folder.rglob('*.hsc')} if folder.is_dir() else set()
        if current != set(self.sources):
            raise ValueError('The scenario script file list changed. Compile again before saving compiled scripts.')


def snapshot(path, root):
    path, root = Path(path).resolve(), Path(root).resolve()
    if not path.is_relative_to(root) or path.suffix.lower() != '.scenario':
        raise ValueError('Choose a scenario inside this project')
    folder = root.parent / 'data' / path.relative_to(root).parent / 'scripts'
    if not folder.is_dir():
        raise ValueError(f'Create the scenario scripts folder first: {folder}')
    sources = {p.resolve(): p.read_bytes() for p in folder.rglob('*.hsc')}
    if not folder.resolve().is_relative_to(root.parent.resolve()) or any(not p.is_relative_to(root.parent.resolve()) for p in sources):
        raise ValueError('Scenario script sources are linked outside this project')
    inputs = {path: sha256(path.read_bytes()).hexdigest()}
    resources = {}
    with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as d:
        for row in block(d.tag.root(), 'scenario resources'):
            for ref in block(row, 'script source'):
                reference = value(ref, 'reference')
                if reference and reference[1]:
                    disk = (root.parent / 'data' / (reference[1].replace('\\', '/') + '.hsc')).resolve()
                    if not disk.is_relative_to(root.parent.resolve()):
                        raise ValueError('A referenced script is outside this project')
                    if not disk.is_file():raise ValueError(f'Missing HaloScript source: {disk}')
                    resources[disk] = disk.read_bytes()
        # Detached imported scenarios may have embedded shared sources but no
        # resource references. Use their matching shared files when available.
        for row in block(d.tag.root(), 'source files'):
            name = str(value(row, 'name', ''))
            if not name or Path(name).name != name:raise ValueError('Unsafe embedded script name')
            disk = root.parent / 'data/globals' / (name + '.hsc')
            if disk.is_file():resources.setdefault(disk.resolve(), disk.read_bytes())
        # Sapien always compiles this shared file itself.
        automatic = root.parent / 'data/globals/global_scripts.hsc'
        if automatic.is_file():resources[automatic.resolve()] = automatic.read_bytes()
        for p, data in {**resources, **sources}.items():inputs[p] = sha256(data).hexdigest()
        # Removing all external editor resources makes native Save private to
        # the scratch tag. The root retains its canonical saved row ordering.
        block(d.tag.root(), 'scenario resources').clear()
        data = d.tag.write_to_bytes()
    return Snapshot(path, root, data, inputs, sources, resources)


def merge(snapshot, compiled):
    snapshot.check()
    with read_only_tags(), ScenarioDocument(snapshot.path, tags_root=snapshot.root, game='reach', must_exist=True) as target, \
         ScenarioDocument(snapshot.path, tags_root=snapshot.root, game='reach', must_exist=True) as source:
        source._tag = source.api.TagFile.read_from_bytes(compiled)
        validate(source.tag.root())
        transfer(source.tag.root(), target.tag.root())
        return target.tag.write_to_bytes()


def save(snapshot, compiled):
    data = merge(snapshot, compiled)
    snapshot.check()
    history = current()
    if history:
        for path, source in snapshot.sources.items():
            history.acknowledge_edited_source(path, source)
    return _commit_files(((snapshot.path, data),), expected={snapshot.path: snapshot.inputs[snapshot.path]}, verify=snapshot.check)
