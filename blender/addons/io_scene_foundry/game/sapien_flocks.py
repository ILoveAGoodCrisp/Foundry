"""Verified Reach flock preview and inspection for the loaded scenario."""
from dataclasses import dataclass, replace
from math import isfinite
from pathlib import Path
import struct
import time

from .reach_model import _request, quote
from .sapien_live_scripts import CompiledMemory
from .sapien_objective_tree import PendingEdit
from .sapien_palettes import FLOCK_CATEGORIES
from .object_transform import key as tag_key
from . import sapien_editor, sapien_flock_native, sapien_sync_native as native
from ..tags import scenario_flocks as tags


ACTIONS = {'CREATE': 'flock_create', 'START': 'flock_start', 'STOP': 'flock_stop', 'DELETE': 'flock_delete'}
FLOCKS = 0x624
PALETTES = (0x618, 0x64c, 0x658)
STALE = 'Save the flock changes and reload Sapien Live View before previewing.'
STRUCTURE = 'Save and reload Live View to preview changes to the flock BSP list.'
KNOWN_FLAGS = (1 << len(tags.FLAGS))-1
RESPECT_KILL_VOLUMES = 'creatures respect kill volumes'


@dataclass(frozen=True)
class Runtime:
    handle: int
    flags: int
    positions: tuple
    truncated: bool
    address: int
    bodies: tuple = ()
    creatures: tuple = ()

    @property
    def producing(self):
        return bool(self.flags & 8)


def inspect(memory, name_id, deadline, *, include_positions=True, include_routes=False):
    p = memory.process
    where = p.sapien_sync_callback + native.FLOCK_DATA
    guards = [(memory.root, p.read(memory.root, 4))]
    mode = 2 if include_routes else int(not include_positions)
    result, = native.exchange(memory.session, memory.expected, guards, (), deadline,
                              operations=((43, name_id, mode, 0, 0),))
    if result != 1:
        raise ValueError('Sapien did not acknowledge flock inspection.')
    size = sapien_flock_native.HEADER_SIZE
    handle, count, flags, status, address = struct.unpack('<4IQ', p.read(where, size))
    limit = sapien_flock_native.EDIT_LIMIT if include_routes else sapien_flock_native.LIMIT
    if count > limit or status not in (0, 1):
        raise ValueError('Sapien’s flock changed while it was being inspected. Refresh the preview.')
    data = p.read(where+size, count*sapien_flock_native.ROW_SIZE) if count else b''
    rows = tuple(struct.iter_unpack('<IQ4xQ' if include_routes else '<I3fQ', data))
    positions = tuple(row[:4] for row in rows) if mode == 0 else ()
    bodies = tuple((handle, body) for handle, _, body in rows) if include_routes else ()
    creatures = tuple(address for _, address, _ in rows) if include_routes and not flags & 1 else ()
    if (len({row[0] for row in rows}) != count
            or any(not all(isfinite(v) and abs(v) < 1e8 for v in row[1:]) for row in positions)
            or any(not 0x10000 <= at < 0x7fffffffffc0 for _, at in bodies)
            or len(set(creatures)) != len(creatures)
            or any(not 0x10000 <= at < 0x7ffffffffe00 for at in creatures)):
        raise ValueError('Sapien returned invalid flock positions.')
    if (handle == 0xffffffff and address) or (handle != 0xffffffff and not 0x10000 <= address < 0x7ffffffff000):
        raise ValueError('Sapien returned an invalid flock datum.')
    return Runtime(handle, flags, positions, bool(status), address, bodies, creatures)


def packed_values(flock, enemy, raw):
    flags = sum(1 << i for i, flag in enumerate(tags.FLAGS) if flag in flock.flags)
    flags |= struct.unpack_from('<H', raw, 10)[0] & ~KNOWN_FLAGS
    return (struct.pack('<hhhHf', flock.definition, flock.bsp, flock.volume, flags, flock.margin),
            struct.pack('<7fhhhh', *flock.production, *flock.scale, flock.source_fade, flock.destination_fade,
                        flock.destroy_duration, flock.creature, flock.big_creature, *flock.count),
            struct.pack('<h', enemy), struct.pack('<f', flock.enemy_distance))


def packed_marker(marker, source):
    if source:
        return struct.pack('<I7f', int(marker.ground), *marker.position, *marker.facing, marker.radius, marker.weight)
    return struct.pack('<I5fh', tags.DESTINATIONS.index(marker.kind), *marker.position, marker.radius, marker.penetration, marker.volume)


def marker_values(raw, source):
    return struct.pack('<I', raw[4]&1)+raw[8:36] if source else raw[4:30]


def preview_creation_settings(row):
    """Settings baked into the selected creature pool and its BSP."""
    big_battle = 'big battle squad' in row.flags
    return row.bsp, big_battle, row.big_creature if big_battle else row.creature


def palette_key(model, family, slot):
    paths = model.palettes[family]
    return slot, tag_key(paths[slot]) if 0 <= slot < len(paths) else ''


def preview_creation_key(model, row):
    bsp, big_battle, creature = preview_creation_settings(row)
    return bsp, big_battle, palette_key(model, 2 if big_battle else 1, creature)


def require_preview_settings(row, loaded_bsps):
    bsp, _, creature = preview_creation_settings(row)
    if row.definition < 0 or creature < 0:
        raise PendingEdit(f'{row.name}: choose a flock definition and creature, or remove its preview to leave it incomplete.')
    if bsp < 0 or not loaded_bsps & (1 << bsp):
        raise PendingEdit(f'{row.name}: load its target BSP before replacing the live preview.')


def ambient_kill_policy_changed(before, after):
    return ('big battle squad' not in after.flags
            and (RESPECT_KILL_VOLUMES in before.flags) != (RESPECT_KILL_VOLUMES in after.flags))


def shape(model):
    """Fields with separately managed references, membership, or creation state."""
    rows = tuple((
        row.uid, row.name, palette_key(model, 0, row.definition), row.volume, row.volume_key, row.enemy,
        preview_creation_key(model, row),
        tuple((point.uid, point.name, point.ground) for point in row.sources),
        tuple((point.uid, point.name, point.kind, point.volume, point.volume_key, point.penetration)
              for point in row.destinations),
    ) for row in model.rows)
    return model.bsps, rows


def authored(model):
    return (model.palettes, model.bsps, tuple(replace(row, sources=tuple(replace(p, binding=(-1, -1)) for p in row.sources))
                                              for row in model.rows))


def runtime_slots(slots, rows):
    """Retain the definition index of each already loaded flock."""
    desired = {row.uid for row in rows}
    result = list(slots)
    added = [row.uid for row in rows if row.uid not in slots]
    result.extend(added[:50-len(result)])
    vacancies = (i for i, uid in enumerate(result) if uid not in desired)
    for uid in added[50-len(slots):]:
        result[next(vacancies)] = uid
    return tuple(result)


def capture(memory, model, *, select=None, header=None):
    p = memory.process
    addresses, guards = memory.block(memory.root+FLOCKS if header is None else header, 84, 50)
    if len(addresses) != len(model.rows):
        raise ValueError(STALE)
    roster = tags.indices(model.rows)
    values = []
    for flock, address in zip(model.rows, addresses):
        if select is not None and flock.uid != select:
            continue
        raw = p.read(address, 84)
        name = memory.text(struct.unpack_from('<I', raw)[0])
        fields = raw[4:16], raw[40:76], raw[76:78], raw[80:84]
        if name != flock.name or fields != packed_values(flock, roster.get(flock.enemy, -1), raw):
            raise ValueError(STALE)
        groups = []
        for source, offset, stride, markers in ((True, 16, 40, flock.sources), (False, 28, 32, flock.destinations)):
            rows, more = memory.block(address+offset, stride, 10)
            guards.extend(more)
            if len(rows) != len(markers):
                raise ValueError(STALE)
            points = []
            for where, marker in zip(rows, markers):
                data = p.read(where, stride)
                if memory.text(struct.unpack_from('<I', data)[0]) != marker.name or marker_values(data, source) != packed_marker(marker, source):
                    raise ValueError(STALE)
                guards.append((where, data))
                points.append((where, data))
            groups.append(points)
        guards.extend(((address, raw[:64]), (address+64, raw[64:])))
        values.append((address, raw, *groups))
    memory.check()
    return values, guards


def verify(memory, model, uid):
    flock = next((row for row in model.rows if row.uid == uid), None)
    if flock is None:
        raise ValueError(STALE)
    memory.load_strings()
    rows, _ = capture(memory, model, select=uid)
    name_id = struct.unpack_from('<I', rows[0][1])[0]
    p = memory.process
    for kind, slot in enumerate((flock.definition, flock.creature, flock.big_creature)):
        if slot < 0:
            continue
        rows, _ = memory.block(memory.root+PALETTES[kind], 16, tags.PALETTES[kind][4])
        if slot >= len(rows):
            raise ValueError(STALE)
        _, token, count, datum = struct.unpack('<4I', p.read(rows[slot], 16))
        if not 0 < count < 256 or datum == 0xffffffff:
            raise ValueError('Load the flock and creature dependencies before previewing.')
        key = p.read(memory.pointer(token, count+1), count).decode('ascii').replace('\\', '/')
        path = key+'.'+tags.PALETTES[kind][3]
        if path.casefold() != model.palettes[kind][slot].casefold():
            raise ValueError(STALE)
    memory.check()
    return flock.name, name_id


def bindings(memory, positions, deadline, *, strict=True):
    """Locate staged sources using the exact native flock BSP/cluster query."""
    p = memory.process
    start = p.sapien_sync_callback + native.FLOCK_DATA
    result = {}
    items = tuple(positions.items())
    for i in range(0, len(items), 64):
        batch = items[i:i+64]
        payload = b''.join(struct.pack('<3f', *point) for _, point in batch)
        p.write(start, payload)
        locations = native.exchange(memory.session, memory.expected, ((start, payload[:12]),), (), deadline,
                                    operations=tuple((44, start+n*12, 0, 0, 0) for n in range(len(batch))))
        for (uid, _), location in zip(batch, locations):
            if location >> 16 != 1:
                if strict:
                    raise PendingEdit('Move the flock source into a loaded BSP to preview it.')
                continue
            result[uid] = struct.pack('<H', location & 0xffff)
    return result


class Flocks(CompiledMemory):
    """Guard flock edits against the loaded rows before publishing."""
    def __init__(self, session, root, source, model):
        from .sapien_flock_membership import Staging
        super().__init__(session)
        self.root_path = Path(root)
        self.path = self.root_path/source
        placements = getattr(session, 'sapien_authoring_state', {}).get('placements')
        self.palette_loader = getattr(placements, 'palette_loader', None)
        self.slots = tuple(row.uid for row in model.rows)
        self.volumes = {}
        self.staging = Staging(self)
        self.binding_snapshot = model, {}
        self.accepted = None
        self.preview_restarts = {}
        self.preview_issue = ''
        self.disk_snapshot = None
        try:
            self.load_strings()
        except (OSError, ValueError) as exc:
            raise PendingEdit(str(exc)) from exc

    @property
    def current(self):
        return self.binding_snapshot[0]

    @property
    def source_bindings(self):
        return self.binding_snapshot[1]

    def acknowledge(self, edit, rows, mapped):
        by_uid = dict(zip(self.slots, rows))
        locations = {marker.uid: struct.unpack('<bb', mapped.get(marker.uid, data[36:38]))
                     for flock in edit.after.rows
                     for _, _, sources, _ in (by_uid[flock.uid],)
                     for (_, data), marker in zip(sources, flock.sources)}
        # Save Scenario Tag may sample this while an unrelated job is queued.
        # Publish the authored model and its derived bindings together.
        self.binding_snapshot = edit.after, locations
        self.accepted = edit
        self.preview_restarts = {row.uid: self.preview_restarts[row.uid] for row in edit.after.rows
                                 if row.uid in self.preview_restarts}

    def matches_saved(self, saved, trigger_indices=None):
        try:
            current = tags.resolve_volume_links(self.current, trigger_indices or {})
        except ValueError:
            return False
        if authored(current)[1:] != authored(saved)[1:]:
            return False
        for family, live, disk in zip(FLOCK_CATEGORIES, current.palettes, saved.palettes):
            if live != disk[:len(live)]:
                return False
            extra = disk[len(live):]
            if extra and (self.palette_loader is None
                          or any(tag_key(path) not in self.palette_loader.available[family][1] for path in extra)):
                return False
        return True

    def check_disk(self, before):
        stamp = self.path.stat()
        key = stamp.st_mtime_ns, stamp.st_size, before.revision
        if key == self.disk_snapshot:
            return
        from ..tags.backend import read_only_tags
        from ..tags.scenario import ScenarioDocument
        with read_only_tags(), ScenarioDocument(self.path, tags_root=self.root_path, game='reach', must_exist=True) as doc:
            if tags.catalog(doc, before) != before:
                raise PendingEdit('Flocks changed on disk. Reload Halo Set Dressing before editing.')
        self.disk_snapshot = key

    def palette_requests(self, current, desired):
        requests = [(FLOCK_CATEGORIES[family], path) for family, path in tags.palette_changes(current, desired)]
        old = {row.uid: row for row in current.rows}
        for row in desired.rows:
            prior = old.get(row.uid)
            for i, (family, field) in enumerate(zip(FLOCK_CATEGORIES, ('definition', 'creature', 'big_creature'))):
                chosen = getattr(row, field)
                if not 0 <= chosen < len(desired.palettes[i]):
                    continue
                path = desired.palettes[i][chosen]
                previous = getattr(prior, field, -1)
                if path and (not 0 <= previous < len(current.palettes[i])
                             or path != current.palettes[i][previous]):
                    requests.append((family, path))
        return tuple(dict.fromkeys(requests))

    def project(self, model, slots, palette_paths=None):
        # Live trigger references follow stable identities and may have a
        # different numeric index from their saved selector.
        trigger = getattr(self.session, 'sapien_authoring_state', {}).get('triggers')
        selectors = None
        order = {}
        if trigger is not None:
            cache_key = model.trigger_stamp or model.volumes
            keys = trigger.saved_slots.get(model.trigger_stamp) or self.volumes.get(cache_key)
            if keys is None:
                if tuple(trigger.names) == model.volumes:
                    keys = tuple(trigger.live_ids)
                else:
                    keys = tuple(trigger.live_ids[trigger.names.index(name)]
                                 if trigger.names.count(name) == 1 else None for name in model.volumes)
                self.volumes[cache_key] = keys
            order = {key: i for i, key in enumerate(trigger.live_ids)}
            selectors = tuple(order.get(key, -1) for key in keys)
        def volume(owner):
            if owner.volume_key:
                key = trigger.aliases.get(owner.volume_key, owner.volume_key) if trigger is not None else owner.volume_key
                return order.get(key, -1)
            index = owner.volume
            return selectors[index] if selectors is not None and 0 <= index < len(selectors) else index
        physical = model.palettes
        if self.palette_loader is not None:
            paths = self.palette_loader.paths if palette_paths is None else palette_paths
            physical = tuple(tuple(paths[family]) for family in FLOCK_CATEGORIES)
        slot_maps = []
        for authored_paths, native_paths in zip(model.palettes, physical):
            by_path = {tag_key(path): i for i, path in enumerate(native_paths) if path}
            slot_maps.append(tuple(i if i < len(native_paths) and tag_key(path) == tag_key(native_paths[i])
                                   else by_path.get(tag_key(path), -1) for i, path in enumerate(authored_paths)))
        def palette(family, index):
            return slot_maps[family][index] if 0 <= index < len(slot_maps[family]) else index
        rows = {row.uid: replace(row, definition=palette(0, row.definition), creature=palette(1, row.creature),
                big_creature=palette(2, row.big_creature), volume=volume(row), destinations=tuple(
                replace(marker, volume=volume(marker)) for marker in row.destinations)) for row in model.rows}
        return replace(model, palettes=physical, rows=tuple(
            rows.get(uid) or tags.Flock(uid, '', production=(0., 0.), count=(0, 0)) for uid in slots))

    def apply(self, edit, deadline, *, client=None):
        self.check()
        if edit == self.accepted:
            return self.restore_previews(client, deadline)
        current, desired = self.current, edit.after
        if current.bsps != desired.bsps:
            raise PendingEdit(STRUCTURE)
        try:
            tags.validate(edit, edit.before, self.root_path)
            self.check_disk(edit.before)
            trigger = getattr(self.session, 'sapien_authoring_state', {}).get('triggers')
            prior = tags.trigger_references(current)
            added_links = {key for _, _, key in tags.trigger_references(desired)-prior if isinstance(key, str)}
            if added_links and (trigger is None or any(trigger.aliases.get(key, key) not in trigger.live_ids for key in added_links)):
                raise PendingEdit('Wait for the linked trigger volume to sync or choose an existing trigger.')
            requests = self.palette_requests(current, desired)
            if requests and self.palette_loader is None:
                raise PendingEdit('Wait for the shared scenario palettes to finish loading.')
            reuse, palette_guards = self.palette_loader.flock_reuse(requests, desired.palettes) if requests else ({}, [])
            pending = self.palette_loader.prepare(requests, deadline, reuse=reuse) if requests else ()
            projected = self.palette_loader.projected(pending, reuse=reuse) if pending else None
            slots = runtime_slots(self.slots, desired.rows)
            before = self.project(current, self.slots)
            after = self.project(desired, slots, projected)
            rows, guards = capture(self, before)
            guards.extend(palette_guards)
            if self.palette_loader is not None:
                for family, path in requests:
                    entry = self.palette_loader.available[family][1].get(tag_key(path))
                    if entry is not None:
                        guards.extend(entry[2])
            if authored(before) == authored(after) and not pending:
                self.acknowledge(edit, rows, {})
                return self.restore_previews(client, deadline)
            stage = self.palette_loader.stage(pending, deadline, reuse=reuse) if pending else None
            try:
                if shape(before) != shape(after):
                    from .sapien_flock_membership import apply
                    message = apply(self, edit, before, after, slots, rows, guards, deadline, stage,
                                    recreate_previews=client is not None)
                else:
                    message = self.apply_fields(edit, before, after, rows, guards, deadline, stage)
            finally:
                if stage is not None:
                    stage.close(deadline)
            return self.restore_previews(client, deadline) or message
        except native.DataChanged as exc:
            raise native.DataChanged('Sapien’s flock changed during the edit. Use Retry Flock Changes.') from exc
        except PendingEdit:
            raise
        except (OSError, ValueError) as exc:
            raise PendingEdit(str(exc)) from exc

    def restore_previews(self, client, deadline):
        if client is None or not self.preview_restarts:
            return ''
        from .sapien_navigation import loaded_floor_bsps

        model = self.project(self.current, self.slots)
        rows = {row.uid: row for row in model.rows}
        restored = False
        problem = ''
        for uid, producing in tuple(self.preview_restarts.items()):
            if time.monotonic() >= deadline:
                break
            try:
                row = rows[uid]
                require_preview_settings(row, loaded_floor_bsps(self.session, self.expected, deadline))
                name, name_id = verify(self, model, uid)
                active = inspect(self, name_id, deadline, include_positions=False)
                literal = quote(name)
                action = 'flock_start' if producing else 'flock_stop'
                if not active.address:
                    # Create and set the production state in one engine request.
                    _request(client, deadline, f'(if (flock_create {literal}) ({action} {literal}) false)')
                elif active.producing != producing:
                    _request(client, deadline, f'({action} {literal})')
                active = inspect(self, name_id, deadline, include_positions=False)
                if active.address and active.producing == producing:
                    self.preview_restarts.pop(uid, None)
                    restored = True
                elif not problem:
                    problem = f'{name}: Sapien could not restore its preview state.'
            except (OSError, ValueError, RuntimeError) as exc:
                # The authored block is already confirmed. A reload or an
                # interrupted command can leave only preview creation pending.
                if not problem:
                    problem = str(exc) or 'Sapien did not acknowledge preview recreation.'
        self.preview_issue = (problem or 'The live edit finished before every preview could be recreated.') if self.preview_restarts else ''
        if self.preview_restarts:
            return 'Flock settings synced. ' + self.preview_issue
        return 'Flock settings synced and affected previews recreated.' if restored else ''

    def commit(self, guards, writes, deadline, stage, **options):
        if stage is not None:
            guards = [*guards, *stage.guards]
            writes = [*stage.writes, *writes]
        if writes:
            native.exchange(self.session, self.expected, guards, writes, deadline, **options)

    def apply_fields(self, edit, before, after, rows, guards, deadline, stage):
        positions = {new.uid: new.position for old_row, new_row in zip(before.rows, after.rows)
                     for old, new in zip(old_row.sources, new_row.sources) if old.position != new.position}
        mapped = bindings(self, positions, deadline)
        roster = tags.indices(after.rows)
        writes, absent = [], []
        for index, ((address, raw, sources, destinations), flock) in enumerate(zip(rows, after.rows)):
            values = packed_values(flock, roster.get(flock.enemy, -1), raw)
            for start, end, data in zip((4,40,76,80), (16,76,78,84), values):
                if raw[start:end] != data:
                    writes.append((address+start, raw[start:end], data))
            for (at, data), marker in zip(sources, flock.sources):
                encoded = packed_marker(marker, True)[4:]+mapped.get(marker.uid, data[36:38])
                if data[8:38] != encoded:
                    writes.append((at+8, data[8:38], encoded))
            for (at, data), marker in zip(destinations, flock.destinations):
                encoded = packed_marker(marker, False)
                if data[4:30] != encoded:
                    writes.append((at+4, data[4:30], encoded))
            updates = [(i, point.position) for i, (old, point) in enumerate(zip(before.rows[index].destinations, flock.destinations))
                       if old.position != point.position]
            moved = [i for i, point in enumerate(flock.sources) if point.uid in mapped]
            old_flock = before.rows[index]
            kill_policy = ambient_kill_policy_changed(old_flock, flock)
            if moved or updates or kill_policy:
                name_id, = struct.unpack_from('<I', raw)
                try:
                    active = inspect(self, name_id, deadline, include_positions=False)
                except ValueError as exc:
                    raise PendingEdit(str(exc)) from exc
                if active.address:
                    more_guards, more_writes = self.runtime_writes(active, index, updates, moved)
                    guards.extend(more_guards)
                    writes.extend(more_writes)
                    if kill_policy:
                        from .sapien_flock_routes import plan
                        policy_guards, policy_writes, _ = plan(self, name_id, active, old_flock, flock, moved, deadline)
                        guards.extend(policy_guards)
                        writes.extend(policy_writes)
                elif kill_policy:
                    absent.append((46, name_id, 0, 0, 0))
        self.commit(guards, writes, deadline, stage, operations=absent)
        if stage is not None:
            stage.committed()
        self.acknowledge(edit, rows, mapped)
        return 'Flock settings and markers updated in Sapien.'

    def runtime_writes(self, active, index, destinations, moved):
        p = self.process
        identity = p.read(active.address, 6)
        if struct.unpack_from('<H', identity)[0] != active.handle >> 16 or struct.unpack_from('<h', identity, 4)[0] != index:
            raise PendingEdit('The running flock changed. Confirm the Blender edit again.')
        guards, writes = [(active.address, identity[:2]), (active.address+4, identity[4:6])], []
        # HaloScript's native destination setters write 12 position bytes in
        # 16-byte lanes starting at +0x10. Preserve each lane's runtime flags.
        for i, position in destinations:
            where = active.address + 16*(i+1)
            old = p.read(where, 12)
            new = struct.pack('<3f', *position)
            if old != new:
                writes.append((where, old, new))
        # Source eligibility is a runtime bitmask, seeded by the same native
        # location query. A moved source in loaded geometry stays eligible.
        if moved:
            where = active.address+0xba
            old = p.read(where, 2)
            mask = struct.unpack('<H', old)[0]
            new = struct.pack('<H', mask | sum(1 << i for i in moved))
            if old != new:
                writes.append((where, old, new))
        return guards, writes


def submit(session, context, model, uid, action):
    if not sapien_editor.supported(session) or not getattr(session, 'live_view', False) or action not in (*ACTIONS, 'INSPECT'):
        raise ValueError('Open this Reach scenario in Foundry’s Sapien Live View to preview a flock.')

    def run(client, deadline):
        writer = getattr(session, 'sapien_authoring_state', {}).get('flocks')
        memory = writer or CompiledMemory(session)
        if memory.expected != context:
            raise ValueError('Live View changed before the flock command ran.')
        effective = model
        if writer is not None:
            if authored(model) != authored(writer.current):
                raise ValueError(STALE)
            effective = writer.project(model, writer.slots)
        name, name_id = verify(memory, effective, uid)
        if action == 'INSPECT':
            return inspect(memory, name_id, deadline)
        if writer is not None and action == 'DELETE' and uid in writer.preview_restarts:
            if not inspect(memory, name_id, deadline, include_positions=False).address:
                writer.preview_restarts.pop(uid, None)
                return name
        response = client.request(f'({ACTIONS[action]} {quote(name)})', max(.001, deadline-time.monotonic()))
        if not response.raw_value:
            raise ValueError(f'Sapien declined {ACTIONS[action]} for {name}. Check the loaded BSP and flock state.')
        memory.check()
        if writer is not None:
            writer.preview_restarts.pop(uid, None)
        return name

    return session._submit_operation(run, timeout=12)
