"""Reach command-script points with stable identities and preserved references."""
from dataclasses import dataclass, replace
from hashlib import sha256
from math import isfinite
import re
import struct

from .backend import read_only_tags
from .scenario import ScenarioDocument
from .scenario_ai import authoring_restriction, block, value
from .scenario_navigation import f32, set_position, vector
from . import scenario_reference_frames as reference_frames
from .scenario_resources import _fingerprint

DATA = 'scripting data'
MAX_SETS, MAX_POINTS = 200, 32
MANUAL_FRAME = 1  # point_set_flags: manual reference frame


@dataclass(frozen=True)
class PointSet:
    name: str
    names: tuple
    bsp: int = -1
    frame: int = -1
    flags: int = 0
    folder: int = -1


@dataclass(frozen=True)
class Pose:
    position: tuple
    facing: tuple
    bsp: int


@dataclass(frozen=True)
class Point:
    key: str
    set_name: str
    name: str
    pose: Pose
    restriction: str = ''
    reference: int = -1


@dataclass(frozen=True)
class Catalog:
    revision: str
    points: dict
    bsps: tuple
    restriction: str
    sets: tuple = ()
    identities: tuple | None = None
    frames: tuple = ()


@dataclass(frozen=True)
class Edit:
    revision: str
    changed: dict
    sets: tuple | None = None
    identities: tuple | None = None
    base_identities: tuple | None = None
    references: dict | None = None
    frame_layout: tuple | None = None
    base_frames: tuple | None = None


@dataclass(frozen=True)
class Saved:
    catalog: Catalog
    count: int
    source_files: tuple = ()


def rows(document):
    groups = block(document.tag.root(), DATA)
    if len(groups) > 1:
        raise ValueError('This scenario has multiple command-script data blocks.')
    return block(groups[0], 'point sets') if groups else ()


def validate_reference(frames, selector, manual):
    if selector == manual == -1:
        return
    if not 0 <= selector < len(frames) or manual not in (-1, selector):
        raise ValueError('The point and set do not identify the same frame.')
    frames[selector].validate()


def same_used_frames(before, after):
    """Compare the definitions addressed by the script editor's own selectors."""
    used = {item.frame for item in before.sets if item.frame >= 0}
    used.update(point.reference for point in before.points.values() if point.reference >= 0 and not point.restriction)
    def definition(catalog, i):
        return catalog.frames[i] if i < len(catalog.frames) else None
    return all(definition(before, i) == definition(after, i) for i in used)


def acknowledge_frame_append(document, observed, table):
    """Advance an open, clean editor when another family appended shared frames."""
    if len(table) <= len(observed.frames) or table[:len(observed.frames)] != observed.frames:
        return None
    # The staged document already contains the new frames. Check its on-disk
    # preimage before acknowledging a revision that also guards script data.
    with ScenarioDocument(document.system_path, tags_root=document.tags_root, game='reach', must_exist=True) as original:
        before = catalog(original)
    if before.revision != observed.revision or before.frames != observed.frames:
        return None
    after = catalog(document)
    if (after.sets, after.points, after.bsps) != (before.sets, before.points, before.bsps):
        return None
    return Saved(replace(after, identities=identities(observed)), 0)


def catalog(document):
    root = document.tag.root()
    points = {}
    bsps = []
    for i, row in enumerate(block(root, 'structure bsps')):
        ref = document.reference(row, 'structure bsp') or document.reference(row, 'local structure bsp')
        bsps.append(ref.ShortName if ref else f'BSP {i}')
    sets = []
    frames = reference_frames.catalog(document)
    for si, point_set in enumerate(rows(document)):
        item = PointSet(value(point_set, 'name'), tuple(value(p, 'name') for p in block(point_set, 'points')),
                        value(point_set, 'bsp index'), value(point_set, 'manual reference frame'),
                        struct.unpack_from('<I', point_set.raw, 48)[0], value(point_set, 'editor folder'))
        sets.append(item)
        for pi, row in enumerate(block(point_set, 'points')):
            facing = value(row, 'facing direction')
            pose = Pose(tuple(value(row, 'position').to_array()), (facing.yaw, facing.pitch), value(row, 'structure bsp'))
            selector = value(row, 'reference frame')
            restriction = ''
            try:
                validate_reference(frames, selector, item.frame)
            except ValueError:
                restriction = 'This script point has an unresolved reference frame.'
            if not all(isfinite(v) for v in (*pose.position, *pose.facing)):
                restriction = 'This script point has invalid coordinates.'
            key = f'{si}:{pi}'
            points[key] = Point(key, item.name, value(row, 'name'), pose, restriction, selector)
    fields = (DATA, 'structure bsps', 'hs syntax datums', 'source files')
    if (any(item.frame >= 0 for item in sets)
            or any(point.reference >= 0 and not point.restriction for point in points.values())):
        fields += (reference_frames.BLOCK,)
    revision = sha256(b''.join(_fingerprint(root.field(name)) for name in fields)).hexdigest()
    return Catalog(revision, points, tuple(bsps), authoring_restriction(document), tuple(sets), frames=frames)


def valid_name(name):
    if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,30}', name):
        raise ValueError('Use a name of up to 31 letters, digits or underscores, starting with a letter or underscore.')
    return name


def identities(catalog):
    return catalog.identities if catalog.identities is not None else tuple(
        (s.name, tuple(f'{s.name}/{n}' for n in s.names)) for s in catalog.sets)


def with_identities(catalog, ids):
    if ids is None: return catalog
    if len(ids) != len(catalog.sets) or any(len(p) != len(s.names) for (_, p), s in zip(ids, catalog.sets)):
        raise ValueError('Script point identities do not match their layout.')
    values = [v for s, points in ids for v in (s, *points)]
    if any(not isinstance(v, str) or not v for v in values) or len(values) != len(set(values)):
        raise ValueError('Script point identities must be unique.')
    return replace(catalog, identities=ids)


def remapping(before, after):
    """Native numeric references follow identities, including whole-set references."""
    dest = {}
    for si, (sid, points) in enumerate(identities(after)):
        dest[sid] = (si << 16) | 0xffff
        dest.update((pid, (si << 16) | pi) for pi, pid in enumerate(points))
    result = {}
    for si, (sid, points) in enumerate(identities(before)):
        result[(si << 16) | 0xffff] = dest.get(sid)
        result.update(((si << 16) | pi, dest.get(pid)) for pi, pid in enumerate(points))
    return result


def source_key(before, after, key):
    si, pi = map(int, key.split(':'))
    pid = identities(after)[si][1][pi]
    for old_si, (_, points) in enumerate(identities(before)):
        if pid in points: return f'{old_si}:{points.index(pid)}'
    return None


def reference_target(sets, data):
    si, pi = (data >> 16) & 0xffff, data & 0xffff
    if si >= len(sets): return None
    item = sets[si]
    if pi == 0xffff: return (item.name, None)
    return (item.name, item.names[pi]) if pi < len(item.names) else None


def reference_preserved(before, after, data):
    return reference_target(before, data) == reference_target(after, data)


def removes_targets(before, after):
    return any(si >= len(after) or item.name != after[si].name or
               item.names != after[si].names[:len(item.names)] for si, item in enumerate(before))


def remapped_reference(before, mapping, data):
    target = mapping.get(data, data)
    if target is None:
        name = reference_target(before, data)
        label = '/'.join(n for n in name if n is not None) if name else str(data)
        raise ValueError(f'A compiled script references {label}. Update and compile its scripts separately before deleting it.')
    # Whole-set operands can feed ai_point_set_get_point with a numeric index.
    # Without changing/compiling that expression we cannot safely compact its points.
    si, pi = data >> 16, data & 0xffff
    if pi == 0xffff and si < len(before):
        new_si = target >> 16
        if any(mapping.get((si << 16) | i) != ((new_si << 16) | i) for i in range(len(before[si].names))):
            raise ValueError(f'A whole-set script reference can index points in {before[si].name}. Update and compile that script before deleting its points.')
    return target


def check_references(document, before, after, mapping=None):
    if before == after and (mapping is None or all(k == v for k, v in mapping.items())): return
    removing = removes_targets(before, after) if mapping is None else any(k != v for k, v in mapping.items())
    if removing and any(value(row, 'type') == 'point_reference' for row in block(document.tag.root(), 'globals')):
        raise ValueError('Point-reference globals can retain removed targets. Set removal is unavailable while this scenario declares them.')
    for row in block(document.tag.root(), 'hs syntax datums'):
        flags = value(row, 'flags')
        if value(row, 'type') == 30 and flags & 1:
            if flags & (4 | 16):
                if removing: raise ValueError('Point-reference variables can retain removed targets. Update their scripts before removing sets.')
                continue
            data = value(row, 'data') & 0xffffffff
            if mapping is not None:
                remapped_reference(before, mapping, data)
            elif not reference_preserved(before, after, data):
                raise ValueError('A compiled script references a point set being removed or replaced. Update and compile its scripts separately first.')


def desired(edit, baseline):
    """Resolve a sparse pose edit and optional complete set layout."""
    baseline = with_identities(baseline, edit.base_identities)
    frames = baseline.frames if edit.frame_layout is None else edit.frame_layout
    if edit.frame_layout is not None:
        reference_frames.validate_tail(baseline.frames, frames)
    sets = baseline.sets if edit.sets is None else edit.sets
    target = with_identities(replace(baseline, sets=sets, identities=None), edit.identities)
    if edit.identities is None and edit.sets is None: target = baseline
    references = dict(edit.references or {})
    reframed = {}
    if edit.sets is None:
        points = dict(baseline.points)
    else:
        if len(sets) > MAX_SETS: raise ValueError('Reach supports at most 200 script point sets.')
        if len({s.name.casefold() for s in sets}) != len(sets):
            raise ValueError('Script point set names must be unique.')
        points = {}
        for si, item in enumerate(sets):
            sid = identities(target)[si][0]
            old_si = next((i for i, (uid, _) in enumerate(identities(baseline)) if uid == sid), -1)
            old = baseline.sets[old_si] if old_si >= 0 else None
            if item != old:
                valid_name(item.name)
                if old is None or (item.frame, item.flags & MANUAL_FRAME) != (old.frame, old.flags & MANUAL_FRAME):
                    if bool(item.flags & MANUAL_FRAME) != (item.frame >= 0):
                        raise ValueError('The point set’s manual frame and flag must agree.')
                    validate_reference(frames, item.frame, item.frame)
                    if item.frame >= 0:
                        reframed.update((f'{si}:{pi}', item.frame) for pi in range(len(item.names)))
                if not -1 <= item.bsp < len(baseline.bsps): raise ValueError('Choose an available BSP for the point set.')
                if not 0 <= item.flags <= 0xffffffff or not -1 <= item.folder <= 32767:
                    raise ValueError('Invalid point-set metadata.')
                for name in item.names: valid_name(name)
                if len({n.casefold() for n in item.names}) != len(item.names): raise ValueError('Point names must be unique within their set.')
                if len(item.names) > MAX_POINTS: raise ValueError('Reach supports at most 32 points in each set.')
            for pi, name in enumerate(item.names):
                key = f'{si}:{pi}'
                origin = source_key(baseline, target, key)
                previous = baseline.points.get(origin)
                if previous:
                    points[key] = replace(previous, key=key, set_name=item.name, name=name)
                else:
                    if key not in edit.changed: raise ValueError('A new script point is missing its position.')
                    points[key] = Point(key, item.name, name, validated(edit.changed[key], len(baseline.bsps)))
                    if item.frame >= 0 and key not in references:
                        raise ValueError('A new script point in this set requires its manual reference frame.')
    for key, (reference, frame) in references.items():
        p = points.get(key)
        if p is None or p.restriction or key not in edit.changed or p.reference == reference:
            raise ValueError('An existing script point must retain its reference frame until its coordinates are converted.')
        point_set = sets[int(key.split(':')[0])]
        validate_reference(frames, reference, point_set.frame)
        if reference >= 0 and frames[reference] != frame:
            raise ValueError('This script point’s reference frame changed. Reload the script point editor.')
        points[key] = replace(p, reference=reference)
    if any(points[key].restriction or points[key].reference != index for key, index in reframed.items()):
        raise ValueError('Convert every point in the set to its new manual reference frame.')
    for key, pose in edit.changed.items():
        if key not in points: raise ValueError('Script point identities changed. Reload the script points.')
        p = points[key]
        if p.restriction: raise ValueError(p.restriction)
        if p.reference >= 0 and pose.bsp != p.pose.bsp:
            raise ValueError('Frame-attached script points retain their structure BSP.')
        points[key] = replace(p, pose=validated(pose, len(baseline.bsps)))
    if len(frames) < len(baseline.frames) and (any(s.frame >= len(frames) for s in sets)
            or any(p.reference >= len(frames) for p in points.values())):
        raise ValueError('A script point or set still uses a reference frame being removed.')
    return replace(target, points=points, frames=frames)


def read(path, root):
    with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as doc:
        return catalog(doc)


def validated(pose, count):
    position = tuple(vector(pose.position))
    if len(pose.facing) != 2 or not all(isfinite(v) for v in pose.facing):
        raise ValueError('Script point facing must be a finite yaw and pitch.')
    if not isinstance(pose.bsp, int) or isinstance(pose.bsp, bool) or not -1 <= pose.bsp < count:
        raise ValueError('Choose an available BSP for the script point.')
    return Pose(position, tuple(f32(v) for v in pose.facing), pose.bsp)


def validate(edit, baseline):
    if baseline.restriction:
        raise ValueError(baseline.restriction)
    if edit.revision != baseline.revision:
        raise ValueError('Script points changed on disk. Reload them before saving.')
    desired(edit, baseline)


def resize(rows, count):
    while len(rows) > count: rows.delete(len(rows)-1)
    while len(rows) < count: rows.add()


def set_structure(document, before, after, *, remap_performances=True):
    mapping = remapping(before, after)
    check_references(document, before.sets, after.sets, mapping)
    if remap_performances:
        from .scenario_performances import remap_script_points
        remap_script_points(document, before, mapping)
    from . import scenario_script_point_sources as sources
    source_files = sources.stage(document, before, after, mapping)
    groups = block(document.tag.root(), DATA)
    if not groups and after.sets: groups.add()
    if not groups: return (), source_files
    sets = block(groups[0], 'point sets')
    old_sets = {sid: sets.snapshot(i) for i, (sid, _) in enumerate(identities(before))}
    old_flags = {sid: item.flags for (sid, _), item in zip(identities(before), before.sets)}
    old_points = {pid: block(sets[si], 'points').snapshot(pi)
                  for si, (_, ids) in enumerate(identities(before)) for pi, pid in enumerate(ids)}
    sets.clear()
    for si, item in enumerate(after.sets):
        sid, pids = identities(after)[si]
        row = sets[sets.paste(len(sets), old_sets[sid]) if sid in old_sets else sets.add()]
        for name, v in (('name', item.name), ('bsp index', item.bsp), ('manual reference frame', item.frame),
                        ('editor folder', item.folder)):
            row.field(name).set(v)
        flags = row.field('flags')
        options = flags.options().flags
        unknown = ~sum(1 << bit for bit, _, _ in options)
        if (item.flags ^ old_flags.get(sid, 0)) & unknown:
            raise ValueError('This point set contains unsupported flags and cannot be duplicated.')
        for bit, name, _ in options: flags.set_flag(name, bool(item.flags & (1 << bit)))
        points = block(row, 'points'); points.clear()
        for pi, (name, pid) in enumerate(zip(item.names, pids)):
            point = points[points.paste(len(points), old_points[pid]) if pid in old_points else points.add()]
            point.field('name').set(name)
            point.field('name_id').set(name)
            if pid not in old_points:
                point.field('reference frame').set(after.points[f'{si}:{pi}'].reference)
                for field in ('structure bsp', 'bsp index', 'sector index'): point.field(field).set(-1)
    for row in block(document.tag.root(), 'hs syntax datums'):
        if value(row, 'type') == 30 and value(row, 'flags') & 1 and not value(row, 'flags') & (4 | 16):
            old = value(row, 'data') & 0xffffffff
            new = mapping.get(old, old)
            if new != old: row.field('data').set(new if new < 0x80000000 else new-0x100000000)
    return sets, source_files


def stage(document, edit, bindings=None, *, remap_performances=True, required_frames=()):
    if edit is None:
        return None
    before = with_identities(catalog(document), edit.base_identities)
    validate(edit, before)
    after = desired(edit, before)
    if before.frames != after.frames:
        after = replace(after, frames=reference_frames.write_tail(document, before.frames, after.frames,
                                                                 preserve_consumers=True, required_frames=required_frames))
    frame_changed = before.frames != after.frames
    sets, source_files = (set_structure(document, before, after, remap_performances=remap_performances)
                          if before.sets != after.sets or identities(before) != identities(after) else (rows(document), ()))
    count = int(before.sets != after.sets or identities(before) != identities(after)) + int(frame_changed)
    for key, point in after.points.items():
        pose = point.pose
        previous = before.points.get(source_key(before, after, key))
        original = previous.pose if previous else None
        reference_changed = previous is None or previous.reference != point.reference
        if pose == original and not reference_changed:
            continue
        si, pi = map(int, key.split(':'))
        row = block(sets[si], 'points')[pi]
        set_position(row, 'position', pose.position)
        facing = row.field('facing direction')
        facing.set(type(facing.value)(*pose.facing))
        if reference_changed:
            row.field('reference frame').set(point.reference)
        row.field('structure bsp').set(pose.bsp)
        if reference_changed or original is None or (pose.position, pose.bsp) != (original.position, original.bsp):
            binding = (-1, -1)
            if bindings is not None and point.reference == -1:
                accepted, binding = bindings.get(key, (None, None))
                if accepted != pose or binding is None:
                    raise ValueError('Script point surfaces are still syncing. Save again when they are ready.')
                if binding != (-1, -1) and (binding[0] != pose.bsp or binding[1] < 0):
                    raise ValueError('Invalid script point sector binding.')
            # An offline edit must not retain the old location's cached sector.
            row.field('bsp index').set(binding[0])
            row.field('sector index').set(binding[1])
        count += 1
    return Saved(replace(catalog(document), identities=identities(after)), count, source_files)
