"""Edit Reach jump and climb hints without replacing other hint blocks."""
from collections import Counter
from dataclasses import dataclass, replace
from hashlib import sha256
from math import dist, isfinite

from .backend import read_only_tags
from .scenario import ScenarioDocument
from .scenario_ai import authoring_restriction, block, value
from .scenario_markers import scenario_schema
from .scenario_navigation import NEW_POINT, set_position, vector
from .scenario_resources import _copy_struct, _fingerprint
from . import scenario_reference_frames


HINTS = 'ai user hint data'
QUADS = 'parallelogram geometry'
JUMPS = 'jump hints'
LINES = 'line segment geometry'
CLIMBS = 'climb hints'
GIANTS = 'giant hints'
RAILS = 'giant rail hints'
AUTHORED = ((LINES, 0, 36), (QUADS, 12, 72), (JUMPS, 24, 8), (CLIMBS, 36, 8))
LABELS = {'JUMP': 'Jump Hint', 'CLIMB': 'Climb Hint', 'RAIL': 'Giant Rail'}
FORMATS = (
    ('JUMP', 'user_hint_jump_block', 'user_hint_parallelogram_block', ''),
    ('CLIMB', 'user_hint_climb_block', 'user_hint_line_segment_block', 'climb:'),
    ('RAIL', 'user_hint_giant_rail_block', 'user_hint_line_segment_block', 'rail:'),
)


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
    references: tuple = ()
    bindings: tuple = ()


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


def rail_rows(group, *, create=False):
    giants = block(group, GIANTS)
    if len(giants) > 1:
        raise ValueError('This scenario has multiple giant hint groups.')
    if not len(giants) and not create:
        return ()
    return block(giants[0] if len(giants) else giants[giants.add()], RAILS)


def read_lines(group, kind, rows, table, bsp_count):
    lines = block(group, LINES)
    for index, row in enumerate(rows):
        geometry = value(row, 'geometry index')
        if not 0 <= geometry < len(lines):
            yield index, None
            continue
        line = lines[geometry]
        bsps = tuple(value(line, f'structure bsp {i}') for i in range(2))
        points = tuple(tuple(value(line, f'Point {i}').to_array()) for i in range(2))
        refs = tuple(value(line, f'reference frame {i}') for i in range(2))
        attached = any(i != -1 for i in refs)
        if (any(not -1 <= i < len(table) for i in refs)
                or any(not (-1 if attached else 0) <= bsp < bsp_count for bsp in bsps)
                or not all(isfinite(v) for point in points for v in point)):
            yield index, None
            continue
        rail = kind == 'RAIL'
        flags = (line if rail else row).field('Flags')
        yield index, Hint(points, bsps, '' if rail else value(row, 'force hoist height'),
                         flags.get_flag('bidirectional'), ('closed',) if rail and flags.get_flag('closed') else (),
                         kind, refs if attached else (),
                         tuple(scenario_reference_frames.identity(table, i) for i in refs) if attached else ())


def catalog(document):
    root = document.tag.root()
    groups = block(root, HINTS)
    frames = scenario_reference_frames.catalog(document)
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
            refs = tuple(value(quad, f'reference frame {i}') for i in range(4))
            attached = any(i != -1 for i in refs)
            if (any(not -1 <= i < len(frames) for i in refs)
                    or any(not (-1 if attached else 0) <= bsp < len(bsp_names) for bsp in bsps)
                    or bsps[0] != bsps[1] or bsps[2] != bsps[3]
                    or not all(isfinite(v) for point in points for v in point)):
                skipped += 1
                unsupported.add('JUMP')
                continue
            if attached:
                unsupported.add('JUMP')
            hints[str(index)] = Hint(points, (bsps[0], bsps[2]), value(row, 'force jump height'),
                                     row.field('Flags').get_flag('bidirectional'), tuple(value(row, 'control flags')),
                                     references=refs if attached else (),
                                     bindings=tuple(scenario_reference_frames.identity(frames, i) for i in refs) if attached else ())
        for kind, rows in (('CLIMB', block(group, CLIMBS)), ('RAIL', rail_rows(group))):
            for index, hint in read_lines(group, kind, rows, frames, len(bsp_names)):
                if hint is None:
                    skipped += 1
                    unsupported.add(kind)
                    continue
                if hint.references:
                    unsupported.add(kind)
                hints[f'{kind.lower()}:{index}'] = hint
    if len(groups) > 1:
        restriction = 'This scenario has multiple AI user hint blocks.'
    return Catalog(stamp, tuple(bsp_names), hints, skipped, restriction, tuple(sorted(unsupported)))


def read(path, root):
    with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as document:
        return catalog(document)


def validated_points(points, kind='JUMP'):
    if kind == 'RAIL':
        start, end = (tuple(vector(point)) for point in points)
        if dist(start, end) < .00001:
            raise ValueError('A giant rail needs two distinct endpoints.')
        return start, end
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
        quad.field(f'reference frame {index}').set(hint.references[index] if hint.references else -1)
        quad.field(f'structure bsp {index}').set(hint.bsps[index // 2 if hint.kind == 'JUMP' else index])
    if hint.kind == 'RAIL':
        flags = quad.field('Flags')
        flags.set_flag('bidirectional', hint.bidirectional)
        flags.set_flag('closed', 'closed' in hint.controls)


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
    name = LABELS[hint.kind]
    return f'New {name}' if NEW_POINT(key) else f"{name} {int(key.split(':')[-1]) + 1}"


def build_required(hint):
    return bool(hint.references) or hint.kind == 'RAIL'


def needs_build(before, edit):
    return any(build_required(before[key]) for key in (*edit.removed, *edit.changed) if key in before) or any(
        build_required(hint) for hint in edit.changed.values())


def draft_frames(edit):
    if edit is not None:
        for hint in edit.changed.values():
            for index, binding in zip(hint.references, hint.bindings):
                frame = scenario_reference_frames.draft_frame(index)
                if frame is not None:
                    if binding != frame.pack().hex():
                        raise ValueError('The hint’s draft frame differs from its object node. Choose its frame again.')
                    yield frame


def bound_frames(edit, table):
    """Keep frames that a combined edit will start using after the shared table is staged."""
    if edit is not None:
        for hint in edit.changed.values():
            for index, binding in zip(hint.references, hint.bindings):
                if binding and scenario_reference_frames.identity(table, index) == binding:
                    yield table[index]


def stage(document, edit):
    if edit is None or not (edit.changed or edit.removed): return None
    before = catalog(document)
    if before.revision != edit.revision and not matches_revision(document,edit.revision):
        raise ValueError('Navigation hints or BSP references changed on disk. Reload the hints before saving.')
    if before.restriction: raise ValueError(before.restriction)
    if (len(set(edit.removed)) != len(edit.removed) or set(edit.removed) - before.hints.keys()
            or set(edit.removed) & edit.changed.keys()):
        raise ValueError('Only editable navigation hints can be deleted.')
    frame_table = scenario_reference_frames.catalog(document)
    pending = set(draft_frames(edit))
    additions = tuple(sorted(pending.difference(frame_table), key=scenario_reference_frames.draft_selector))
    changed = {}
    for key, hint in edit.changed.items():
        old = before.hints.get(key)
        heights = (options('global_ai_jump_height_enum') if hint.kind == 'JUMP'
                   else options('forced_hoist_height_enum') if hint.kind == 'CLIMB' else ('',))
        controls = options('jump_flags') if hint.kind == 'JUMP' else ('closed',) if hint.kind == 'RAIL' else ()
        if (hint.kind not in LABELS or (old and hint.kind != old.kind)
                or old is None and not NEW_POINT(key) or len(hint.bsps) != 2
                or any(type(bsp) is not int or not (-1 if hint.references else 0) <= bsp < len(before.bsps) for bsp in hint.bsps)
                or hint.height not in heights or set(hint.controls) - set(controls)
                or type(hint.bidirectional) is not bool):
            raise ValueError('Invalid navigation hint or BSP selection.')
        if hint.references:
            size = 4 if hint.kind == 'JUMP' else 2
            if (len(hint.points) != size or len(hint.references) != size or len(hint.bindings) != size
                    or not any(i >= 0 for i in hint.references)
                    or any(type(i) is not int or i < -1 for i in hint.references)):
                raise ValueError('The navigation hint reference frame changed. Reload the hint.')
            indices = []
            for index, binding in zip(hint.references, hint.bindings):
                if frame := scenario_reference_frames.draft_frame(index):
                    index = (frame_table + additions).index(frame)
                elif (index >= 0 and not binding) or scenario_reference_frames.identity(frame_table, index) != binding:
                    raise ValueError('The navigation hint reference frame changed. Reload the hint.')
                indices.append(index)
            for p in hint.points:
                vector(p)
            hint = replace(hint, references=tuple(indices))
        elif old is None or hint.points != old.points or old.references:
            validated_points(hint.points, hint.kind)
        changed[key] = hint
    if pending:
        scenario_reference_frames.validate_placement_nodes(document, pending)
    if additions:
        scenario_reference_frames.write_tail(document, frame_table, frame_table + additions)
    groups = block(document.tag.root(), HINTS)
    group = groups[0] if len(groups) else groups[groups.add()]
    indices = {}
    definitions = scenario_schema('reach')['blocks']
    rows_by_kind = {'JUMP': block(group, JUMPS), 'CLIMB': block(group, CLIMBS),
                    'RAIL': rail_rows(group, create=any(h.kind == 'RAIL' for h in changed.values()))}
    quads, lines = block(group, QUADS), block(group, LINES)
    retired_lines = set()
    for kind, _, _, prefix in FORMATS:
        rows = rows_by_kind[kind]
        removed = {int(k.split(':')[-1]) for k in edit.removed if before.hints[k].kind == kind}
        kept = [prefix+str(i) for i in range(len(rows)) if i not in removed]
        indices.update({key: prefix+str(i) for i, key in enumerate(kept)})
        if kind == 'JUMP':
            remove_rows(rows, quads, removed)
        else:
            # Climb hints and giant rails share the line table.
            retired_lines.update(value(rows[index], 'geometry index') for index in removed)
            for index in sorted(removed, reverse=True): rows.delete(index)
    line_uses = Counter(value(row, 'geometry index') for kind in ('CLIMB', 'RAIL') for row in rows_by_kind[kind])
    for kind, row_def, geo_def, prefix in FORMATS:
        rows = rows_by_kind[kind]
        geometry, counts = (quads, Counter(value(row, 'geometry index') for row in rows)) if kind == 'JUMP' else (lines, line_uses)
        rail = kind == 'RAIL'
        for key, hint in changed.items():
            if hint.kind != kind: continue
            old = before.hints.get(key)
            if old == hint: continue
            if old is None:
                if len(rows) >= definitions[row_def]['max_count']: raise ValueError('Scenario hint limit reached.')
                index = rows.add(); indices[key] = prefix+str(index)
            else: index = int(indices[key].split(':')[-1])
            row = rows[index]
            if (old is None or hint.points != old.points or hint.bsps != old.bsps or hint.references != old.references
                    or rail and (hint.bidirectional != old.bidirectional or hint.controls != old.controls)):
                field = row.field('geometry index'); original = field.value
                if old is None or counts[original] > 1:
                    free = next((i for i in range(len(geometry)) if not counts[i]), None) if kind != 'JUMP' else None
                    if free is None:
                        if len(geometry) >= definitions[geo_def]['max_count']: raise ValueError('Scenario hint geometry limit reached.')
                        free = geometry.add()
                    field.set(free)
                    if old is not None:
                        _copy_struct(geometry[original], geometry[free]); counts[original] -= 1
                    elif kind == 'CLIMB':
                        flags = geometry[free].field('Flags')
                        flags.set_flag('bidirectional', False)
                        flags.set_flag('closed', False)
                    counts[free] += 1
                write_geometry(geometry[field.value], hint)
            if not rail:
                row.field('Flags').set_flag('bidirectional', hint.bidirectional)
                row.field('force hoist height' if kind == 'CLIMB' else 'force jump height').set(hint.height)
            if kind == 'JUMP':
                for name in options('jump_flags'): row.field('control flags').set_flag(name, name in hint.controls)
    for index in retired_lines:
        if not line_uses[index]:
            # Keep the reusable slot but release its object-node dependencies.
            for endpoint in range(2):
                lines[index].field(f'reference frame {endpoint}').set(-1)
    count = len(edit.removed) + sum(before.hints.get(key) != hint for key, hint in changed.items())
    return Saved(catalog(document), indices, count) if count else None
