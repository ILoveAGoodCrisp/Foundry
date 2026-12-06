"""Blender-owned Reach Sapien authoring, serialized on the session worker.

Verified fields, objective trees and object transforms are Blender-owned.
Script compilation remains a separate operation from live authoring and saving.
"""
from copy import deepcopy
from pathlib import Path
import struct

from . import sapien_sync_native as native
from .object_transform import key
from .sapien_edit_status import PendingEdit, UnsupportedEdit, issue
from ..scenario_object_identity import ObjectIdentifier
from ..tags import scenario_objective_edits as edits
from ..tags import scenario_objective_behaviour as behaviour
from ..tags.scenario_ai import block
from ..tags.scenario_markers import folder_chain

TABLE = 0x3f47840
TASK_FIELDS = {'movement': (6, 'h', 'movement'), 'attitude': (102, 'h', 'attitude'),
    'unit_filter': (94, 'h', 'filter'), 'squad_group': (54, 'h', None),
    'max_bodies': (100, 'h', None), 'lifetime_count': (90, 'h', None),
    'min_strength': (104, 'f', None), 'duration': (28, 'f', None),
    'exhaustion_delay': (32, 'f', None), 'capacity_min': (96, 'h', None),
    'capacity_max': (98, 'h', None)}
BEHAVIOUR = {'follow': (8, 'h'), 'follow_squad': (10, 'h'), 'follow_radius': (12, 'f'),
    'follow_z': (16, 'f'), 'front_radius': (24, 'f'), 'dialogue': (56, 'h'), 'kungfu': (60, 'h')}
MASKS = {'inhibit': 2, 'difficulty': 4, 'players': 20}
LINKED_CATEGORIES = {'sound scenery': 'SOUND', 'effect scenery': 'EFFECTS', 'creatures': 'CREATURES'}
BSP_POSE = 'Edit this placement’s transform in its BSP source and rebuild the structure.'


def masked(value, names, options):
    mask = sum(1 << i for i in range(len(options)))
    bits = sum(1 << options.index(n) for n in names)
    return (value & ~mask) | bits


def task_values(task, raw):
    values = {}
    fields, settings = task['fields'], task['behaviour']
    for name, (offset, fmt, enum) in TASK_FIELDS.items():
        value = edits.options(enum).index(fields[name]) if enum else fields[name]
        values[offset] = struct.pack('<' + fmt, value)
    for name, (offset, fmt) in BEHAVIOUR.items():
        value = behaviour.options(name).index(settings[name]) if name in {'follow', 'dialogue'} else settings[name]
        values[offset] = struct.pack('<' + fmt, value)
    flags = struct.unpack_from('<H', raw)[0]
    options = edits.options('flags')
    for name, flag in edits.FLAGS.items():
        bit = 1 << options.index(flag)
        flags = flags | bit if fields[name] else flags & ~bit
    values[0] = struct.pack('<H', flags)
    exclusive = struct.unpack_from('<H', raw, 92)[0]
    values[92] = struct.pack('<H', exclusive | 1 if fields['exclusive'] else exclusive & ~1)
    for name, offset in MASKS.items():
        values[offset] = struct.pack('<H', masked(struct.unpack_from('<H', raw, offset)[0],
                                                 settings[name], behaviour.options(name)))
    return values


def objective_values(objective, raw):
    settings = objective['settings']
    return {16: struct.pack('<H', masked(struct.unpack_from('<H', raw, 16)[0], settings['flags'],
                                         behaviour.options('objective_flags'))),
            18: struct.pack('<h', settings['zone'])}


def fixed_properties_only(old, new):
    """No index retargeting, new strings, script compilation or block allocation."""
    if len(old) != len(new): return False
    for a, b in zip(old, new):
        if any(a.get(k) != b.get(k) for k in ('name', 'first', 'deleted')): return False
        if a['settings']['opposing'] != b['settings']['opposing']: return False
        if len(a['tasks']) != len(b['tasks']): return False
        for x, y in zip(a['tasks'], b['tasks']):
            if any(x.get(k) != y.get(k) for k in (*edits.LINKS, 'areas', 'conditions', 'directions', 'deleted')): return False
            if x['fields']['tag_name'] != y['fields']['tag_name']: return False
            for k in behaviour.SCRIPTS:
                if any(x['behaviour'][n] != y['behaviour'][n] for n in (k, k + '_index')): return False
    return True


class Memory:
    def __init__(self, session):
        self.session = session
        self.process = session.process
        self.expected = session.info().connections, native.model_context(self.process)
        self.root = self.expected[1][2]

    def block(self, address, stride, limit):
        pointer,count,guards=self.block_data(address,stride,limit)
        return [pointer+i*stride for i in range(count)],guards

    def block_data(self,address,stride,limit):
        """Resolve packed large arrays without making one Python object per row."""
        header = self.process.read(address, 12)
        count, token, _ = struct.unpack('<III', header)
        if count > limit: raise ValueError('Unexpected Sapien tag block size')
        guards = [(address, header)]
        if not count: return 0,0,guards
        table = self.process.base + TABLE + (token >> 28) * 8
        base = self.process.read(table, 8)
        guards.append((table, base))
        pointer = (struct.unpack('<Q', base)[0] + token * 4) & 0xffffffffffffffff
        if not 0x10000 <= pointer < 0x00007fffffffffff - count * stride:
            raise ValueError('Invalid Sapien tag block address')
        return pointer,count,guards

    def check(self):
        native.check_context(self.session, self.expected)


def editor_folder_guards(owner, document, folders, assigned):
    if not assigned:
        return []
    offset, stride = root_layout()['editor folders']
    if stride != 260:
        raise PendingEdit('Unverified Reach editor folder layout.')
    addresses, guards = owner.block(owner.root + offset, stride, 32767)
    rows = block(document.tag.root(), 'editor folders')
    indices = {index for slot in assigned for index, _ in folder_chain(folders, slot)}
    for index in sorted(indices):
        if index >= len(addresses):
            raise PendingEdit('The selected editor folder is missing in Sapien. Reload Live View.')
        # The parent index and terminated name identify the folder. Ignore padding.
        raw = bytes(rows[index].raw)
        data = raw[:4] + raw[4:].split(b'\0', 1)[0]
        if len(data) < stride:
            data += b'\0'
        address = addresses[index]
        if owner.process.read(address, len(data)) != data:
            raise PendingEdit('The selected editor folder differs in Sapien. Reload Live View.')
        guards.extend((address+i, data[i:i+64]) for i in range(0, len(data), 64))
    return guards


def root_layout():
    """Native schema sizes, never the serialized tag-file offsets."""
    from ..tags.scenario_markers import scenario_schema, field_name
    schema = scenario_schema('reach')
    sizes = {'long_integer': 4, 'short_integer': 2, 'char_integer': 1, 'real': 4,
             'angle': 4, 'tag_reference': 16, 'block': 12, 'data': 20, 'string_id': 4,
             'long_flags': 4, 'word_flags': 2, 'byte_flags': 1, 'short_enum': 2,
             'char_enum': 1, 'long_enum': 4, 'real_point_3d': 12, 'real_rectangle_3d': 24}
    root = schema['structs'][schema['blocks'][schema['block']]['struct']]
    offset, result = 0, {}
    for f in root['fields']:
        kind = f['type']
        if kind == 'struct': size = schema['structs'][f['definition']]['size']
        elif kind == 'array':
            array = schema['arrays'][f['definition']]
            size = array['count'] * schema['structs'][array['struct']]['size']
        elif kind in {'pad', 'skip', 'string'}: size = f['definition']
        elif kind in {'explanation', 'custom', 'terminator'}: size = 0
        else: size = sizes[kind]
        if kind == 'block':
            definition = schema['blocks'][f['definition']]
            result[field_name(f['name'])] = offset, schema['structs'][definition['struct']]['size']
        elif kind in {'angle', 'real', 'long_integer', 'short_integer', 'string_id', 'word_flags'}:
            result[field_name(f['name'])] = offset, size
        offset += size
    if offset != root['size'] or result['ai objectives'] != (0x734, 36):
        raise UnsupportedEdit('Reach scenario schema differs from the verified Sapien build')
    return result


def checked_placement_id(raw, authored, category, index):
    """Keep Sapien's packed ID after checking the engine's identity fields."""
    if raw != authored.pack():
        live = ObjectIdentifier(*struct.unpack('<IhBB', raw))
        if live.origin_bsp < -1 or live.key != authored.key:
            raise ValueError(f'Loaded {category}[{index}] object ID differs from the tag '
                             f'(saved {authored.encode()}, loaded {raw.hex()})')
    return raw


def placement_pose(row):
    from ..tags.scenario_objects import native_field
    position = native_field(row, ('object data', 'position')).value
    rotation = native_field(row, ('object data', 'rotation')).value
    scale = native_field(row, ('object data', 'scale')).value
    return struct.pack('<7f', position.x, position.y, position.z, rotation.yaw, rotation.pitch, rotation.roll, scale)


class Objects(Memory):
    def __init__(self, session, tags_root, source):
        super().__init__(session)
        from ..tags.scenario import ScenarioDocument
        from ..tags.backend import read_only_tags
        from ..tags.scenario_object_resource_merge import GROUPS, LOCAL_PALETTES
        from ..tags.scenario_objects import object_types
        from ..tags.scenario_resource_layout import linked_object_resource
        categories = {name: (category, local) for category, (_, fields) in GROUPS.items() if category != 'LIGHTS'
                      for local, name, _, _ in fields}
        self.rows = {}
        self.linked_palettes = {}
        self.mixed_linked = set()
        self.compiled_poses = set()
        self.offsets = root_layout()
        self.source = key(source)
        if self.source.removesuffix('.scenario') != key(self.expected[1][0]):
            raise ValueError('Object markers belong to another scenario')
        with read_only_tags(), ScenarioDocument(Path(tags_root) / source, tags_root=tags_root, game='reach', must_exist=True) as doc:
            for name, palette, *_ in object_types('reach'):
                root = doc.tag.root()
                authored, palette_rows = block(root, name), block(root, palette)
                try:
                    rows = self.read_category(doc, name, palette, authored, palette_rows,
                                              verify_palette=name in LINKED_CATEGORIES)
                except ValueError:
                    if name not in categories:
                        raise
                    category, local = categories[name]
                    if (resource := linked_object_resource(doc, category)) is None:
                        raise
                    # Verify the resource against the native placements before
                    # allowing unrelated placement and environment edits.
                    split = resource.root()
                    separate, separate_palette = block(split, local), block(split, LOCAL_PALETTES.get(palette, palette))
                    try:
                        self.read_category(doc, name, palette, separate, separate_palette, verify_palette=True)
                    except ValueError:
                        paths = self.read_mixed_category(doc, name, palette,
                                                        ((authored, palette_rows), (separate, separate_palette)))
                        self.mixed_linked.add(name)
                    else:
                        paths = tuple(key(ref.RelativePathWithExtension) if (ref := doc.reference(row, 'name'))
                                      else '' for row in separate_palette)
                    self.linked_palettes[name] = paths
                    continue
                if self.rows.keys() & rows.keys():
                    raise ValueError('Scenario contains duplicate object IDs')
                self.rows.update(rows)
        self.check()

    def read_mixed_category(self, doc, name, palette, sources):
        """Verify a native union of root and linked placements without owning its slots."""
        from .sapien_clusters import reference_name
        from ..tags.scenario_objects import object_identifier
        expected, known_paths = {}, {}
        empty = False
        error = f'Loaded {name} placements differ from the scenario and its linked resource; reload Live View'
        for rows, palette_rows in sources:
            paths = []
            for row in palette_rows:
                if (value := row.field('name').value) and (ref := doc.reference(row, 'name')):
                    path = key(ref.RelativePathWithExtension)
                    known_paths[value[0], key(value[1])] = path
                    paths.append(path)
                else:
                    paths.append('')
                    empty = True
            seen = set()
            for row in rows:
                identity = object_identifier(row)
                slot = row.field('type').value
                if identity is None or identity.key in seen or not -1 <= slot < len(paths):
                    raise ValueError(error)
                seen.add(identity.key)
                expected.setdefault(identity.key, set()).add((paths[slot] if slot >= 0 else '', placement_pose(row)))
        offset, stride = self.offsets[palette]
        definitions, guards = self.block(self.root + offset, stride, 32768)
        guards = list(guards)
        live_paths = []
        for address in definitions:
            raw = self.process.read(address, 16)
            guards.append((address, raw))
            group, _, length, datum = struct.unpack('<4I', raw)
            if not length and datum == 0xffffffff and empty:
                live_paths.append('')
                continue
            path = known_paths.get((group, reference_name(self, raw, guards, group=group, label=name)))
            if path is None:
                raise ValueError(error)
            live_paths.append(path)
        offset, stride = self.offsets[name]
        addresses, block_guards = self.block(self.root + offset, stride, 32768)
        guards.extend(block_guards)
        if len(addresses) != len(expected):
            raise ValueError(error)
        for address in addresses:
            raw = self.process.read(address, 68)
            guards.append((address, raw))
            identity = ObjectIdentifier(*struct.unpack_from('<IhBB', raw, 60))
            slot, = struct.unpack_from('<h', raw)
            if identity.origin_bsp < -1 or not -1 <= slot < len(live_paths):
                raise ValueError(error)
            path = live_paths[slot] if slot >= 0 else ''
            from_bsp = identity.source == 0 and identity.origin_bsp >= 0
            if not any(path == tag and (from_bsp or same_pose_bytes(raw[8:36], pose))
                       for tag, pose in expected.pop(identity.key, ())):
                raise ValueError(error)
        if any(self.process.read(address, len(raw)) != raw for address, raw in guards):
            raise ValueError(f'Sapien changed the {name} placements during resource verification; reopen Live View')
        return tuple(live_paths)

    def read_category(self, doc, name, palette, authored, palette_rows, *, verify_palette=False):
        from ..tags.scenario_objects import object_identifier, native_field

        layout = self.offsets
        offset, stride = layout[name]
        addresses, guards = self.block(self.root + offset, stride, 32768)
        if len(authored) != len(addresses):
            raise ValueError('Scenario object structure changed; save and reload Live View')
        offset, stride = layout[palette]
        definitions, definition_guards = self.block(self.root + offset, stride, 32768)
        rows = {}
        if verify_palette:
            from .sapien_clusters import reference_name
            if len(palette_rows) != len(definitions):
                raise ValueError(f'Loaded {name} palette differs from its tag')
            for item, address in zip(palette_rows, definitions):
                if ref := item.field('name').value:
                    raw = self.process.read(address, 16)
                    if reference_name(self, raw, [], group=ref[0], label=name) != key(ref[1]):
                        raise ValueError(f'Loaded {name} tag differs from its palette')
        for ordinal, (row, address) in enumerate(zip(authored, addresses)):
            identity = object_identifier(row)
            if identity is None:
                continue
            raw = self.process.read(address, 88)
            live_id = checked_placement_id(raw[60:68], identity, name, ordinal)
            index = struct.unpack_from('<h', raw)[0]
            if verify_palette and index != row.field('type').value:
                raise ValueError(f'Loaded {name} placement uses a different palette slot')
            if not 0 <= index < len(definitions):
                continue
            if index >= len(palette_rows):
                raise ValueError('Sapien object palette differs from the tag; reload Live View')
            definition = self.process.read(definitions[index], 16)
            tag = struct.unpack_from('<I', definition, 12)[0]
            field = native_field(row, ('object data', 'parent id')).as_struct()
            # Attached transforms require their own guarded placement path.
            if field.field('parent object').value >= 0 or any(field.field(n).value for n in ('parent marker', 'connection marker')):
                continue
            # Accept only the engine's normalization of authored placement poses.
            if not same_pose_bytes(raw[8:36], placement_pose(row)):
                if identity.source == 0 and identity.origin_bsp >= 0:
                    # Reach can restore a structure placement's transform
                    # from the compiled BSP while retaining its scenario ID.
                    self.compiled_poses.add(identity.key)
                    continue
                raise ValueError(f'Loaded {name}[{ordinal}] transform differs from the tag; reload Live View')
            if identity.key in rows:
                raise ValueError('Scenario contains duplicate object IDs')
            ref = doc.reference(palette_rows[index], 'name')
            tag_path = ref.RelativePathWithExtension if ref else ''
            rows[identity.key] = dict(address=address, pose=raw[8:36], tag=tag, live_id=live_id,
                definition=tag_path, guards=guards + definition_guards + [(address, raw[:4]),
                (address + 60, raw[60:88]), (definitions[index], definition)])
        return rows


    def apply(self, transform, deadline, *, inspect=False, physics_moves=None):
        from .object_transform import basis
        transform.validate()
        self.check()
        if key(transform.source_scenario) != self.source or transform.identifier is None:
            raise ValueError('Import this scenario object to restore its source identity')
        if transform.identifier.key in self.compiled_poses:
            raise ValueError(BSP_POSE)
        row = self.rows.get(transform.identifier.key)
        if row is None: raise ValueError('This placement is new, attached or missing; save and reload Live View')
        if key(transform.definition) != key(row['definition']):
            raise ValueError('Object tag changed; save and reload Live View')
        after = struct.pack('<7f', *transform.position, *transform.rotation, transform.scale)
        if not inspect and same_pose_bytes(after, row['pose']): return None
        forward, up = basis(*transform.rotation)
        payload = row['live_id'] + struct.pack('<I10fII', row['tag'], *transform.position,
                    *forward, *up, transform.scale, 0, int(not inspect))
        writes = [] if inspect else [(row['address'] + 8, row['pose'], after)]
        result = native.exchange(self.session, self.expected, row['guards'], writes, deadline, pose=payload)
        if not inspect:
            if physics_moves is not None:
                identity = transform.identifier.key
                handle = result[0]
                pending = physics_moves.get(identity)
                before = pending[0] if pending and pending[2] == handle else row['pose']
                if same_pose_bytes(before, after):
                    physics_moves.pop(identity, None)  # A cancelled drag restored its pose.
                else:
                    physics_moves[identity] = before, transform, handle
            row['pose'] = after
        return result

    def wake(self, client, deadline, transform, handle, *, allowed):
        """Resolve the still-active instance before waking its salted handle."""
        from .reach_model import _request
        try:
            current, *_ = self.apply(transform, deadline, inspect=True)
        except ValueError as exc:
            if any(reason in str(exc) for reason in ('no active object', 'Attached objects', 'new, attached or missing', 'Object tag changed')):
                return True
            raise
        if current != handle:
            return True  # An editor rebuild or zone switch can replace the instance.
        if not allowed():
            return False
        literal = handle if handle < 0x80000000 else handle - 0x100000000
        exists = f'(>= (object_get_health {literal}) 0)'
        _request(client, deadline, f'(begin (if {exists} (object_wake_physics {literal})) {exists})')
        return True


def same_pose_bytes(a, b):
    import math
    x, y = struct.unpack('<7f', a), struct.unpack('<7f', b)
    return (all(abs(i-j) < 1e-4 for i,j in zip(x[:3],y[:3]))
            and all(abs(math.remainder(i-j, math.tau)) < 1e-5 for i,j in zip(x[3:6],y[3:6]))
            and abs((x[6] or 1.)-(y[6] or 1.)) < 1e-5)


class Objectives(Memory):
    def __init__(self, session, tags_root, source, baseline=None):
        super().__init__(session)
        if key(source).removesuffix('.scenario') != key(self.expected[1][0]):
            raise ValueError('The objective draft belongs to another scenario')
        from ..tags.scenario import ScenarioDocument
        from ..tags.backend import read_only_tags
        with read_only_tags():
            self.document = ScenarioDocument(Path(tags_root) / source, tags_root=tags_root, game='reach', must_exist=True)
        self.accepted = edits.snapshot(self.document)
        if baseline is None: baseline = self.accepted
        if self.accepted != baseline:
            raise ValueError('Objective draft and scenario differ; save and reload Live View')
        addresses, self.guards = self.block(self.root + 0x734, 36, 64)
        if len(addresses) != len(baseline): raise ValueError('Loaded objective count differs from the tag')
        self.rows = {}
        for oi, address in enumerate(addresses):
            raw = self.process.read(address, 36)
            guards = self.guards + [(address, raw[:4]), (address + 20, raw[20:22])]
            self._bind((oi, -1), address, raw, guards, objective_values(baseline[oi], raw))
            tasks, task_guards = self.block(address + 24, 132, 100)
            if len(tasks) != len(baseline[oi]['tasks']): raise ValueError('Loaded task count differs from the tag')
            for ti, task in enumerate(tasks):
                raw = self.process.read(task, 132)
                identity = [(task + 64, raw[64:76])]
                self._bind((oi, ti), task, raw, guards + task_guards + identity,
                           task_values(baseline[oi]['tasks'][ti], raw))
        self.check()
        from .sapien_objective_tree import TreeEditor
        self.tree = self.staging = TreeEditor(self)
        self.baseline = deepcopy(baseline)

    def _bind(self, index, address, raw, guards, values):
        if any(raw[offset:offset + len(value)] != value for offset, value in values.items()):
            raise ValueError(f'Loaded objective/task {index} differs from the tag; reload Live View')
        self.rows[index] = address, raw, guards, values

    def task_values(self, task, raw, *, accepted=False):
        values = task_values(task, raw)
        if hasattr(self,'ai'):
            values = self.ai.project_task_values(values,self.ai_reference_source if accepted else None)
        return values

    def acknowledge_ai_source(self):
        if hasattr(self,'tree'):self.tree.slots.acknowledge(self.accepted)
        if hasattr(self,'ai'): self.ai_reference_source = deepcopy(self.ai.source_keys)
        if hasattr(self,'ai'): self.ai_reference_validation = deepcopy(getattr(self.ai,'task_reference_draft',None))
        if hasattr(self,'navigation'): self.navigation_source = self.navigation.source_revision

    def objective_values(self, objective, raw, *, accepted=False):
        values = objective_values(objective, raw)
        if hasattr(self, 'navigation'):
            source = self.navigation_source if accepted else self.navigation.source_revision
            values[18] = struct.pack('<h', self.navigation.zone(objective['settings']['zone'], source))
        return values

    def apply(self, desired, deadline, *, baseline=None, performance_preview=None):
        self.check()
        baseline = self.baseline if baseline is None else baseline
        compiled=getattr(self.session,'sapien_compilation_metadata',None)
        if compiled and compiled[0]==self.expected and baseline==desired==compiled[1] and desired!=self.accepted:
            from .sapien_live_scripts import same_authored
            if same_authored(self.accepted,desired):
                from ..tags.backend import read_only_tags
                from ..tags.scenario import ScenarioDocument
                with read_only_tags(),ScenarioDocument(self.document.system_path,tags_root=self.document.tags_root,game='reach',must_exist=True) as document:
                    if edits.snapshot(document)!=baseline:raise ValueError('Compiled script metadata differs from the saved scenario')
                    self.tree.slots=self.tree.slots.plan(desired,desired)
                    self.accepted=deepcopy(desired);self.baseline=deepcopy(baseline)
                    self.acknowledge_ai_source();self.tree.capture();self.rebind()
                    self.tree.add_baseline(baseline,document)
                return ''
        source_changed = hasattr(self,'ai') and self.ai_reference_source != self.ai.source_keys
        source_changed |= hasattr(self,'ai') and getattr(self,'ai_reference_validation',None) != getattr(self.ai,'task_reference_draft',None)
        source_changed |= hasattr(self,'navigation') and self.navigation_source != self.navigation.source_revision
        if desired == self.accepted and not source_changed:
            if baseline != self.baseline:
                try: self.tree.validate(baseline, desired)
                except ValueError as exc: return str(exc)
                self.baseline = deepcopy(baseline)
            return ''
        from .sapien_objective_tree import normalized, same_saved_snapshot
        saved_snapshot = (self.navigation.objective_snapshot(self.accepted, self.navigation_source)
                          if hasattr(self,'navigation') else normalized(self.accepted))
        if baseline == desired and same_saved_snapshot(saved_snapshot, desired):
            self.tree.validate(baseline,desired)
            self.tree.slots=self.tree.slots.plan(baseline,desired)
            self.accepted = deepcopy(desired)
            self.baseline = deepcopy(baseline)
            self.acknowledge_ai_source()
            self.rebind()
            return ''
        fixed = fixed_properties_only(self.accepted, desired)
        changed_rows = {}
        guards, writes = [], []
        if fixed:
            # A single Blender edit can change several task rows. Guard and
            # publish them together so a rejected row cannot leave changes
            # applied to other tasks from the same draft.
            try: self.tree.validate(baseline,desired)
            except ValueError as exc: return issue(exc)
            for (oi,ti), (address,raw,row_guards,before) in self.rows.items():
                after = (self.objective_values(desired[oi], raw) if ti < 0 else self.task_values(desired[oi]['tasks'][ti], raw))
                fields = [(address+offset,before[offset],value) for offset,value in after.items() if before[offset]!=value]
                if fields:
                    writes.extend(fields)
                    guards.extend(row_guards)
                    changed_rows[oi,ti] = address,raw,row_guards,after
            guards = native.pack_guards(guards)
            fixed = len(guards)+len(writes) <= native.MAX_ROWS
        status = ''
        if fixed:
            if writes: native.exchange(self.session, self.expected, guards, writes, deadline)
        else:
            try: status = self.tree.apply(baseline, desired, deadline, performance_preview=performance_preview)
            except PendingEdit as exc: return issue(exc)
        try:
            self.check()
            self.accepted = deepcopy(desired)
            self.baseline = deepcopy(baseline)
            self.acknowledge_ai_source()
            if fixed:
                self.rows.update(changed_rows)
                self.tree.capture()
            else:
                self.rebind()
        except Exception:
            if not fixed or writes: self.process.sapien_sync_uncertain = True
            raise
        return status

    def rebind(self):
        """Bind compact Blender draft keys to persistent native tree slots."""
        om, tm = self.tree.slots.maps(self.accepted)
        addresses, self.guards = self.block(self.root + 0x734, 36, 64)
        self.rows = {}
        for oi, ni in om.items():
            if ni < 0: continue
            address = addresses[ni]
            raw = self.process.read(address,36)
            guards = self.guards + [(address,raw[:4]),(address+20,raw[20:22])]
            self._bind((oi,-1),address,raw,guards,self.objective_values(self.accepted[oi],raw,accepted=True))
            tasks, more = self.block(address+24,132,100)
            for ti, nt in tm[oi].items():
                if nt < 0: continue
                at = tasks[nt]
                raw = self.process.read(at,132)
                self._bind((oi,ti),at,raw,guards+more+[(at+64,raw[64:76])],self.task_values(self.accepted[oi]['tasks'][ti],raw,accepted=True))
