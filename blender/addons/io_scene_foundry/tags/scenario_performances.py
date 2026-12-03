"""Replay undoable Thespian authoring in a guarded Reach scenario transaction."""
from collections import Counter
from dataclasses import dataclass, field
from functools import lru_cache
from hashlib import sha256
import json
from math import isfinite
import re
import struct

from ..mantini.mantini_performances import Document
from . import scenario_performance_points as point_refs, scenario_performance_scenery as scenery
from . import scenario_performance_tasks as task_refs
from .scenario_ai import block, value
from .scenario_mission_dialogue import performance_lines
from .scenario_resources import _fingerprint, _walk
from .scenario_markers import field_name, scenario_schema
from .scenario_script_point_sources import stage_renames


BLOCK = 'thespian'
PALETTES = (('Actor type', 'character palette'), ('Weapon type', 'weapon palette'), ('Vehicle type', 'vehicle palette'))
INPUTS = (BLOCK, 'scripting data', 'ai objectives', 'editor folders', *(palette for _, palette in PALETTES))
NAME = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_-]{0,126}')
OPERANDS = {'thespian_performance_test': {1: (0,)}, 'thespian_performance_activate': {1: (0,)},
            'thespian_performance_setup_and_begin': {3: (0,)}, 'performance_new': {2: (0,)},
            'thespian_performance_kill_by_name': {1: (0,)}}
POSE_FIELDS = ('position', 'template facing', 'thespian radius', 'attraction radius', 'attraction probability per second')
SLEEP_FIELDS = ('sleep minimum', 'sleep maximum')


@dataclass(frozen=True)
class Edit:
    revision: str
    operations: str
    point_ids: tuple | None = None
    objective_ids: tuple | None = None
    objective_draft_ids: tuple | None = None


@dataclass(frozen=True)
class Staged:
    count: int
    palettes: tuple
    points: tuple = ()
    point_ids: tuple | None = None
    tasks: tuple = ()
    objective_ids: tuple | None = None
    scenery: tuple = ()


@dataclass(frozen=True)
class Definition:
    name: str
    pose: bytes
    structure: bytes
    tree: object = field(default=None, compare=False, repr=False)
    reference_structure: bytes | None = field(default=None, compare=False, repr=False)
    dialogue: tuple[str, ...] = field(default=(), compare=False, repr=False)


@dataclass(frozen=True)
class Preview:
    before: tuple[Definition, ...]
    after: tuple[Definition, ...]


def same_live_definition(current, selected):
    """Saving can resolve draft references to tag indices without changing the performance."""
    if (current is None or selected is None or current.reference_structure is None
            or selected.reference_structure is None):
        return current == selected
    return (current.name == selected.name and current.pose == selected.pose
            and current.reference_structure == selected.reference_structure)


def dialogue_uses(definitions):
    return Counter(name for definition in definitions if definition for name in definition.dialogue)


def definitions(document, *, live=False, editor=None, points=None, objectives=None):
    def definition(index, row, tree):
        position, facing, radius, attraction, probability = (value(row, field) for field in POSE_FIELDS)
        pose = struct.pack('<8f', *position.to_array(), facing.yaw, facing.pitch, radius, attraction, probability)
        structure = sha256(b''.join(_fingerprint(f) for f in row.fields() if f.name not in POSE_FIELDS))
        if editor:
            refs = tuple((path[2:], ref) for path, ref in sorted(editor.point_refs.edits.items()) if path[1] == index)
            assignments = tuple((path[2:], ref) for path, ref in sorted(editor.task_refs.edits.items()) if path[1] == index)
            scenery_refs = tuple((path[2:], ref) for path, ref in sorted(editor.scenery_refs.items()) if path[1] == index)
            if refs or assignments or scenery_refs:
                structure.update(repr((refs, assignments, scenery_refs)).encode())
        reference_structure = None
        if editor and tree is not None:
            from ..game.sapien_performance_tree import reference_structure_digest
            reference_structure = reference_structure_digest(tree)
            assignments = next((children for offset, _, children in tree.children if offset == 84), ())
            if any(row.retired for row in assignments):
                structure.update(bytes(row.retired for row in assignments))
        return Definition(value(row, 'name'), pose, structure.digest(), tree, reference_structure, performance_lines(row))

    rows = block(document.tag.root(), BLOCK)
    if live:
        from ..game.sapien_performance_tree import capture
        return tuple(definition(i, row, tree) for i, (row, tree) in enumerate(zip(rows, capture(document, editor, points, objectives), strict=True)))
    return tuple(definition(i, row, None) for i, row in enumerate(rows))


def revision(document):
    root = document.tag.root()
    return sha256(b''.join(_fingerprint(root.field(name)) for name in INPUTS)).hexdigest()


def field_info(editor, path, index, field, bit):
    fields, _ = editor.fields(path, index)
    match = next((item for item in fields if item['name'] == field and item.get('bit', -1) == bit), None)
    if match is None:
        raise ValueError('The performance field changed. Select it again.')
    return match


@lru_cache(maxsize=None)
def capacity(block_path):
    schema = scenario_schema('reach')
    info = schema['blocks'][schema['block']]
    for name in block_path:
        fields = schema['structs'][info['struct']]['fields']
        spec = next(f for f in fields if f['type'] == 'block' and field_name(f['name']) == name)
        info = schema['blocks'][spec['definition']]
    return info['max_count']


def operate(editor, operation):
    action, path, index, *args = operation
    if not isinstance(path, list) or not path or path[0] != BLOCK or index < 0:
        raise ValueError('Choose a row in the scenario’s performance tree.')
    if action == 'POINT':
        editor.point_refs.set(editor, [*path, index], *args)
        return index
    if action == 'TASK_TARGET':
        editor.task_refs.set(editor, (*path, index), *args)
        return index
    if action == 'SCENERY_TARGET':
        from ..scenario_object_identity import ObjectIdentifier
        identity, name = args
        target = ObjectIdentifier.decode(identity) if isinstance(identity, str) else None
        if path[-1] != scenery.ACTION_BLOCK or not isinstance(target, ObjectIdentifier) or not isinstance(name, str) or not name:
            raise ValueError('Choose a named scenery placement for this action.')
        editor.scenery_refs[(*path, index)] = target.encode()
        editor.set(path, index, scenery.FIELD, 'TEXT', name)
        return index
    if action == 'REASSIGN_ROLE':
        target, = args
        if (len(path) != 3 or path[-1] != 'Actors' or type(target) is not int or index == target
                or not (0 <= index < len(editor.block(path)) and 0 <= target < len(editor.block(path)))):
            raise ValueError('Choose a different role in the same performance.')
        references = tuple(editor.role_references(path[1]))
        affected = [(row, field) for row, field in references if field.value == index]
        participants = {row[:-1] for row, field in references if row[-2] == 'Actors' and field.value == target}
        if any(row[:-1] in participants for row, _ in affected):
            raise ValueError('Both roles participate in the same sync action. Edit its participants before reassigning.')
        for _, field in affected:
            field.set(target)
        if affected:
            editor.changed()
        return index
    if action == 'TIMING':
        minimum, maximum = args
        if path[-1] != 'Lines' or type(minimum) is not int or type(maximum) is not int or not 0 <= minimum <= maximum <= 32767:
            raise ValueError('Enter a line sleep range from 0 to 32767 ticks, with minimum no greater than maximum.')
        row = editor.row(path, index)
        for name, duration in zip(SLEEP_FIELDS, (minimum, maximum)):
            if value(row, name) != duration:
                editor.set(path, index, name, 'INT', duration)
        return index
    if action == 'VALUE':
        field, bit, desired = args
        info = field_info(editor, path, index, field, bit)
        key = (*path, index, field)
        if path[-1] == 'tasks' and field in task_refs.FIELDS and key[:-1] in editor.task_refs.edits:
            raise ValueError('Use the objective and task identity choices after assigning a draft target.')
        was_bound = field == scenery.FIELD and editor.scenery_refs.pop(key[:-1], None) is not None
        if info['value'] == desired and key not in editor.point_refs.edits and not was_bound:
            return index
        if (path == [BLOCK] and field in {'name', 'script name', 'global name'} or path[-1] == 'Actors' and field == 'Actor name'):
            optional = field in {'script name', 'global name'}
            if not (optional and desired == '') and (not isinstance(desired, str) or not NAME.fullmatch(desired)):
                raise ValueError('Use letters, numbers, underscores or hyphens for this name.')
        if info['kind'] == 'CHOICE' and desired not in {key for key, _ in info['choices']}:
            raise ValueError('That choice is no longer available.')
        if info['kind'] == 'VECTOR' and len(desired) != len(info['value']):
            raise ValueError('Enter every component of this value.')
        if field == point_refs.SET and path == [BLOCK]:
            editor.point_refs.check_unassigned(editor, [*path, index])
        editor.point_refs.edits.pop(key, None)
        editor.set(path, index, field, info['kind'], desired, bit)
        if path[-1] == 'tasks' and field == 'objective':
            editor.row(path, index).field('task').set(-1)
        return index
    if action == 'TAG':
        editor.palette_tag(path, index, *args)
        return index
    if action not in {'ADD', 'DUPLICATE', 'DELETE', 'UP', 'DOWN'}:
        raise ValueError('Unknown performance editing operation.')
    if action in {'ADD', 'DUPLICATE'} and len(editor.block(path)) >= capacity(tuple(path[::2])):
        raise ValueError(f'Reach’s {path[-1]} list is full.')
    if action == 'ADD' and args:
        position, = args
        if path != [BLOCK] or len(position) != 3 or not all(isfinite(component) for component in position):
            raise ValueError('Choose a performance definition and a finite world position.')
    target = editor.edit(path, index, action)
    if action == 'ADD' and args:
        editor.set(path, target, 'position', 'VECTOR', position)
    if action != 'ADD' and (target != index or action in {'DELETE', 'DUPLICATE'}):
        editor.point_refs.moved(path, index, target, action)
        editor.task_refs.moved(path, index, target, action)
        editor.scenery_refs = point_refs.move_rows(editor.scenery_refs, path, index, target, action)
    return target


def replay(document, edit):
    if edit.revision != revision(document):
        raise ValueError('Performances or their scenario references changed. Reload the performance draft before editing.')
    editor = Document.from_scenario(document)
    editor.point_refs = point_refs.Bindings(point_refs.Table.native(document, edit.point_ids))
    editor.task_refs = task_refs.Bindings(task_refs.Table.native(document, edit.objective_ids))
    editor.scenery_refs = {}
    before = editor.performance_names()
    for operation in json.loads(edit.operations):
        operate(editor, operation)
    editor.validate()
    return editor, before


def guard_names(document, before, after, *, read_dependencies=None):
    removed = {name.casefold() for name in before if name} - {name.casefold() for name in after if name}
    if not removed:
        return
    root = document.tag.root()
    strings = value(root, 'script string data')
    for row in block(root, 'hs syntax datums'):
        at, flags = value(row, 'source_offset'), value(row, 'flags')
        if value(row, 'type') == 11 and flags & 1 and not flags & 20 and 0 <= at < len(strings):
            text = strings[at:].split(b'\0', 1)[0].decode('ascii', errors='replace').strip('"').casefold()
            if text in removed:
                raise ValueError(f'A compiled script still uses {text}. Update and compile its references before changing it.')
    stage_renames(document, dict.fromkeys(removed), reference_type='performance', positions=OPERANDS,
                  read_dependencies=read_dependencies)


def palette_refs(document, palette):
    result = []
    for row in block(document.tag.root(), palette):
        field = next(f for f in row.fields() if f.type_name == 'tag reference')
        reference = document.reference(row, field.name)
        result.append(reference.RelativePathWithExtension if reference else '')
    return tuple(result)


def role_refs(document):
    """Capture exact palette tags before AI and object tools compact indices."""
    root = document.tag.root()
    result = []
    for field, palette in PALETTES:
        paths = palette_refs(document, palette)
        for i, performance in enumerate(block(root, BLOCK)):
            for j, actor in enumerate(block(performance, 'Actors')):
                index = value(actor, field)
                if 0 <= index < len(paths) and paths[index]:
                    result.append((i, j, field, paths[index]))
    return tuple(result)


def prepare(document, edit):
    """Stage the performance tree before shared point and objective remapping."""
    if edit is None or edit.operations == '[]':
        return Staged(0, role_refs(document))
    root = document.tag.root()
    lengths = {palette: len(block(root, palette)) for _, palette in PALETTES}
    editor, before = replay(document, edit)
    guard_names(document, before, editor.performance_names())
    bindings = role_refs(document)
    for palette, length in lengths.items():
        rows = block(root, palette)
        while len(rows) > length:
            rows.delete(len(rows)-1)
    return Staged(editor.revision, bindings, tuple(editor.point_refs.edits.items()), edit.point_ids,
                  tuple(editor.task_refs.edits.items()), edit.objective_draft_ids or edit.objective_ids,
                  tuple(editor.scenery_refs.items()))


def stage_tasks(document, staged, objectives=None):
    if staged is not None and staged.tasks:
        task_refs.resolve(document, staged.tasks, staged.objective_ids, json.loads(objectives.after) if objectives else None)


def finish(document, staged, point_ids=None):
    root = document.tag.root()
    if staged.points:
        table = point_refs.Table.native(document, point_ids if point_ids is not None else staged.point_ids)
        point_refs.finish(Document.from_scenario(document), dict(staged.points), table)
    if staged.scenery:
        scenery.finish(Document.from_scenario(document), staged.scenery)
    palettes = {field: [path.replace('\\', '/').casefold() for path in palette_refs(document, palette)]
                for field, palette in PALETTES}
    blocks = dict(PALETTES)
    count = staged.count
    for performance, actor, field, tag in staged.palettes:
        paths = palettes[field]
        key = tag.replace('\\', '/').casefold()
        selector = block(block(root, BLOCK)[performance], 'Actors')[actor].field(field)
        if key in paths:
            index = paths.index(key)
        else:
            rows = block(root, blocks[field])
            index = rows.add()
            row = rows[index]
            reference = next(f.name for f in row.fields() if f.type_name == 'tag reference')
            document.set_reference(row, reference, tag)
            paths.append(key)
        if selector.value != index:
            selector.set(index)
            count += 1
    return count, revision(document)


def remap_script_points(document, before, mapping):
    """Keep the performance's selected set and its local point selectors together."""
    root = document.tag.root()
    for row in block(root, BLOCK):
        set_field = row.field('Point set')
        old_set = set_field.value
        if not 0 <= old_set < len(before.sets):
            continue
        key = old_set << 16 | 0xffff
        target = mapping.get(key, key)
        label = value(row, 'name')
        if target is None:
            raise ValueError(f'{label} uses this script point set. Reassign it before removing the set.')
        for field in _walk(row):
            if ('block index' not in field.type_name or field.name.casefold() not in {'point', 'debug spawn point', 'attach to point'}
                    or not 0 <= field.value < len(before.sets[old_set].names)):
                continue
            key = old_set << 16 | field.value
            point = mapping.get(key, key)
            if point is None or (point >> 16) != (target >> 16):
                raise ValueError(f'{label} uses this script point. Reassign the point before removing it.')
            if (point & 0xffff) != field.value:
                field.set(point & 0xffff)
        if target >> 16 != old_set:
            set_field.set(target >> 16)
