"""Retain a verified private Reach structure build for an atomic scenario save."""
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from tempfile import TemporaryDirectory
from uuid import uuid4

from .backend import TagDocument, group_names, read_only_tags
from .scenario import ScenarioDocument
from .scenario_resources import _fingerprint
from .scenario_save_history import FilePayload, current, disk_revision, read_bytes, revision


@dataclass(frozen=True)
class Package:
    source: Path
    root: Path
    baseline: str
    dependencies: tuple[tuple[Path, str | None], ...]
    scenario: bytes
    assets: tuple[tuple[Path, FilePayload], ...]


def reference_fields(record, layouts):
    identity = record.name, record.size
    members = layouts.get(identity)
    if members is None:
        members = layouts[identity] = tuple((i, field.clean_name, field.type_name)
                                            for i, field in enumerate(record.fields())
                                            if field.type_name in {'tag reference', 'struct', 'array', 'block'})
    for index, name, kind in members:
        field = record.field(name) if name else record.fields()[index]
        if kind == 'tag reference':
            yield field
        elif kind == 'struct':
            yield from reference_fields(field.as_struct(), layouts)
        else:
            children = field.as_block() if kind == 'block' else field.as_array()
            if len(children):
                first = children[0]
                yield from reference_fields(first, layouts)
                if layouts[first.name, first.size]:
                    for index in range(1, len(children)):
                        yield from reference_fields(children[index], layouts)


def freeze(source, root, candidate, storage, baseline, dependencies, *, private_scope=None):
    """Copy reachable generated files and rewrite their private references."""
    folder = candidate.parent.resolve()
    private_scope = (private_scope or folder).resolve()
    if (source.resolve() != source or not source.is_relative_to(root) or candidate.resolve() != candidate
            or not folder.is_relative_to(private_scope) or not private_scope.is_relative_to(root)
            or source.is_relative_to(private_scope) or private_scope == root):
        raise ValueError('The compiled structure must belong to this project’s private build.')
    target = source.parent / ('foundry_structure_' + uuid4().hex[:12])
    paths = {}
    pending = []

    def rewrite(document):
        changed = False
        extensions = group_names(str(document.definitions / document.definitions_profile / '_meta.json'))
        for field in reference_fields(document.tag.root(), {}):
            if not (ref := field.value) or not ref[1]:
                continue
            group, name = ref
            relative = PureWindowsPath(name)
            if relative.anchor or '..' in relative.parts:
                raise ValueError('A rebuilt tag has an invalid tag reference.')
            lexical = root.joinpath(*relative.parts)
            if not lexical.is_relative_to(private_scope):
                continue
            extension = extensions.get(document.api.format_group_tag(group))
            if not extension:
                raise ValueError(f'Unsupported generated tag reference {name}.')
            path = lexical.with_name(f'{lexical.name}.{extension}')
            if (not path.is_relative_to(folder) or path.resolve() != path or not path.is_file()
                    or path == candidate):
                raise ValueError(f'The rebuilt scenario references an unavailable generated tag {path.name}.')
            if path not in paths:
                destination = paths[path] = target / path.relative_to(folder)
                pending.append(path)
            else:
                destination = paths[path]
            field.set((group, str(destination.relative_to(root).with_suffix(''))))
            changed = True
        return changed

    with read_only_tags(), TemporaryDirectory(prefix='foundry_publish_', dir=storage) as scratch:
        with ScenarioDocument(candidate, tags_root=root, game='reach', must_exist=True) as document:
            rewrite(document)
            scenario = document.tag.write_to_bytes()
        outputs = []
        for index, path in enumerate(pending):
            with TagDocument(path, tags_root=root, game='reach', must_exist=True) as generated:
                payload = path
                if rewrite(generated):
                    directory = Path(scratch) / str(index)
                    directory.mkdir()
                    payload = directory / path.name
                    generated.tag.write_atomic(payload)
            outputs.append((paths[path], FilePayload.capture(payload, storage)))
    if not outputs:
        raise ValueError('The verified structure build has no generated tags.')
    if disk_revision(source) != baseline:
        raise ValueError('The scenario changed while preparing the rebuilt structure. Build it again.')
    package = Package(source, root, baseline, tuple(dependencies), scenario, tuple(outputs))
    check_dependencies(package)
    return package


def check_dependencies(package):
    for path, stamp in package.dependencies:
        if disk_revision(path) != stamp:
            raise ValueError(f'{path.name} changed after the structure build. Build the structure again.')


def restoring(document):
    scope = current()
    if scope is None or document.system_path not in scope.reads:
        return False
    disk = document.api.TagFile.read(document.system_path).root()
    restored = document.tag.root()
    return any(_fingerprint(disk.field(field)) != _fingerprint(restored.field(field))
               for field in ('structure bsps', 'structure seams', 'local structure seams'))


def stage(document, package, authored):
    """Install the verified result only against the draft it was built from."""
    if document.system_path != package.source or document.tags_root != package.root:
        raise ValueError('The rebuilt structure belongs to a different scenario or project.')
    if revision(read_bytes(package.source)) != package.baseline:
        raise ValueError('The scenario changed after the structure build. Build the structure again.')
    if document.tag.write_to_bytes() != authored:
        raise ValueError('Discard the prepared structure, save the pending scenario edits, then build the structure again.')
    check_dependencies(package)
    for path, _ in package.assets:
        if path.resolve() != path or not path.is_relative_to(package.source.parent):
            raise ValueError(f'The rebuilt tag destination {path.name} is no longer in the scenario folder.')
    prepared = document.api.TagFile.read_from_bytes(package.scenario)
    for name in ('scripts', 'script string data', 'hs syntax datums', 'source files'):
        if _fingerprint(prepared.root().field(name)) != _fingerprint(document.tag.root().field(name)):
            raise ValueError('The rebuilt structure changed the authored or compiled scripts.')
    return package.scenario, package.assets
