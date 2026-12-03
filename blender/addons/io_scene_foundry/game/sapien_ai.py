"""Blender-owned Reach Sapien AI definitions and reference-safe tree edits.

Stable live squad slots preserve unrelated runtime AI during structural edits.
Object and AI palettes share stable native slots. Script compilation is separate.
"""
from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path
import math
import struct
import time

from .sapien_authoring import Memory, root_layout
from .sapien_objective_tree import InitialAssignment, Layout, Node, PendingEdit
from .sapien_staging import Arena
from . import sapien_sync_native as native
from .object_transform import key
from .reach_model import quote
from . import sapien_ai_palettes as palette_refs
from ..tags import scenario_ai_edits as edits
from ..tags.scenario_markers import block_definition


def quoted_target(*components):
    if any(not value.strip() or '/' in value for value in components):
        raise PendingEdit('Select a named AI entry without a slash in its name.')
    try:
        return quote('/'.join(components))
    except ValueError as exc:
        raise PendingEdit(str(exc)) from exc


def rows(state):
    """Native identity, stable Blender key, flat editable values."""
    groups = {g['key']: g['native'] for g in state['groups']}
    for g in state['groups']:
        yield ('group', g['native']), g['key'], dict(name=g['name'], parent=groups.get(g['parent'], -1), objective=g['objective'])
    for s in state['squads']:
        si = s['native']
        yield ('squad', si), s['key'], dict(s['fields'], parent=groups.get(s['parent'], -1))
        cells = {c['key']: c['native'] for c in s['cells']}
        for c in s['cells']:
            yield ('cell', si, c['native']), c['key'], dict(c['fields'], choices=deepcopy(c['choices']))
        for p in s['points']:
            yield ('point', si, p['native']), p['key'], dict(p['fields'], cell=cells.get(p['cell'], -1), frame=edits.spawn_frame(p),
                position=p['position'][:], rotation=p['rotation'][:])
        for formation in s.get('formations', ()):
            yield ('formation', si, formation['native']), formation['key'], formation_values(formation)


def formation_values(formation):
    return dict(formation['fields'], position=formation['position'][:], rotation=formation['rotation'][:],
                frame=formation['frame'], conditions=formation['conditions'])


def live_spawn_frame(table, binding):
    if (not isinstance(binding, (tuple, list)) or len(binding) != 3 or
            type(binding[0]) is not int or binding[0] < 0 or type(binding[1]) is not int or binding[1] < -1):
        raise PendingEdit('The spawn reference frame is unresolved. Reload AI placements.')
    index, bsp, signature = binding
    if edits.pose_binding(table, index, bsp) == list(binding):
        return index
    matches = [i for i, frame in enumerate(table) if frame.pack().hex() == signature]
    if len(matches) != 1 or edits.pose_binding(table, matches[0], bsp) is None:
        raise PendingEdit('The spawn reference frame is missing or ambiguous in Sapien. Reload AI placements.')
    return matches[0]


def spawn_frame_publication(owner, bindings):
    from .sapien_reference_frames import FramePublication
    pending = {}
    for binding in bindings:
        if binding and (frame := edits.draft_frame(binding[0])) is not None:
            if frame.pack().hex() != binding[2]:
                raise PendingEdit('The draft spawn frame does not match its object node.')
            pending[frame] = None
    if pending:
        return FramePublication(owner, tuple(pending), may_add=pending)


def local_pose_guards(owner, bindings, targets=(), slots=None, planned=None):
    if not bindings and not targets:
        return []
    from .sapien_reference_frames import read_table
    table, _, guards = read_table(owner)
    for index, bsp, expected in bindings:
        actual = edits.pose_binding(table, index, bsp)
        if not actual or not expected or expected[1:] != actual[1:]:
            raise PendingEdit('The local pose reference frame differs from the running scenario. Reload AI placements.')
    for identity, binding in targets:
        slot = live_spawn_frame(planned.layout if planned else table, binding)
        if slots is not None:
            slots[identity] = slot
    return guards


def topology(state):
    return ([g['native'] for g in state['groups']], [(s['native'], s['branch'],
        [c['native'] for c in s['cells']], [p['native'] for p in s['points']],
        [f['native'] for f in s.get('formations', ())]) for s in state['squads']])


def saved_rows_acknowledged(writer, saved):
    """Compare a compact saved selector with the node Sapien has acknowledged."""
    if topology(saved) != topology(writer.initial):
        return False
    for identity, _, row in rows(saved):
        accepted = writer.accepted.get(identity)
        if accepted is None:
            return False
        if identity[0] in {'point', 'formation'}:
            _, si, index = identity
            family = 'points' if identity[0] == 'point' else 'formations'
            source = saved['squads'][si][family][index].get('pose_frame')
            live = writer.model['squads'][si][family][index].get('pose_frame')
            if source or live:
                if not source or not live or source[1:] != live[1:] or identity in writer.frame_conflicts:
                    return False
                row['frame'] = accepted['frame']
        if not edits.equal(row, accepted):
            return False
    return True


DEFINITIONS = dict(group='squad_groups_block', squad='squads_block_struct',
                   cell='cell_block_struct', point='spawn_points_block_struct', formation='spawn_formation_block_struct')
SCRIPT = dict(cell='Placement script', point='placement script', formation='placement script')
NATIVE_FIELD = {'objective': 'initial objective', 'rotation': 'facing (yaw, pitch)',
                'conditions': 'place on', 'frame': 'reference frame'}


def choice_nodes(layout, definition, name, field, choices, templates):
    offsets = {label: at for label, at, _, _ in layout.fields(definition)}
    size = layout.schema['structs'][definition]['size']
    nodes = []
    for i, choice in enumerate(choices):
        raw = bytearray(templates[i]) if i < len(templates) else bytearray(size)
        if 'conditions' in choice or name == edits.EQUIPMENT:
            # Each weighted choice carries its own conditions after a removal,
            # including two rows that reference the same palette entry.
            raw[:offsets[field]] = bytes.fromhex(choice.get('conditions', edits.DEFAULT_CONDITIONS))
        elif i >= len(templates):
            struct.pack_into('<H', raw, 0, 15)
        struct.pack_into('<h', raw, offsets[field], choice['index'])
        struct.pack_into('<h', raw, offsets['chance'], choice['chance'])
        nodes.append(Node(definition, raw))
    return nodes


class Placements(Memory):
    def __init__(self, session, tags_root, source, objectives):
        super().__init__(session)
        native.require_ready(self.process)
        if key(source).removesuffix('.scenario') != key(self.expected[1][0]):
            raise ValueError('AI placements belong to another scenario')
        from ..tags.backend import read_only_tags
        from ..tags.scenario import ScenarioDocument
        self.objectives, self.layout = objectives, Layout()
        with read_only_tags():
            doc = ScenarioDocument(Path(tags_root)/source, tags_root=tags_root, game='reach', must_exist=True)
            self.initial = edits.snapshot(doc)
        self.document = doc
        self.model = deepcopy(self.initial)
        from .sapien_ai_slots import Slots
        self.slots = Slots(self.model)
        self.loaded_palettes = deepcopy(self.initial['palettes'])
        from .sapien_ai_references import source_keys, References
        self.source_keys = source_keys(self.model)
        self.baseline_token = edits.encode(self.model)
        self.baseline_state = deepcopy(self.model)
        self.bind(self.model, verify=True)
        from .sapien_ai_tree import Staging
        self.staging = Staging(self)
        from .sapien_palettes import shared
        self.palette_loader = shared(self)
        self.palette_loader.listeners.append(self)
        self.palettes_changed()
        self.references = References(self)
        self.ai_reference_addresses = set()
        self.objectives.ai = self
        self.objectives.ai_reference_source = deepcopy(self.source_keys)
        tree = self.objectives.tree
        # Its first baseline predates binding this companion writer.
        tree.baselines = {(k[0], self.baseline_token) if isinstance(k, tuple) and not k[1] else k: v
                          for k,v in tree.baselines.items()}
        self.initial_references()

    rows = staticmethod(rows)

    def live_names(self, name='squads'):
        active={r['key']:r['fields']['name'] if name=='squads' else r['name'] for r in self.model[name]}
        return tuple(active.get(k,'') for k in self.slots.keys[name])

    def palettes_changed(self):
        from .sapien_palettes import AI_CATEGORIES
        self.loaded_palettes = self.palette_loader.ai_paths()
        self.initial['palettes'] = deepcopy(self.loaded_palettes)
        self.model['palettes'] = deepcopy(self.loaded_palettes)
        self.palette_guards = self.palette_loader.guards(AI_CATEGORIES.values())

    def adopt_baseline(self, baseline):
        token = edits.encode(baseline)
        if token == self.baseline_token: return
        self.staging.document(baseline)  # Verify/cache the saved file before adoption.
        from .sapien_ai_references import source_keys
        self.baseline_state = deepcopy(baseline)
        self.baseline_token = token
        self.source_keys = source_keys(baseline)

    def owned_guards(self, identities=None):
        guards = list(self.palette_guards)
        for identity in self.bindings if identities is None else identities:
            if identity[0] == 'cell' and self.initial['squads'][identity[1]]['branch'] != 'designer': continue
            address, more, fields, values = self.bindings[identity]
            guards.extend(more)
            for name, raw in values.items():
                at = fields[NATIVE_FIELD.get(name, name)][0]
                guards.append((address+at, self.objectives.tree.reference_values.get(address+at, raw)))
            if identity[0] == 'cell':
                for name in edits.CHOICES: guards.extend(self.choices[identity,name][3])
        return list(dict(guards).items())

    def action_guards(self, target):
        """Guard definitions used by this action and the selectors that resolve its name."""
        group_parents = {i[1]: row['parent'] for i, row in self.accepted.items() if i[0] == 'group'}
        squad_parents = {i[1]: row['parent'] for i, row in self.accepted.items() if i[0] == 'squad'}
        group_action = target[0] == 'group'
        if group_action:
            children = {}
            for group, parent in group_parents.items():
                children.setdefault(parent, []).append(group)
            groups, pending = set(), [target[1]]
            while pending:
                group = pending.pop()
                if group in groups:
                    raise PendingEdit('The selected squad group has a parent cycle.')
                groups.add(group)
                pending.extend(children.get(group, ()))
            squads = {s for s, parent in squad_parents.items() if parent in groups}
            parent = group_parents[target[1]]
        else:
            squads, groups = {target[1]}, set()
            parent = squad_parents[target[1]]
        while parent >= 0:
            if parent in groups or parent not in group_parents:
                raise PendingEdit('The selected AI entry has an invalid squad group parent.')
            groups.add(parent)
            parent = group_parents[parent]

        selected = {i for i in self.bindings if i[1] in (groups if i[0] == 'group' else squads)}
        guards = self.owned_guards(selected)
        # The engine resolves a squad/group name globally. On a group action a
        # foreign group or squad could also be reparented into the selection.
        # Verify only these selectors on otherwise unrelated definitions.
        for identity, binding in self.bindings.items():
            if identity in selected or identity[0] not in {'squad', 'group'}:
                continue
            address, more, fields, values = binding
            guards.extend(more)
            for field in ('name', 'parent') if group_action else ('name',):
                guards.append((address + fields[field][0], values[field]))
        return native.pack_guards(guards)

    def check_action(self, target, deadline):
        guards = self.action_guards(target)
        if len(guards) > native.MAX_ROWS:
            raise PendingEdit('This AI selection exceeds the live validation limit. Select a smaller group or squad.')
        native.exchange(self.session, self.expected, guards, [], deadline)

    def initial_references(self, *, rebase=False, targets=None):
        """Current AI selectors are relocated whenever either tree changes."""
        tree = self.objectives.tree
        if rebase:
            for at in self.ai_reference_addresses:
                tree.reference_values.pop(at, None); tree.assignment_targets.pop(at, None)
            self.ai_reference_addresses.clear()
        references = []
        targets = targets or {}
        for identity,(address,guards,fields,values) in self.bindings.items():
            kind = identity[0]
            if kind not in {'squad','group'}: continue
            offsets = [fields['initial objective'][0]]
            if kind == 'squad': offsets.append(fields['initial task'][0])
            native_values = [(address+at,self.process.read(address+at,2)) for at in offsets]
            first = native_values[0][0]
            if first not in tree.assignment_targets:
                target = targets.get(self.identity_keys[identity])
                if target is None:
                    # bind(verify=True) checked the authored numeric selectors.
                    # Shipped scenarios can use the same task name in multiple rows.
                    target = InitialAssignment(*(struct.unpack('<h', raw)[0] for _, raw in native_values))
                tree.assignment_targets[first] = target
            for at, raw in native_values:
                tree.reference_values.setdefault(at,raw); self.ai_reference_addresses.add(at)
            references.append(dict(oi=-1,ti=-1 if kind=='squad' else None,values=native_values,
                                   guards=guards,root_block='squads' if kind=='squad' else 'squad groups'))
        return references

    def project_task_values(self, values, source=None, desired=None):
        from .sapien_ai_references import indices
        source = self.source_keys if source is None else source
        state = self.model if desired is None else desired
        mapping = self.slots.mapping(state) if hasattr(self,'slots') else indices(state)
        result = dict(values)
        for offset,kind in ((10,'squad'),(54,'group')):
            index = struct.unpack('<h',values[offset])[0]
            keys = source[kind]
            result[offset] = struct.pack('<h',mapping.get(keys[index],-1) if 0<=index<len(keys) else index)
        return result

    def update_model(self, updates, catalog):
        """Merge acknowledged fixed rows without changing their saved identities."""
        group_keys = [g['key'] for g in self.model['groups']]
        for identity,value in updates.items():
            kind = identity[0]; value = deepcopy(value)
            if kind == 'group':
                row = self.model['groups'][identity[1]]
                parent = value.pop('parent'); row.update(value)
                row['parent'] = group_keys[parent] if parent>=0 else ''
            elif kind == 'squad':
                row = self.model['squads'][identity[1]]; parent = value.pop('parent')
                row['fields'] = value; row['parent'] = group_keys[parent] if parent>=0 else ''
            elif kind == 'formation':
                row = self.model['squads'][identity[1]]['formations'][identity[2]]
                for name in ('position', 'rotation', 'frame', 'conditions'):
                    row[name] = value.pop(name)
                row['fields'] = value
            else:
                squad = self.model['squads'][identity[1]]
                row = squad['cells' if kind=='cell' else 'points'][identity[2]]
                if kind == 'cell': row['choices'] = value.pop('choices')
                else:
                    cell = value.pop('cell'); row['cell'] = squad['cells'][cell]['key'] if cell>=0 else ''
                    if 'frame' in value:
                        row['frame'] = value.pop('frame')
                    row['position'] = value.pop('position'); row['rotation'] = value.pop('rotation')
                row['fields'] = value
            if kind in {'point', 'formation'}:
                binding = catalog.get('pose_frames', {}).get(identity)
                if binding is not None:
                    row['pose_frame'] = list(binding)
                elif edits.spawn_frame(row) < 0:
                    row.pop('pose_frame', None)
        self.model['objectives'] = deepcopy(catalog['objectives'])

    def apply_structure(self, desired, baseline, deadline):
        self.check(); native.require_ready(self.process)
        self.adopt_baseline(baseline)
        if hasattr(self.objectives, 'patrols'):self.objectives.patrols.guard_squads(desired)
        from .sapien_ai_tree import canonical
        from .sapien_ai_slots import retired_squads
        planned_slots=self.slots.plan(desired)
        erased=retired_squads(self.model,desired,self.slots)
        requests, _, palette_paths = palette_refs.requests(self.palette_loader, desired['palettes'],
            {i: v for i, _, v in rows(canonical(desired))}, self.accepted)
        frame_plan = spawn_frame_publication(self, (row['pose_frame'] for row, _ in edits.draft_frame_rows(desired)))
        groups,squads,guards = self.staging.prepare(baseline,desired,palette_paths=palette_paths, frame_plan=frame_plan)
        groups,squads=planned_slots.arrange(desired,groups,squads,self.staging.physical)
        targets = {key:self.initial_assignment(key,row,desired['objectives'],identity[0])[2]
                   for identity,key,row in rows(canonical(desired)) if identity[0] in {'group','squad'}}
        writes,more = self.references.plan(desired,mapping=planned_slots.mapping(desired)); guards.extend(more)
        runtime=self.runtime_slots(deadline)
        guards.extend(runtime)
        o = self.objectives
        for (oi,ti),(address,raw,more,before) in o.rows.items():
            if ti<0: continue
            from .sapien_authoring import task_values
            # The incoming task namespace is compact; runtime selectors use
            # stable live squad/group slots, including after historical saves.
            values=task_values(o.accepted[oi]['tasks'][ti],raw)
            after=dict(values);mapping=planned_slots.mapping(desired)
            for at,kind in ((10,'squad'),(54,'group')):
                index=struct.unpack('<h',values[at])[0];keys=o.ai_reference_source[kind]
                after[at]=struct.pack('<h',mapping.get(keys[index],-1) if 0<=index<len(keys) else index)
            guards.extend(more)
            for at in (10,54):
                if before[at]!=after[at]: writes.append((address+at,before[at],after[at]))
                else: guards.append((address+at,before[at]))
        guards = native.pack_guards(guards)
        if len(guards)+len(writes)+2>native.MAX_ROWS:
            raise PendingEdit('This AI edit exceeds the live transaction limit; save and reload')
        p = self.process
        layout = root_layout()
        jobs, requests_for_blocks = [], []
        for name, nodes in (('squad groups', groups), ('squads', squads)):
            offset, stride = layout[name]
            address = self.root + offset
            old = p.read(address, 12)
            jobs.append((address, old, nodes))
            requests_for_blocks.append((len(nodes), stride, old[8:], block_definition('reach', name)['max_count']))
        pending = self.palette_loader.prepare(requests, deadline)
        with ExitStack() as cleanup:
            if frame_plan:
                cleanup.enter_context(frame_plan.stage(deadline))
                guards.extend(frame_plan.guards)
            palette_stage = self.palette_loader.stage(pending, deadline)
            cleanup.callback(palette_stage.close, deadline)
            guards.extend(palette_stage.guards)
            if len(dict(guards))+len(writes)+2+len(palette_stage.writes)>native.MAX_ROWS:
                raise PendingEdit('This AI palette edit exceeds the live transaction limit; save and reload')
            arena = Arena(self, capacity=len(jobs))
            cleanup.callback(arena.close, deadline)
            staged = arena.allocate_many(requests_for_blocks, deadline)
            self.staging.fill([(item.slot, nodes) for item, (_, _, nodes) in zip(staged, jobs)], deadline)
            changes = palette_stage.writes+[(at,old,item.header) for item,(at,old,_) in zip(staged,jobs)]+writes
            if frame_plan and frame_plan.write:
                changes.append(frame_plan.write)
            native.exchange(self.session,self.expected,native.pack_guards([*guards,*arena.guards]),changes,deadline,
                            ai_slots=(len(self.slots.keys['groups']),len(groups),len(self.slots.keys['squads']),len(squads),erased),
                            frame_append=frame_plan.append if frame_plan else None)
            if frame_plan:
                frame_plan.published = True
            for item, (_, old, _) in zip(staged, jobs):
                arena.published(item, old)
            palette_stage.committed()
        try:
            self.check()
            self.references.acknowledge(writes)
            self.slots=planned_slots
            self.model = palette_refs.state(desired, palette_paths)
            if hasattr(o, 'patrols'):o.patrols.squad_ack(deadline)
            self.bind(self.model)
            self.initial_references(rebase=True,targets=targets)
            o.rebind(); o.tree.capture()
            self.staging.remember(self.model)
        except Exception:
            p.sapien_sync_uncertain = True
            raise
        active={planned_slots.index('squads',s['key']) for s in desired['squads']}
        count=len(active.intersection(erased))
        return ('AI definitions synced; unrelated squads preserved' if not count else
                f'AI definitions synced; re-place {count} edited squad(s) to use their new starts')

    def runtime_slots(self, deadline):
        """Guard allocation state before any targeted erase or definition swap."""
        scratch=self.process.sapien_sync_callback+native.SCRATCH+0x700
        self.staging.operations([(21,scratch,0x448,0,0),(21,scratch+8,0x450,0,0)],deadline)
        pointers=struct.unpack('<QQ',self.process.read(scratch,16))
        guards=[]
        for name,pointer,stride in zip(('squads','groups'),pointers,(236,36)):
            if pointer<0x10000:raise PendingEdit('Sapien AI pools are not ready')
            raw=self.process.read(pointer,0x58)
            count=struct.unpack_from('<I',raw,0x44)[0]
            if (not raw[0x31] or struct.unpack_from('<Q',raw,0x20)[0]!=stride
                    or count!=len(self.slots.keys[name]) or struct.unpack_from('<I',raw,0x48)[0]!=count):
                raise PendingEdit('Sapien AI runtime slots changed outside Blender; reload Live View')
            guards.extend((pointer+at,raw[at:at+size]) for at,size in ((0x20,8),(0x31,1),(0x40,16),(0x50,8)))
        return guards

    def bind(self, state, *, verify=False):
        from .sapien_ai_tree import canonical
        previous_bsp_conflicts = {self.identity_keys[identity] for identity in getattr(self, 'formation_bsp_conflicts', ())}
        self.initial = canonical(state)
        self.identity_keys = {identity:key for identity,key,_ in rows(self.initial)}
        self.identities = {key:identity for identity,key in self.identity_keys.items()}
        self.accepted = {identity: value for identity, _, value in rows(self.initial)}
        self.bindings, self.choices, self.choice_templates, self.local = {}, {}, {}, set()
        self.frame_conflicts = set()
        self.spawn_frame_slots = {}
        frame_table = None
        self.formation_bsp_conflicts = {self.identities[k] for k in previous_bsp_conflicts if k in self.identities} if not verify else set()
        saved_bsps = {('formation', si, fi): edits.value(row, 'structure bsp', -1)
                      for si, squad in enumerate(edits.block(self.document.tag.root(), 'squads'))
                      for fi, row in enumerate(edits.block(squad, 'spawn formations'))} if verify else {}
        p = self.process
        groups, gg = self.block(self.root+0x38c, 40, 32768)
        squads, sg = self.block(self.root+0x398, 108, 32768)
        if len(groups) != len(self.slots.keys['groups']) or len(squads) != len(self.slots.keys['squads']):
            raise ValueError('Loaded AI structure differs from the tag; reload Live View')
        def bind(identity, address, guards):
            nonlocal frame_table
            definition = DEFINITIONS[identity[0]]
            fields = {name: (at, size, spec) for name,at,size,spec in self.layout.fields(definition)}
            values = {}
            for name, value in self.accepted[identity].items():
                if name in {'choices', 'rotation'}: continue
                native_name = NATIVE_FIELD.get(name, name)
                at,size,spec = fields[native_name]
                raw = p.read(address+at, size)
                if name == 'frame':
                    family = 'points' if identity[0] == 'point' else 'formations'
                    binding = self.initial['squads'][identity[1]][family][identity[2]].get('pose_frame')
                    if binding and frame_table is None:
                        from .sapien_reference_frames import read_table
                        frame_table = read_table(self)[0]
                    physical, = struct.unpack('<h', raw)
                    if (binding and (not 0 <= physical < len(frame_table) or frame_table[physical].pack().hex() != binding[2])
                            or not binding and physical != value):
                        self.frame_conflicts.add(identity)
                elif verify and spec['type'] != 'string_id' and raw != (bytes.fromhex(value) if name == 'conditions' else self.pack(spec, value)):
                    raise ValueError(f'Loaded AI {identity} {name} differs from the tag; reload Live View')
                values[name] = raw
            if identity[0] in {'point', 'formation'}:
                rotation_at = fields['facing (yaw, pitch)'][0]
                values['rotation'] = p.read(address+rotation_at, 12)
            if identity[0] == 'formation':
                for name in ('reference frame', 'structure bsp', 'placement script index', 'point set', 'patrol mode', 'points'):
                    at, size, _ = fields[name]
                    raw = p.read(address+at, size)
                    guards = [*guards, (address+at, raw)]
                    if name == 'structure bsp' and verify and struct.unpack('<h', raw)[0] != saved_bsps[identity]:
                        self.formation_bsp_conflicts.add(identity)
                    if name == 'structure bsp':
                        self.spawn_frame_slots[identity] = struct.unpack('<h', values['frame'])[0], struct.unpack('<h', raw)[0]
            if identity[0] == 'point':
                frame = values['frame']
                guards = [*guards, (address+fields['reference frame'][0], frame)]
                selector, = struct.unpack('<h', frame)
                bsp = values['structure bsp']
                self.spawn_frame_slots[identity] = selector, struct.unpack('<h', bsp)[0]
                if selector >= 0:
                    self.local.add(identity)
                    guards = [*guards, (address + fields['structure bsp'][0], bsp)]
            self.bindings[identity] = (address, guards, fields, values)
        for i,g in enumerate(self.initial['groups']):bind(('group',i),groups[self.slots.index('groups',g['key'])],gg)
        for i,s in enumerate(self.initial['squads']):
            at=squads[self.slots.index('squads',s['key'])]
            bind(('squad',i),at,sg)
            state = self.initial['squads'][i]
            points,pg = self.block(at+60,124,256)
            formation_offset, _, spec = self.bindings[('squad',i)][2]['spawn formations']
            formation_block = self.layout.schema['blocks'][spec['definition']]
            stride = self.layout.schema['structs'][formation_block['struct']]['size']
            formations, fg = self.block(at+formation_offset, stride, formation_block['max_count'])
            cells,cg = self.block(at+(84 if state['branch']=='designer' else 96),108,256)
            if (len(points)!=len(state['points']) or len(cells)!=len(state['cells'])
                    or len(formations)!=len(state.get('formations', ()))):
                raise ValueError('Loaded AI children differ from the tag; reload Live View')
            for j,where in enumerate(points): bind(('point',i,j),where,sg+pg)
            for j, where in enumerate(formations): bind(('formation',i,j), where, sg+fg)
            for j,where in enumerate(cells):
                identity=('cell',i,j);bind(identity,where,sg+cg)
                for name in edits.CHOICES:
                    offset,_,spec=self.bindings[identity][2][name]
                    definition=self.layout.child(spec)
                    stride=self.layout.schema['structs'][definition]['size']
                    addresses,guards=self.block(where+offset,stride,8)
                    raw=[p.read(a,stride) for a in addresses]
                    self.choices[identity,name]=(where+offset,definition,raw,guards+list(zip(addresses,raw)))
                    self.choice_templates[identity,name]=raw[:]
        if hasattr(self, 'palette_loader'): self.palettes_changed()
        else:
            self.palette_guards=[]
            for kind,(name,_,_) in edits.PALETTES.items():
                offset,stride=root_layout()[name]
                addresses,guards=self.block(self.root+offset,stride,32768)
                if len(addresses)!=len(self.initial['palettes'][kind]):
                    raise ValueError('Loaded AI palette differs from the tag')
                self.palette_guards.extend(guards)
        self.check()

    @staticmethod
    def pack(spec,value):
        kind=spec['type']
        if kind=='string':
            raw=value.encode('ascii')
            if len(raw)>31: raise PendingEdit('AI names must be at most 31 characters')
            return raw.ljust(32,b'\0')
        if kind=='real_point_3d': return struct.pack('<3f',*value)
        if kind=='real': return struct.pack('<f',value)
        return struct.pack('<h',value)

    def selected_assignment(self, row, catalog, kind):
        field='objective' if kind=='group' else 'initial objective'
        oi,ti=row[field],row.get('initial task',-1)
        if oi<0:
            if ti>=0: raise PendingEdit('Choose an initial objective before its task')
            return InitialAssignment(-1)
        try:
            obj=catalog[oi]
            if obj.get('deleted'): raise IndexError
            name=obj['name']; task=obj['tasks'][ti] if ti>=0 else None
        except (IndexError,KeyError): raise PendingEdit('The selected initial objective/task is pending deletion')
        slots=self.objectives.tree.slots
        # The Blender selector is an index. Use it directly when this catalog
        # row has reached the live writer, even if task names repeat.
        if oi<len(slots.current):
            current=slots.current[oi]
            if current['name']==name and obj['tasks']==[
                    t['fields']['tag_name'] + (' (pending deletion)' if t.get('deleted') else '') for t in current['tasks']]:
                objectives,tasks=slots.maps()
                if objectives[oi]>=0 and (ti<0 or tasks[oi][ti]>=0):
                    return InitialAssignment(objectives[oi],tasks[oi].get(ti,-1))
        current=slots.names()
        matches=[i for i,o in enumerate(current) if o['name']==name]
        if len(matches)!=1: raise PendingEdit('Sync the initial objective before placing this squad')
        index=matches[0]; tasks=current[index]['tasks']
        matches=[i for i,t in enumerate(tasks) if t==task] if task is not None else [-1]
        if len(matches)!=1: raise PendingEdit('Sync the initial task before placing this squad')
        return InitialAssignment(index,matches[0])

    def initial_assignment(self, key, row, catalog, kind):
        tree = self.objectives.tree
        identity = self.identities.get(key)
        previous = self.accepted.get(identity)
        fields = ('objective',) if kind=='group' else ('initial objective','initial task')
        target = None
        if previous is not None and all(previous[f]==row[f] for f in fields):
            # Retain the exact native target across unrelated edits and block
            # relocation, even if retired now and restored by objective undo.
            address,_,specs,_ = self.bindings[identity]
            target = tree.assignment_targets.get(address+specs['initial objective'][0])
        if target is None:
            target = self.selected_assignment(row,catalog,kind)
        objective, task = target.live(tree.slots.maps())
        return objective, task, target

    def validate(self, updates, catalog, frame_slots=None, frame_plan=None):
        if catalog['topology'] != topology(self.initial):
            raise PendingEdit('The AI structure update must finish before these row edits')
        desired=dict(self.accepted);desired.update(updates)
        counts=dict(group=len(self.initial['groups']),squad=len(self.initial['squads']))
        renamed_spawns = set()
        pose_bindings = []
        frame_targets = []
        def index(value,count,label):
            if type(value) is not int or not -1<=value<count:
                raise PendingEdit(f'{label}: choose a loaded scenario entry')
        for identity,row in updates.items():
            if identity not in self.bindings: raise PendingEdit('This AI entry is waiting for its structure update')
            old=self.accepted[identity];kind=identity[0]
            if row==old: continue  # Preserve shipped, unchanged reference-only values.
            if kind=='cell' and self.initial['squads'][identity[1]]['branch']!='designer' and row!=old:
                raise PendingEdit('Templated cells are reference only')
            if row['name']!=old['name']:
                name=row['name']
                peers=[r['name'].casefold() for k,r in desired.items() if k[:-1]==identity[:-1]]
                if kind in {'point', 'formation'}:
                    renamed_spawns.add(identity[1])
                if not edits.valid_placement_name(name) or peers.count(name.casefold())>1:
                    raise PendingEdit('Use a unique AI name of up to 31 letters, digits or underscores')
            if kind in SCRIPT and row[SCRIPT[kind]]!=old[SCRIPT[kind]]:
                raise PendingEdit('Save and compile placement scripts separately, then reload Live View')
            if kind == 'formation':
                if identity in self.frame_conflicts:
                    raise PendingEdit('The formation reference frame changed. Reload AI placements before editing it.')
                moved = any(row[k] != old[k] for k in ('position', 'rotation', 'frame'))
                if moved and identity in self.formation_bsp_conflicts:
                    raise PendingEdit('The formation BSP differs from the tag. Reload before moving it.')
                if any(len(row[name]) != 3 or any(not math.isfinite(v) or abs(v) > 1e10 for v in row[name])
                       for name in ('position', 'rotation')):
                    raise PendingEdit('Formation transforms must be finite.')
                if not math.isfinite(row['initial movement distance']):
                    raise PendingEdit('Formation movement distance must be finite.')
                if row['initial movement mode'] != old['initial movement mode']:
                    modes = self.layout.schema['enums_flags']['actor_movement_modes']['options']
                    if type(row['initial movement mode']) is not int or not 0 <= row['initial movement mode'] < len(modes):
                        raise PendingEdit('Choose a Reach formation movement mode.')
                for name in ('formation', 'activity name', 'movement set'):
                    text = row[name]
                    if text != old[name] and (len(text) > 127 or '\0' in text or text and not text.isascii()):
                        raise PendingEdit('Formation names require up to 127 ASCII characters without embedded nulls.')
                if row['conditions'] != old['conditions']:
                    try:
                        edits.condition_fields(row['conditions'])
                        if edits.condition_template(bytes.fromhex(row['conditions'])) != edits.condition_template(bytes.fromhex(old['conditions'])):
                            raise ValueError('Keep the reserved bits of the original formation conditions.')
                    except ValueError as exc:
                        raise PendingEdit(str(exc)) from exc
            if kind in {'group','squad'}:
                index(row['parent'],counts['group'],'Parent group')
                self.initial_assignment(self.identity_keys[identity],row,catalog['objectives'],kind)
            if kind=='squad':
                index(row['team'],len(self.layout.schema['enums_flags']['ai_team_enum']['options']),'Team')
                if row['initial zone']!=old['initial zone']:
                    if not hasattr(self.objectives,'navigation') and catalog['zones']!=self.initial['zones']:
                        raise PendingEdit('Save and reload navigation edits before changing the initial zone')
                    index(row['initial zone'],len(catalog['zones']),'Initial zone')
            if kind=='cell':
                if not 0<=row['normal diff count']<=32767: raise PendingEdit('Invalid cell actor count')
                for name,(palette,_) in edits.CHOICES.items():
                    entries=row['choices'][name]
                    if entries == old['choices'].get(name):
                        continue
                    if len(entries)>8 or any(not 0<=c['index']<len(catalog['palettes'][palette]) or not 0<=c['chance']<=32767 for c in entries):
                        raise PendingEdit(f'Choose valid {palette} entries and weights')
                    for entry in entries:
                        if 'conditions' in entry:
                            try:
                                edits.condition_fields(entry['conditions'])
                            except ValueError as exc:
                                raise PendingEdit(str(exc)) from exc
            if kind in {'cell','point'}:
                index(row['vehicle type'],len(catalog['palettes']['vehicle']),'Vehicle')
                if 'grenade type' in row and row['grenade type'] != old.get('grenade type'):
                    grenade = row['grenade type']
                    if type(grenade) is not int or not 0 <= grenade < len(edits.grenade_types()):
                        raise PendingEdit('Choose a Reach grenade type')
                for name in ('vehicle variant','actor variant name','vehicle variant name'):
                    if name in row and (len(row[name])>127 or not row[name].isascii()): raise PendingEdit('Variant names require at most 127 ASCII characters')
            if kind=='point':
                if identity in self.frame_conflicts:
                    raise PendingEdit('The starting point’s loaded reference frame differs from the tag. Reload before editing it.')
                if identity in self.local:
                    if self.initial['squads'][identity[1]]['branch'] != 'designer' and any(
                            row[name] != old[name] for name in row if name not in {'position', 'rotation', 'frame'}):
                        raise PendingEdit('A frame-attached template starting point must retain its template settings.')
                    if row['structure bsp'] != old['structure bsp']:
                        raise PendingEdit('A frame-attached starting point must retain its BSP.')
                index(row['cell'],len(self.initial['squads'][identity[1]]['cells']),'Cell')
                if len(row['position'])!=3 or len(row['rotation'])!=3 or not all(math.isfinite(v) and abs(v)<1e10 for v in row['position']+row['rotation']):
                    raise PendingEdit('Starting-point transforms must be finite')
                for name,palette in (('character type','character'),('initial weapon','weapon'),('initial secondary weapon','weapon'),('initial equipment','equipment')):
                    index(row[name],len(catalog['palettes'][palette]),name)
            if kind in {'point', 'formation'} and row['frame'] != old['frame']:
                desired_binding = catalog.get('pose_frames', {}).get(identity)
                target = row['frame']
                if (type(target) is not int or target < -1
                        or (target == -1 and desired_binding is not None)
                        or (target >= 0 and (not desired_binding or desired_binding[0] != target))):
                    raise PendingEdit('Choose a valid spawn reference frame.')
                slot, bsp = self.spawn_frame_slots[identity]
                if row.get('structure bsp', bsp) != bsp or desired_binding and desired_binding[:2] != [target, bsp]:
                    raise PendingEdit('Choose a valid spawn reference frame and retain its BSP.')
                if slot >= 0:
                    family = 'points' if kind == 'point' else 'formations'
                    source = self.model['squads'][identity[1]][family][identity[2]].get('pose_frame')
                    pose_bindings.append((slot, bsp, source))
                if target >= 0:
                    frame_targets.append((identity, desired_binding))
                elif frame_slots is not None:
                    frame_slots[identity] = -1
                if self.bindings[identity][3]['rotation'] != struct.pack('<3f', *old['rotation']):
                    raise PendingEdit('Sapien’s spawn orientation changed. Reload before assigning a frame.')
            elif (identity in self.local or kind == 'formation' and row['frame'] >= 0) and (
                    row['position'] != old['position'] or row['rotation'] != old['rotation']):
                expected = catalog.get('pose_frames', {}).get(identity)
                if not expected:
                    raise PendingEdit('Reload AI placements to resolve the local pose reference frame.')
                if row['rotation'] != old['rotation'] and self.bindings[identity][3]['rotation'] != struct.pack('<3f', *old['rotation']):
                    raise PendingEdit('Sapien’s local orientation differs from the draft. Reload before rotating this spawn.')
                pose_bindings.append((*self.spawn_frame_slots[identity], expected))
        for si in renamed_spawns:
            squad = self.initial['squads'][si]
            original = next((s for s in self.baseline_state['squads'] if s['key'] == squad['key']), None)
            names = {family: [dict(key=r['key'], fields={'name': desired[kind,si,ri]['name']})
                              for ri,r in enumerate(squad.get(family, ()))]
                     for kind,family in (('point','points'), ('formation','formations'))}
            try:
                edits.validate_spawn_names(names, original)
            except ValueError as exc:
                raise PendingEdit(str(exc)) from exc
        for i in range(counts['group']):
            seen=set();parent=i
            while parent>=0:
                if parent in seen: raise PendingEdit('Squad group parents cannot form a cycle')
                seen.add(parent);parent=desired['group',parent]['parent']
        return local_pose_guards(self, pose_bindings, frame_targets, frame_slots, frame_plan)

    def apply(self, updates, catalog, deadline):
        self.check();native.require_ready(self.process)
        requests, updates, palette_paths = palette_refs.requests(self.palette_loader, catalog['palettes'], updates, self.accepted)
        catalog = dict(catalog, palettes=palette_paths)
        frame_slots = {}
        pending_bindings = (catalog.get('pose_frames', {}).get(key) for key, row in updates.items()
                            if 'frame' in row and row['frame'] != self.accepted.get(key, {}).get('frame'))
        frame_plan = spawn_frame_publication(self, pending_bindings)
        pose_guards = self.validate(updates, catalog, frame_slots, frame_plan)
        tree=self.objectives.tree;p=self.process
        writes=[];guards=[*self.palette_guards, *pose_guards];values={};assignments={};jobs=[]
        relink=any(i[0] in {'squad','group'} and row['parent']!=self.accepted[i]['parent'] for i,row in updates.items())
        if relink:guards.extend(self.runtime_slots(deadline))
        for identity,row in updates.items():
            address,more,fields,previous=self.bindings[identity]
            if identity[0]=='cell' and self.initial['squads'][identity[1]]['branch']!='designer':
                continue  # Sapien owns/rebuilds generated template cells.
            guards.extend(more);after={};kind=identity[0];old=self.accepted[identity]
            obj=task=None
            if kind in {'group','squad'}:
                obj,task,target=self.initial_assignment(self.identity_keys[identity],row,catalog['objectives'],kind)
                assignments[address+fields['initial objective'][0]]=target
            for name,value in row.items():
                if name=='choices': continue
                if (name == 'frame' or identity in frame_slots or identity in self.local or kind == 'formation') and value == old[name]:
                    # Keep the original bytes of the frame-local pose, BSP
                    # and every other field the author left alone.
                    after[name] = previous[name]
                    if identity in frame_slots and name in {'position', 'rotation', 'structure bsp'}:
                        guards.append((address + fields[NATIVE_FIELD.get(name, name)][0], previous[name]))
                    continue
                if name=='frame': at=fields['reference frame'][0];raw=struct.pack('<h',frame_slots[identity])
                elif name=='rotation': at=fields['facing (yaw, pitch)'][0];raw=struct.pack('<3f',*value)
                elif name=='conditions': at=fields['place on'][0];raw=bytes.fromhex(value)
                else:
                    label=NATIVE_FIELD.get(name,name)
                    at,size,spec=fields[label]
                    if label=='initial objective': value=obj
                    elif label=='initial task': value=task
                    elif label=='initial zone' and hasattr(self.objectives,'navigation'):
                        value=self.objectives.navigation.squad_zone(self.identity_keys[identity],value,catalog['zones'])
                    if spec['type']=='string_id':
                        raw=previous[name]
                        if value!=old[name]:
                            slot=p.sapien_sync_callback+native.SCRATCH+0x800
                            p.write(slot,value.encode('ascii')+b'\0')
                            raw=struct.pack('<I',tree.operations([(4,slot,0,0,0)],deadline)[0])
                    else:
                        if name=='parent' and value>=0:value=self.slots.index('groups',self.initial['groups'][value]['key'])
                        raw=self.pack(spec,value)
                before=tree.reference_values.get(address+at,previous[name])
                after[name]=raw
                if before!=raw: writes.append((address+at,before,raw))
                else: guards.append((address+at,before))
            if kind=='cell':
                for name,(_,field) in edits.CHOICES.items():
                    if row['choices'][name]==old['choices'][name]: continue
                    header,definition,_,more=self.choices[identity,name]
                    nodes = choice_nodes(self.layout, definition, name, field, row['choices'][name], self.choice_templates[identity, name])
                    guards.extend(more)
                    stride = self.layout.schema['structs'][definition]['size']
                    jobs.append((identity, name, header, p.read(header, 12), nodes, definition, stride))
            values[identity]=after
        if len(jobs)>64 or len(guards)+len(writes)+len(jobs)>native.MAX_ROWS:
            raise PendingEdit('This AI edit exceeds the live transaction limit; save and reload')
        pending = self.palette_loader.prepare(requests, deadline)
        with ExitStack() as cleanup:
            if frame_plan:
                cleanup.enter_context(frame_plan.stage(deadline))
                guards.extend(frame_plan.guards)
                if frame_plan.write:
                    writes.append(frame_plan.write)
            palette_stage = self.palette_loader.stage(pending, deadline)
            cleanup.callback(palette_stage.close, deadline)
            guards.extend(palette_stage.guards)
            if len(dict(guards))+len(writes)+len(jobs)+len(palette_stage.writes)>native.MAX_ROWS:
                raise PendingEdit('This AI palette edit exceeds the live transaction limit; save and reload')
            writes = list(palette_stage.writes)+writes
            if jobs:
                arena = Arena(self, capacity=len(jobs))
                cleanup.callback(arena.close, deadline)
                staged = arena.allocate_many(((len(nodes), stride, old[8:], 8)
                                              for _,_,_,old,nodes,_,stride in jobs), deadline)
                guards.extend(arena.guards)
                for item, (_,_,address,old,nodes,_,_) in zip(staged, jobs):
                    tree.fill(item.slot, nodes, deadline)
                    writes.append((address, old, item.header))
            if writes:
                counts=len(self.slots.keys['groups']),len(self.slots.keys['squads'])
                native.exchange(self.session,self.expected,native.pack_guards(guards),writes,deadline,
                                ai_slots=(counts[0],counts[0],counts[1],counts[1],[]) if relink else None,
                                frame_append=frame_plan.append if frame_plan else None)
                if frame_plan:
                    frame_plan.published = True
            if jobs:
                for item, (_,_,_,old,_,_,_) in zip(staged, jobs):
                    arena.published(item, old)
            palette_stage.committed()
        try:
            self.check()
            for address,_,raw in writes:
                if address in tree.reference_values: tree.reference_values[address]=raw
            tree.assignment_targets.update(assignments)
            for identity,after in values.items():
                address,more,fields,_=self.bindings[identity]
                if identity in self.spawn_frame_slots:
                    slot = struct.unpack('<h', after['frame'])[0]
                    bsp = self.spawn_frame_slots[identity][1]
                    if identity[0] == 'point':
                        bsp = struct.unpack('<h', after['structure bsp'])[0]
                        if slot >= 0: self.local.add(identity)
                        else: self.local.discard(identity)
                    self.spawn_frame_slots[identity] = slot, bsp
                    refreshed = {address + fields['reference frame'][0]: after['frame']}
                    if identity[0] == 'point':
                        refreshed[address + fields['structure bsp'][0]] = after['structure bsp']
                    more = [(at, refreshed.get(at, raw)) for at, raw in more]
                    if identity[0] == 'point' and slot >= 0:
                        more = list((dict(more) | refreshed).items())
                self.bindings[identity]=(address,more,fields,after)
                self.accepted[identity]=deepcopy(updates[identity])
            self.update_model(updates,catalog)
            if hasattr(self.objectives, 'patrols'):self.objectives.patrols.squad_ack(deadline)
            for identity, name, address, _, _, definition, stride in jobs:
                addresses, more = self.block(address, stride, 8)
                raw = [p.read(a, stride) for a in addresses]
                self.choices[identity,name]=(address,definition,raw,more+list(zip(addresses,raw)))
        except Exception:
            if writes:
                p.sapien_sync_uncertain = True
            raise

    def replace(self, client, deadline, squad_index):
        """An explicit action after every draft edit has been validated/applied."""
        self.check()
        name=self.accepted['squad',squad_index]['name']
        argument = quoted_target(name)
        if sum(r['name'].casefold()==name.casefold() for k,r in self.accepted.items() if k[0] in {'group','squad'})!=1:
            raise PendingEdit('Use a squad name that is distinct from other squads and squad groups')
        self.check_action(('squad', squad_index), deadline)
        # A single script request preserves erase/place order and avoids a
        # connection change between two separately queued commands. No replay.
        result=client.request(f'(begin (ai_erase {argument}) (ai_place {argument}) (ai_living_count {argument}))',max(.001,deadline-time.monotonic()))
        self.check()
        return f'{name}: re-placed {result.value} actor(s)'

    def action(self, client, deadline, request):
        """Resolve the stable selection only after pending edits have committed."""
        identity = self.identities.get(request['key'])
        if identity is None: raise PendingEdit('The selected AI entry was deleted')
        mode = request['mode']
        if mode == 'REPLACE':
            if identity[0]!='squad': raise PendingEdit('Select a squad to re-place')
            return self.replace(client,deadline,identity[1])
        if mode not in {'PLACE','ERASE','FRAME'} or identity[0] not in {'squad','group','point','formation'}:
            raise PendingEdit('Select a squad, squad group, starting point or formation')
        row = self.accepted[identity]; name = row['name']
        if identity[0] in {'point', 'formation'}:
            parent = self.accepted['squad',identity[1]]['name']
            components = (parent,name); target = parent+'/'+name
            peers = [v['name'] for k,v in self.accepted.items() if k[0] in {'point','formation'} and k[1]==identity[1]]
            if sum(v['name'].casefold()==parent.casefold() for k,v in self.accepted.items() if k[0] in {'squad','group'})!=1:
                raise PendingEdit('Use an unambiguous squad name before placing a starting point or formation')
        else:
            components = (name,); target = name
            peers = [v['name'] for k,v in self.accepted.items() if k[0] in {'squad','group'}]
        argument = quoted_target(*components)
        if sum(n.casefold()==name.casefold() for n in peers)!=1:
            raise PendingEdit('Use an unambiguous AI name before placing or erasing')
        self.check()
        self.check_action(identity, deadline)
        if mode == 'FRAME':
            from . import ai_objective_inspection as inspection
            def query(expression):
                self.check()
                return client.request(expression, deadline - time.monotonic())
            try:
                handles, total = inspection.actor_handles(query, argument)
                snapshot = inspection.world_locations(self.session, self.expected, handles, deadline)
            except ValueError as exc:
                raise PendingEdit(str(exc)) from exc
            self.check()
            return target, total, tuple(obj.pose.position for obj in snapshot.objects)
        verb = 'ai_place' if mode=='PLACE' else 'ai_erase'
        result = client.request(f'(begin ({verb} {argument}) (ai_living_count {argument}))',max(.001,deadline-time.monotonic()))
        self.check()
        return f'{target}: {"placed" if mode=="PLACE" else "erased"}; {result.value} actor(s) alive'
