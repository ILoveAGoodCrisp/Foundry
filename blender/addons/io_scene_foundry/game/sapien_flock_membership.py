"""Update Reach flock definitions without shifting running flock indices."""
import struct
import time

from . import sapien_ai_tree as tree, sapien_flock_routes as routes, sapien_flocks as flocks, sapien_sync_native as native
from .object_transform import key as tag_key
from .sapien_objective_tree import PendingEdit
from .sapien_staging import Arena
from ..tags import scenario_flocks as tags
from ..tags.backend import read_only_tags
from ..tags.scenario import ScenarioDocument


class Staging(tree.Staging):
    def __init__(self, owner):
        self.owner = owner
        self.strings = {'': 0}

    def operations(self, operations, deadline):
        results = []
        for start in range(0, len(operations), 64):
            results.extend(self.owner.operations(operations[start:start+64], deadline))
        return results


def references(rows, records):
    for flock, (address, raw, _, destinations) in zip(rows, records):
        yield (flock.uid, None), address+8, raw[8:10], None
        for marker, (where, data) in zip(flock.destinations, destinations):
            yield (flock.uid, marker.uid), where+28, data[28:30], address+28


def selectors(model):
    result = {}
    for flock in model.rows:
        result[(flock.uid, None)] = flock.volume_key or flock.volume
        result.update({(flock.uid, marker.uid): marker.volume_key or marker.volume for marker in flock.destinations})
    return result


def trigger_references(writer, edit, before, after, rows, staged, header):
    trigger = getattr(writer.session, 'sapien_authoring_state', {}).get('triggers')
    if trigger is None:
        return None, {}, ()
    table = trigger.references.native
    old = {key: at for key, at, _, _ in references(before.rows, rows)}
    old_selectors = selectors(writer.current)
    new_selectors = selectors(edit.after)
    root_guard = (writer.root+flocks.FLOCKS, header)
    updates = {}
    for key, at, data, parent in references(after.rows, staged):
        selector, = struct.unpack('<h', data)
        identity = trigger.live_ids[selector] if selector >= 0 else None
        prior = table.get(old.get(key))
        # Retain a removed trigger's identity so the trigger writer can restore
        # that reference if Undo restores the trigger later.
        target = new_selectors.get(key, -1)
        if isinstance(target, str):
            identity = trigger.aliases.get(target, target)
        elif selector < 0 and target >= 0:
            same = (writer.current.volumes == edit.after.volumes and old_selectors.get(key) == new_selectors[key])
            if not same or prior is None or prior['key'] is None:
                raise PendingEdit('Choose a loaded trigger volume for the flock or clear its reference.')
            identity = prior['key']
        guards = (root_guard,) if parent is None else (root_guard, (parent, writer.process.read(parent, 12)))
        updates[at] = dict(key=identity, raw=data, guards=list(guards))
    return table, updates, tuple(old.values())


def guard_names(writer, desired):
    edit = tags.Edit(writer.current, desired)
    names, destinations = tags.removed_names(edit)
    removed = names | destinations
    if not removed:
        return
    with read_only_tags(), ScenarioDocument(writer.path, tags_root=writer.root_path, game='reach', must_exist=True) as doc:
        tags.guard_names(doc, edit)
    # An explicit live compile may have introduced references since the tag
    # was saved. Check the pinned native literals as well as the saved inputs.
    at, _, _ = writer.fields['hs syntax datums']
    rows, _ = writer.block(writer.root+at, 24, 65536)
    if not rows:
        return
    at, _, _ = writer.fields['script string data']
    strings = writer.data(writer.root+at)
    syntax = writer.process.read(rows[0], len(rows)*24)
    for salt, _, kind, flags, _, _, _, offset in struct.iter_unpack('<4H4I', syntax):
        if not salt or kind != 11 or flags & 9 != 9 or flags & 20 or offset >= len(strings):
            continue
        text = strings[offset:offset+130].split(b'\0', 1)[0].decode('ascii', errors='replace').strip('"').casefold()
        if text in removed:
            raise PendingEdit(f'A live script still uses {text}. Update and compile its references first.')


def creation_changes(before, after, original, desired):
    # The runtime pool belongs to the creating BSP and creature family.
    # Reach reads the bounding trigger and ecology margin during steering.
    return (flocks.preview_creation_key(before, original) != flocks.preview_creation_key(after, desired)
            or (original.definition != desired.definition and desired.definition < 0))


def node_for(flock, original, raw, sources, destinations, roster, mapped):
    node = tree.Node('flock_instance_block', bytearray(raw or bytes(84)))
    if original is None or original.name != flock.name:
        node.strings[0] = flock.name
    slices = ((4, 16), (40, 76), (76, 78), (80, 84))
    for (start, end), value in zip(slices, flocks.packed_values(flock, roster.get(flock.enemy, -1), node.raw)):
        node.raw[start:end] = value
    for family, native_rows, source, definition, stride in (
            ('sources', sources, True, 'flock_source_block', 40),
            ('destinations', destinations, False, 'flock_destination_block', 32)):
        old = {point.uid: (point, data) for point, (_, data) in zip(getattr(original, family, ()), native_rows)}
        values = []
        for point in getattr(flock, family):
            previous, data = old.get(point.uid, (None, bytes(stride)))
            child = tree.Node(definition, bytearray(data))
            if previous is None or previous.name != point.name:
                child.strings[0] = point.name
            packed = flocks.packed_marker(point, source)
            if source:
                flags, = struct.unpack_from('<I', data, 4)
                struct.pack_into('<I', child.raw, 4, flags & ~1 | int(point.ground))
                child.raw[8:36] = packed[4:]
                child.raw[36:38] = mapped.get(point.uid, data[36:38])
            else:
                child.raw[4:30] = packed
            values.append(child)
        node.children[(family,)] = values
    return node


def apply(writer, edit, before, after, slots, rows, guards, deadline, palette_stage, *, recreate_previews=False):
    guard_names(writer, edit.after)
    p = writer.process
    old = {row.uid: (row, *record) for row, record in zip(before.rows, rows)}
    visible = {row.uid for row in edit.after.rows}
    requested = {row.uid: row for row in after.rows if row.uid in visible}
    current = {row.uid for row in writer.current.rows}
    writes, absent, retires, running, restarts = [], [], [], {}, {}
    loaded_bsps = None
    for index, (row, (_, raw, _, _)) in enumerate(zip(before.rows, rows)):
        desired = requested.get(row.uid)
        if row.uid not in current:
            continue
        recreate = desired is not None and creation_changes(before, after, row, desired)
        if (row == desired and not recreate and flocks.palette_key(before, 0, row.definition)
                == flocks.palette_key(after, 0, desired.definition)):
            continue
        name_id, = struct.unpack_from('<I', raw)
        active = flocks.inspect(writer, name_id, deadline, include_positions=False)
        if not active.address:
            absent.append((46, name_id, 0, 0, 0))
            continue
        if recreate:
            if not recreate_previews:
                raise PendingEdit(f'Remove the live preview for {row.name} before changing its creation settings.')
            if loaded_bsps is None:
                from .sapien_navigation import loaded_floor_bsps
                loaded_bsps = loaded_floor_bsps(writer.session, writer.expected, deadline)
            flocks.require_preview_settings(desired, loaded_bsps)
            guards.append((active.address+2, struct.pack('<H', active.flags)))
            restarts[row.uid] = active.producing
        if desired is None or recreate:
            # The native removal runs after all guards, before swapping definitions.
            identity, _ = writer.runtime_writes(active, index, (), ())
            guards.extend(identity)
            retires.append((45, active.handle, 0, 0, 0))
        else:
            running[row.uid] = index, active

    existing = {point.uid: (row.bsp, point.position, data[36:38])
                for row, _, _, points, _ in old.values() for point, (_, data) in zip(row.sources, points)}
    by_position = {(bsp, position): binding for bsp, position, binding in existing.values() if binding != b'\xff\xff'}
    mapped, pending = {}, {}
    for row in requested.values():
        for point in row.sources:
            prior = existing.get(point.uid)
            if prior is not None and prior[:2] == (row.bsp, point.position):
                continue
            inherited = by_position.get((row.bsp, point.position)) if prior is None else None
            if inherited is None or row.uid in running:
                pending[point.uid] = point.position
            else:
                mapped[point.uid] = inherited
    mapped.update(flocks.bindings(writer, pending, deadline))
    route_batches = []
    for uid, (index, active) in running.items():
        original, desired = old[uid][0], requested[uid]
        moved = [i for i, point in enumerate(desired.sources) if point.uid in mapped]
        sources_shifted = routes.sources_shifted(original.sources, desired.sources)
        reroute = routes.changed(original.destinations, desired.destinations)
        destinations = []
        if sources_shifted or reroute or flocks.ambient_kill_policy_changed(original, desired):
            name_id, = struct.unpack_from('<I', old[uid][2])
            route_batches.append((name_id, active, original, desired, moved))
        if not reroute:
            destinations = [(i, point.position) for i, (prior, point) in enumerate(zip(original.destinations, desired.destinations))
                            if prior.position != point.position]
        more_guards, more_writes = writer.runtime_writes(active, index, destinations, () if sources_shifted else moved)
        guards.extend(more_guards)
        writes.extend(more_writes)
        if flocks.palette_key(before, 0, original.definition) != flocks.palette_key(after, 0, desired.definition):
            # Reach's flock_definition_set (26a900) changes only this datum.
            # Guard and update it alongside the authored palette selector.
            path = tag_key(after.palettes[0][desired.definition])
            datum = writer.palette_loader.loaded.get(path)
            if datum is None or datum == 0xffffffff:
                raise PendingEdit('Wait for the new flock definition to load.')
            where = active.address+8
            cached = p.read(where, 4)
            updated = struct.pack('<I', datum)
            if cached != updated:
                writes.append((where, cached, updated))

    roster = tags.indices(after.rows)
    nodes = []
    for row in after.rows:
        original, _, raw, sources, destinations = old.get(row.uid, (None, None, None, (), ()))
        nodes.append(node_for(row, original, raw, sources, destinations, roster, mapped))
    header = writer.root+flocks.FLOCKS
    previous = p.read(header, 12)
    arena = Arena(writer, capacity=1)
    try:
        candidate = arena.allocate(len(nodes), 84, previous[8:], deadline, limit=50)
        writer.staging.fill([(candidate.slot, nodes)], deadline)
        writer.strings.update({identifier: name for name, identifier in writer.staging.strings.items()})
        staged, staged_guards = flocks.capture(writer, after, header=candidate.slot)
        replacement = candidate.header
        table, updates, retired = trigger_references(writer, edit, before, after, rows, staged, replacement)
        assignments = []
        for batch in route_batches:
            route_guards, route_writes, queued = routes.plan(writer, *batch, deadline)
            guards.extend(route_guards)
            writes.extend(route_writes)
            assignments.extend(queued)
        writer.commit(native.pack_guards(guards+arena.guards+staged_guards, size=256*1024),
                      [(header, previous, replacement), *writes], deadline,
                      palette_stage, operations=absent+retires, flock_routes=assignments)
        arena.published(candidate, previous)
        try:
            if palette_stage is not None:
                palette_stage.committed()
            if table is not None:
                for at in retired:
                    table.pop(at, None)
                table.update(updates)
            writer.slots = slots
            writer.acknowledge(edit, staged, mapped)
            writer.preview_restarts.update(restarts)
        except Exception:
            p.sapien_sync_uncertain = True
            raise
    finally:
        arena.close(max(deadline, time.monotonic()+1))
    return 'Flock membership and settings updated in Sapien.'
