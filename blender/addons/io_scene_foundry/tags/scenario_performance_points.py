"""Keep Thespian point choices attached to the script-point editor's identities."""
from collections import Counter
from dataclasses import dataclass

from .scenario_ai import block, value


SET = 'Point set'
POINTS = {'point', 'debug spawn point', 'attach to point'}


def selector(name, kind):
    return 'block index' in kind and (name == SET or name.casefold() in POINTS)


@dataclass(frozen=True)
class Table:
    names: tuple
    ids: tuple

    @classmethod
    def native(cls, document, identities=None):
        sections = block(document.tag.root(), 'scripting data')
        rows = block(sections[0], 'point sets') if len(sections) else ()
        sets = tuple((value(row, 'name'), tuple(value(p, 'name') for p in block(row, 'points')))
                     for row in rows)
        if identities is None:
            identities = tuple((name, tuple(f'{name}/{p}' for p in points)) for name, points in sets)
        if len(identities) != len(sets) or any(len(ids) != len(names) for (_, ids), (_, names) in zip(identities, sets)):
            raise ValueError('Script point identities differ from the saved scenario. Reload the script point editor.')
        return cls(sets, identities)

    def identity(self, set_index, point_index=None):
        if 0 <= set_index < len(self.ids):
            sid, points = self.ids[set_index]
            if point_index is None or 0 <= point_index < len(points):
                return (sid, points[point_index] if point_index is not None else None)

    def position(self, ref):
        sid, pid = ref
        places = [i for i, (uid, _) in enumerate(self.ids) if sid == uid]
        if len(places) == 1:
            si = places[0]
            points = self.ids[si][1]
            if pid is None or points.count(pid) == 1:
                return si, points.index(pid) if pid is not None else None

    def name(self, ref):
        at = self.position(ref) if ref else None
        if at is not None:
            si, pi = at
            name, points = self.names[si]
            return name, points[pi] if pi is not None else None

    def choices(self, parent=None):
        if parent is None:
            return [(self.identity(si), name) for si, (name, _) in enumerate(self.names)]
        at = self.position(parent)
        if at is None:
            return []
        si = at[0]
        return [(self.identity(si, pi), name) for pi, name in enumerate(self.names[si][1])]


class Bindings:
    def __init__(self, base):
        self.base = base
        self.edits = {}

    def ref(self, editor, row_path, name):
        target = (*row_path, name)
        if target in self.edits:
            return self.edits[target]
        row = editor.row(row_path[:-1], row_path[-1])
        number = value(row, name)
        if name == SET:
            return self.base.identity(number)
        set_index = value(editor.row(row_path[:1], row_path[1]), SET)
        return self.base.identity(set_index, number) if set_index >= 0 else None

    def set(self, editor, row_path, name, ref):
        row = editor.row(row_path[:-1], row_path[-1])
        field = row.field(name)
        if field is None or not selector(name, field.type_name):
            raise ValueError('Select a script point reference.')
        if ref is not None:
            if (not isinstance(ref, list) or len(ref) != 2 or not isinstance(ref[0], str) or not ref[0]
                    or (ref[1] is not None) != (name != SET) or ref[1] is not None and not isinstance(ref[1], str)):
                raise ValueError('Invalid script point identity.')
            ref = tuple(ref)
            if name != SET:
                parent = self.ref(editor, row_path[:2], SET)
                if parent is None or parent[0] != ref[0]:
                    raise ValueError('This point belongs to a different point set.')
        if self.ref(editor, row_path, name) == ref and (ref is not None or field.value == -1):
            return
        if name == SET:
            self.check_unassigned(editor, row_path)
        target = (*row_path, name)
        if ref is None:
            self.edits.pop(target, None)
        else:
            self.edits[target] = ref
        field.set(-1)
        editor.changed()

    def check_unassigned(self, editor, row_path):
        if (any(key[:2] == tuple(row_path) and key[-1] != SET for key in self.edits)
                or any(selector(field.name, field.type_name) and field.name != SET and field.value >= 0
                       for field in editor._walk(editor.row(row_path[:-1], row_path[-1])))):
            raise ValueError('Clear this performance’s point assignments before changing its point set.')

    def uses(self, editor, performance):
        """The four Reach fields that select a local point in the performance's set."""
        def assigned(path, field, row):
            if (*path, field) in self.edits or value(row, field) >= 0:
                yield path, field, self.ref(editor, path, field)

        root = ('thespian', performance)
        for i, actor in enumerate(editor.block((*root, 'Actors'))):
            yield from assigned((*root, 'Actors', i), 'debug spawn point', actor)
        for i, line in enumerate(editor.block((*root, 'Lines'))):
            for name, field in (('Point interaction', 'point'), ('Sync Actions', 'attach to point'), ('Sounds', 'attach to point')):
                for j, row in enumerate(block(line, name)):
                    yield from assigned((*root, 'Lines', i, name, j), field, row)

    def moved(self, path, previous, index, action):
        self.edits = move_rows(self.edits, path, previous, index, action)


def point_matches(table, uses, target):
    if target is not None and (len(target) != 2 or target[1] is not None or table.position(target) is None):
        raise ValueError('Choose an available point set.')
    names = {}
    if target is not None:
        for ref, name in table.choices(target):
            if name:
                names.setdefault(name.casefold(), []).append(ref)
    source = next((old for _, _, old in uses if old), None)
    counts = Counter(name.casefold() for _, name in table.choices((source[0], None)) if name) if source else {}
    matches, missing = [], []
    for path, field, old in uses:
        source = table.name(old)
        name = source[1] if source else ''
        candidates = names.get(name.casefold(), ()) if name and counts.get(name.casefold()) == 1 else ()
        if len(candidates) == 1 and table.position(candidates[0]) is not None:
            matches.append((path, field, candidates[0]))
        else:
            missing.append(name or 'Unavailable point')
    return matches, missing


def move_rows(edits, path, previous, index, action):
    start = len(path)
    match = tuple(path)
    result = {}
    for key, ref in edits.items():
        if key[:start] != match:
            result[key] = ref
            continue
        slot, tail = key[start], key[start+1:]
        if action == 'DELETE':
            if slot != previous:
                result[(*match, slot - (slot > previous), *tail)] = ref
        elif action == 'DUPLICATE':
            result[(*match, slot + (slot >= index), *tail)] = ref
            if slot == previous:
                result[(*match, index, *tail)] = ref
        else:
            target = index if slot == previous else previous if slot == index else slot
            result[(*match, target, *tail)] = ref
    return result


def finish(editor, bindings, table):
    for key, ref in bindings.items():
        at = table.position(ref)
        if at is None:
            name = value(editor.row([key[0]], key[1]), 'name')
            raise ValueError(f'{name} uses a removed script point or point set. Reassign it before saving.')
        si, pi = at
        row = editor.row(key[:-2], key[-2])
        row.field(key[-1]).set(si if pi is None else pi)
