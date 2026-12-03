"""Detached native objective trees and reference-safe Reach Sapien commits.

Blender drafts and saved tags use compact authoring namespaces. Native objective
and task slots persist through history; engine-thread snapshots preserve running
AI and surviving task progress. Script compilation is always explicit.
"""
from copy import copy, deepcopy
from dataclasses import dataclass, field
import struct

from contextlib import nullcontext

from . import sapien_sync_native as native
from .sapien_edit_status import PendingEdit
from .sapien_reference_frames import FramePublication
from .sapien_staging import Arena
from ..tags import scenario_objective_edits as edits
from ..tags import scenario_objective_structure as structure
from ..tags import scenario_objective_behaviour as behaviour
from ..tags import scenario_reference_frames, scenario_task_directions
from ..tags.scenario_ai import block
from ..tags.scenario_markers import scenario_schema, field_name

SIZES = dict(string=32, long_string=256, string_id=4, old_string_id=4,
    long_integer=4, short_integer=2, char_integer=1, real=4, angle=4,
    long_flags=4, word_flags=2, byte_flags=1, long_enum=4, short_enum=2, char_enum=1,
    long_block_flags=4, word_block_flags=2, byte_block_flags=1, fraction_bounds=8,
    short_block_index=2, long_block_index=4, char_block_index=1,
    custom_short_block_index=2, custom_long_block_index=4, custom_char_block_index=1,
    tag_reference=16, block=12, data=20, short_bounds=4, real_bounds=8,
    angle_bounds=8, real_fraction_bounds=8, real_fraction=4,
    real_point_3d=12, real_vector_3d=12, real_euler_angles_3d=12,
    real_point_2d=8, real_vector_2d=8, real_euler_angles_2d=8,
    real_quaternion=16, real_plane_3d=16, real_rectangle_3d=24,
    real_rgb_color=12, real_argb_color=16, rgb_color=4, argb_color=4,
    point_2d=4, rectangle_2d=8, vertex_buffer=32, pageable_resource=8,
    api_interop=12, explanation=0, custom=0, terminator=0, useless_pad=0)


LEAF_REFERENCES = {'squad_patrol_point_block', 'task_distribution_block_struct'}


class Layout:
    def __init__(self):
        self.schema = scenario_schema('reach')
        self.cache = {}

    def fields(self, name):
        if name not in self.cache:
            offset, rows = 0, []
            for spec in self.schema['structs'][name]['fields']:
                kind = spec['type']
                if kind in {'pad', 'skip'}: size = spec['definition']
                elif kind == 'struct': size = self.schema['structs'][spec['definition']]['size']
                elif kind == 'array':
                    array = self.schema['arrays'][spec['definition']]
                    size = array['count'] * self.schema['structs'][array['struct']]['size']
                else: size = SIZES[kind]
                rows.append((field_name(spec.get('name')), offset, size, spec))
                offset += size
            if offset != self.schema['structs'][name]['size']:
                raise ValueError('Unverified native scenario layout: ' + name)
            self.cache[name] = rows
        return self.cache[name]

    def child(self, spec):
        return self.schema['blocks'][spec['definition']]['struct']


@dataclass
class Node:
    definition: str
    raw: bytearray
    children: dict = field(default_factory=dict)
    strings: dict = field(default_factory=dict)


def read_tree(memory, layout, address, definition, guards):
    size = layout.schema['structs'][definition]['size']
    raw = memory.process.read(address, size)
    node = Node(definition, bytearray(raw))
    for name, offset, length, spec in layout.fields(definition):
        if spec['type'] == 'block':
            child = layout.child(spec)
            rows, more = memory.block(address + offset, layout.schema['structs'][child]['size'], 65536)
            guards.extend(more)
            node.children[name] = [read_tree(memory, layout, at, child, guards) for at in rows]
    # Runtime connectivity flags are computed by Sapien and are not authored.
    ignored = [(58, 60)] if definition == 'tasks_block_struct' else ([(12, 28)] if definition == 'zone_set_block_struct' else [])
    for start in range(0, size, 64):
        end = min(start + 64, size)
        cuts = [(start, end)]
        for lo, hi in ignored:
            cuts = [(a,b) for x,y in cuts for a,b in ((x,min(y,lo)),(max(x,hi),y)) if a < b]
        guards.extend((address+a, raw[a:b]) for a,b in cuts)
    return node


def overlay(layout, original, old, new, *, areas=None):
    """Retain native-only values, applying the validated tag draft by field."""
    node = deepcopy(original) if original else Node(new.name, bytearray(new.raw))
    node.definition = original.definition if original else new.name
    for name, at, size, spec in layout.fields(node.definition):
        kind = spec['type']
        if not size: continue
        a, b = old.field(name) if old is not None and name else None, new.field(name) if name else None
        if kind == 'block':
            before, after = a.as_block() if a else [], b.as_block()
            children = original.children.get(name, []) if original else []
            mapped = [link['index'] for link in areas] if name == 'areas' and areas is not None else list(range(len(after)))
            node.children[name] = [overlay(layout, children[i] if 0 <= i < len(children) else None,
                before[i] if 0 <= i < len(before) else None, row)
                for i, row in zip(mapped, after)]
        elif kind == 'string_id':
            if a is None or a.value != b.value: node.strings[at] = b.value or ''
        elif a is None or new.raw[at:at+size] != old.raw[at:at+size]:
            node.raw[at:at+size] = new.raw[at:at+size]
    return node


def compact_nodes(nodes, desired, layout):
    om, tm = structure.maps(desired)
    result = []
    def refs(node):
        fields = layout.fields(node.definition)
        by_name = {name: at for name,at,_,_ in fields}
        for name, at, _, spec in fields:
            if spec.get('definition') == 'objectives_block' and spec['type'].endswith('block_index'):
                oi = struct.unpack_from('<h', node.raw, at)[0]
                struct.pack_into('<h', node.raw, at, om.get(oi, oi))
                task_at = by_name.get('initial task' if name == 'initial objective' else 'task')
                if task_at is not None and oi in tm:
                    ti = struct.unpack_from('<h', node.raw, task_at)[0]
                    struct.pack_into('<h', node.raw, task_at, tm[oi].get(ti, ti) if om[oi] >= 0 else -1)
        for name, children in node.children.items():
            kept = []
            for child in children:
                if child.definition == 'opposing_objective_block':
                    oi = struct.unpack_from('<h', child.raw)[0]
                    if om.get(oi, oi) < 0: continue
                refs(child); kept.append(child)
            node.children[name] = kept
    for oi, node in enumerate(nodes):
        if om[oi] < 0: continue
        first = struct.unpack_from('<h', node.raw, 20)[0]
        struct.pack_into('<h', node.raw, 20, tm[oi].get(first, first))
        tasks = []
        for ti, task in enumerate(node.children['tasks']):
            if tm[oi][ti] < 0: continue
            for at in (70,72,74):
                old = struct.unpack_from('<h', task.raw, at)[0]
                struct.pack_into('<h', task.raw, at, tm[oi].get(old, old))
            tasks.append(task)
        node.children['tasks'] = tasks
        refs(node); result.append(node)
    return result


class TreeEditor:
    def __init__(self, owner):
        native.require_ready(owner.process)
        self.owner = owner
        self.layout = Layout()
        self.baselines = {}
        self.current_guards = []
        self.native = []
        self.reference_values = {}
        # Squad selectors may be authored by the AI-placement writer between
        # objective edits. Preserve their current semantic target across tree
        # compaction, renaming, deletion and undo.
        self.assignment_targets = {}
        self.leaf_rows = {}
        self.leaf_guards = {}
        self.retired_performance_assignments = {}
        from .sapien_objective_slots import Slots
        self.slots=Slots(owner.accepted)
        self.capture()
        self.add_baseline(owner.accepted, owner.document)

    def capture(self):
        o = self.owner
        rows, guards = o.block(o.root + 0x734, 36, 64)
        self.native = [read_tree(o, self.layout, row, 'objectives_block', guards) for row in rows]
        self.current_guards = list(dict(guards).items())

    def add_baseline(self, baseline, document):
        om,tm=self.slots.maps();active=[i for i in om if om[i]>=0]
        forward=({i:om[j] for i,j in enumerate(active)},
                 {i:{k:tm[j][t] for k,t in enumerate(t for t in tm[j] if tm[j][t]>=0)} for i,j in enumerate(active)})
        inverse={v:k for k,v in forward[0].items()}
        tasks={oi:{v:k for k,v in values.items()} for oi,values in forward[1].items()}
        refs = capture_references(self.owner, self.layout, document,native_mapping=forward)
        for ref in refs:
            if ref.get('script'):
                ni=ref['oi'];ref['oi']=inverse.get(ni,-1)
                if ref['ti']!=0x1fff:ref['ti']=tasks.get(ref['oi'],{}).get(ref['ti'],-1)
            for address, raw in ref['values']:
                self.reference_values.setdefault(address, raw)
            if ref.get('leaf'):
                address = ref['values'][0][0]
                self.leaf_rows.setdefault(address, ref['rows'])
                self.leaf_guards.setdefault(address, ref['row_guards'])
                converted=[]
                for value in ref['rows']:
                    raw=bytearray(value);ni=struct.unpack_from('<h',raw)[0];oi=inverse.get(ni,-1)
                    struct.pack_into('<h',raw,0,oi)
                    if ref['definition']!='squad_patrol_point_block':
                        ti=struct.unpack_from('<h',raw,2)[0];struct.pack_into('<h',raw,2,tasks.get(oi,{}).get(ti,-1))
                    converted.append(bytes(raw))
                ref['rows']=converted
        self.baselines[self.baseline_key(baseline)] = (document.tag.write_to_bytes(), self.slots.logical(self.native), refs)

    def baseline_key(self, baseline):
        return edits.encode(baseline), getattr(getattr(self.owner,'ai',None),'baseline_token','')

    def validate(self, baseline, desired):
        o = self.owner
        encoded = edits.encode(baseline)
        cache_key = self.baseline_key(baseline)
        if cache_key not in self.baselines:
            # Save Scenario Tag compacts draft slots. Only adopt a new baseline
            # if it exactly describes the tree we acknowledged before the save.
            accepted = (o.navigation.objective_snapshot(o.accepted, o.navigation_source)
                        if hasattr(o, 'navigation') else normalized(o.accepted))
            if not same_saved_snapshot(accepted, baseline):
                raise ValueError('Objective baseline changed; save and reload Live View')
            from ..tags.backend import read_only_tags
            from ..tags.scenario import ScenarioDocument
            with read_only_tags(), ScenarioDocument(o.document.system_path, tags_root=o.document.tags_root,
                    game='reach', must_exist=True) as document:
                if edits.snapshot(document) != baseline: raise ValueError('Saved objective baseline differs from Blender')
                self.add_baseline(baseline, document)
        data, original, refs = self.baselines[cache_key]
        doc = copy(o.document)
        doc._tag = doc.api.TagFile.read_from_bytes(data)
        if hasattr(o, 'patrols'):
            # The patrol writer owns this relocatable block and validates its
            # current semantic references in the shared commit below.
            block(doc.tag.root(), 'squad patrols').clear()
        if hasattr(o, 'cues'):
            block(doc.tag.root(), 'full cues').clear();block(doc.tag.root(), 'quick cues').clear()
        # Live performance blocks can be rebuilt independently between
        # objective edits. Validate their current assignments on publish.
        block(doc.tag.root(), 'thespian').clear()
        if hasattr(o, 'navigation'): o.navigation.validation_zones(doc)
        ai_draft = getattr(getattr(o,'ai',None),'task_reference_draft',None)
        if ai_draft is not None:
            # Only a detached validation document is changed here. The native
            # AI writer later builds complete rows, palettes and script guards.
            squads=block(doc.tag.root(),'squads');squads.clear()
            for squad in ai_draft['squads']:
                row=squads[squads.add()]
                for name in ('initial objective','initial task'):row.field(name).set(squad['fields'][name])
        edit = edits.Edit(edits.revision(doc), encoded, edits.encode(desired))
        # Scripts remain an explicit compilation workflow. Structural reference
        # remapping does not compile or run script source.
        for oi, obj in enumerate(desired):
            for ti, task in enumerate(obj['tasks']):
                old = baseline[oi]['tasks'][ti] if oi < len(baseline) and ti < len(baseline[oi]['tasks']) else structure.new_task('')
                if task.get('deleted') or obj.get('deleted'): continue
                if task['conditions'] != old['conditions'] or any(task['behaviour'][k] != old['behaviour'][k]
                       for n in behaviour.SCRIPTS for k in (n,n+'_index')):
                    raise ValueError('Save and compile script changes separately before live objective editing')
        sources = getattr(getattr(o,'ai',None),'source_keys',None)
        counts = {kind:len(values) for kind,values in sources.items()} if sources else None
        saved = edits.stage(doc, edit, defer_compaction=True, ai_counts=counts)
        if ai_draft is not None:
            from types import SimpleNamespace
            from ..tags.scenario_ai_edits import encode
            before_ai = getattr(o,'ai_reference_validation',None) or dict(squads=o.ai.baseline_state['squads'])
            behaviour.validate_follow(doc,edit,saved,SimpleNamespace(before=encode(before_ai),after=encode(ai_draft)))
        return doc, original, data, refs

    def apply(self, baseline, desired, deadline, *, performance_preview=None):
        o = self.owner
        native.require_ready(o.process)
        try:
            doc, original, data, references = self.validate(baseline, desired)
            frame_plan = plan_task_frames(o, doc, desired)
            planned=self.slots.plan(baseline,desired)
            if hasattr(o, 'patrols'):references = [r for r in references if r.get('root_block') != 'squad patrols']
            if hasattr(o, 'cues'):references = [r for r in references if r.get('root_block') not in {'full cues','quick cues'}]
            if hasattr(o,'ai'):
                references = [r for r in references if r.get('root_block') not in {'squads','squad groups'}]
                references += o.ai.initial_references()
            assignments = planned.rename_targets(self.assignment_targets,self.slots)
            refs, ref_guards = reference_writes(references, self.reference_values, desired, assignments, mapping=planned.maps())
            leaves = leaf_plans(references, self.leaf_rows, desired, mapping=planned.maps())
            patrol_updates = None
            if hasattr(o, 'patrols'):
                extra, more, patrol_updates = o.patrols.objective_refs(o.accepted, desired, mapping=planned.maps(),previous_mapping=self.slots.maps())
                refs.extend(extra);ref_guards.extend(more)
            cue_updates = None
            if hasattr(o, 'cues'):
                extra,more,cue_updates=o.cues.objective_refs(o.accepted,desired, mapping=planned.maps(),previous_mapping=self.slots.maps())
                refs.extend(extra);ref_guards.extend(more)
            from .sapien_performance_assignments import plan as performance_plan
            performance_writes, more, retired = performance_plan(o, self.slots, planned, self.retired_performance_assignments, performance_preview)
            ref_guards.extend(more)
        except ValueError as exc:
            raise PendingEdit(str(exc)) from exc
        before = doc.api.TagFile.read_from_bytes(data)
        old_rows, new_rows = block(before.root(), 'ai objectives'), block(doc.tag.root(), 'ai objectives')
        nodes = []
        for oi, row in enumerate(new_rows):
            old = old_rows[oi] if oi < len(old_rows) else None
            raw = original[oi] if oi < len(original) else None
            node = overlay(self.layout, raw, old, row)
            old_tasks = block(old, 'tasks') if old else []
            for ti, task in enumerate(block(row, 'tasks')):
                node.children['tasks'][ti] = overlay(self.layout,
                    raw.children['tasks'][ti] if raw and ti < len(raw.children['tasks']) else None,
                    old_tasks[ti] if ti < len(old_tasks) else None, task, areas=desired[oi]['tasks'][ti]['areas'])
            nodes.append(node)
        nodes = planned.arrange(nodes,desired,self.native)
        link_templates = None
        if hasattr(o, 'navigation'):
            link_templates = o.navigation.link_templates.copy()
            o.navigation.project_objectives(nodes, desired, source=o.navigation.source_revision,
                                            capture=True, mapping=planned.maps(), templates=link_templates)
        if hasattr(o,'ai'):
            from .sapien_authoring import task_values
            om,tm=planned.maps()
            for oi,obj in enumerate(desired):
                if om[oi]<0:continue
                for ti,entry in enumerate(obj['tasks']):
                    if tm[oi][ti]<0:continue
                    task=nodes[om[oi]].children['tasks'][tm[oi][ti]]
                    values = o.ai.project_task_values(task_values(entry,task.raw))
                    for at in (10,54): task.raw[at:at+2] = values[at]
        if sum(len(n.children['tasks']) for n in nodes) > 3200:
            raise ValueError('Reach supports at most 3200 tasks across all objectives')
        for ref, _ in leaves:
            ref_guards.extend(ref['guards'])
            ref_guards.extend(self.leaf_guards[ref['values'][0][0]])
        from .sapien_objective_runtime import transaction
        runtime,more=transaction(self,planned,deadline);ref_guards.extend(more)
        p = o.process
        root = o.root+0x734
        jobs = [(root,p.read(root,12),nodes,36,64)]
        for ref,values in leaves:
            address = ref['values'][0][0]
            stride = self.layout.schema['structs'][ref['definition']]['size']
            jobs.append((address,self.reference_values[address],values,stride,65536))
        with frame_plan.stage(deadline) if frame_plan else nullcontext():
            frame_writes = [frame_plan.write] if frame_plan and frame_plan.write else []
            frame_guards = frame_plan.guards if frame_plan else []
            guards = native.pack_guards(self.current_guards + ref_guards + frame_guards)
            if (len(leaves)>64 or len(guards)+len(refs)+len(performance_writes)+len(frame_writes)+3*len(jobs)
                    > native.MAX_ROWS):
                raise PendingEdit('This objective tree exceeds the live transaction limit; save and reload Live View')
            arena = Arena(o,capacity=len(jobs))
            try:
                staged = arena.allocate_many(((len(values),stride,old[8:],limit) for _,old,values,stride,limit in jobs),deadline)
                for item,(_,_,values,_,_) in zip(staged,jobs): self.fill(item.slot,values,deadline)
                headers = [(address,old,item.header) for item,(address,old,_,_,_) in zip(staged,jobs)]
                native.exchange(o.session, o.expected, guards+arena.guards, frame_writes+headers+refs+performance_writes, deadline,
                                objective_state=runtime, frame_append=frame_plan.append if frame_plan else None)
                if frame_plan:
                    frame_plan.published = True
                for item,(_,old,_,_,_) in zip(staged,jobs): arena.published(item,old)
            finally:
                arena.close(deadline)
        try:
            o.check()
            self.slots=planned
            self.retired_performance_assignments = retired
            for address, _, value in refs: self.reference_values[address] = value
            self.assignment_targets = assignments
            for address,_,values,stride,limit in jobs[1:]:
                self.reference_values[address] = p.read(address,12)
                self.leaf_rows[address] = [bytes(n.raw) for n in values]
                rows,guards = o.block(address,stride,limit)
                guards.extend((at,p.read(at,stride)) for at in rows)
                self.leaf_guards[address] = guards
            if patrol_updates is not None:o.patrols.objective_ack(patrol_updates, deadline)
            if cue_updates is not None:o.cues.objective_ack(cue_updates, deadline)
            if link_templates is not None:o.navigation.link_templates = link_templates
            self.capture()
        except Exception:
            p.sapien_sync_uncertain = True
            raise
        return 'Objective/task edits synced; running AI preserved'

    def operations(self, operations, deadline):
        o = self.owner
        result = []
        for at in range(0,len(operations),64):
            result.extend(native.exchange(o.session,o.expected,[(o.root+0x734,o.process.read(o.root+0x734,12))],[],deadline,
                operations=operations[at:at+64]))
        return result

    def fill(self, header, nodes, deadline, *, connectivity=True):
        if not nodes: return
        o, p = self.owner, self.owner.process
        stride = len(nodes[0].raw)
        addresses, _ = o.block(header,stride,65536)
        if len(addresses) != len(nodes):
            raise PendingEdit('The native allocator returned an incomplete objective block.')
        writes, allocations, children, area_jobs = [], [], [], []
        for node, address in zip(nodes, addresses):
            old = p.read(address,stride)
            raw = bytearray(node.raw)
            for name, at, size, spec in self.layout.fields(node.definition):
                if spec['type'] == 'block':
                    raw[at:at+12] = old[at:at+12]
                    values = node.children[name]
                    if values:
                        allocations.append((1,address+at,len(values),0,0))
                        children.append((address+at,values))
                elif spec['type'] == 'string_id' and at in node.strings:
                    text = node.strings[at].encode('ascii') + b'\0'
                    if len(text)>128: raise ValueError('Invalid objective string ID')
                    slot = p.sapien_sync_callback + native.SCRATCH + 0x800
                    p.write(slot,text)
                    value = self.operations([(4,slot,0,0,0)],deadline)[0]
                    struct.pack_into('<I',raw,at,value)
            for at in range(0,stride,64):
                size=min(64,stride-at)
                writes.append((address+at,old[at:at+size],bytes(raw[at:at+size])))
            if node.definition == 'tasks_block_struct': area_jobs.append(address)
        for at in range(0,len(writes),native.MAX_ROWS-1):
            native.exchange(o.session,o.expected,[(o.root+0x734,p.read(o.root+0x734,12))],writes[at:at+native.MAX_ROWS-1],deadline)
        self.operations(allocations,deadline)
        for at,values in children: self.fill(at,values,deadline,connectivity=connectivity)
        if not connectivity: return
        operations=[]
        for task in area_jobs:
            areas,_=o.block(task+108,28,64)
            if areas: operations.append((5,areas[0],len(areas),0,0))
        self.operations(operations,deadline)
        writes=[]
        for task in area_jobs:
            old=p.read(task+58,2)
            writes.append((task+58,old,struct.pack('<H',struct.unpack('<H',old)[0]|1)))
        if writes: native.exchange(o.session,o.expected,[],writes,deadline)


def plan_task_frames(owner, document, desired):
    table = scenario_reference_frames.catalog(document)
    selectors = {}
    for row in scenario_task_directions.direction_rows(document, desired):
        field = row.field('reference frame0')
        index = field.value
        if 0 <= index < len(table):
            selectors.setdefault(index, []).append(field)
    if not selectors:
        return None
    plan = FramePublication(owner, tuple(table[index] for index in selectors),
                            may_add=set(scenario_task_directions.draft_frames(desired)),
                            known=scenario_reference_frames.catalog(owner.document))
    for (index, fields), slot in zip(selectors.items(), plan.slots, strict=True):
        if index != slot:
            for field in fields:
                field.set(slot)
    return plan


def same_saved_snapshot(accepted, baseline):
    if accepted == baseline:
        return True
    return (scenario_task_directions.stable_directions(deepcopy(accepted)) ==
            scenario_task_directions.stable_directions(deepcopy(baseline)))


def normalized(desired):
    """Draft slots to the snapshot shape produced by Save Scenario Tag."""
    om,tm=structure.maps(desired)
    result=[]
    for oi,obj in enumerate(deepcopy(desired)):
        if om[oi]<0: continue
        obj.pop('deleted',None)
        obj['first']=tm[oi].get(obj['first'],obj['first'])
        obj['settings']['opposing']=[dict(index=i,objective=target) for i,target in enumerate(
            om.get(e['objective'],e['objective']) for e in obj['settings']['opposing']) if target>=0]
        tasks=[]
        for ti,task in enumerate(obj['tasks']):
            if tm[oi][ti]<0: continue
            task.pop('deleted',None)
            for k in ('parent','first_child','next_sibling'): task[k]=tm[oi].get(task[k],task[k])
            for i,link in enumerate(task['areas']): link['index']=i
            tasks.append(task)
        obj['tasks']=tasks;result.append(obj)
    return result


def topology(desired):
    return tuple((oi,tuple(ti for ti,t in enumerate(o['tasks']) if not t.get('deleted')))
                 for oi,o in enumerate(desired) if not o.get('deleted'))


def capture_references(owner, layout, document, *, native_mapping=None):
    """Capture main-scenario selectors and compiled AI literal indices.

    No compiler invocation: these are the same literal remaps as tag saving.
    Cue and patrol assignment rows are staged separately so a
    deleted target removes its assignment instead of leaving an invalid index.
    Companion cue/AI writers own their generated and templated references.
    """
    result, cache = [], {}
    def relevant(definition):
        if definition in cache: return cache[definition]
        cache[definition] = False
        for spec in layout.schema['structs'][definition]['fields']:
            kind = spec['type']
            if spec.get('definition') == 'objectives_block' and kind.endswith('block_index'):
                cache[definition] = True
            elif kind == 'block' and relevant(layout.child(spec)): cache[definition] = True
            elif kind == 'struct' and relevant(spec['definition']): cache[definition] = True
        return cache[definition]
    def visit(row, address, definition, guards):
        fields = layout.fields(definition)
        offsets = {name:at for name,at,_,_ in fields}
        for name,at,_,spec in fields:
            kind = spec['type']
            if spec.get('definition') == 'objectives_block' and kind.endswith('block_index'):
                oi = row.field(name).value
                task = row.field('initial task' if name == 'initial objective' else 'task')
                ni = native_mapping[0].get(oi,oi) if native_mapping else oi
                values = [(address+at,struct.pack('<h',ni))]
                if task is not None:
                    ti = native_mapping[1].get(oi,{}).get(task.value,task.value) if native_mapping else task.value
                    values.append((address+offsets[task.clean_name],struct.pack('<h',ti)))
                for target,raw in values:
                    if owner.process.read(target,len(raw)) != raw:
                        raise ValueError('Loaded objective references differ from the tag; reload Live View')
                result.append(dict(oi=oi,ti=task.value if task else None,values=values,guards=guards,path=row.path,
                    remove=definition in LEAF_REFERENCES))
            elif kind == 'block' and relevant(layout.child(spec)):
                child = layout.child(spec)
                rows, more = owner.block(address+at,layout.schema['structs'][child]['size'],65536)
                children = block(row,name)
                if len(children)!=len(rows): raise ValueError('Loaded AI reference block differs from the tag')
                if child in LEAF_REFERENCES:
                    raw_rows = [owner.process.read(where,layout.schema['structs'][child]['size']) for where in rows]
                    for item,raw in zip(children,raw_rows):
                        task=item.field('task')
                        oi=item.field('objective').value;ti=task.value if task is not None else None
                        ni=native_mapping[0].get(oi,oi) if native_mapping else oi
                        expected=struct.pack('<h',ni)
                        if task is not None:expected+=struct.pack('<h',native_mapping[1].get(oi,{}).get(ti,ti) if native_mapping else ti)
                        if raw[:len(expected)]!=expected:
                            raise ValueError('Loaded AI assignments differ from the tag; reload Live View')
                    result.append(dict(leaf=True,definition=child,values=[(address+at,owner.process.read(address+at,12))],
                        rows=raw_rows,guards=guards,row_guards=more+list(zip(rows,raw_rows)),path=row.path+'/'+name))
                    continue
                for item,where in zip(children,rows): visit(item,where,child,guards+more)
            elif kind == 'struct' and name != 'templated' and relevant(spec['definition']):
                visit(row.field(name).as_struct(),address+at,spec['definition'],guards)
    root = document.tag.root()
    definition = layout.schema['blocks'][layout.schema['block']]['struct']
    for name,at,_,spec in layout.fields(definition):
        if spec['type']!='block' or name in {'ai objectives','actual cues','thespian'}: continue
        if hasattr(owner,'ai') and name in {'squads','squad groups'}: continue
        if hasattr(owner,'patrols') and name == 'squad patrols': continue
        if hasattr(owner,'cues') and name in {'full cues','quick cues'}: continue
        child = layout.child(spec)
        if not relevant(child) and name!='hs syntax datums': continue
        rows, guards = owner.block(owner.root+at,layout.schema['structs'][child]['size'],65536)
        children = block(root,name)
        if name == 'hs syntax datums':
            # hs_syntax_get reads this verified global datum array in Sapien;
            # scenario load transfers the serialized block into this pool.
            p = owner.process
            global_at = p.base + 0x4770ce0
            pointer = p.read(global_at,8)
            pool = struct.unpack('<Q',pointer)[0]
            header = p.read(pool,0x58)
            if struct.unpack_from('<Q',header,0x20)[0] != 24 or not header[0x31]:
                raise ValueError('Unexpected Sapien script table layout')
            count = struct.unpack_from('<I',header,0x44)[0]
            data = struct.unpack_from('<Q',header,0x50)[0]
            if not 0 <= count <= 65536 or data < 0x10000:
                raise ValueError('Loaded script table differs from the tag')
            guards = [(global_at,pointer),(pool+0x20,header[0x20:0x28]),(pool+0x50,header[0x50:0x58])]
            payload = p.read(data,count*24) if count else b''
            for index in range(count):
                address,raw = data+index*24,payload[index*24:(index+1)*24]
                salt,kind,flags = struct.unpack_from('<H',raw)[0],*struct.unpack_from('<HH',raw,4)
                value = struct.unpack_from('<I',raw,16)[0]
                if not salt or kind!=19 or not flags&1 or flags&(4|16) or value&0xe0000000!=0xc0000000: continue
                result.append(dict(oi=value&0xffff,ti=(value>>16)&0x1fff,script=True,
                    values=[(address+16,raw[16:20])],guards=guards+[(address,raw[:16])]))
            continue
        if len(rows)!=len(children): raise ValueError('Loaded AI reference block differs from the tag: '+name)
        start = len(result)
        for row,address in zip(children,rows): visit(row,address,child,guards)
        for ref in result[start:]: ref['root_block'] = name
    return result


@dataclass(frozen=True)
class InitialAssignment:
    """A squad or group's verified native objective and task slots."""
    objective: int
    task: int = -1

    def live(self, mapping):
        objectives, tasks = mapping
        index = next((i for i, slot in objectives.items() if slot >= 0 and slot == self.objective), None)
        if index is None:
            return -1, -1
        active_tasks = tasks.get(index, {}).values()
        return self.objective, self.task if self.task in active_tasks else -1


def renamed_assignments(targets, before, after, same_slots=True):
    result = dict(targets)
    if not same_slots: return result
    for address,target in targets.items():
        if isinstance(target, InitialAssignment):
            continue
        name,task = target
        oi = next((i for i,o in enumerate(before) if o['name']==name),-1)
        if not 0<=oi<len(after) or after[oi].get('deleted'): continue
        ti = next((i for i,t in enumerate(before[oi]['tasks']) if t['fields']['tag_name']==task),-1)
        if ti>=0 and ti<len(after[oi]['tasks']) and not after[oi]['tasks'][ti].get('deleted'):
            task=after[oi]['tasks'][ti]['fields']['tag_name']
        result[address]=(after[oi]['name'],task)
    return result


def reference_writes(references, current, desired, assignments=None, *, mapping=None):
    om,tm=structure.maps(desired) if mapping is None else mapping
    writes,guards=[],[]
    for ref in references:
        if ref.get('leaf'): continue
        oi,ti=ref['oi'],ref['ti']
        target=(assignments or {}).get(ref['values'][0][0])
        if isinstance(target, InitialAssignment):
            obj,task=target.live((om,tm))
        else:
            if target is not None:
                name,task_name=target
                oi=next((i for i,o in enumerate(desired) if o['name']==name),-1) if name is not None else -1
                if ti is not None:
                    ti=next((i for i,t in enumerate(desired[oi]['tasks']) if t['fields']['tag_name']==task_name),-1) if oi>=0 else -1
            obj=om.get(oi,oi)
            task=(ti if ti is None or ti==0x1fff and ref.get('script') else tm.get(oi,{}).get(ti,ti)) if obj>=0 else -1
        if ref.get('remove') and (oi>=0 and obj<0 or ti is not None and ti>=0 and task<0):
            raise ValueError('This deletion removes a patrol/performance assignment; use Save Scenario Tag and Reload')
        if ref.get('script'):
            after=[struct.pack('<I',0xc0000000 | task<<16 | obj if obj>=0 and task>=0 else 0xffffffff)]
        else:
            after=[struct.pack('<h',obj)]
            if ti is not None: after.append(struct.pack('<h',task))
        for (address,_),value in zip(ref['values'],after):
            old=current[address]
            if old!=value:
                writes.append((address,old,value));guards.extend(ref['guards'])
    return writes,list(dict(guards).items())


def leaf_plans(references, current, desired, *, mapping=None):
    """Remove deleted cue/patrol assignments and retain their hidden fields."""
    om,tm = structure.maps(desired) if mapping is None else mapping
    result=[]
    for ref in references:
        if not ref.get('leaf'): continue
        rows=[]
        for old in ref['rows']:
            raw=bytearray(old)
            oi=struct.unpack_from('<h',raw)[0]
            ti=struct.unpack_from('<h',raw,2)[0] if ref['definition']!='squad_patrol_point_block' else None
            obj=om.get(oi,oi)
            task=tm.get(oi,{}).get(ti,ti) if ti is not None and obj>=0 else -1
            if oi>=0 and obj<0 or ti is not None and ti>=0 and task<0:
                if ref['definition']=='squad_patrol_point_block':raise PendingEdit('Remove the objective from its patrol destinations before deleting it.')
                continue
            struct.pack_into('<h',raw,0,obj)
            if ti is not None: struct.pack_into('<h',raw,2,task)
            rows.append(Node(ref['definition'],raw))
        if [bytes(n.raw) for n in rows] != current[ref['values'][0][0]]: result.append((ref,rows))
    return result
