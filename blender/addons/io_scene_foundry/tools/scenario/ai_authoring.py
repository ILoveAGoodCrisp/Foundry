"""Outliner-backed, undoable Reach squad and cell drafts."""
import copy
import json
from pathlib import Path
from uuid import uuid4
from zlib import crc32

import bpy

from ...tags import scenario_ai, scenario_ai_edits as tags
from ...tags.backend import read_only_tags
from ...tags.scenario import ScenarioDocument
from ...tags.scenario_markers import scenario_schema

KEY = 'foundry_ai_draft_key'
_loading = False
_data_cache = {}
_enum_cache = {}


def token(prefix):
    return prefix + ':' + uuid4().hex


def data(context):
    text = context.scene.nwo_ai_authoring.data
    key = context.scene.as_pointer()
    cached = _data_cache.get(key)
    if cached is None or cached[0] != text:
        cached = (text, json.loads(text) if text else None)
        _data_cache[key] = cached
    return cached[1]


def enum_items(rows):
    # Blender keeps pointers to callback strings: retain the returned lists.
    key = tuple(rows)
    if key not in _enum_cache:
        def number(identifier):
            if identifier in {'NONE', '-1'}:
                return 0
            if identifier.isdecimal():
                return int(identifier) + 1
            return (crc32(identifier.encode()) & 0x7fffffff) or 1
        result = [(identifier, label, description, 0, number(identifier)) for identifier, label, description in key]
        if len({row[4] for row in result}) != len(result):
            raise ValueError('AI selector identities collide. Rename or recreate the conflicting draft entry.')
        _enum_cache[key] = result
    return _enum_cache[key]


def collection(context, key):
    return next((c for c in context.scene.collection.children_recursive if c.get(KEY) == key), None)


def active(context):
    layer = context.view_layer.active_layer_collection
    selected = layer.collection if layer else None
    if selected is not None and selected.get(KEY):
        return selected
    ob = context.active_object
    if ob is not None:
        return next((c for c in ob.users_collection if c.get(KEY)), None)
    return None


def group_items(self, context):
    draft = data(context)
    owners = {c.get(KEY): c for c in context.scene.collection.children_recursive if c.get(KEY)} if draft else {}
    return enum_items([('NONE', 'None', '')] + [(g['key'], (owners[g['key']].nwo_ai_group.tag_name if g['key'] in owners else g['name']) or '(unnamed)', '') for g in draft['groups']]) if draft else enum_items([('NONE', 'None', '')])


def palette_items(self, context):
    draft = data(context)
    palette = self.palette
    values = draft['palettes'].get(palette, []) if draft else []
    return enum_items([('-1', 'None / Inherit', '')] + [(str(i), Path(path.replace('\\', '/')).stem or '(empty)', path) for i, path in enumerate(values)])


def choice_items(kind):
    def items(self, context):
        return palette_items(type('Palette', (), {'palette': kind})(), context)
    return items


def zone_items(self, context):
    draft = data(context)
    return enum_items([('-1', 'None', '')] + [(str(i), name or f'Zone {i}', '') for i, name in enumerate(zone_names(context, draft))])


def zone_names(context, draft):
    from . import objectives
    state = objectives.browser(context) if hasattr(context.window_manager, 'nwo_objective_browser') else None
    if state and context.scene.nwo_ai_authoring.source == state.source:
        return [zone.name + (' (pending deletion)' if zone.deleted else '') for zone in objectives.navigation_catalog(state).zones]
    return draft['zones'] if draft else []


def objective_items(self, context):
    draft = data(context)
    return enum_items([('-1', 'None', '')] + [(str(i), row['name'] or f'Objective {i}', '') for i, row in enumerate(objective_names(context, draft))])


def objective_names(context, draft):
    source = getattr(context.scene, 'nwo_objective_draft', None)
    if source and source.source and source.source == context.scene.nwo_ai_authoring.source:
        return [dict(name=o.name + (' (pending deletion)' if o.deleted else ''),
                     tasks=[t.tag_name + (' (pending deletion)' if t.deleted else '') for t in o.tasks]) for o in source.objectives]
    return draft['objectives'] if draft else []


def task_items(self, context):
    draft = data(context)
    objective = int(self.objective or '-1')
    objectives = objective_names(context, draft)
    values = objectives[objective]['tasks'] if 0 <= objective < len(objectives) else []
    return enum_items([('-1', 'None', '')] + [(str(i), name or f'Task {i}', '') for i, name in enumerate(values)])


def cell_items(self, context):
    draft = data(context)
    squad = next((s for s in draft['squads'] if s['key'] == self.squad), None) if draft else None
    return enum_items([('NONE', 'No Cell', '')] + [(c['key'], (owner.nwo_ai_group.tag_name if (owner := collection(context, c['key'])) else c['fields']['name']) or '(unnamed)', '') for c in squad['cells']]) if squad else enum_items([('NONE', 'No Cell', '')])


def changed(self, context):
    if _loading:
        return
    from ..game_view_sapien_ai import changed as live_changed
    live_changed(self.id_data, context)
    for window in context.window_manager.windows:
        for area in window.screen.areas:
            if area.type in {'VIEW_3D', 'OUTLINER', 'PROPERTIES'}:
                area.tag_redraw()


def assignment_changed(self,context):
    changed(self,context)
    if not _loading:
        from . import ai_task_references
        ai_task_references.changed(context)


def renamed(self, context):
    if _loading:
        return
    owner = self.id_data
    if isinstance(owner, bpy.types.Collection):
        owner.name = owner.get('scenario_ai_kind', 'AI').replace('_', ' ').title() + ': ' + self.tag_name
    elif isinstance(owner, bpy.types.Object):
        owner.name = self.tag_name or 'AI Starting Point'
    changed(self, context)
    if isinstance(owner,bpy.types.Collection) and owner.get('scenario_ai_kind') in {'SQUAD','SQUAD_GROUP'}:
        from . import ai_task_references
        ai_task_references.changed(context)


class NWO_AIChoice(bpy.types.PropertyGroup):
    palette: bpy.props.StringProperty()
    index: bpy.props.EnumProperty(name='Type', items=palette_items, update=changed)
    chance: bpy.props.IntProperty(name='Weight', default=100, min=0, max=32767, update=changed)


class NWO_AIGroup(bpy.types.PropertyGroup):
    tag_name: bpy.props.StringProperty(name='Name', description='HaloScript name: up to 31 letters, digits or underscores', update=renamed)
    parent: bpy.props.EnumProperty(name='Parent Group', items=group_items, update=changed)
    team: bpy.props.EnumProperty(name='Team', items=[(str(i), n.replace('_', ' ').title(), '') for i, n in enumerate(scenario_schema('reach')['enums_flags']['ai_team_enum']['options'])], update=changed)
    zone: bpy.props.EnumProperty(name='Initial Zone', items=zone_items, update=changed)
    objective: bpy.props.EnumProperty(name='Initial Objective', items=objective_items, update=assignment_changed)
    task: bpy.props.EnumProperty(name='Initial Task', items=task_items, update=assignment_changed)
    count: bpy.props.IntProperty(name='Normal Difficulty Count', default=1, min=0, max=32767, update=changed)
    vehicle: bpy.props.EnumProperty(name='Vehicle', items=choice_items('vehicle'), update=changed)
    vehicle_variant: bpy.props.StringProperty(name='Vehicle Variant', update=changed)
    script: bpy.props.StringProperty(name='Placement Script', update=changed)
    characters: bpy.props.CollectionProperty(type=NWO_AIChoice)
    weapons: bpy.props.CollectionProperty(type=NWO_AIChoice)
    secondary: bpy.props.CollectionProperty(type=NWO_AIChoice)


class NWO_AIPoint(bpy.types.PropertyGroup):
    tag_name: bpy.props.StringProperty(name='Starting Point Name', description='HaloScript name within this squad', update=renamed)
    squad: bpy.props.StringProperty()
    cell: bpy.props.EnumProperty(name='Cell', items=cell_items, update=changed)
    character: bpy.props.EnumProperty(name='Character', items=choice_items('character'), update=changed)
    weapon: bpy.props.EnumProperty(name='Weapon', items=choice_items('weapon'), update=changed)
    secondary: bpy.props.EnumProperty(name='Secondary Weapon', items=choice_items('weapon'), update=changed)
    equipment: bpy.props.EnumProperty(name='Equipment', items=choice_items('equipment'), update=changed)
    vehicle: bpy.props.EnumProperty(name='Vehicle', items=choice_items('vehicle'), update=changed)
    script: bpy.props.StringProperty(name='Placement Script', update=changed)


def structure_changed(self, context):
    # Make pending topology visible immediately to playtest/save controls,
    # before the next viewport tick samples the new collections and markers.
    from ..game_view_sapien_ai import restored
    if context is not None: restored(context)
    if context is not None and not _loading:
        from . import ai_task_references
        ai_task_references.changed(context)


class NWO_AIDraft(bpy.types.PropertyGroup):
    source: bpy.props.StringProperty()
    root: bpy.props.StringProperty()
    revision: bpy.props.StringProperty()
    baseline: bpy.props.StringProperty(update=structure_changed)
    data: bpy.props.StringProperty(update=structure_changed)


def point_fields(ob, point, squad):
    props = ob.nwo_ai_point
    props.squad = squad['key']
    props.tag_name, props.cell = point['fields']['name'], point['cell'] or 'NONE'
    for prop, field in (('character', 'character type'), ('weapon', 'initial weapon'), ('secondary', 'initial secondary weapon'),
                        ('equipment', 'initial equipment'), ('vehicle', 'vehicle type')):
        setattr(props, prop, str(point['fields'][field]))
    props.script = point['fields']['placement script']


def bind_collections(context, draft_data, catalog):
    global _loading
    from . import ai
    _loading = True
    try:
        by_id = {c.get('scenario_ai_id'): c for c in context.scene.collection.children_recursive if c.get('scenario_ai_id')}
        points = {ob.nwo.get('scenario_ai_id'): ob for ob in context.scene.objects if ob.nwo.get('scenario_ai_id')}
        for row, kind, path in [(g, 'SQUAD_GROUP', (('squad groups', g['native']),)) for g in draft_data['groups']]:
            owner = by_id.get(scenario_ai.identity(catalog.source, path))
            if owner is not None:
                owner[KEY] = row['key']
                props = owner.nwo_ai_group
                props.tag_name, props.parent, props.objective = row['name'], row['parent'] or 'NONE', str(row['objective'])
        for squad in draft_data['squads']:
            owner = by_id.get(scenario_ai.identity(catalog.source, (('squads', squad['native']),)))
            if owner is not None:
                owner[KEY] = squad['key']
                props = owner.nwo_ai_group
                props.tag_name, props.parent = squad['fields']['name'], squad['parent'] or 'NONE'
                for prop, field in (('team', 'team'), ('zone', 'initial zone'), ('objective', 'initial objective'), ('task', 'initial task')):
                    setattr(props, prop, str(squad['fields'][field]))
            for cell in squad['cells']:
                path = (('squads', squad['native']), (squad['branch'], -1), ('cells', cell['native']))
                owner = by_id.get(scenario_ai.identity(catalog.source, path))
                if owner is not None:
                    owner[KEY] = cell['key']
                    props = owner.nwo_ai_group
                    props.tag_name, props.count = cell['fields']['name'], cell['fields']['normal diff count']
                    props.vehicle = str(cell['fields']['vehicle type'])
                    props.vehicle_variant, props.script = cell['fields']['vehicle variant'], cell['fields']['Placement script']
                    for name, prop in (('character type', 'characters'), ('initial weapon', 'weapons'), ('initial secondary weapon', 'secondary')):
                        choices = getattr(props, prop)
                        choices.clear()
                        for entry in cell['choices'][name]:
                            choice = choices.add()
                            choice.palette = tags.CHOICES[name][0]
                            choice.index, choice.chance = str(entry['index']), entry['chance']
            for point in squad['points']:
                path = (('squads', squad['native']), ('spawn points', point['native']))
                ob = points.get(scenario_ai.identity(catalog.source, path))
                if ob is not None:
                    ob.nwo[KEY] = point['key']
                    point_fields(ob, point, squad)
    finally:
        _loading = False
    # Reloading the tag can restore the same draft JSON while changing RNA
    # values under the loading guard. Explicitly resample those restored values.
    from ..game_view_sapien_ai import restored
    restored(context)


def begin(context, path, root, catalog=None):
    draft = context.scene.nwo_ai_authoring
    if draft.data and Path(draft.source) == path and Path(draft.root) == root:
        return
    if draft.data and edit_for(context, Path(draft.source), Path(draft.root)) is not None:
        raise ValueError('Save the current AI placement draft before loading another scenario.')
    with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as doc:
        issue = scenario_ai.authoring_restriction(doc)
        if issue:
            return
        state = tags.snapshot(doc)
        revision = tags.revision(doc)
    catalog = catalog or scenario_ai.read(root, path.relative_to(root).as_posix(), 'reach')
    previous = tuple(getattr(draft, name) for name in ('source', 'root', 'revision', 'baseline', 'data'))
    try:
        draft.source, draft.root, draft.revision = str(path), str(root), revision
        draft.baseline = draft.data = tags.encode(state)
        bind_collections(context, state, catalog)
    except Exception:
        for name, value in zip(('source', 'root', 'revision', 'baseline', 'data'), previous):
            setattr(draft, name, value)
        raise


def snapshot(context):
    from . import ai
    state = copy.deepcopy(data(context))
    if state is None:
        return None
    state['zones'] = zone_names(context, state)
    state['objectives'] = objective_names(context, state)
    collections = {c.get(KEY): c for c in context.scene.collection.children_recursive if c.get(KEY)}
    for group in state['groups']:
        owner = collections.get(group['key'])
        if owner:
            p = owner.nwo_ai_group
            group.update(name=p.tag_name, parent='' if p.parent == 'NONE' else p.parent, objective=int(p.objective or '-1'))
    point_objects = {ob.nwo.get(KEY): ob for ob in context.scene.objects if ob.nwo.get(KEY)}
    for squad in state['squads']:
        owner = collections.get(squad['key'])
        if owner:
            props = owner.nwo_ai_group
            squad['parent'] = '' if props.parent == 'NONE' else props.parent
            for field, val in (('name', props.tag_name), ('team', int(props.team or '0')), ('initial zone', int(props.zone or '-1')),
                               ('initial objective', int(props.objective or '-1')), ('initial task', int(props.task or '-1'))):
                squad['fields'][field] = val
        for cell in squad['cells']:
            owner = collections.get(cell['key'])
            if owner:
                props = owner.nwo_ai_group
                cell['fields'].update({'name': props.tag_name, 'normal diff count': props.count, 'vehicle type': int(props.vehicle or '-1'),
                                       'vehicle variant': props.vehicle_variant, 'Placement script': props.script})
                for name, prop in (('character type', 'characters'), ('initial weapon', 'weapons'), ('initial secondary weapon', 'secondary')):
                    cell['choices'][name] = [dict(index=int(c.index or '-1'), chance=c.chance) for c in getattr(props, prop)]
        retained = []
        for point in squad['points']:
            ob = point_objects.get(point['key'])
            if ob is None:
                continue
            if not ob.nwo.get('scenario_ai_local_frame'):
                position, rotation = ai.sample_spawn(ob, context)
                if tags.equal(position, point['position']):
                    position = point['position']
                if tags.rotation_equal(rotation, point['rotation']):
                    rotation = point['rotation']
                point['position'], point['rotation'] = list(position), list(rotation)
                p = ob.nwo_ai_point
                point['cell'] = '' if p.cell == 'NONE' else p.cell
                point['fields'].update({'name': p.tag_name, 'placement script': p.script, 'character type': int(p.character or '-1'),
                    'initial weapon': int(p.weapon or '-1'), 'initial secondary weapon': int(p.secondary or '-1'),
                    'initial equipment': int(p.equipment or '-1'), 'vehicle type': int(p.vehicle or '-1')})
            retained.append(point)
        squad['points'] = retained
    return state


def edit_for(context, path, root, *, include_unchanged=False):
    draft = context.scene.nwo_ai_authoring
    if not draft.data or Path(draft.source) != path or Path(draft.root) != root:
        return None
    after = snapshot(context)
    if tags.equal(after, json.loads(draft.baseline)):
        return tags.Edit(draft.revision, draft.baseline, draft.baseline) if include_unchanged else None
    return tags.Edit(draft.revision, draft.baseline, tags.encode(after))


def accept_saved(context, saved):
    if saved is None or (not saved.count and saved.revision == context.scene.nwo_ai_authoring.revision):
        return lambda: None
    from . import ai
    draft = context.scene.nwo_ai_authoring
    previous = (draft.revision, draft.baseline, draft.data)
    changes = []
    def remember(owner, name, value):
        old = owner.get(name)
        if hasattr(old, 'to_list'):
            old = old.to_list()
        changes.append((owner, name, old))
        owner[name] = value
    canonical = json.loads(saved.data)
    keys = {}
    def canonical_key(binding):
        kind, *indices = binding
        return {'SQUAD_GROUP': 'g', 'SQUAD': 's', 'CELL': 'c', 'SPAWN': 'p'}[kind] + ':' + ':'.join(map(str, indices))
    for key, binding in saved.bindings.items():
        keys[canonical_key(binding)] = key
    for group in canonical['groups']:
        group['key'], group['parent'] = keys.get(group['key'], group['key']), keys.get(group['parent'], group['parent'])
    for squad in canonical['squads']:
        squad['key'], squad['parent'] = keys.get(squad['key'], squad['key']), keys.get(squad['parent'], squad['parent'])
        for cell in squad['cells']:
            cell['key'] = keys.get(cell['key'], cell['key'])
        for point in squad['points']:
            point['key'], point['cell'] = keys.get(point['key'], point['key']), keys.get(point['cell'], point['cell'])
    source = Path(draft.source).relative_to(Path(draft.root)).as_posix()
    catalog = scenario_ai.read(Path(draft.root), source, 'reach')
    groups = {g.id: g for g in catalog.groups}
    points = {p.id: p for p in catalog.spawns}
    for key, binding in saved.bindings.items():
        kind, *indices = binding
        path = (('squad groups', indices[0]),) if kind == 'SQUAD_GROUP' else (('squads', indices[0]),)
        if kind == 'CELL':
            branch = canonical['squads'][indices[0]]['branch']
            path += ((branch, -1), ('cells', indices[1]))
        if kind == 'SPAWN':
            path += (('spawn points', indices[1]),)
        identity = scenario_ai.identity(source, path)
        if kind == 'SPAWN':
            ob = next((ob for ob in context.scene.objects if ob.nwo.get(KEY) == key), None)
            point = points.get(identity)
            if ob is not None and point is not None:
                for name, value in (('scenario_ai_id', point.id), ('scenario_ai_group', point.group),
                        ('scenario_ai_native_path', json.dumps(point.path)), ('scenario_ai_metadata', json.dumps(point.metadata)),
                        ('scenario_ai_revision', point.revision), ('scenario_ai_rotation', point.rotation)):
                    remember(ob.nwo, name, value)
        else:
            owner = collection(context, key)
            group = groups.get(identity)
            if owner is not None and group is not None:
                for name, value in (('scenario_ai_id', identity), ('scenario_ai_parent', group.parent),
                                    ('scenario_ai_metadata', json.dumps(group.metadata))):
                    remember(owner, name, value)
                owner.name = group.kind.replace('_', ' ').title() + ': ' + group.name
    draft.revision = saved.revision
    draft.data = draft.baseline = tags.encode(canonical)
    for squad in canonical['squads']:
        owner = collection(context, squad['key'])
        if owner is not None:
            # Enum values are explicit index+1 numbers; keep the reference stable
            # while the navigation browser still displays the pre-save indices.
            remember(owner.nwo_ai_group, 'zone', squad['fields']['initial zone'] + 1)
            remember(owner.nwo_ai_group, 'objective', squad['fields']['initial objective'] + 1)
            remember(owner.nwo_ai_group, 'task', squad['fields']['initial task'] + 1)
    for group in canonical['groups']:
        owner = collection(context, group['key'])
        if owner is not None:
            remember(owner.nwo_ai_group, 'objective', group['objective'] + 1)
    # Apply explicit parent and cell assignments to the Outliner hierarchy.
    memberships = []
    point_memberships = []
    scene_collections = tuple(dict.fromkeys((context.scene.collection, *context.scene.collection.children_recursive)))
    for row in [*canonical['groups'], *canonical['squads']]:
        child = collection(context, row['key'])
        parent = collection(context, row['parent']) if row['parent'] else None
        if child is None:
            continue
        parent = parent or next((c for c in scene_collections if c.get('scenario_ai_id') == 'reach:' + source.casefold()), context.scene.collection)
        before = [c for c in scene_collections if child.name in c.children]
        if child.name not in parent.children:
            parent.children.link(child)
        for old in before:
            if old != parent and old.get('scenario_ai_id'):
                old.children.unlink(child)
        memberships.append((child, before, parent))
    for squad in canonical['squads']:
        for point in squad['points']:
            ob = next((ob for ob in context.scene.objects if ob.nwo.get(KEY) == point['key']), None)
            parent = collection(context, point['cell'] or squad['key'])
            if ob is None or parent is None:
                continue
            before = tuple(ob.users_collection)
            if ob.name not in parent.objects:
                parent.objects.link(ob)
            for old in before:
                if old != parent and old.get('scenario_ai_id'):
                    old.objects.unlink(ob)
            point_memberships.append((ob, before, parent))
    def restore():
        draft.revision, draft.baseline, draft.data = previous
        for owner, name, value in reversed(changes):
            if value is None:
                owner.pop(name, None)
            else:
                owner[name] = value
        for child, before, parent in memberships:
            for old in before:
                if child.name not in old.children:
                    old.children.link(child)
            if parent not in before and child.name in parent.children:
                parent.children.unlink(child)
        for ob, before, parent in point_memberships:
            for old in before:
                if ob.name not in old.objects:
                    old.objects.link(ob)
            if parent not in before and ob.name in parent.objects:
                parent.objects.unlink(ob)
    return restore


def activate(context, owner):
    context.view_layer.update()
    from .workspaces import layer_rows
    layer = next((l for l in layer_rows(context.view_layer.layer_collection) if l.collection == owner), None)
    if layer:
        context.view_layer.active_layer_collection = layer


def create_collection(context, state, row, kind, parent=None):
    draft = context.scene.nwo_ai_authoring
    owner = bpy.data.collections.new(row.get('name') or row.get('fields', {}).get('name') or 'AI Entry')
    owner[KEY] = row['key']
    owner['scenario_ai_id'] = 'draft:' + row['key']
    owner['scenario_ai_kind'], owner['scenario_ai_game'] = kind, 'reach'
    owner['scenario_ai_source'] = Path(draft.source).relative_to(Path(draft.root)).as_posix()
    if parent is None:
        identity = 'reach:' + owner['scenario_ai_source'].casefold()
        parent = next((c for c in context.scene.collection.children_recursive if c.get('scenario_ai_id') == identity), None)
        if parent is None:
            parent = bpy.data.collections.new('AI — ' + Path(draft.source).stem)
            parent['scenario_ai_id'], parent['scenario_ai_game'] = identity, 'reach'
            context.scene.collection.children.link(parent)
    parent.children.link(owner)
    return owner


class NWO_OT_AIGroupAdd(bpy.types.Operator):
    bl_idname = 'nwo.ai_group_add'
    bl_label = 'Add AI Entry'
    bl_description = 'Create a squad group, squad or cell; live Sapien rebuilds AI after structural edits'
    bl_options = {'UNDO'}
    kind: bpy.props.EnumProperty(items=(('SQUAD_GROUP', 'Squad Group', ''), ('SQUAD', 'Squad', ''), ('CELL', 'Cell', '')), options={'HIDDEN', 'SKIP_SAVE'})
    name: bpy.props.StringProperty(name='Name', default='new_squad')

    def invoke(self, context, event):
        self.name = {'SQUAD_GROUP': 'new_group', 'SQUAD': 'new_squad', 'CELL': 'new_cell'}[self.kind]
        return context.window_manager.invoke_props_dialog(self)

    def execute(self, context):
        state = snapshot(context)
        if state is None:
            return {'CANCELLED'}
        selected = active(context)
        key = selected.get(KEY) if selected else ''
        parent = ''
        if self.kind == 'SQUAD_GROUP':
            parent = key if key.startswith('g:') or key.startswith('group:') else ''
            row = dict(key=token('group'), native=-1, name=self.name, parent=parent, objective=-1)
            state['groups'].append(row)
        elif self.kind == 'SQUAD':
            parent = key if selected and selected.get('scenario_ai_kind') == 'SQUAD_GROUP' else ''
            row = dict(key=token('squad'), native=-1, parent=parent, branch='designer',
                fields={'name': self.name, 'team': 3, 'initial zone': -1, 'initial objective': -1, 'initial task': -1}, cells=[], points=[])
            state['squads'].append(row)
        else:
            squad = next((s for s in state['squads'] if s['key'] == key or any(c['key'] == key for c in s['cells'])), None)
            if squad is None or squad['branch'] != 'designer':
                self.report({'ERROR'}, 'Select a designer squad or one of its cells in the Outliner.')
                return {'CANCELLED'}
            parent = squad['key']
            row = dict(key=token('cell'), native=-1,
                fields={'name': self.name, 'normal diff count': 1, 'vehicle type': -1, 'vehicle variant': '', 'Placement script': ''},
                choices={name: [] for name in tags.CHOICES})
            if state['palettes']['character']:
                row['choices']['character type'] = [dict(index=0, chance=100)]
            squad['cells'].append(row)
        context.scene.nwo_ai_authoring.data = tags.encode(state)
        owner = create_collection(context, state, row, self.kind, collection(context, parent) if parent else None)
        p = owner.nwo_ai_group
        p.tag_name = self.name
        if self.kind == 'SQUAD_GROUP':
            p.parent, p.objective = parent or 'NONE', '-1'
        elif self.kind == 'SQUAD':
            p.parent, p.team, p.zone, p.objective, p.task = parent or 'NONE', '3', '-1', '-1', '-1'
        else:
            p.vehicle = '-1'
            if row['choices']['character type']:
                choice = p.characters.add()
                choice.palette, choice.index, choice.chance = 'character', '0', 100
        activate(context, owner)
        return {'FINISHED'}


class NWO_OT_AIChoice(bpy.types.Operator):
    bl_idname = 'nwo.ai_cell_choice'
    bl_label = 'Edit Cell Palette Choices'
    bl_options = {'UNDO'}
    choices: bpy.props.EnumProperty(items=(('characters', 'Characters', ''), ('weapons', 'Weapons', ''), ('secondary', 'Secondary Weapons', '')))
    index: bpy.props.IntProperty(default=-1)

    def execute(self, context):
        owner = active(context)
        if owner is None:
            return {'CANCELLED'}
        rows = getattr(owner.nwo_ai_group, self.choices)
        if self.index >= 0:
            rows.remove(self.index)
        elif len(rows) < 8:
            row = rows.add()
            row.palette = 'character' if self.choices == 'characters' else 'weapon'
            row.index = '0' if data(context)['palettes'][row.palette] else '-1'
        changed(owner.nwo_ai_group, context)
        return {'FINISHED'}


class NWO_OT_AIStartingPoint(bpy.types.Operator):
    bl_idname = 'nwo.ai_starting_point_add'
    bl_label = 'Add Starting Point at Cursor'
    bl_description = 'Create a starting point; live Sapien rebuilds AI, then use Place to test it'
    bl_options = {'UNDO'}
    name: bpy.props.StringProperty(default='new_start', name='Name')

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self)

    def execute(self, context):
        from . import ai
        state = snapshot(context)
        owner = active(context)
        key = owner.get(KEY) if owner else ''
        squad = next((s for s in state['squads'] if s['key'] == key or any(c['key'] == key for c in s['cells'])), None) if state else None
        if squad is None:
            self.report({'ERROR'}, 'Select a squad or cell in the Outliner.')
            return {'CANCELLED'}
        cell = key if any(c['key'] == key for c in squad['cells']) else squad['cells'][0]['key'] if squad['cells'] else ''
        point = dict(key=token('point'), native=-1, cell=cell, position=[0, 0, 0], rotation=[0, 0, 0],
            fields={'name': self.name, 'character type': -1, 'initial weapon': -1, 'initial secondary weapon': -1,
                    'initial equipment': -1, 'vehicle type': -1, 'seat type': 0, 'structure bsp': -1,
                    'placement script': '', 'actor variant name': '', 'vehicle variant name': ''})
        squad['points'].append(point)
        context.scene.nwo_ai_authoring.data = tags.encode(state)
        ob = bpy.data.objects.new(self.name, None)
        ob.empty_display_type, ob.empty_display_size = 'ARROWS', ai.import_transform.distance(.2)
        ob.location = context.scene.cursor.location
        ob.nwo.export_this = False
        draft = context.scene.nwo_ai_authoring
        ob.nwo[KEY] = point['key']
        ob.nwo['scenario_ai_id'], ob.nwo['scenario_ai_kind'], ob.nwo['scenario_ai_game'] = 'draft:' + point['key'], 'SPAWN', 'reach'
        ob.nwo['scenario_ai_source'] = Path(draft.source).relative_to(Path(draft.root)).as_posix()
        ob.nwo['scenario_ai_group'] = owner['scenario_ai_id']
        ob.nwo['scenario_ai_tags_root'], ob.nwo['scenario_ai_revision'] = draft.root, draft.revision
        ob.nwo['scenario_ai_rotation'], ob.nwo['scenario_ai_metadata'] = [0., 0., 0.], '{}'
        target = collection(context, cell or squad['key'])
        target.objects.link(ob)
        point_fields(ob, point, squad)
        context.view_layer.update()
        for selected in context.selected_objects:
            selected.select_set(False)
        ob.select_set(True)
        context.view_layer.objects.active = ob
        return {'FINISHED'}


class NWO_OT_AIDelete(bpy.types.Operator):
    bl_idname = 'nwo.ai_entry_delete'
    bl_label = 'Delete AI Entry'
    bl_description = 'Delete this AI entry and its starting points; live Sapien rebuilds AI and Blender undo restores the definitions'
    bl_options = {'UNDO'}

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(self, event)

    def execute(self, context):
        state = snapshot(context)
        owner = active(context)
        if state is None or owner is None:
            return {'CANCELLED'}
        key = owner[KEY]
        doomed = {key}
        if any(g['key'] == key for g in state['groups']):
            for g in state['groups']:
                if g['parent'] == key:
                    g['parent'] = ''
                    c = collection(context, g['key'])
                    if c:
                        c.nwo_ai_group.parent = 'NONE'
            for s in state['squads']:
                if s['parent'] == key:
                    s['parent'] = ''
                    c = collection(context, s['key'])
                    if c:
                        c.nwo_ai_group.parent = 'NONE'
            state['groups'] = [g for g in state['groups'] if g['key'] != key]
        for s in state['squads']:
            if s['key'] == key:
                doomed.update(c['key'] for c in s['cells'])
                doomed.update(p['key'] for p in s['points'])
            if any(c['key'] == key for c in s['cells']):
                doomed.update(p['key'] for p in s['points'] if p['cell'] == key)
                s['cells'] = [c for c in s['cells'] if c['key'] != key]
                s['points'] = [p for p in s['points'] if p['key'] not in doomed]
        state['squads'] = [s for s in state['squads'] if s['key'] != key]
        # Keep retained child collections when deleting a grouping node.
        for child in tuple(owner.children):
            if child.get(KEY) not in doomed:
                context.scene.collection.children.link(child)
        for ob in tuple(context.scene.objects):
            if ob.nwo.get(KEY) in doomed:
                bpy.data.objects.remove(ob, do_unlink=True)
        doomed_collections = {c for c in context.scene.collection.children_recursive if c.get(KEY) in doomed}
        for c in doomed_collections:
            bpy.data.collections.remove(c)
        context.scene.nwo_ai_authoring.data = tags.encode(state)
        return {'FINISHED'}


class NWO_OT_AIPointDelete(bpy.types.Operator):
    bl_idname = 'nwo.ai_starting_point_delete'
    bl_label = 'Delete Starting Point'
    bl_description = 'Delete the selected starting points from Blender and the live Sapien scenario'
    bl_options = {'UNDO'}

    @classmethod
    def poll(cls, context):
        return bool(context.object and context.object.nwo.get(KEY) and context.scene.nwo_ai_authoring.data)

    def execute(self, context):
        state = snapshot(context)
        keys = {ob.nwo.get(KEY) for ob in context.selected_objects}
        points = {p['key'] for s in state['squads'] for p in s['points']} & keys
        if not points: return {'CANCELLED'}
        for squad in state['squads']: squad['points'] = [p for p in squad['points'] if p['key'] not in points]
        for ob in tuple(context.selected_objects):
            if ob.nwo.get(KEY) in points: bpy.data.objects.remove(ob,do_unlink=True)
        context.scene.nwo_ai_authoring.data = tags.encode(state)
        return {'FINISHED'}


def draw_actions(layout, context):
    if not context.scene.nwo_ai_authoring.data:
        return
    row = layout.row(align=True)
    for kind, label in (('SQUAD_GROUP', 'Group'), ('SQUAD', 'Squad'), ('CELL', 'Cell')):
        row.operator('nwo.ai_group_add', text=label, icon='ADD').kind = kind
    layout.operator('nwo.ai_starting_point_add', icon='EMPTY_AXIS')
    layout.operator_menu_enum('nwo.ai_palette_add', 'kind', text='Add Palette Tag', icon='ADD')
    controller = live_controller(context)
    if controller and controller.ai.last_error:
        layout.operator('nwo.ai_retry_changes', icon='FILE_REFRESH')
    layout.operator('nwo.ai_authoring_reload', icon='FILE_REFRESH')


def draw_inspector(layout, context):
    owner = active(context)
    if owner is None:
        layout.label(text='Select a squad group, squad or cell in the Outliner.')
        return
    kind = owner.get('scenario_ai_kind')
    state = data(context)
    squad = next((s for s in state['squads'] if s['key'] == owner[KEY] or any(c['key'] == owner[KEY] for c in s['cells'])), None) if state else None
    templated = bool(squad and squad['branch'] != 'designer')
    if squad:
        draw_replace(layout, context, squad['key'])
    elif kind == 'SQUAD_GROUP':
        draw_live_actions(layout, context, owner[KEY])
    p = owner.nwo_ai_group
    layout.label(text=kind.replace('_', ' ').title(), icon='OUTLINER_COLLECTION')
    if kind == 'CELL' and templated:
        layout.label(text='Generated by a squad template · reference only', icon='LOCKED')
        layout = layout.column()
        layout.enabled = False
    layout.prop(p, 'tag_name')
    if kind in {'SQUAD_GROUP', 'SQUAD'}:
        layout.prop(p, 'parent')
        layout.prop(p, 'objective')
    if kind == 'SQUAD':
        layout.prop(p, 'team')
        layout.prop(p, 'zone')
        layout.prop(p, 'task')
    if kind == 'CELL':
        for prop in ('count', 'vehicle', 'vehicle_variant', 'script'):
            if prop == 'vehicle': loadout_field(layout, p, prop, 'vehicle', owner[KEY])
            else: layout.prop(p, prop)
        for prop, title in (('characters', 'Characters'), ('weapons', 'Weapons'), ('secondary', 'Secondary Weapons')):
            box = layout.box()
            row = box.row(align=True)
            row.label(text=title)
            row.operator('nwo.ai_cell_choice', text='', icon='ADD').choices = prop
            palette_buttons(row, 'character' if prop == 'characters' else 'weapon', owner[KEY], prop)
            for i, choice in enumerate(getattr(p, prop)):
                row = box.row(align=True)
                row.prop(choice, 'index', text='')
                row.prop(choice, 'chance', text='')
                palette_buttons(row, 'character' if prop == 'characters' else 'weapon', owner[KEY], prop, i)
                op = row.operator('nwo.ai_cell_choice', text='', icon='X')
                op.choices, op.index = prop, i
    layout.operator('nwo.ai_entry_delete', icon='TRASH')
    row = layout.row()
    row.enabled = not templated
    row.operator('nwo.ai_entry_duplicate', icon='DUPLICATE')


def draw_point(layout, ob):
    if not ob.nwo.get(KEY):
        return False
    p = ob.nwo_ai_point
    draw_replace(layout, bpy.context, p.squad, actions=False)
    draw_live_actions(layout, bpy.context, ob.nwo.get(KEY), suffix=' Point')
    for prop in ('tag_name', 'cell', 'character', 'weapon', 'secondary', 'equipment', 'vehicle', 'script'):
        if prop in {'character','weapon','secondary','equipment','vehicle'}:
            loadout_field(layout, p, prop, 'weapon' if prop == 'secondary' else prop, ob.nwo[KEY])
        else: layout.prop(p, prop)
    layout.operator('nwo.ai_point_duplicate', icon='DUPLICATE')
    layout.operator('nwo.ai_starting_point_delete', icon='TRASH')
    return True


def live_controller(context):
    from .. import game_view
    view=game_view._live
    controller=getattr(view,'sapien_sync',None)
    return controller if controller and view.scene==context.scene and not controller.failed and not controller.closed else None


def draw_replace(layout, context, squad_key, *, actions=True):
    if live_controller(context) is not None:
        if actions: draw_live_actions(layout, context, squad_key)
        layout.operator('nwo.ai_squad_replace', text='Re-place Squad', icon='FILE_REFRESH').squad_key=squad_key
        if live_controller(context).ai.last_error:
            layout.operator('nwo.ai_retry_changes', icon='FILE_REFRESH')


def palette_buttons(row, kind, target, field, index=-1):
    for loaded, icon in ((False, 'FILE_FOLDER'), (True, 'VIEWZOOM')):
        if loaded and live_controller(bpy.context) is None: continue
        op = row.operator('nwo.ai_palette_add', text='', icon=icon)
        op.kind, op.target_key, op.target_field, op.choice_index, op.use_loaded = kind, target, field, index, loaded


def loadout_field(layout, props, field, kind, target):
    row = layout.row(align=True); row.prop(props, field)
    palette_buttons(row, kind, target, field)


def draw_live_actions(layout, context, target_key, suffix=''):
    if live_controller(context) is None: return
    row = layout.row(align=True)
    for mode,label,icon in (('PLACE','Place','PLAY'),('ERASE','Erase','X')):
        op=row.operator('nwo.ai_live_action',text=label+suffix,icon=icon)
        op.target_key,op.mode=target_key,mode


class NWO_OT_AILiveAction(bpy.types.Operator):
    bl_idname = 'nwo.ai_live_action'
    bl_label = 'Test AI in Sapien'
    bl_description = 'Sync Blender edits, then place or erase the selected AI without saving or reloading'
    target_key: bpy.props.StringProperty(options={'HIDDEN'})
    mode: bpy.props.EnumProperty(items=(('PLACE','Place',''),('ERASE','Erase','')))

    @classmethod
    def poll(cls, context):
        return live_controller(context) is not None and bool(context.scene.nwo_ai_authoring.data)

    def execute(self, context):
        controller=live_controller(context)
        try:
            controller.ai.request_action(context,self.target_key,self.mode)
            controller.dirty=True
        except ValueError as exc:
            self.report({'WARNING'},str(exc));return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_AIReplaceSquad(bpy.types.Operator):
    bl_idname = 'nwo.ai_squad_replace'
    bl_label = 'Re-place Squad'
    bl_description = 'Sync Blender spawn edits, then erase and place this squad in Sapien without saving or reloading the scenario'
    squad_key: bpy.props.StringProperty(options={'HIDDEN'})

    @classmethod
    def poll(cls, context):
        return live_controller(context) is not None and bool(context.scene.nwo_ai_authoring.data)

    def execute(self, context):
        controller=live_controller(context)
        try:
            key=self.squad_key
            if not key:
                owner=active(context)
                selected=owner.get(KEY) if owner else ''
                squad=next((s for s in data(context)['squads'] if s['key']==selected or any(c['key']==selected for c in s['cells'])),None)
                key=squad['key'] if squad else ''
            controller.ai.request_replace(context,key)
            # Recheck pending objective edits before issuing the placement.
            controller.dirty=True
        except ValueError as exc:
            self.report({'WARNING'},str(exc));return {'CANCELLED'}
        self.report({'INFO'},'Syncing spawn edits before re-placing the squad')
        return {'FINISHED'}


def init_group_properties(context, owner, row, kind):
    p = owner.nwo_ai_group
    p.tag_name = row['name'] if kind == 'SQUAD_GROUP' else row['fields']['name']
    if kind == 'SQUAD_GROUP':
        p.parent, p.objective = row['parent'] or 'NONE', str(row['objective'])
    elif kind == 'SQUAD':
        p.parent = row['parent'] or 'NONE'
        for prop, field in (('team', 'team'), ('zone', 'initial zone'), ('objective', 'initial objective'), ('task', 'initial task')):
            setattr(p, prop, str(row['fields'][field]))
    else:
        p.count, p.vehicle = row['fields']['normal diff count'], str(row['fields']['vehicle type'])
        p.vehicle_variant, p.script = row['fields']['vehicle variant'], row['fields']['Placement script']
        for name, prop in (('character type', 'characters'), ('initial weapon', 'weapons'), ('initial secondary weapon', 'secondary')):
            choices = getattr(p, prop)
            choices.clear()
            for entry in row['choices'][name]:
                choice = choices.add()
                choice.palette, choice.index, choice.chance = tags.CHOICES[name][0], str(entry['index']), entry['chance']


def duplicate_marker(context, original, point, squad, owner):
    ob = original.copy()
    ob.name = point['fields']['name']
    ob.nwo[KEY] = point['key']
    ob.nwo['scenario_ai_id'] = 'draft:' + point['key']
    ob.nwo['scenario_ai_group'] = owner['scenario_ai_id']
    owner.objects.link(ob)
    point_fields(ob, point, squad)
    return ob


def duplicate_row(row, prefix):
    result = copy.deepcopy(row)
    result.update(key=token(prefix), native=-1, template=row.get('template', row['native']))
    return result


class NWO_OT_AIDuplicate(bpy.types.Operator):
    bl_idname = 'nwo.ai_entry_duplicate'
    bl_label = 'Duplicate AI Entry'
    bl_options = {'UNDO'}
    name: bpy.props.StringProperty(name='Name', default='ai_copy')

    def invoke(self, context, event):
        owner = active(context)
        if owner is None:
            return {'CANCELLED'}
        self.name = owner.nwo_ai_group.tag_name[:26] + '_copy'
        return context.window_manager.invoke_props_dialog(self)

    def execute(self, context):
        state = snapshot(context)
        selected = active(context)
        if state is None or selected is None:
            return {'CANCELLED'}
        key = selected[KEY]
        group = next((g for g in state['groups'] if g['key'] == key), None)
        squad = next((s for s in state['squads'] if s['key'] == key or any(c['key'] == key for c in s['cells'])), None)
        point_map = {ob.nwo.get(KEY): ob for ob in context.scene.objects if ob.nwo.get(KEY)}
        if group:
            result = duplicate_row(group, 'group')
            result['name'] = self.name
            state['groups'].append(result)
            context.scene.nwo_ai_authoring.data = tags.encode(state)
            owner = create_collection(context, state, result, 'SQUAD_GROUP', collection(context, result['parent']))
            init_group_properties(context, owner, result, 'SQUAD_GROUP')
        elif squad and squad['branch'] == 'designer':
            if key == squad['key']:
                result = duplicate_row(squad, 'squad')
                result['fields']['name'] = self.name
                cells = {c['key']: duplicate_row(c, 'cell') for c in squad['cells']}
                result['cells'] = list(cells.values())
                result['points'] = [duplicate_row(p, 'point') for p in squad['points']]
                for p, original in zip(result['points'], squad['points']):
                    p['cell'] = cells[original['cell']]['key'] if original['cell'] in cells else ''
                state['squads'].append(result)
                context.scene.nwo_ai_authoring.data = tags.encode(state)
                owner = create_collection(context, state, result, 'SQUAD', collection(context, result['parent']))
                init_group_properties(context, owner, result, 'SQUAD')
                for cell in result['cells']:
                    child = create_collection(context, state, cell, 'CELL', owner)
                    init_group_properties(context, child, cell, 'CELL')
                for p, original in zip(result['points'], squad['points']):
                    duplicate_marker(context, point_map[original['key']], p, result, collection(context, p['cell']) or owner)
            else:
                original_cell = next(c for c in squad['cells'] if c['key'] == key)
                result = duplicate_row(original_cell, 'cell')
                result['fields']['name'] = self.name
                squad['cells'].append(result)
                originals = [p for p in squad['points'] if p['cell'] == key]
                points = [duplicate_row(p, 'point') for p in originals]
                for p in points:
                    p['cell'] = result['key']
                    p['fields']['name'] = p['fields']['name'][:22] + '_copy_' + p['key'][-4:]
                squad['points'].extend(points)
                context.scene.nwo_ai_authoring.data = tags.encode(state)
                owner = create_collection(context, state, result, 'CELL', collection(context, squad['key']))
                init_group_properties(context, owner, result, 'CELL')
                for p, original in zip(points, originals):
                    duplicate_marker(context, point_map[original['key']], p, squad, owner)
        else:
            self.report({'ERROR'}, 'Select a squad group, designer squad or designer cell.')
            return {'CANCELLED'}
        activate(context, owner)
        return {'FINISHED'}


class NWO_OT_AIPointDuplicate(bpy.types.Operator):
    bl_idname = 'nwo.ai_point_duplicate'
    bl_label = 'Duplicate Starting Point at Cursor'
    bl_options = {'UNDO'}
    name: bpy.props.StringProperty(name='Name', default='start_copy')

    def invoke(self, context, event):
        self.name = context.active_object.nwo_ai_point.tag_name[:26] + '_copy'
        return context.window_manager.invoke_props_dialog(self)

    def execute(self, context):
        state = snapshot(context)
        ob = context.active_object
        if not state or ob is None:
            return {'CANCELLED'}
        squad = next((s for s in state['squads'] if any(p['key'] == ob.nwo.get(KEY) for p in s['points'])), None)
        if squad is None:
            return {'CANCELLED'}
        original = next(p for p in squad['points'] if p['key'] == ob.nwo[KEY])
        point = duplicate_row(original, 'point')
        point['fields']['name'] = self.name
        squad['points'].append(point)
        context.scene.nwo_ai_authoring.data = tags.encode(state)
        child = duplicate_marker(context, ob, point, squad, collection(context, point['cell'] or squad['key']))
        child.location = context.scene.cursor.location
        context.view_layer.update()
        for selected in context.selected_objects:
            selected.select_set(False)
        child.select_set(True)
        context.view_layer.objects.active = child
        return {'FINISHED'}


def loaded_palette_items(self, context):
    c = live_controller(context)
    if c is None or 'ai' not in c.state: return []
    from ...game.sapien_palettes import AI_CATEGORIES
    manager = c.state['ai'].palette_loader
    return enum_items([(path, Path(path).stem, path) for path in manager.available[AI_CATEGORIES[self.kind]][1]])


class NWO_OT_AIPaletteAdd(bpy.types.Operator):
    bl_idname = 'nwo.ai_palette_add'
    bl_label = 'Add AI Palette Tag'
    bl_description = 'Add an AI tag and load its dependencies in Sapien; use Re-place Squad to test the loadout'
    bl_options = {'REGISTER', 'UNDO'}
    bl_property = 'loaded_tag'
    kind: bpy.props.EnumProperty(items=[(key, key.title(), '') for key in tags.PALETTES], options={'HIDDEN', 'SKIP_SAVE'})
    filepath: bpy.props.StringProperty(subtype='FILE_PATH')
    filter_glob: bpy.props.StringProperty(options={'HIDDEN'})
    use_loaded: bpy.props.BoolProperty(default=False, options={'HIDDEN', 'SKIP_SAVE'})
    loaded_tag: bpy.props.EnumProperty(name='Loaded Tag', items=loaded_palette_items)
    target_key: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    target_field: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    choice_index: bpy.props.IntProperty(default=-1, options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def poll(cls, context): return bool(context.scene.nwo_ai_authoring.data)

    @classmethod
    def description(cls, context, properties):
        return 'Use a tag already loaded by object or AI editing' if properties.use_loaded else cls.bl_description

    def invoke(self, context, event):
        if self.use_loaded:
            context.window_manager.invoke_search_popup(self)
            return {'RUNNING_MODAL'}
        self.filter_glob = '*.' + tags.PALETTES[self.kind][2]
        self.filepath = context.scene.nwo_ai_authoring.root + '/'
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        state = snapshot(context)
        draft = context.scene.nwo_ai_authoring
        try:
            from ...game.sapien_palettes import tag_path
            from ...game.object_transform import key
            path = (Path(draft.root)/self.loaded_tag if self.use_loaded else Path(self.filepath)).absolute()
            relative = key(tag_path(str(path.relative_to(Path(draft.root).absolute()))))
            if path.suffix.lower() != '.' + tags.PALETTES[self.kind][2]:
                raise ValueError('Choose a tag of the selected palette type.')
            if not path.is_file(): raise ValueError('The selected tag does not exist.')
            owner = None
            if self.target_field:
                owner = collection(context, self.target_key)
                if owner is not None:
                    squad = next((s for s in state['squads'] if any(c['key']==self.target_key for c in s['cells'])), None)
                    if squad is None or squad['branch'] != 'designer': raise ValueError('Choose an editable designer cell.')
                    allowed = {'characters':'character', 'weapons':'weapon', 'secondary':'weapon', 'vehicle':'vehicle'}
                    props = owner.nwo_ai_group
                    if self.target_field in {'characters','weapons','secondary'}:
                        choices = getattr(props,self.target_field)
                        if self.choice_index < -1 or self.choice_index >= len(choices): raise ValueError('This loadout choice no longer exists.')
                        if self.choice_index == -1 and len(choices)>=8: raise ValueError('A cell supports at most eight choices of this type.')
                else:
                    owner = next((ob for ob in context.scene.objects if ob.nwo.get(KEY)==self.target_key), None)
                    if owner is None or owner.nwo.get('scenario_ai_local_frame'): raise ValueError('Choose an editable AI starting point.')
                    allowed = {'character':'character','weapon':'weapon','secondary':'weapon','equipment':'equipment','vehicle':'vehicle'}
                    props = owner.nwo_ai_point
                if allowed.get(self.target_field) != self.kind: raise ValueError('Choose the matching loadout tag type.')
            paths = [key(p) for p in state['palettes'][self.kind]]
            if relative not in paths: paths.append(relative); state['palettes'][self.kind].append(relative)
            index = paths.index(relative)
            draft.data = tags.encode(state)
            if owner is not None:
                if isinstance(owner,bpy.types.Collection) and self.target_field in {'characters','weapons','secondary'}:
                    choices = getattr(props,self.target_field)
                    choice = choices.add() if self.choice_index == -1 else choices[self.choice_index]
                    choice.palette, choice.index = self.kind, str(index)
                    if self.choice_index == -1: choice.chance = 100
                else: setattr(props,self.target_field,str(index))
                # Retain the palette and its consumer together across Undo,
                # Redo and the live sampler's bounded row batches.
                draft.data = tags.encode(snapshot(context))
        except (ValueError, OSError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_AIRetryChanges(bpy.types.Operator):
    bl_idname = 'nwo.ai_retry_changes'
    bl_label = 'Retry AI Changes'
    bl_description = 'Recheck repaired dependencies and apply the pending AI draft without re-placing actors'

    @classmethod
    def poll(cls, context): return live_controller(context) is not None

    def execute(self, context):
        live_controller(context).ai.restore()
        return {'FINISHED'}


class NWO_OT_AIReload(bpy.types.Operator):
    bl_idname = 'nwo.ai_authoring_reload'
    bl_label = 'Reload AI Placements from Tag'
    bl_description = 'Discard staged squad, cell and starting-point edits and reload the saved tag'
    bl_options = {'UNDO'}

    def invoke(self, context, event):
        draft = context.scene.nwo_ai_authoring
        if edit_for(context, Path(draft.source), Path(draft.root)):
            return context.window_manager.invoke_confirm(self, event, title='Discard staged AI placement edits?')
        return self.execute(context)

    def execute(self, context):
        from . import ai
        draft = context.scene.nwo_ai_authoring
        path, root = Path(draft.source), Path(draft.root)
        from . import save_history
        save_history.forget_external(context.scene,path)
        catalog = scenario_ai.read(root, path.relative_to(root).as_posix(), 'reach')
        state = data(context)
        new_keys = {g['key'] for g in state['groups'] if g['native'] < 0}
        for squad in state['squads']:
            if squad['native'] < 0:
                new_keys.add(squad['key'])
            new_keys.update(c['key'] for c in squad['cells'] if c['native'] < 0)
            new_keys.update(p['key'] for p in squad['points'] if p['native'] < 0)
        for ob in tuple(context.scene.objects):
            if ob.nwo.get(KEY) in new_keys:
                bpy.data.objects.remove(ob, do_unlink=True)
        remove = {c for c in context.scene.collection.children_recursive if c.get(KEY) in new_keys}
        for owner in remove:
            bpy.data.collections.remove(owner)
        draft.data = draft.baseline = ''
        ai.import_catalog(context, catalog)
        begin(context, path, root, catalog)
        points = {p.id: p for p in catalog.spawns}
        for ob in context.scene.objects:
            point = points.get(ob.nwo.get('scenario_ai_id'))
            if point and not ob.nwo.get('scenario_ai_local_frame'):
                ob.matrix_world = ai.spawn_matrix(point, context.scene.nwo)
                ai.set_spawn_baseline(ob, point, root)
        return {'FINISHED'}


classes = (NWO_AIChoice, NWO_AIGroup, NWO_AIPoint, NWO_AIDraft,
           NWO_OT_AIGroupAdd, NWO_OT_AIChoice, NWO_OT_AIReplaceSquad, NWO_OT_AILiveAction, NWO_OT_AIStartingPoint, NWO_OT_AIDelete, NWO_OT_AIPointDelete,
           NWO_OT_AIDuplicate, NWO_OT_AIPointDuplicate, NWO_OT_AIPaletteAdd, NWO_OT_AIRetryChanges, NWO_OT_AIReload)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Collection.nwo_ai_group = bpy.props.PointerProperty(type=NWO_AIGroup)
    bpy.types.Object.nwo_ai_point = bpy.props.PointerProperty(type=NWO_AIPoint)
    bpy.types.Scene.nwo_ai_authoring = bpy.props.PointerProperty(type=NWO_AIDraft)


def unregister():
    del bpy.types.Scene.nwo_ai_authoring
    del bpy.types.Object.nwo_ai_point
    del bpy.types.Collection.nwo_ai_group
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
    _data_cache.clear()
    _enum_cache.clear()
