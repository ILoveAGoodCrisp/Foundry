"""Edit Reach jump and climb hints without replacing other hint blocks."""
from collections import Counter
from dataclasses import dataclass
from hashlib import sha256
from math import isfinite

from .backend import read_only_tags
from .scenario import ScenarioDocument
from .scenario_ai import authoring_restriction, block, value
from .scenario_markers import scenario_schema
from .scenario_navigation import NEW_POINT, set_position, vector
from .scenario_resources import _copy_struct, _fingerprint


HINTS = 'ai user hint data'
QUADS = 'parallelogram geometry'
JUMPS = 'jump hints'
LINES = 'line segment geometry'
CLIMBS = 'climb hints'
AUTHORED = ((LINES, 0, 36), (QUADS, 12, 72), (JUMPS, 24, 8), (CLIMBS, 36, 8))


def options(name):
    return tuple(scenario_schema('reach')['enums_flags'][name]['options'])


@dataclass(frozen=True)
class Hint:
    points: tuple
    bsps: tuple
    height: str
    bidirectional: bool
    controls: tuple = ()
    kind: str = 'JUMP'


@dataclass(frozen=True)
class Catalog:
    revision: str
    bsps: tuple
    hints: dict
    skipped: int
    restriction: str
    unsupported: tuple = ()


@dataclass(frozen=True)
class Edit:
    revision: str
    changed: dict
    removed: tuple


@dataclass(frozen=True)
class Saved:
    catalog: Catalog
    indices: dict
    count: int
    connections: bool = False
    navigation_revision: str = ''
    graph_revision: str = ''


def revision(document):
    """Guard jump/line dependants independently of the sibling air editor.

    Giant rails and wells share geometry indices, so they remain protected.
    An air-only group with empty jump dependants is equivalent to no group.
    """
    root=document.tag.root();digest=sha256(_fingerprint(root.field('structure bsps')))
    guarded=(*[name for name,_,_ in AUTHORED],'well hints','cookie cutters','giant hints','flood hints')
    for i,group in enumerate(block(root,HINTS)):
        for name in guarded:
            field=group.field(name)
            if field is not None and len(field.as_block()):
                digest.update(i.to_bytes(4,'little')+name.encode()+_fingerprint(field))
    return digest.hexdigest()


def matches_revision(document,expected):
    if revision(document)==expected:return True
    # Accept unchanged drafts saved by the earlier shared-block revision scheme.
    root=document.tag.root()
    return sha256(_fingerprint(root.field(HINTS))+_fingerprint(root.field('structure bsps'))).hexdigest()==expected


def catalog(document):
    root = document.tag.root()
    groups = block(root, HINTS)
    bsp_names = []
    for index, row in enumerate(block(root, 'structure bsps')):
        ref = document.reference(row, 'structure bsp') or document.reference(row, 'local structure bsp')
        bsp_names.append(ref.ShortName if ref else f'BSP {index}')
    stamp = revision(document)
    restriction = authoring_restriction(document)
    hints, skipped, unsupported = {}, 0, set()
    for group in groups:
        quads = block(group, QUADS)
        for index, row in enumerate(block(group, JUMPS)):
            geometry = value(row, 'geometry index')
            if not 0 <= geometry < len(quads):
                skipped += 1
                unsupported.add('JUMP')
                continue
            quad = quads[geometry]
            bsps = tuple(value(quad, f'structure bsp {i}') for i in range(4))
            points = tuple(tuple(value(quad, f'Point {i}').to_array()) for i in range(4))
            if (any(value(quad, f'reference frame {i}') != -1 for i in range(4))
                    or any(not 0 <= bsp < len(bsp_names) for bsp in bsps)
                    or bsps[0] != bsps[1] or bsps[2] != bsps[3]
                    or not all(isfinite(v) for point in points for v in point)):
                skipped += 1
                unsupported.add('JUMP')
                continue
            hints[str(index)] = Hint(points, (bsps[0], bsps[2]), value(row, 'force jump height'),
                                     row.field('Flags').get_flag('bidirectional'), tuple(value(row, 'control flags')))
        lines = block(group, LINES)
        for index, row in enumerate(block(group, CLIMBS)):
            geometry = value(row, 'geometry index')
            if not 0 <= geometry < len(lines):
                skipped += 1
                unsupported.add('CLIMB')
                continue
            line = lines[geometry]
            bsps = tuple(value(line, f'structure bsp {i}') for i in range(2))
            points = tuple(tuple(value(line, f'Point {i}').to_array()) for i in range(2))
            if (any(value(line, f'reference frame {i}') != -1 for i in range(2))
                    or any(not 0 <= bsp < len(bsp_names) for bsp in bsps)
                    or not all(isfinite(v) for point in points for v in point)):
                skipped += 1
                unsupported.add('CLIMB')
                continue
            hints[f'climb:{index}'] = Hint(points, bsps, value(row, 'force hoist height'),
                row.field('Flags').get_flag('bidirectional'), (), 'CLIMB')
    if len(groups) > 1:
        restriction = 'This scenario has multiple AI user hint blocks.'
    return Catalog(stamp, tuple(bsp_names), hints, skipped, restriction, tuple(sorted(unsupported)))


def read(path, root):
    with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as document:
        return catalog(document)


def validated_points(points, kind='JUMP'):
    if kind == 'CLIMB':
        start, end = (tuple(vector(point)) for point in points)
        if sum((end[i]-start[i])**2 for i in (0, 1)) < 1e-10 or end[2] <= start[2]:
            raise ValueError('Climb end must be above the start, with horizontal separation toward the ledge.')
        return start, end
    p0, p1, p2, p3 = (tuple(vector(point)) for point in points)

    def normal(a, b, c):
        x, y, z = (b[i] - a[i] for i in range(3))
        u, v, w = (c[i] - a[i] for i in range(3))
        return y * w - z * v, z * u - x * w, x * v - y * u

    normals = normal(p0, p1, p2), normal(p1, p3, p2)
    if sum(a * b for a, b in zip(*normals)) <= 1e-10:
        raise ValueError('Jump hint edges must form a quad without crossing or collapsing.')
    return p0, p1, p2, p3


def write_geometry(quad, hint):
    for index, point in enumerate(hint.points):
        set_position(quad, f'Point {index}', point)
        quad.field(f'reference frame {index}').set(-1)
        quad.field(f'structure bsp {index}').set(hint.bsps[index if hint.kind == 'CLIMB' else index // 2])


def remove_rows(jumps, quads, removed):
    orphaned = {value(jumps[i], 'geometry index') for i in removed}
    for index in sorted(removed, reverse=True):
        jumps.delete(index)
    used = {value(row, 'geometry index') for row in jumps}
    for index in sorted(orphaned - used, reverse=True):
        quads.delete(index)
        for row in jumps:
            field = row.field('geometry index')
            if field.value > index:
                field.set(field.value - 1)


def label(key, hint):
    return f"{'Climb' if hint.kind == 'CLIMB' else 'Jump'} Hint {int(key.split(':')[-1]) + 1}" if not NEW_POINT(key) else f"New {hint.kind.title()} Hint"


def stage(document, edit):
    if edit is None or not (edit.changed or edit.removed): return None
    before = catalog(document)
    if before.revision != edit.revision and not matches_revision(document,edit.revision):
        raise ValueError('Navigation hints or BSP references changed on disk. Reload the hints before saving.')
    if before.restriction: raise ValueError(before.restriction)
    if (len(set(edit.removed)) != len(edit.removed) or set(edit.removed) - before.hints.keys()
            or set(edit.removed) & edit.changed.keys()):
        raise ValueError('Only editable navigation hints can be deleted.')
    for key, hint in edit.changed.items():
        old = before.hints.get(key)
        if (hint.kind not in {'JUMP', 'CLIMB'} or (old and hint.kind != old.kind)
                or old is None and not NEW_POINT(key) or len(hint.bsps) != 2
                or any(type(bsp) is not int or not 0 <= bsp < len(before.bsps) for bsp in hint.bsps)
                or hint.height not in options('forced_hoist_height_enum' if hint.kind == 'CLIMB' else 'global_ai_jump_height_enum')
                or set(hint.controls) - (set(options('jump_flags')) if hint.kind == 'JUMP' else set())
                or type(hint.bidirectional) is not bool):
            raise ValueError('Invalid navigation hint or BSP selection.')
        if old is None or hint.points != old.points: validated_points(hint.points, hint.kind)
    groups = block(document.tag.root(), HINTS)
    group = groups[0] if len(groups) else groups[groups.add()]
    indices = {}
    definitions = scenario_schema('reach')['blocks']
    for kind, name, geometry_name, row_def, geo_def, prefix in (
            ('JUMP', JUMPS, QUADS, 'user_hint_jump_block', 'user_hint_parallelogram_block', ''),
            ('CLIMB', CLIMBS, LINES, 'user_hint_climb_block', 'user_hint_line_segment_block', 'climb:')):
        rows, geometry = block(group, name), block(group, geometry_name)
        removed = {int(k.split(':')[-1]) for k in edit.removed if before.hints[k].kind == kind}
        kept = [prefix+str(i) for i in range(len(rows)) if i not in removed]
        indices.update({key: prefix+str(i) for i, key in enumerate(kept)})
        if kind == 'JUMP': remove_rows(rows, geometry, removed)
        else:
            # Giant rails also reference line geometry. Keep their indices
            # stable and reuse unreferenced line slots instead of compacting.
            for index in sorted(removed, reverse=True): rows.delete(index)
        counts = Counter(value(row, 'geometry index') for row in rows)
        if kind == 'CLIMB':
            counts.update(value(rail, 'geometry index') for giant in block(group, 'giant hints')
                          for rail in block(giant, 'giant rail hints'))
        for key, hint in edit.changed.items():
            if hint.kind != kind: continue
            old = before.hints.get(key)
            if old == hint: continue
            if old is None:
                if len(rows) >= definitions[row_def]['max_count']: raise ValueError('Scenario hint limit reached.')
                index = rows.add(); indices[key] = prefix+str(index)
            else: index = int(indices[key].split(':')[-1])
            row = rows[index]
            if old is None or hint.points != old.points or hint.bsps != old.bsps:
                field = row.field('geometry index'); original = field.value
                if old is None or counts[original] > 1:
                    free = next((i for i in range(len(geometry)) if not counts[i]), None) if kind == 'CLIMB' else None
                    if free is None:
                        if len(geometry) >= definitions[geo_def]['max_count']: raise ValueError('Scenario hint geometry limit reached.')
                        free = geometry.add()
                    field.set(free)
                    if old is not None:
                        _copy_struct(geometry[original], geometry[free]); counts[original] -= 1
                    counts[free] += 1
                write_geometry(geometry[field.value], hint)
            row.field('Flags').set_flag('bidirectional', hint.bidirectional)
            row.field('force hoist height' if kind == 'CLIMB' else 'force jump height').set(hint.height)
            if kind == 'JUMP':
                for name in options('jump_flags'): row.field('control flags').set_flag(name, name in hint.controls)
    count = len(edit.removed) + sum(before.hints.get(key) != hint for key, hint in edit.changed.items())
    return Saved(catalog(document), indices, count) if count else None
