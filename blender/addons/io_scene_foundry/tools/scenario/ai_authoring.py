"""Outliner-backed, undoable Reach squad and cell drafts."""
import copy
import json
from collections import Counter
from contextlib import nullcontext
from functools import lru_cache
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
CHOICE_PROPS = {'character type': 'characters', 'initial weapon': 'weapons', 'initial secondary weapon': 'secondary'}


def token(prefix):
    return prefix + ':' + uuid4().hex


@lru_cache(maxsize=4)
def legacy_loadouts(source, root, revision):
    import blam_tags
    try:
        with read_only_tags(), ScenarioDocument(Path(source), tags_root=Path(root), game='reach', must_exist=True) as doc:
            if tags.revision(doc) != revision:
                raise ValueError('The AI placement draft and its source tag have different revisions.')
            saved = tags.saved_loadouts(doc)
            table = tags.reference_frames.catalog(doc)
            bindings = {}
            point_frames = {}
            for si, squad in enumerate(doc.block(doc.tag.root(), 'squads')):
                saved[si, 'formations'] = tags.formation_rows(squad, si, table, doc)
                for family, block_name in (('points', 'spawn points'), ('formations', 'spawn formations')):
                    for ri, row in enumerate(doc.block(squad, block_name)):
                        if family == 'points':
                            point_frames[si, ri] = tags.value(row, 'reference frame', -1)
                        binding = tags.saved_pose_binding(doc, row, table)
                        if binding is not None:
                            bindings[si, family, ri] = binding
            saved['pose_frames'] = bindings
            saved['point_frames'] = point_frames
            return saved
    except blam_tags.BlamTagsError as exc:
        raise ValueError('The original Reach loadout settings could not be read.') from exc


def unavailable_source(scene, source):
    from . import save_history
    from ...tags.scenario_save_history import current
    path = Path(source)
    try:
        stamp = path.stat().st_mtime_ns
    except OSError:
        stamp = None
    return stamp, save_history.epoch(scene, path), bool(current())


def data(context, attribute='data'):
    draft = context.scene.nwo_ai_authoring
    text = getattr(draft, attribute)
    key = context.scene.as_pointer(), attribute
    signature = text, draft.source, draft.root, draft.revision
    cached = _data_cache.get(key)
    if (cached is None or cached[0] != signature
            or cached[2] is not None and cached[2] != unavailable_source(context.scene, draft.source)):
        state = json.loads(text) if text else None
        unavailable = None
        # Older blends did not store the entire loadout. Recover values by
        # source slot, which is how those builds preserved spawn conditions.
        if state:
            missing = [(squad, kind, row) for squad in state['squads'] for kind in ('cells', 'points')
                       for row in squad[kind] if 'grenade type' not in row['fields']
                       or not (tags.POINT_BEHAVIOUR if kind == 'points' else tags.CELL_BEHAVIOUR).keys() <= row['fields'].keys()
                       or kind == 'cells' and (tags.EQUIPMENT not in row['choices']
                                               or any('conditions' not in choice for choices in row['choices'].values() for choice in choices))]
            missing_formations = [s for s in state['squads'] if 'formations' not in s]
            missing_bindings = 'pose_bindings_version' not in state and bool(draft.revision)
            missing_frames = [(s.get('template', s['native']), p) for s in state['squads']
                              for p in s['points'] if 'frame' not in p]
            if missing or missing_formations or missing_bindings or missing_frames:
                from . import save_history
                from ...tags.scenario_save_history import current, transaction
                try:
                    path = Path(draft.source).resolve()
                    scope = nullcontext() if current() else transaction(save_history.floor_reads(context.scene, path))
                    with scope:
                        native = legacy_loadouts(draft.source, draft.root, draft.revision)
                except (ImportError, OSError, RuntimeError, ValueError):
                    native = {}
                    unavailable = unavailable_source(context.scene, draft.source)
                for squad in missing_formations:
                    index = squad.get('template', squad['native'])
                    if index < 0:
                        squad['formations'] = []
                    elif (index, 'formations') in native:
                        forms = copy.deepcopy(native[index, 'formations'])
                        if squad['native'] < 0:
                            for form in forms:
                                template = form['native']
                                form.update(key=f"f:{squad['key']}:{template}", template=template, native=-1)
                        squad['formations'] = forms
                if missing_bindings and 'pose_frames' in native:
                    for squad in state['squads']:
                        si = squad.get('template', squad['native'])
                        for family in ('points', 'formations'):
                            for row in squad.get(family, ()):
                                ri = row.get('template', row['native'])
                                binding = native['pose_frames'].get((si, family, ri))
                                if binding is not None:
                                    row.setdefault('pose_frame', binding)
                    state['pose_bindings_version'] = 1
                for si, point in missing_frames:
                    source_slot = si, point.get('template', point['native'])
                    if point.get('pose_frame'):
                        point['frame'] = point['pose_frame'][0]
                    elif source_slot in native.get('point_frames', {}):
                        point['frame'] = native['point_frames'][source_slot]
                    elif min(source_slot) < 0:
                        point['frame'] = -1
                for squad, kind, row in missing:
                    si, ri = squad.get('template', squad['native']), row.get('template', row['native'])
                    address = si, squad['branch'] if kind == 'cells' else kind, ri
                    if si < 0 or ri < 0 or address in native:
                        defaults = tags.POINT_BEHAVIOUR if kind == 'points' else tags.CELL_BEHAVIOUR
                        grenade, saved_choices, behaviour = native.get(address, (0, {}, defaults))
                        row['fields'].setdefault('grenade type', grenade)
                        for name, value in behaviour.items():
                            row['fields'].setdefault(name, value)
                        if kind == 'cells':
                            row['choices'].setdefault(tags.EQUIPMENT, copy.deepcopy(saved_choices.get(tags.EQUIPMENT, [])))
                            for name, choices in row['choices'].items():
                                original = saved_choices.get(name, [])
                                for i, choice in enumerate(choices):
                                    choice.setdefault('conditions', original[i]['conditions'] if i < len(original) else tags.DEFAULT_CONDITIONS)
        cached = signature, state, unavailable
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
        result = [(row[0], row[1], row[2], 0, row[3] if len(row) == 4 else number(row[0])) for row in key]
        if len({row[4] for row in result}) != len(result):
            raise ValueError('AI selector identities collide. Rename or recreate the conflicting draft entry.')
        _enum_cache[key] = result
    return _enum_cache[key]


def draft_collections(context):
    return scene_draft_collections(context.scene)


def scene_draft_collections(scene):
    draft = scene.nwo_ai_authoring
    return (c for c in scene.collection.children_recursive if c.get(KEY) and belongs_to_draft(c, draft))


def draft_points(context, objects=None):
    draft = context.scene.nwo_ai_authoring
    if objects is None:
        objects = context.scene.objects
    return (ob for ob in objects if ob.nwo.get(KEY) and belongs_to_draft(ob.nwo, draft))


def collection(context, key):
    return next((c for c in draft_collections(context) if c[KEY] == key), None) if key else None


def active(context):
    layer = context.view_layer.active_layer_collection
    selected = layer.collection if layer else None
    draft = context.scene.nwo_ai_authoring
    if not draft.data:
        return None
    if selected is not None and selected.get(KEY):
        return selected if belongs_to_draft(selected, draft) else None
    ob = context.active_object
    if ob is not None:
        return next((c for c in ob.users_collection if c.get(KEY) and belongs_to_draft(c, draft)), None)
    return None


def group_items(self, context):
    draft = data(context)
    owners = {c[KEY]: c for c in draft_collections(context)} if draft else {}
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
    conditions: bpy.props.StringProperty(options={'HIDDEN'}, update=changed)


def sampled_choices(props, name, stored):
    result = []
    for i, row in enumerate(getattr(props, CHOICE_PROPS[name])):
        entry = dict(index=int(row.index or '-1'), chance=row.chance)
        conditions = row.conditions or (stored[i].get('conditions') if i < len(stored) else tags.DEFAULT_CONDITIONS)
        if conditions is not None:
            entry['conditions'] = conditions
        result.append(entry)
    return result


def spawn_in_owner(context, owner, marker):
    """Use the staged squad/cell assignment, including hidden or unlinked-from-view-layer markers."""
    if marker is None or owner is None or marker.nwo.get('scenario_ai_kind') not in {'SPAWN', 'FORMATION'}:
        return False
    draft = context.scene.nwo_ai_authoring
    if (not belongs_to_draft(owner, draft) or not belongs_to_draft(marker.nwo, draft)
            or context.scene.objects.get(marker.name) != marker):
        return False
    key = owner.get(KEY)
    state = data(context)
    if not (key and state):
        return False
    if marker.nwo.get('scenario_ai_kind') == 'FORMATION':
        from . import spawn_formations
        if owner.get('scenario_ai_kind') != 'SQUAD':
            return False
        squad, row = spawn_formations.entry(context, marker, state)
        return row is not None and squad['key'] == key
    point_key = marker.nwo.get(KEY)
    props = marker.nwo_ai_point
    squad = next((s for s in state['squads'] if s['key'] == props.squad), None)
    if squad is None or not any(point['key'] == point_key for point in squad['points']):
        return False
    if owner.get('scenario_ai_kind') == 'CELL':
        return any(c['key'] == key for c in squad['cells']) and props.cell == key
    return owner.get('scenario_ai_kind') == 'SQUAD' and key == squad['key']


def spawn_marker_poll(props, marker):
    return spawn_in_owner(bpy.context, props.id_data, marker)


def inspected_spawn(context, kind=None):
    owner = active(context)
    marker = owner.nwo_ai_group.inspected_spawn if owner is not None else None
    if marker is None or kind and marker.nwo.get('scenario_ai_kind') != kind:
        return None
    return marker if spawn_in_owner(context, owner, marker) else None


def inspected_start(context):
    return inspected_spawn(context, 'SPAWN')


def inspected_formation(context):
    return inspected_spawn(context, 'FORMATION')


def open_spawn_use(context, squad_name, spawn_name, kind, *, saved):
    state = data(context, 'baseline' if saved else 'data')
    if not state:
        raise ValueError('Open the scenario in Halo AI Placements first.')
    owners = {owner[KEY]: owner for owner in draft_collections(context)}

    def squad_name_for(squad):
        owner = owners.get(squad['key'])
        return squad['fields']['name'] if saved or owner is None else owner.nwo_ai_group.tag_name

    squads = [squad for squad in state['squads'] if squad_name_for(squad) == squad_name]
    if len(squads) != 1:
        raise ValueError(f'Squad {squad_name!r} is missing or ambiguous in the Blender draft.')
    squad = squads[0]
    if kind == 'FORMATION':
        from . import spawn_formations
        forms = [row for row in squad.get('formations', ()) if row['fields']['name'] == spawn_name]
        marker = spawn_formations.marker_for(context, squad, forms[0]) if len(forms) == 1 else None
    else:
        rows = {row['key']: row for row in squad['points'] if not saved or row['fields']['name'] == spawn_name}
        markers = [ob for ob in draft_points(context) if ob.nwo[KEY] in rows and ob.nwo.get('scenario_ai_kind') == kind]
        if saved:
            marker = markers[0] if len(rows) == len(markers) == 1 else None
        else:
            matches = []
            for ob in markers:
                row = rows[ob.nwo[KEY]]
                name = ob.nwo_ai_point.tag_name if can_edit_start_properties(ob, squad, row) else row['fields']['name']
                if name == spawn_name:
                    matches.append(ob)
            marker = matches[0] if len(matches) == 1 else None
            if marker and sum(ob.nwo[KEY] == marker.nwo[KEY] for ob in markers) != 1:
                marker = None
    if marker is None:
        raise ValueError(f'Spawn {spawn_name!r} is missing or ambiguous in the Blender draft.')
    owner = owners.get(marker.nwo_ai_point.cell) if kind == 'SPAWN' else None
    if owner is None:
        owner = owners.get(squad['key'])
    if owner is None or not owner.is_editable or not spawn_in_owner(context, owner, marker):
        raise ValueError('The squad or cell for this spawn is unavailable in the Blender draft.')
    owner.nwo_ai_group.inspected_spawn = marker
    return owner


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
    inspected_spawn: bpy.props.PointerProperty(name='Spawn Marker', type=bpy.types.Object, poll=spawn_marker_poll,
        description='Inspect a starting point or squad formation, including hidden markers')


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
    from . import formation_preview
    from ..game_view_sapien_ai import restored
    formation_preview.invalidate(self.id_data)
    if context is not None: restored(context)
    if context is not None and not _loading:
        from . import ai_task_references, cues
        ai_task_references.changed(context)
        cues.palette_changed(context, self.source, self.root)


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
    from . import ai, formation_preview, spawn_formations
    _loading = True
    try:
        ai.recover_import_roots(context.scene, catalog, (catalog.source,))
        by_id = {c['scenario_ai_id']: c for c in context.scene.collection.children_recursive
                 if c.get('scenario_ai_id') and ai.from_catalog(c, catalog)}
        points = {ob.nwo['scenario_ai_id']: ob for ob in context.scene.objects
                  if ob.nwo.get('scenario_ai_id') and ai.from_catalog(ob.nwo, catalog)}
        if any(squad.get('formations') for squad in draft_data['squads']):
            formation_preview.prepare(catalog.tags_root)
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
                    for name, prop in CHOICE_PROPS.items():
                        choices = getattr(props, prop)
                        choices.clear()
                        for entry in cell['choices'][name]:
                            choice = choices.add()
                            choice.palette = tags.CHOICES[name][0]
                            choice.index, choice.chance = str(entry['index']), entry['chance']
                            choice.conditions = entry.get('conditions', '')
            for point in squad['points']:
                path = (('squads', squad['native']), ('spawn points', point['native']))
                ob = points.get(scenario_ai.identity(catalog.source, path))
                if ob is not None:
                    ob.nwo[KEY] = point['key']
                    point_fields(ob, point, squad)
            for formation in squad.get('formations', ()):
                ob = points.get(spawn_formations.native_id(catalog.source, squad, formation))
                if ob is not None:
                    spawn_formations.bind(ob, formation, squad)
    finally:
        _loading = False
    # Reloading the tag can restore the same draft JSON while changing RNA
    # values under the loading guard. Explicitly resample those restored values.
    from ..game_view_sapien_ai import restored
    restored(context)


def check_scenario_switch(context, path, root):
    draft = context.scene.nwo_ai_authoring
    if not draft.data or (Path(draft.source), Path(draft.root)) == (path, root):
        return
    if edit_for(context, Path(draft.source), Path(draft.root)) is not None:
        raise ValueError('Save the current AI placement draft before loading another scenario.')


def begin(context, path, root, catalog=None):
    draft = context.scene.nwo_ai_authoring
    if draft.data and Path(draft.source) == path and Path(draft.root) == root:
        return
    check_scenario_switch(context, path, root)
    with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as doc:
        issue = scenario_ai.authoring_restriction(doc)
        if issue:
            draft.source, draft.root, draft.revision = str(path), str(root), ''
            draft.data = draft.baseline = ''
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
    from . import ai, spawn_formations
    state = copy.deepcopy(data(context))
    if state is None:
        return None
    state['zones'] = zone_names(context, state)
    state['objectives'] = objective_names(context, state)
    collections = {c[KEY]: c for c in draft_collections(context)}
    for group in state['groups']:
        owner = collections.get(group['key'])
        if owner:
            p = owner.nwo_ai_group
            group.update(name=p.tag_name, parent='' if p.parent == 'NONE' else p.parent, objective=int(p.objective or '-1'))
    point_objects = {ob.nwo[KEY]: ob for ob in draft_points(context)}
    graph = context.evaluated_depsgraph_get()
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
                for name in CHOICE_PROPS:
                    cell['choices'][name] = sampled_choices(props, name, cell['choices'][name])
        retained = []
        for point in squad['points']:
            ob = point_objects.get(point['key'])
            if ob is None:
                continue
            if not ob.nwo.get('scenario_ai_local_frame'):
                position, rotation = ai.sample_spawn(ob, context, graph)
                if tags.equal(position, point['position']):
                    position = point['position']
                if tags.rotation_equal(rotation, point['rotation']):
                    rotation = point['rotation']
                point['position'], point['rotation'] = list(position), list(rotation)
            if can_edit_start_properties(ob, squad, point):
                p = ob.nwo_ai_point
                point['cell'] = '' if p.cell == 'NONE' else p.cell
                point['fields'].update({'name': p.tag_name, 'placement script': p.script, 'character type': int(p.character or '-1'),
                    'initial weapon': int(p.weapon or '-1'), 'initial secondary weapon': int(p.secondary or '-1'),
                    'initial equipment': int(p.equipment or '-1'), 'vehicle type': int(p.vehicle or '-1')})
            retained.append(point)
        squad['points'] = retained
    spawn_formations.snapshot(context, state)
    return state


def edit_for(context, path, root, *, include_unchanged=False):
    draft = context.scene.nwo_ai_authoring
    if not draft.data or Path(draft.source) != path or Path(draft.root) != root:
        return None
    after = snapshot(context)
    baseline = data(context, 'baseline')
    if tags.equal(after, baseline):
        if not include_unchanged:
            return None
        before = tags.encode(baseline)
        return tags.Edit(draft.revision, before, before)
    return tags.Edit(draft.revision, tags.encode(baseline), tags.encode(after))


def accept_saved(context, saved):
    if saved is None or (not saved.count and saved.revision == context.scene.nwo_ai_authoring.revision):
        return lambda: None
    from . import ai, spawn_formations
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
        return {'SQUAD_GROUP': 'g', 'SQUAD': 's', 'CELL': 'c', 'SPAWN': 'p', 'FORMATION': 'f'}[kind] + ':' + ':'.join(map(str, indices))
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
        for form in squad.get('formations', ()):
            form['key'] = keys.get(form['key'], form['key'])
    source = Path(draft.source).relative_to(Path(draft.root)).as_posix()
    catalog = scenario_ai.read(Path(draft.root), source, 'reach')
    ai.recover_import_roots(context.scene, catalog, (source,))
    groups = {g.id: g for g in catalog.groups}
    points = {p.id: p for p in catalog.spawns}
    point_objects = {ob.nwo[KEY]: ob for ob in draft_points(context)}
    # A saved older .blend can still have formation markers identified only by
    # their pre-save squad and child slots. Bind them before accepting compaction.
    formation_lookup = spawn_formations.markers(context)
    for squad in data(context)['squads']:
        for form in squad.get('formations', ()):
            if form['key'] in point_objects:
                continue
            ob = spawn_formations.marker_for(context, squad, form, formation_lookup)
            if ob is not None:
                point_objects[form['key']] = ob
                remember(ob.nwo, KEY, form['key'])
    owners = {c[KEY]: c for c in draft_collections(context)}
    for key, binding in saved.bindings.items():
        kind, *indices = binding
        path = (('squad groups', indices[0]),) if kind == 'SQUAD_GROUP' else (('squads', indices[0]),)
        if kind == 'CELL':
            branch = canonical['squads'][indices[0]]['branch']
            path += ((branch, -1), ('cells', indices[1]))
        if kind in {'SPAWN', 'FORMATION'}:
            path += (('spawn formations' if kind == 'FORMATION' else 'spawn points', indices[1]),)
        identity = scenario_ai.identity(source, path)
        if kind in {'SPAWN', 'FORMATION'}:
            ob = point_objects.get(key)
            point = points.get(identity)
            if ob is not None and point is not None:
                for name, value in (('scenario_ai_id', point.id), ('scenario_ai_group', point.group),
                        ('scenario_ai_native_path', json.dumps(point.path)), ('scenario_ai_metadata', json.dumps(point.metadata)),
                        ('scenario_ai_revision', point.revision), ('scenario_ai_rotation', point.rotation)):
                    remember(ob.nwo, name, value)
        else:
            owner = owners.get(key)
            group = groups.get(identity)
            if owner is not None and group is not None:
                for name, value in (('scenario_ai_id', identity), ('scenario_ai_parent', group.parent),
                                    ('scenario_ai_metadata', json.dumps(group.metadata))):
                    remember(owner, name, value)
                owner.name = group.kind.replace('_', ' ').title() + ': ' + group.name
    draft.revision = saved.revision
    draft.data = draft.baseline = tags.encode(canonical)
    for squad in canonical['squads']:
        owner = owners.get(squad['key'])
        if owner is not None:
            # Enum values are explicit index+1 numbers; keep the reference stable
            # while the navigation browser still displays the pre-save indices.
            remember(owner.nwo_ai_group, 'zone', squad['fields']['initial zone'] + 1)
            remember(owner.nwo_ai_group, 'objective', squad['fields']['initial objective'] + 1)
            remember(owner.nwo_ai_group, 'task', squad['fields']['initial task'] + 1)
    for group in canonical['groups']:
        owner = owners.get(group['key'])
        if owner is not None:
            remember(owner.nwo_ai_group, 'objective', group['objective'] + 1)
    # Apply explicit parent and cell assignments to the Outliner hierarchy.
    memberships = []
    point_memberships = []
    scene_collections = tuple(dict.fromkeys((context.scene.collection, *context.scene.collection.children_recursive)))
    source_root = next((c for c in scene_collections if c.get('scenario_ai_id') == 'reach:' + source.casefold()
                        and ai.from_catalog(c, catalog)), context.scene.collection)
    for row in [*canonical['groups'], *canonical['squads']]:
        child = owners.get(row['key'])
        parent = owners.get(row['parent'])
        if child is None:
            continue
        parent = parent or source_root
        before = [c for c in scene_collections if child.name in c.children]
        if child.name not in parent.children:
            parent.children.link(child)
        for old in before:
            if old != parent and old.get('scenario_ai_id') and belongs_to_draft(old, draft):
                old.children.unlink(child)
        memberships.append((child, before, parent))
    for squad in canonical['squads']:
        for point in (*squad['points'], *squad.get('formations', ())):
            ob = point_objects.get(point['key'])
            parent = owners.get(point.get('cell') or squad['key'])
            if ob is None or parent is None:
                continue
            before = tuple(ob.users_collection)
            if ob.name not in parent.objects:
                parent.objects.link(ob)
            for old in before:
                if old != parent and old.get('scenario_ai_id') and belongs_to_draft(old, draft):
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
    owner['scenario_ai_tags_root'] = draft.root
    if parent is None:
        identity = 'reach:' + owner['scenario_ai_source'].casefold()
        parent = next((c for c in context.scene.collection.children_recursive
                       if c.get('scenario_ai_id') == identity and Path(c.get('scenario_ai_tags_root') or draft.root) == Path(draft.root)), None)
        if parent is None:
            parent = bpy.data.collections.new('AI — ' + Path(draft.source).stem)
            parent['scenario_ai_id'], parent['scenario_ai_game'] = identity, 'reach'
            context.scene.collection.children.link(parent)
        parent['scenario_ai_tags_root'], parent['scenario_ai_source'] = draft.root, owner['scenario_ai_source']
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
                fields={'name': self.name, 'team': 3, 'initial zone': -1, 'initial objective': -1, 'initial task': -1},
                cells=[], points=[], formations=[])
            state['squads'].append(row)
        else:
            squad = next((s for s in state['squads'] if s['key'] == key or any(c['key'] == key for c in s['cells'])), None)
            if squad is None or squad['branch'] != 'designer':
                self.report({'ERROR'}, 'Select a designer squad or one of its cells in the Outliner.')
                return {'CANCELLED'}
            parent = squad['key']
            row = dict(key=token('cell'), native=-1,
                fields={'name': self.name, 'normal diff count': 1, 'vehicle type': -1, 'vehicle variant': '', 'Placement script': '', 'grenade type': 0, **tags.CELL_BEHAVIOUR},
                choices={name: [] for name in tags.CHOICES})
            if state['palettes']['character']:
                row['choices']['character type'] = [dict(index=0, chance=100, conditions=tags.DEFAULT_CONDITIONS)]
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
                choice.conditions = tags.DEFAULT_CONDITIONS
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
        cell = editable_cell(context, data(context), owner.get(KEY)) if owner else None
        if cell is None:
            return {'CANCELLED'}
        name = next(key for key, prop in CHOICE_PROPS.items() if prop == self.choices)
        rows = getattr(owner.nwo_ai_group, self.choices)
        if self.index >= 0:
            if self.index >= len(rows):
                return {'CANCELLED'}
            entries = sampled_choices(owner.nwo_ai_group, name, cell['choices'][name])
            if any('conditions' not in entry for entry in entries):
                self.report({'ERROR'}, 'Restore the matching scenario to retain the other choices’ spawn conditions.')
                return {'CANCELLED'}
            # Legacy RNA rows have no conditions of their own until first edit.
            for choice, entry in zip(rows, entries):
                if not choice.conditions:
                    choice.conditions = entry['conditions']
            rows.remove(self.index)
        elif len(rows) < 8:
            row = rows.add()
            row.palette = 'character' if self.choices == 'characters' else 'weapon'
            row.index = '0' if data(context)['palettes'][row.palette] else '-1'
            row.conditions = tags.DEFAULT_CONDITIONS
        changed(owner.nwo_ai_group, context)
        return {'FINISHED'}


class NWO_OT_AIStartingPoint(bpy.types.Operator):
    bl_idname = 'nwo.ai_starting_point_add'
    bl_label = 'Add Starting Point at Cursor'
    bl_description = 'Create a starting point; live Sapien rebuilds AI, then use Place to test it'
    bl_options = {'UNDO'}
    name: bpy.props.StringProperty(default='new_start', name='Name')

    def invoke(self, context, event):
        from . import spawn_formations
        state = snapshot(context)
        squad = spawn_formations.owner_squad(context, state) if state else None
        if squad:
            self.name = spawn_formations.next_name(squad, 'new_start')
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
        from . import spawn_formations
        name = self.name if self.properties.is_property_set('name') else spawn_formations.next_name(squad, 'new_start')
        try:
            spawn_formations.validate_name(squad, name)
        except ValueError as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        cell = key if any(c['key'] == key for c in squad['cells']) else squad['cells'][0]['key'] if squad['cells'] else ''
        point = dict(key=token('point'), native=-1, frame=-1, cell=cell, position=[0, 0, 0], rotation=[0, 0, 0],
            fields={'name': name, 'character type': -1, 'initial weapon': -1, 'initial secondary weapon': -1,
                    'initial equipment': -1, 'vehicle type': -1, 'seat type': 0, 'structure bsp': -1,
                    'placement script': '', 'actor variant name': '', 'vehicle variant name': '', 'grenade type': 0, **tags.POINT_BEHAVIOUR})
        squad['points'].append(point)
        context.scene.nwo_ai_authoring.data = tags.encode(state)
        ob = bpy.data.objects.new(name, None)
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


def remove_draft_entries(context, keys):
    """Remove this scenario's entries, keeping personal objects and child collections in the scene."""
    if not keys:
        return
    scene = context.scene
    retiring = {c for c in draft_collections(context) if c[KEY] in keys}
    points = {ob for ob in draft_points(context) if ob.nwo[KEY] in keys}
    if retiring:
        group_ids = {c['scenario_ai_id'] for c in retiring if c.get('scenario_ai_id')}
        points.update(ob for ob in scene.objects if ob.nwo.get('scenario_ai_kind') == 'FORMATION'
                      and ob.nwo.get('scenario_ai_group') in group_ids and belongs_to_draft(ob.nwo, scene.nwo_ai_authoring))
    if any(len(ob.users_scene) > 1 for ob in points) or any(
            other != scene and not retiring.isdisjoint(other.collection.children_recursive) for other in bpy.data.scenes):
        raise ValueError('These AI entries are shared with another Blender scene. Make them single-user before deleting them.')
    if retiring:
        kept = {scene.collection, *scene.collection.children_recursive} - retiring
        parented = {child for parent in kept for child in parent.children}
        for owner in retiring:
            for child in owner.children:
                if child not in retiring and child not in parented:
                    scene.collection.children.link(child)
                    parented.add(child)
            for ob in owner.objects:
                if ob not in points and kept.isdisjoint(ob.users_collection):
                    scene.collection.objects.link(ob)
    for ob in points:
        bpy.data.objects.remove(ob, do_unlink=True)
    for owner in retiring:
        bpy.data.collections.remove(owner)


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
        detached = []
        if any(g['key'] == key for g in state['groups']):
            for g in state['groups']:
                if g['parent'] == key:
                    g['parent'] = ''
                    detached.append(g['key'])
            for s in state['squads']:
                if s['parent'] == key:
                    s['parent'] = ''
                    detached.append(s['key'])
            state['groups'] = [g for g in state['groups'] if g['key'] != key]
        for s in state['squads']:
            if s['key'] == key:
                doomed.update(c['key'] for c in s['cells'])
                doomed.update(p['key'] for p in s['points'])
                doomed.update(f['key'] for f in s.get('formations', ()))
            if any(c['key'] == key for c in s['cells']):
                doomed.update(p['key'] for p in s['points'] if p['cell'] == key)
                s['cells'] = [c for c in s['cells'] if c['key'] != key]
                s['points'] = [p for p in s['points'] if p['key'] not in doomed]
        state['squads'] = [s for s in state['squads'] if s['key'] != key]
        try:
            remove_draft_entries(context, doomed)
        except ValueError as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        for key in detached:
            if child := collection(context, key):
                child.nwo_ai_group.parent = 'NONE'
        context.scene.nwo_ai_authoring.data = tags.encode(state)
        return {'FINISHED'}


class NWO_OT_AIPointDelete(bpy.types.Operator):
    bl_idname = 'nwo.ai_starting_point_delete'
    bl_label = 'Delete Starting Point'
    bl_description = 'Delete the selected starting points from Blender and the live Sapien scenario'
    bl_options = {'UNDO'}
    owner_id: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    marker_id: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        draft = context.scene.nwo_ai_authoring
        return bool(draft.data and (editable_start(context.object, draft) or inspected_start(context)))

    def execute(self, context):
        state = snapshot(context)
        if self.owner_id or self.marker_id:
            marker = starting_point_target(self, context)
            if marker is None:
                self.report({'WARNING'}, 'Select the starting point again.')
                return {'CANCELLED'}
            selected = [marker]
        elif editable_start(context.object, context.scene.nwo_ai_authoring):
            selected = list(draft_points(context, context.selected_objects))
        else:
            return {'CANCELLED'}
        keys = {ob.nwo[KEY] for ob in selected}
        points = {p['key'] for s in state['squads'] for p in s['points']} & keys
        if not points: return {'CANCELLED'}
        for squad in state['squads']: squad['points'] = [p for p in squad['points'] if p['key'] not in points]
        try:
            remove_draft_entries(context, points)
        except ValueError as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        context.scene.nwo_ai_authoring.data = tags.encode(state)
        return {'FINISHED'}


def draw_actions(layout, context):
    if not context.scene.nwo_ai_authoring.data:
        return
    row = layout.row(align=True)
    for kind, label in (('SQUAD_GROUP', 'Group'), ('SQUAD', 'Squad'), ('CELL', 'Cell')):
        row.operator('nwo.ai_group_add', text=label, icon='ADD').kind = kind
    row = layout.row(align=True)
    row.operator('nwo.ai_starting_point_add', text='Starting Point', icon='ADD')
    row.operator('nwo.ai_formation', text='Formation', icon='ADD').action = 'ADD'
    layout.operator_menu_enum('nwo.ai_palette_add', 'kind', text='Add Palette Tag', icon='ADD')
    controller = live_controller(context)
    if controller and controller.ai.last_error:
        layout.operator('nwo.ai_retry_changes', icon='FILE_REFRESH')
    layout.operator('nwo.ai_authoring_reload', icon='FILE_REFRESH')
    if context.active_object and context.active_object.nwo.get('scenario_ai_kind') == 'FORMATION':
        from . import spawn_formations
        if spawn_formations.owns(context, context.active_object):
            spawn_formations.draw(layout.box(), context, context.active_object)


def draw_inspector(layout, context):
    inspector_layout = layout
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
        if squad:
            from . import spawn_formations
            spawn_formations.draw_squad(layout, owner, squad)
    if kind == 'CELL':
        for prop in ('count', 'vehicle', 'vehicle_variant', 'script'):
            if prop == 'vehicle': loadout_field(layout, p, prop, 'vehicle', owner[KEY])
            else: layout.prop(p, prop)
        cell = next((c for c in squad['cells'] if c['key'] == owner[KEY]), None) if squad else None
        if cell:
            index = cell['fields'].get('grenade type')
            name = GRENADE_ITEMS[index][1] if isinstance(index, int) and 0 <= index < len(GRENADE_ITEMS) else 'Unknown'
            row = layout.row(align=True)
            row.label(text='Grenade Type')
            row.operator('nwo.ai_cell_grenades', text=name).target = owner[KEY]
            layout.operator('nwo.ai_spawn_behaviour', text='Edit Activity and Movement Set').cell = owner[KEY]
            draw_equipment(layout, state, cell)
        for name, title in (('character type', 'Characters'), ('initial weapon', 'Weapons'), ('initial secondary weapon', 'Secondary Weapons')):
            prop = CHOICE_PROPS[name]
            box = layout.box()
            row = box.row(align=True)
            row.label(text=title)
            row.operator('nwo.ai_cell_choice', text='', icon='ADD').choices = prop
            palette_buttons(row, 'character' if prop == 'characters' else 'weapon', owner[KEY], prop)
            for i, choice in enumerate(getattr(p, prop)):
                row = box.row(align=True)
                row.prop(choice, 'index', text='')
                row.prop(choice, 'chance', text='')
                draw_condition_button(row, owner[KEY], name, i)
                palette_buttons(row, 'character' if prop == 'characters' else 'weapon', owner[KEY], prop, i)
                op = row.operator('nwo.ai_cell_choice', text='', icon='X')
                op.choices, op.index = prop, i
    layout.operator('nwo.ai_entry_delete', icon='TRASH')
    row = layout.row()
    row.enabled = not templated
    row.operator('nwo.ai_entry_duplicate', icon='DUPLICATE')
    formations = squad and kind == 'SQUAD' and squad.get('formations')
    if squad and (squad['points'] or formations) and kind in {'SQUAD', 'CELL'}:
        box = inspector_layout.box()
        box.prop(p, 'inspected_spawn', text='Spawn Marker' if formations else 'Starting Point')
        marker = inspected_spawn(context)
        if marker is not None:
            if marker.nwo.get('scenario_ai_kind') == 'FORMATION':
                from . import spawn_formations
                spawn_formations.draw(box, context, marker, inspector=owner)
            else:
                draw_start_fields(box, context, marker, owner)
        elif p.inspected_spawn is not None:
            box.label(text='Choose a marker in this squad or cell.', icon='INFO')


def draw_point(layout, ob):
    context = bpy.context
    if not context.scene.nwo_ai_authoring.data:
        return False
    if ob.nwo.get('scenario_ai_kind') == 'FORMATION':
        from . import spawn_formations
        return spawn_formations.draw(layout, context, ob)
    if not ob.nwo.get(KEY) or not belongs_to_draft(ob.nwo, context.scene.nwo_ai_authoring):
        return False
    draw_replace(layout, context, ob.nwo_ai_point.squad, actions=False)
    draw_start_fields(layout, context, ob)
    return True


def draw_start_fields(layout, context, ob, inspector=None):
    from . import ai_spawn_frames
    p = ob.nwo_ai_point
    focus = layout.operator('nwo.frame_ai_start', icon='VIEWZOOM')
    focus.marker_id = str(ob.session_uid)
    if inspector is not None:
        focus.owner_id = str(inspector.session_uid)
    draw_live_actions(layout, context, ob.nwo.get(KEY), suffix=' Point')
    form = layout.column()
    form.enabled = ob.is_editable and len(ob.users_scene) == 1
    ai_spawn_frames.draw(form, ob, inspector)
    if ob.nwo.get('scenario_ai_local_frame'):
        from . import formation_preview
        resolved = formation_preview.draw_frame_status(layout, context, ob)
        pose = layout.column()
        pose.enabled = form.enabled
        draw_local_pose(pose, ob, inspector, resolved)
        form.enabled = form.enabled and spawn_for_object(ob, data(context), context.scene.nwo_ai_authoring) is not None
    for prop in ('tag_name', 'cell', 'character', 'weapon', 'secondary', 'equipment', 'vehicle', 'script'):
        if prop in {'character','weapon','secondary','equipment','vehicle'}:
            loadout_field(form, p, prop, 'weapon' if prop == 'secondary' else prop, ob.nwo[KEY])
        else: form.prop(p, prop)
        if prop == 'tag_name' and p.tag_name:
            state = data(context)
            squad = next((s for s in state['squads'] if s['key'] == p.squad), None) if state else None
            if squad and any(f['fields']['name'].casefold() == p.tag_name.casefold() for f in squad.get('formations', ())):
                form.label(text='This name also identifies a formation in the squad.', icon='ERROR')
    behaviour = form.operator('nwo.ai_spawn_behaviour', text='Edit Starting Behaviour')
    behaviour.marker_id = str(ob.session_uid)
    op = form.operator('nwo.ai_spawn_overrides', text='Edit Grenade, Seat and Variants')
    if inspector is not None:
        behaviour.owner_id = str(inspector.session_uid)
        op.owner_id, op.marker_id = str(inspector.session_uid), str(ob.session_uid)
    else:
        form.operator('nwo.ai_copy_spawn_loadout', text='Copy Loadout to Selected Starts', icon='COPYDOWN')
    actions = layout.row(align=True)
    actions.enabled = ob.is_editable and len(ob.users_scene) == 1
    label = 'Duplicate in Frame' if ob.nwo.get('scenario_ai_local_frame') else 'Duplicate at Cursor'
    duplicate = actions.operator('nwo.ai_point_duplicate', text=label, icon='DUPLICATE')
    delete = actions.operator('nwo.ai_starting_point_delete', text='Delete', icon='TRASH')
    if inspector is not None:
        for op in (duplicate, delete):
            op.owner_id, op.marker_id = str(inspector.session_uid), str(ob.session_uid)


SEATS = tuple(scenario_schema('reach')['enums_flags']['ai_placement_seat_preference_enum']['options'])
GRENADE_ITEMS = [(str(i), label.title(), '') for i, label in enumerate(tags.grenade_types())]
OVERRIDE_FIELDS = ('seat type', 'actor variant name', 'vehicle variant name')
LOADOUT_PROPS = ('character', 'weapon', 'secondary', 'equipment', 'vehicle')


@lru_cache(maxsize=32)
def matching_source(source, root, draft_source, draft_root):
    return bool(source and (not root or Path(root) == Path(draft_root)) and Path(draft_root, source) == Path(draft_source))


def belongs_to_draft(owner, draft):
    return matching_source(owner.get('scenario_ai_source'), owner.get('scenario_ai_tags_root'), draft.source, draft.root)


def editable_start(ob, draft):
    return (ob is not None and ob.is_editable and ob.nwo.get('scenario_ai_kind') == 'SPAWN'
            and belongs_to_draft(ob.nwo, draft))


def starting_point_target(operator, context):
    if operator.owner_id:
        owner = active(context)
        marker = inspected_start(context) if owner and str(owner.session_uid) == operator.owner_id else None
    else:
        marker = context.active_object
    if (editable_start(marker, context.scene.nwo_ai_authoring) and len(marker.users_scene) == 1
            and (not operator.marker_id or str(marker.session_uid) == operator.marker_id)):
        return marker


def can_edit_start_properties(ob, squad, point):
    if ob.nwo.get('scenario_ai_local_frame'):
        return squad['branch'] == 'designer'
    return True


def spawn_for_object(ob, state, draft):
    if state and editable_start(ob, draft):
        return next((point for squad in state['squads'] if squad['key'] == ob.nwo_ai_point.squad
                     for point in squad['points'] if point['key'] == ob.nwo.get(KEY)
                     and can_edit_start_properties(ob, squad, point)), None)


def draw_local_pose(layout, marker, inspector, resolved):
    row = layout.row(align=True)
    edit = row.operator('nwo.ai_local_spawn_pose', icon='ORIENTATION_LOCAL')
    cursor = row.row(align=True)
    cursor.enabled = resolved
    move = cursor.operator('nwo.ai_local_spawn_pose', text='Move to Cursor', icon='PIVOT_CURSOR')
    move.at_cursor = True
    for op in (edit, move):
        op.marker_id = str(marker.session_uid)
        if inspector is not None:
            op.owner_id = str(inspector.session_uid)


def can_frame_spawn(context):
    from .. import game_view, game_view_play
    view = game_view._live
    return (context.screen is not None and any(area.type == 'VIEW_3D' for area in context.screen.areas)
            and (not view or view.scene != context.scene or view.camera_source == 'BLENDER' and not game_view_play.active(view)))


class NWO_OT_FrameAIStart(bpy.types.Operator):
    bl_idname = 'nwo.frame_ai_start'
    bl_label = 'Frame Starting Point'
    bl_description = 'Center the editor viewport on the authored starting point and keep the current selection'
    bl_options = {'INTERNAL'}
    owner_id: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    marker_id: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        if not can_frame_spawn(context):
            cls.poll_message_set('Open a 3D viewport in Editor View to frame a starting point.')
            return False
        return True

    def execute(self, context):
        from ...coordinate_system import CoordinateSystem
        from . import formation_preview, objectives
        owner = active(context) if self.owner_id else None
        if self.owner_id and (owner is None or str(owner.session_uid) != self.owner_id):
            return {'CANCELLED'}
        marker = inspected_start(context) if owner else context.active_object
        if (marker is None or marker.nwo.get('scenario_ai_kind') != 'SPAWN'
                or self.marker_id and str(marker.session_uid) != self.marker_id
                or not belongs_to_draft(marker.nwo, context.scene.nwo_ai_authoring)):
            self.report({'WARNING'}, 'Select the starting point again.')
            return {'CANCELLED'}
        if marker.nwo.get('scenario_ai_local_frame'):
            matrix, status = formation_preview.preview_pose(context, marker)
            if matrix is None:
                self.report({'WARNING'}, status)
                return {'CANCELLED'}
        else:
            matrix = marker.evaluated_get(context.evaluated_depsgraph_get()).matrix_world
        coordinates = CoordinateSystem.from_scene(context.scene.nwo)
        objectives.frame_points(context.screen, [matrix.translation], coordinates.distance(2., world_units=True))
        return {'FINISHED'}


class NWO_OT_AILocalSpawnPose(bpy.types.Operator):
    bl_idname = 'nwo.ai_local_spawn_pose'
    bl_label = 'Edit Frame-Local Pose'
    bl_description = 'Edit the spawn offset and facing relative to its attached object node, in Halo coordinates'
    bl_options = {'UNDO'}
    owner_id: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    marker_id: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    at_cursor: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})
    position: bpy.props.FloatVectorProperty(name='Local Position (WU)', size=3, options={'SKIP_SAVE'})
    yaw: bpy.props.FloatProperty(name='Yaw', subtype='ANGLE', options={'SKIP_SAVE'})
    pitch: bpy.props.FloatProperty(name='Pitch', subtype='ANGLE', options={'SKIP_SAVE'})
    roll: bpy.props.FloatProperty(name='Roll', subtype='ANGLE', options={'SKIP_SAVE'})

    def target(self, context, state):
        from . import spawn_formations
        draft = context.scene.nwo_ai_authoring
        if self.owner_id:
            owner = active(context)
            ob = inspected_spawn(context) if owner and self.owner_id == str(owner.session_uid) else None
        else:
            ob = context.object
        if (ob is None or self.marker_id and self.marker_id != str(ob.session_uid) or not ob.is_editable
                or len(ob.users_scene) != 1 or not ob.nwo.get('scenario_ai_local_frame')):
            raise ValueError('Select the frame-attached spawn again.')
        if ob.nwo.get('scenario_ai_kind') == 'FORMATION':
            _, row = spawn_formations.entry(context, ob, state)
        elif editable_start(ob, draft):
            row = next((point for squad in state['squads'] if squad['key'] == ob.nwo_ai_point.squad
                        for point in squad['points'] if point['key'] == ob.nwo.get(KEY)), None)
        else:
            row = None
        if row is None:
            raise ValueError('Select an editable spawn from this scenario.')
        binding = row.get('pose_frame')
        if not binding:
            raise ValueError('The spawn has no valid saved reference frame.')
        target = (draft.source, draft.root, ob.session_uid, row['key'], tuple(binding), tuple(row['position']), tuple(row['rotation']))
        return row, ob, target

    @classmethod
    def description(cls, context, properties):
        if properties.at_cursor:
            return 'Place this spawn at the 3D cursor using the displayed anchor pose and retain its facing'
        return cls.bl_description

    def invoke(self, context, event):
        if self.at_cursor:
            return self.execute(context)
        try:
            row, _, self.original = self.target(context, data(context))
        except (OSError, RuntimeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        self.position = row['position']
        self.yaw, self.pitch, self.roll = row['rotation']
        return context.window_manager.invoke_props_dialog(self)

    def execute(self, context):
        try:
            state = copy.deepcopy(data(context))
            row, marker, target = self.target(context, state)
            if hasattr(self, 'original') and self.original != target:
                raise ValueError('The spawn or its local pose changed. Reopen the pose editor.')
            if self.at_cursor:
                from . import formation_preview, patrols
                pose = formation_preview.local_spawn(context.scene, marker)
                frame, status = formation_preview.preview_anchor(context, marker, pose)
                if frame is None:
                    raise ValueError(status)
                self.position = frame.point(patrols.world(context, context.scene.cursor.location), to_world=False)
            if self.properties.is_property_set('position'):
                row['position'] = list(self.position)
            for i, prop in enumerate(('yaw', 'pitch', 'roll')):
                if self.properties.is_property_set(prop):
                    row['rotation'][i] = getattr(self, prop)
            tags.validate_pose(row)
            context.scene.nwo_ai_authoring.data = tags.encode(state)
        except (OSError, RuntimeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_AISpawnOverrides(bpy.types.Operator):
    bl_idname = 'nwo.ai_spawn_overrides'
    bl_label = 'Starting Point Loadout Overrides'
    bl_options = {'UNDO'}
    owner_id: bpy.props.StringProperty(options={'HIDDEN','SKIP_SAVE'})
    marker_id: bpy.props.StringProperty(options={'HIDDEN','SKIP_SAVE'})
    grenade: bpy.props.EnumProperty(name='Grenade Type', items=GRENADE_ITEMS)
    seat: bpy.props.EnumProperty(name='Vehicle Seat', items=[
        (str(i), name.title(), '') for i, name in enumerate(SEATS)])
    actor_variant: bpy.props.StringProperty(name='Actor Variant', maxlen=127)
    vehicle_variant: bpy.props.StringProperty(name='Vehicle Variant', maxlen=127)

    def marker(self, context):
        if self.owner_id or self.marker_id:
            owner = active(context)
            if owner is None or str(owner.session_uid) != self.owner_id:
                return None
            marker = inspected_start(context)
            if marker is None or str(marker.session_uid) != self.marker_id:
                return None
        else:
            marker = context.object
        return marker if marker is not None and len(marker.users_scene) == 1 else None

    def invoke(self, context, event):
        draft = context.scene.nwo_ai_authoring
        marker = self.marker(context)
        point = spawn_for_object(marker, data(context), draft)
        if point is None:
            return {'CANCELLED'}
        self.original = tuple(point['fields'].get(name) for name in (*OVERRIDE_FIELDS, 'grenade type'))
        self.target = (draft.source, draft.root, marker.session_uid, point['key'])
        index, self.actor_variant, self.vehicle_variant, grenade = self.original
        if grenade is None or not 0 <= grenade < len(GRENADE_ITEMS):
            self.report({'ERROR'}, 'Reload the matching scenario to edit this starting point’s grenade type.')
            return {'CANCELLED'}
        self.grenade = str(grenade)
        if not 0 <= index < len(SEATS):
            self.report({'ERROR'}, f'This starting point has an unknown Reach seat preference ({index}).')
            return {'CANCELLED'}
        self.seat = str(index)
        return context.window_manager.invoke_props_dialog(self)

    def execute(self, context):
        draft = context.scene.nwo_ai_authoring
        state = copy.deepcopy(data(context))
        marker = self.marker(context)
        point = spawn_for_object(marker, state, draft)
        if point is None:
            return {'CANCELLED'}
        if hasattr(self, 'target') and (self.target != (draft.source, draft.root, marker.session_uid, point['key'])
                or self.original != tuple(point['fields'].get(name) for name in (*OVERRIDE_FIELDS, 'grenade type'))):
            self.report({'ERROR'}, 'The starting point changed. Reopen its loadout overrides.')
            return {'CANCELLED'}
        if any(value and (not value.isascii() or '\0' in value) for value in (self.actor_variant, self.vehicle_variant)):
            self.report({'ERROR'}, 'Reach variant names accept up to 127 ASCII characters.')
            return {'CANCELLED'}
        for field, prop in zip(OVERRIDE_FIELDS, ('seat', 'actor_variant', 'vehicle_variant')):
            if self.properties.is_property_set(prop):
                point['fields'][field] = int(self.seat) if prop == 'seat' else getattr(self, prop)
        if self.properties.is_property_set('grenade'):
            point['fields']['grenade type'] = int(self.grenade)
        draft.data = tags.encode(state)
        return {'FINISHED'}


class NWO_OT_AICopySpawnLoadout(bpy.types.Operator):
    bl_idname = 'nwo.ai_copy_spawn_loadout'
    bl_label = 'Copy Loadout to Selected Starting Points'
    bl_description = 'Copy the active starting point’s character, weapons, equipment, grenade type, vehicle, seat and variants'
    bl_options = {'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.object is not None and len(context.selected_objects) > 1

    def execute(self, context):
        draft = context.scene.nwo_ai_authoring
        state = copy.deepcopy(data(context))
        active = context.object
        source = spawn_for_object(active, state, draft)
        if source is None:
            return {'CANCELLED'}
        if 'grenade type' not in source['fields']:
            self.report({'ERROR'}, 'Reload the matching scenario to copy this starting point’s grenade type.')
            return {'CANCELLED'}
        points = {(s['key'], p['key']): (s, p) for s in state['squads'] for p in s['points']}
        targets = []
        for ob in context.selected_objects:
            if ob == active or len(ob.users_scene) != 1 or not editable_start(ob, draft):
                continue
            entry = points.get((ob.nwo_ai_point.squad, ob.nwo.get(KEY)))
            if entry and can_edit_start_properties(ob, *entry):
                targets.append((ob, entry[1]))
        if not targets:
            self.report({'ERROR'}, 'Select another editable starting point belonging only to this scene.')
            return {'CANCELLED'}
        counts = Counter(ob.nwo[KEY] for ob in context.scene.objects if ob.nwo.get(KEY) and belongs_to_draft(ob.nwo, draft))
        if counts[source['key']] != 1 or any(counts[p['key']] != 1 for _, p in targets):
            self.report({'ERROR'}, 'These markers share a starting point ID. Use Duplicate Starting Point to create separate entries.')
            return {'CANCELLED'}
        for ob, point in targets:
            for name in LOADOUT_PROPS:
                setattr(ob.nwo_ai_point, name, getattr(active.nwo_ai_point, name))
            for name in (*OVERRIDE_FIELDS, 'grenade type'):
                point['fields'][name] = source['fields'][name]
        draft.data = tags.encode(state)
        self.report({'INFO'}, f'Copied loadout to {len(targets)} starting point{"s" if len(targets) != 1 else ""}.')
        return {'FINISHED'}


def editable_cell(context, state, key):
    owner = active(context)
    if state and owner and owner.is_editable and owner.get(KEY) == key and belongs_to_draft(owner, context.scene.nwo_ai_authoring):
        return next((cell for squad in state['squads'] if squad['branch'] == 'designer'
                     for cell in squad['cells'] if cell['key'] == key), None)


def behaviour_names(field):
    def search(_operator, context, _text):
        state = data(context) if context else None
        if not state:
            return ()
        return sorted({value for squad in state['squads'] for family in ('cells', 'points', 'formations')
                       for row in squad.get(family, ()) if (value := row['fields'].get(field))}, key=str.casefold)
    return search


class NWO_OT_AISpawnBehaviour(bpy.types.Operator):
    bl_idname = 'nwo.ai_spawn_behaviour'
    bl_label = 'Edit AI Spawn Behaviour'
    bl_description = 'Set the behaviour Reach uses when it places actors from this starting point or cell'
    bl_options = {'UNDO'}
    owner_id: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    marker_id: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    cell: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    activity: bpy.props.StringProperty(name='Activity', search=behaviour_names('activity name'), search_options={'SUGGESTION'}, options={'SKIP_SAVE'})
    movement_set: bpy.props.StringProperty(name='Movement Set', search=behaviour_names('movement set'), search_options={'SUGGESTION'}, options={'SKIP_SAVE'})
    voice: bpy.props.StringProperty(name='Voice Designator', search=behaviour_names('voice designator'), search_options={'SUGGESTION'}, options={'SKIP_SAVE'})
    distance: bpy.props.FloatProperty(name='Initial Distance (WU)', description='Distance the actor travels forward before doing anything else', options={'SKIP_SAVE'})
    mode: bpy.props.EnumProperty(name='Initial Movement', items=[('KEEP', 'Keep Saved Mode', '')] + [
        (str(i), name.title(), '') for i, name in enumerate(scenario_schema('reach')['enums_flags']['actor_movement_modes']['options'])], options={'SKIP_SAVE'})

    def target(self, context, state):
        draft = context.scene.nwo_ai_authoring
        if self.cell:
            row = editable_cell(context, state, self.cell)
            owner = active(context)
            defaults = tags.CELL_BEHAVIOUR
        else:
            owner = starting_point_target(self, context)
            row = spawn_for_object(owner, state, draft)
            defaults = tags.POINT_BEHAVIOUR
        if not row or not defaults.keys() <= row['fields'].keys():
            raise ValueError('Select an editable start or designer cell from the matching scenario.')
        fields = row['fields']
        identity = (context.scene.session_uid, draft.root, draft.source, owner.session_uid, row['key'],
                    tuple(fields[name] for name in defaults))
        return fields, defaults, identity

    def invoke(self, context, event):
        try:
            fields, _, self.original = self.target(context, data(context))
            self.activity, self.movement_set = fields['activity name'], fields['movement set']
            if not self.cell:
                self.voice = fields['voice designator']
                self.distance = fields['initial movement distance']
                index = fields['initial movement mode']
                modes = scenario_schema('reach')['enums_flags']['actor_movement_modes']['options']
                self.mode = str(index) if 0 <= index < len(modes) else 'KEEP'
        except ValueError as exc:
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}
        return context.window_manager.invoke_props_dialog(self)

    def draw(self, context):
        self.layout.prop(self, 'activity')
        self.layout.prop(self, 'movement_set')
        if not self.cell:
            self.layout.prop(self, 'mode')
            self.layout.prop(self, 'distance')
            self.layout.prop(self, 'voice')

    def execute(self, context):
        try:
            state = copy.deepcopy(data(context))
            fields, defaults, identity = self.target(context, state)
            if identity != getattr(self, 'original', identity):
                raise ValueError('The selected spawn or its behaviour changed. Open the editor again.')
            before = fields.copy()
            for name, prop in (('activity name', 'activity'), ('movement set', 'movement_set'),
                               ('voice designator', 'voice'), ('initial movement distance', 'distance')):
                if name in defaults and self.properties.is_property_set(prop):
                    fields[name] = getattr(self, prop)
            if not self.cell and self.mode != 'KEEP':
                fields['initial movement mode'] = int(self.mode)
            tags.validate_spawn_behaviour(fields, before, defaults)
            if fields == before:
                return {'CANCELLED'}
            context.scene.nwo_ai_authoring.data = tags.encode(state)
        except (ValueError, RuntimeError) as exc:
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


def draw_condition_button(layout, key, name, index):
    op = layout.operator('nwo.ai_cell_choice_conditions', text='', icon='FILTER')
    op.target, op.choice_type, op.index = key, name, index


class NWO_OT_AICellChoiceConditions(bpy.types.Operator):
    bl_idname = 'nwo.ai_cell_choice_conditions'
    bl_label = 'Edit Spawn Conditions'
    bl_description = 'Choose the difficulties, Firefight rounds and sets that allow this loadout choice'
    bl_options = {'UNDO'}
    target: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    choice_type: bpy.props.EnumProperty(items=[(name, name.title(), '') for name in tags.CHOICES], options={'HIDDEN', 'SKIP_SAVE'})
    index: bpy.props.IntProperty(min=0, options={'HIDDEN', 'SKIP_SAVE'})
    difficulties: bpy.props.BoolVectorProperty(name='Difficulty', size=4, default=(True, True, True, True))
    rounds: bpy.props.IntVectorProperty(name='Firefight Rounds', size=2, min=-32768, max=32767)
    sets: bpy.props.IntVectorProperty(name='Firefight Sets', size=2, min=-32768, max=32767)

    def selection(self, context):
        cell = editable_cell(context, data(context), self.target)
        choices = cell['choices'].get(self.choice_type) if cell else None
        if choices is None:
            return None
        owner = active(context)
        prop = CHOICE_PROPS.get(self.choice_type)
        if prop:
            choices = sampled_choices(owner.nwo_ai_group, self.choice_type, choices)
        if self.index >= len(choices) or 'conditions' not in choices[self.index]:
            return None
        return owner, choices

    def invoke(self, context, event):
        selection = self.selection(context)
        if not selection:
            self.report({'ERROR'}, 'Restore the matching scenario and select an editable cell loadout.')
            return {'CANCELLED'}
        owner, choices = selection
        draft = context.scene.nwo_ai_authoring
        self.original = draft.source, draft.root, owner.session_uid, copy.deepcopy(choices)
        flags, _, r0, r1, s0, s1 = tags.condition_fields(choices[self.index]['conditions'])
        self.difficulties = tuple(bool(flags & (1 << bit)) for bit in range(4))
        self.rounds, self.sets = (r0, r1), (s0, s1)
        return context.window_manager.invoke_props_dialog(self, width=420)

    def draw(self, context):
        layout = self.layout
        layout.label(text='Difficulty')
        row = layout.row(align=True)
        for bit, name in enumerate(('Easy', 'Normal', 'Heroic', 'Legendary')):
            row.prop(self, 'difficulties', index=bit, text=name, toggle=True)
        for prop, title in (('rounds', 'Firefight Rounds'), ('sets', 'Firefight Sets')):
            layout.label(text=title)
            row = layout.row(align=True)
            row.prop(self, prop, index=0, text='From')
            row.prop(self, prop, index=1, text='Through')

    def execute(self, context):
        selection = self.selection(context)
        if not selection:
            return {'CANCELLED'}
        owner, choices = selection
        draft = context.scene.nwo_ai_authoring
        if hasattr(self, 'original') and self.original != (draft.source, draft.root, owner.session_uid, choices):
            self.report({'ERROR'}, 'The loadout changed. Reopen its spawn conditions.')
            return {'CANCELLED'}
        original = choices[self.index]['conditions']
        flags, _, r0, r1, s0, s1 = tags.condition_fields(original)
        difficulties = self.difficulties if self.properties.is_property_set('difficulties') else [bool(flags & (1 << i)) for i in range(4)]
        rounds = self.rounds if self.properties.is_property_set('rounds') else (r0, r1)
        sets = self.sets if self.properties.is_property_set('sets') else (s0, s1)
        encoded = tags.edited_conditions(original, difficulties, rounds, sets)
        prop = CHOICE_PROPS.get(self.choice_type)
        if prop:
            getattr(owner.nwo_ai_group, prop)[self.index].conditions = encoded
        else:
            state = copy.deepcopy(data(context))
            editable_cell(context, state, self.target)['choices'][self.choice_type][self.index]['conditions'] = encoded
            context.scene.nwo_ai_authoring.data = tags.encode(state)
        return {'FINISHED'}


def draw_equipment(layout, state, cell):
    box = layout.box()
    row = box.row(align=True)
    row.label(text='Equipment')
    choices = cell['choices'].get(tags.EQUIPMENT)
    if choices is None:
        box.label(text='Reload the matching scenario to edit equipment.', icon='INFO')
        return
    add = row.row(align=True)
    add.enabled = len(choices) < 8
    pick = add.row(align=True)
    pick.enabled = any(state['palettes']['equipment'])
    pick.operator('nwo.ai_cell_equipment', text='', icon='ADD').target = cell['key']
    palette_buttons(add, 'equipment', cell['key'], 'equipment_choices')
    for i, choice in enumerate(choices):
        index = choice['index']
        palette = state['palettes']['equipment']
        path = palette[index] if 0 <= index < len(palette) else ''
        row = box.row(align=True)
        label = Path(path.replace('\\', '/')).stem or '(empty)'
        op = row.operator('nwo.ai_cell_equipment', text=f'{label}   ·   Weight {choice["chance"]}')
        op.target, op.index = cell['key'], i
        draw_condition_button(row, cell['key'], tags.EQUIPMENT, i)
        palette_buttons(row, 'equipment', cell['key'], 'equipment_choices', i)
        op = row.operator('nwo.ai_cell_equipment', text='', icon='X')
        op.target, op.index, op.remove = cell['key'], i, True


class NWO_OT_AICellEquipment(bpy.types.Operator):
    bl_idname = 'nwo.ai_cell_equipment'
    bl_label = 'Edit Cell Equipment'
    bl_options = {'UNDO'}
    target: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    index: bpy.props.IntProperty(default=-1, options={'HIDDEN', 'SKIP_SAVE'})
    remove: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})
    equipment: bpy.props.EnumProperty(name='Equipment', items=choice_items('equipment'))
    weight: bpy.props.IntProperty(name='Weight', default=100, min=0, max=32767)

    def invoke(self, context, event):
        state = data(context)
        cell = editable_cell(context, state, self.target)
        choices = cell['choices'].get(tags.EQUIPMENT) if cell else None
        if choices is None or not -1 <= self.index < len(choices):
            return {'CANCELLED'}
        self.original = (active(context).session_uid, copy.deepcopy(choices), tuple(state['palettes']['equipment']))
        if self.remove:
            return self.execute(context)
        if self.index >= 0:
            choice = choices[self.index]
            self.equipment, self.weight = str(choice['index']), choice['chance']
        else:
            index = next((i for i, path in enumerate(state['palettes']['equipment']) if path), None)
            if index is None or len(choices) >= 8:
                return {'CANCELLED'}
            self.equipment, self.weight = str(index), 100
        return context.window_manager.invoke_props_dialog(self)

    def execute(self, context):
        state = copy.deepcopy(data(context))
        cell = editable_cell(context, state, self.target)
        choices = cell['choices'].get(tags.EQUIPMENT) if cell else None
        if choices is None or not -1 <= self.index < len(choices):
            return {'CANCELLED'}
        palette = state['palettes']['equipment']
        if hasattr(self, 'original') and self.original != (active(context).session_uid, choices, tuple(palette)):
            self.report({'ERROR'}, 'The cell equipment changed. Reopen its loadout.')
            return {'CANCELLED'}
        if self.remove and self.index >= 0:
            choices.pop(self.index)
        else:
            index = int(self.equipment or '-1')
            if self.remove or not 0 <= index < len(palette) or not palette[index]:
                self.report({'ERROR'}, 'Choose equipment from the scenario palette.')
                return {'CANCELLED'}
            if self.index < 0:
                if len(choices) >= 8:
                    self.report({'ERROR'}, 'A cell supports up to eight equipment choices.')
                    return {'CANCELLED'}
                choices.append(dict(index=index, chance=self.weight, conditions=tags.DEFAULT_CONDITIONS))
            else:
                choices[self.index].update(index=index, chance=self.weight)
        context.scene.nwo_ai_authoring.data = tags.encode(state)
        return {'FINISHED'}


class NWO_OT_AICellGrenades(bpy.types.Operator):
    bl_idname = 'nwo.ai_cell_grenades'
    bl_label = 'Cell Grenade Type'
    bl_options = {'UNDO'}
    target: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    grenade: bpy.props.EnumProperty(name='Grenade Type', items=GRENADE_ITEMS)

    def invoke(self, context, event):
        cell = editable_cell(context, data(context), self.target)
        index = cell['fields'].get('grenade type') if cell else None
        if index is None or not 0 <= index < len(GRENADE_ITEMS):
            self.report({'ERROR'}, 'Select a designer cell from the matching scenario.')
            return {'CANCELLED'}
        self.original = active(context).session_uid, index
        self.grenade = str(index)
        return context.window_manager.invoke_props_dialog(self)

    def execute(self, context):
        state = copy.deepcopy(data(context))
        cell = editable_cell(context, state, self.target)
        if not cell or (hasattr(self, 'original') and
                        self.original != (active(context).session_uid, cell['fields'].get('grenade type'))):
            return {'CANCELLED'}
        cell['fields']['grenade type'] = int(self.grenade)
        context.scene.nwo_ai_authoring.data = tags.encode(state)
        return {'FINISHED'}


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


def palette_buttons(row, kind, target, field, index=-1, marker_id=''):
    for loaded, icon in ((False, 'FILE_FOLDER'), (True, 'VIEWZOOM')):
        op = row.operator('nwo.ai_palette_add', text='', icon=icon)
        op.kind, op.target_key, op.target_field, op.choice_index, op.use_loaded = kind, target, field, index, loaded
        if marker_id:
            op.marker_id = marker_id


def loadout_field(layout, props, field, kind, target):
    row = layout.row(align=True); row.prop(props, field)
    owner = props.id_data
    palette_buttons(row, kind, target, field, marker_id=str(owner.session_uid) if isinstance(owner, bpy.types.Object) else '')


def draw_live_actions(layout, context, target_key, suffix=''):
    controller = live_controller(context)
    if controller is None: return
    row = layout.row(align=True)
    for mode,label,icon in (('PLACE','Place','PLAY'),('ERASE','Erase','X')):
        op=row.operator('nwo.ai_live_action',text=label+suffix,icon=icon)
        op.target_key,op.mode=target_key,mode
    focus = layout.row()
    focus.enabled = controller.ai.frame_context(context) is not None
    op = focus.operator('nwo.ai_live_action', text='Frame Living Actors', icon='VIEWZOOM')
    op.target_key, op.mode = target_key, 'FRAME'
    if controller.ai.frame_notice and controller.ai.frame_notice[0] == target_key:
        layout.label(text=controller.ai.frame_notice[1], icon='INFO')


class NWO_OT_AILiveAction(bpy.types.Operator):
    bl_idname = 'nwo.ai_live_action'
    bl_label = 'Test AI in Sapien'
    bl_description = 'Sync Blender edits, then place or erase the selected AI without saving or reloading'
    target_key: bpy.props.StringProperty(options={'HIDDEN'})
    mode: bpy.props.EnumProperty(items=(('PLACE','Place',''),('ERASE','Erase',''),('FRAME','Frame Living Actors','')))

    @classmethod
    def description(cls, context, properties):
        if properties.mode == 'FRAME':
            from ...game.ai_objective_inspection import MAX_ACTORS
            return f'Fit up to {MAX_ACTORS} living actors from this selection in Editor View at their current game positions'
        return cls.bl_description

    @classmethod
    def poll(cls, context):
        return live_controller(context) is not None and bool(context.scene.nwo_ai_authoring.data)

    def execute(self, context):
        controller=live_controller(context)
        try:
            if self.mode == 'FRAME' and controller.ai.frame_context(context) is None:
                raise ValueError('Switch to Editor View in Object Mode to frame living actors.')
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
        for name, prop in CHOICE_PROPS.items():
            choices = getattr(p, prop)
            choices.clear()
            for entry in row['choices'][name]:
                choice = choices.add()
                choice.palette, choice.index, choice.chance = tags.CHOICES[name][0], str(entry['index']), entry['chance']
                choice.conditions = entry.get('conditions', '')


def duplicate_marker(context, original, point, squad, owner):
    ob = original.copy()
    ob.name = point['fields']['name']
    ob.nwo[KEY] = point['key']
    ob.nwo['scenario_ai_id'] = 'draft:' + point['key']
    ob.nwo['scenario_ai_group'] = owner['scenario_ai_id']
    ob.nwo.pop('scenario_ai_native_path', None)
    owner.objects.link(ob)
    if tags.spawn_frame(point) >= 0:
        from .ai import set_frame_visibility
        set_frame_visibility(context, ob, True)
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
        from . import spawn_formations
        state = snapshot(context)
        selected = active(context)
        if state is None or selected is None:
            return {'CANCELLED'}
        key = selected[KEY]
        group = next((g for g in state['groups'] if g['key'] == key), None)
        squad = next((s for s in state['squads'] if s['key'] == key or any(c['key'] == key for c in s['cells'])), None)
        point_map = {ob.nwo[KEY]: ob for ob in draft_points(context)}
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
                if 'formations' in squad:
                    result['formations'] = [duplicate_row(f, 'formation') for f in squad['formations']]
                    spawn_formations.disambiguate_copied_formations(result)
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
                for form, source in zip(result.get('formations', ()), squad.get('formations', ())):
                    original = point_map.get(source['key']) or spawn_formations.marker_for(context, squad, source)
                    spawn_formations.duplicate_marker(context, original, form, result, owner)
            else:
                original_cell = next(c for c in squad['cells'] if c['key'] == key)
                result = duplicate_row(original_cell, 'cell')
                result['fields']['name'] = self.name
                squad['cells'].append(result)
                originals = [p for p in squad['points'] if p['cell'] == key]
                points = [duplicate_row(p, 'point') for p in originals]
                for p in points:
                    p['cell'] = result['key']
                    p['fields']['name'] = spawn_formations.next_name(squad, p['fields']['name'][:26] + '_copy')
                    squad['points'].append(p)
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
    bl_label = 'Duplicate Starting Point'
    bl_description = 'Copy an attached start in its reference frame or place a world-space copy at the 3D cursor'
    bl_options = {'UNDO'}
    name: bpy.props.StringProperty(name='Name', default='start_copy')
    owner_id: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    marker_id: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        draft = context.scene.nwo_ai_authoring
        return bool(draft.data and (editable_start(context.active_object, draft) or inspected_start(context)))

    def invoke(self, context, event):
        from . import spawn_formations
        marker = starting_point_target(self, context)
        if marker is None:
            return {'CANCELLED'}
        self.marker_id = str(marker.session_uid)
        state = data(context)
        squad = next((s for s in state['squads'] if s['key'] == marker.nwo_ai_point.squad), None) if state else None
        if not squad:
            return {'CANCELLED'}
        self.name = spawn_formations.next_name(squad, marker.nwo_ai_point.tag_name[:26] + '_copy')
        return context.window_manager.invoke_props_dialog(self)

    def execute(self, context):
        state = snapshot(context)
        ob = starting_point_target(self, context)
        if not state or ob is None:
            return {'CANCELLED'}
        squad = next((s for s in state['squads'] if any(p['key'] == ob.nwo.get(KEY) for p in s['points'])), None)
        if squad is None:
            return {'CANCELLED'}
        limit = scenario_schema('reach')['blocks']['spawn_points_block']['max_count']
        if len(squad['points']) >= limit:
            self.report({'ERROR'}, f'A Reach squad supports {limit} starting points.')
            return {'CANCELLED'}
        original = next(p for p in squad['points'] if p['key'] == ob.nwo[KEY])
        attached = bool(ob.nwo.get('scenario_ai_local_frame'))
        if attached and not original.get('pose_frame'):
            self.report({'ERROR'}, 'Resolve the starting point’s reference frame before duplicating it.')
            return {'CANCELLED'}
        from . import spawn_formations
        name = self.name if self.properties.is_property_set('name') else spawn_formations.next_name(squad, original['fields']['name'][:26] + '_copy')
        try:
            spawn_formations.validate_name(squad, name)
        except ValueError as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        point = duplicate_row(original, 'point')
        point['fields']['name'] = name
        squad['points'].append(point)
        owner = collection(context, point['cell'] or squad['key'])
        if owner is None or not owner.is_editable:
            self.report({'ERROR'}, 'Reload AI Placements to restore the starting point’s collection.')
            return {'CANCELLED'}
        child = duplicate_marker(context, ob, point, squad, owner)
        context.scene.nwo_ai_authoring.data = tags.encode(state)
        if attached:
            inspector = active(context) if self.owner_id else owner
            if not self.owner_id:
                activate(context, inspector)
            inspector.nwo_ai_group.inspected_spawn = child
            return {'FINISHED'}
        pose = child.matrix_world.copy()
        pose.translation = context.scene.cursor.location
        child.matrix_world = pose
        if self.owner_id:
            active(context).nwo_ai_group.inspected_spawn = child
        context.view_layer.update()
        for selected in context.selected_objects:
            selected.select_set(False)
        child.select_set(True)
        context.view_layer.objects.active = child
        return {'FINISHED'}


def loaded_palette_items(self, context):
    if hasattr(self, 'opened_tags'):
        return self.opened_tags
    if context is None:
        return []
    draft = getattr(context.scene, 'nwo_ai_authoring', None)
    if not draft or not draft.data:
        return []
    from .object_edits import placed_loadout_tags
    from ...game.object_transform import key
    paths = {key(path) for path in data(context)['palettes'][self.kind] if path}
    paths.update(placed_loadout_tags(context.scene, draft.source, draft.root, self.kind))
    c = live_controller(context)
    if c and 'ai' in c.state and Path(draft.root) == c.root and Path(draft.source) == c.root / c.source:
        from ...game.sapien_palettes import AI_CATEGORIES
        manager = c.state['ai'].palette_loader
        paths.update(manager.available[AI_CATEGORIES[self.kind]][1])
    paths = sorted(path for path in paths if path.endswith('.' + self.kind))
    stems = Counter(Path(path).stem for path in paths)
    return enum_items([(path, Path(path).stem if stems[Path(path).stem] == 1 else path, path) for path in paths])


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
    loaded_tag: bpy.props.EnumProperty(name='Scenario Tag', items=loaded_palette_items)
    target_key: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    target_field: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    marker_id: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    choice_index: bpy.props.IntProperty(default=-1, options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def poll(cls, context): return bool(context.scene.nwo_ai_authoring.data)

    @classmethod
    def description(cls, context, properties):
        if properties.target_field == 'cue_filter':
            return f'Choose a {properties.kind} tag, add it to the scenario palette and use it as a cue filter'
        return 'Search this scenario’s AI palette, placed objects and tags loaded in Sapien' if properties.use_loaded else cls.bl_description

    def invoke(self, context, event):
        draft = context.scene.nwo_ai_authoring
        self.picker_owner = (context.scene.session_uid, draft.source, draft.root)
        if self.target_field == 'cue_filter':
            from . import cues
            try:
                self.original_cue_settings = cues.palette_target(context, self.target_key, self.marker_id).settings
            except ValueError as exc:
                self.report({'WARNING'}, str(exc))
                return {'CANCELLED'}
        if self.target_field == 'equipment_choices':
            cell = editable_cell(context, data(context), self.target_key)
            if cell is None or tags.EQUIPMENT not in cell['choices']:
                return {'CANCELLED'}
            self.original_equipment = active(context).session_uid, copy.deepcopy(cell['choices'][tags.EQUIPMENT])
        if self.use_loaded:
            self.opened_tags = loaded_palette_items(self, context)
            if not self.opened_tags:
                self.report({'INFO'}, f'This scenario has no {self.kind} tags. Use the file picker to add one.')
                return {'CANCELLED'}
            context.window_manager.invoke_search_popup(self)
            return {'RUNNING_MODAL'}
        self.filter_glob = '*.' + tags.PALETTES[self.kind][2]
        self.filepath = context.scene.nwo_ai_authoring.root + '/'
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        draft = context.scene.nwo_ai_authoring
        origin = (context.scene.session_uid, draft.source, draft.root)
        if getattr(self, 'picker_owner', origin) != origin:
            self.report({'WARNING'}, 'The active scenario changed. Open its palette picker again.')
            return {'CANCELLED'}
        try:
            state = snapshot(context)
            from ...game.sapien_palettes import tag_path
            from ...game.object_transform import key
            if self.use_loaded:
                chosen = self.loaded_tag
                if hasattr(self, 'opened_tags'):
                    del self.opened_tags
                if not any(row[0] == chosen for row in loaded_palette_items(self, context)):
                    raise ValueError('The tag is no longer available in this scenario. Open the picker again.')
                path = Path(draft.root, chosen).absolute()
            else:
                path = Path(self.filepath).absolute()
            relative = key(tag_path(str(path.relative_to(Path(draft.root).absolute()))))
            if path.suffix.lower() != '.' + tags.PALETTES[self.kind][2]:
                raise ValueError('Choose a tag of the selected palette type.')
            if not path.is_file(): raise ValueError('The selected tag does not exist.')
            owner = None
            cue = None
            if self.target_field == 'cue_filter':
                from . import cues
                cue = cues.palette_target(context, self.target_key, self.marker_id)
                if self.kind not in {'character', 'weapon'} or getattr(self, 'original_cue_settings', cue.settings) != cue.settings:
                    raise ValueError('The cue filters changed. Choose the tag again.')
                available = cues.available(context, cues.decode(cues.draft_for(context.scene).baseline))
                names = available.characters if self.kind == 'character' else available.weapons
                name, = cues.tags.palette_names((relative,), self.kind, names)
                if names.count(name) > 1:
                    raise ValueError('This tag has more than one palette entry. Choose a uniquely identifiable filter.')
                settings = cues.filter_settings(cue, self.kind, name)
            elif self.target_field:
                owner = collection(context, self.target_key)
                if owner is not None:
                    squad = next((s for s in state['squads'] if any(c['key']==self.target_key for c in s['cells'])), None)
                    if squad is None or squad['branch'] != 'designer': raise ValueError('Choose an editable designer cell.')
                    allowed = {'characters':'character', 'weapons':'weapon', 'secondary':'weapon', 'vehicle':'vehicle', 'equipment_choices':'equipment'}
                    props = owner.nwo_ai_group
                    if self.target_field in {'characters','weapons','secondary','equipment_choices'}:
                        if self.target_field == 'equipment_choices':
                            cell = editable_cell(context, state, self.target_key)
                            if cell is None or tags.EQUIPMENT not in cell['choices']:
                                raise ValueError('Select the designer cell that owns this equipment loadout.')
                            choices = cell['choices'][tags.EQUIPMENT]
                            if hasattr(self, 'original_equipment') and self.original_equipment != (owner.session_uid, choices):
                                raise ValueError('The cell equipment changed. Reopen its loadout.')
                        else:
                            choices = getattr(props,self.target_field)
                        if self.choice_index < -1 or self.choice_index >= len(choices): raise ValueError('This loadout choice no longer exists.')
                        if self.choice_index == -1 and len(choices)>=8: raise ValueError('A cell supports at most eight choices of this type.')
                else:
                    matches = [ob for ob in draft_points(context) if ob.nwo[KEY] == self.target_key]
                    owner = matches[0] if len(matches) == 1 else None
                    if (owner is None or len(owner.users_scene) != 1
                            or self.marker_id and self.marker_id != str(owner.session_uid)):
                        raise ValueError('Reopen the palette for the intended starting point.')
                    if spawn_for_object(owner, state, context.scene.nwo_ai_authoring) is None: raise ValueError('Choose an editable AI starting point.')
                    allowed = {'character':'character','weapon':'weapon','secondary':'weapon','equipment':'equipment','vehicle':'vehicle'}
                    props = owner.nwo_ai_point
                if allowed.get(self.target_field) != self.kind: raise ValueError('Choose the matching loadout tag type.')
            paths = [key(p) for p in state['palettes'][self.kind]]
            if relative not in paths: paths.append(relative); state['palettes'][self.kind].append(relative)
            index = paths.index(relative)
            if self.target_field == 'equipment_choices':
                if self.choice_index == -1:
                    choices.append(dict(index=index, chance=100, conditions=tags.DEFAULT_CONDITIONS))
                else:
                    choices[self.choice_index]['index'] = index
                draft.data = tags.encode(state)
                return {'FINISHED'}
            draft.data = tags.encode(state)
            if cue is not None:
                cue.settings = settings
            if owner is not None:
                if isinstance(owner,bpy.types.Collection) and self.target_field in {'characters','weapons','secondary'}:
                    choices = getattr(props,self.target_field)
                    choice = choices.add() if self.choice_index == -1 else choices[self.choice_index]
                    choice.palette, choice.index = self.kind, str(index)
                    if self.choice_index == -1:
                        choice.chance = 100
                        choice.conditions = tags.DEFAULT_CONDITIONS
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
        catalog = scenario_ai.read(root, path.relative_to(root).as_posix(), 'reach')
        state = data(context)
        new_keys = {g['key'] for g in state['groups'] if g['native'] < 0}
        for squad in state['squads']:
            if squad['native'] < 0:
                new_keys.add(squad['key'])
            new_keys.update(c['key'] for c in squad['cells'] if c['native'] < 0)
            new_keys.update(p['key'] for p in squad['points'] if p['native'] < 0)
            new_keys.update(f['key'] for f in squad.get('formations', ()) if f['native'] < 0)
        try:
            remove_draft_entries(context, new_keys)
        except ValueError as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        save_history.forget_external(context.scene, path)
        draft.data = draft.baseline = ''
        ai.import_catalog(context, catalog)
        begin(context, path, root, catalog)
        points = {p.id: p for p in catalog.spawns}
        for ob in context.scene.objects:
            point = points.get(ob.nwo.get('scenario_ai_id'))
            if point and ai.from_catalog(ob.nwo, catalog) and not ob.nwo.get('scenario_ai_local_frame'):
                ob.matrix_world = ai.spawn_matrix(point, context.scene.nwo)
                ai.set_spawn_baseline(ob, point, root)
        return {'FINISHED'}


classes = (NWO_AIChoice, NWO_AIGroup, NWO_AIPoint, NWO_AIDraft,
           NWO_OT_AIGroupAdd, NWO_OT_AIChoice, NWO_OT_AIReplaceSquad, NWO_OT_AILiveAction, NWO_OT_AIStartingPoint, NWO_OT_AIDelete, NWO_OT_AIPointDelete,
           NWO_OT_AIDuplicate, NWO_OT_AIPointDuplicate, NWO_OT_AISpawnOverrides, NWO_OT_AILocalSpawnPose, NWO_OT_AICopySpawnLoadout, NWO_OT_AICellGrenades,
           NWO_OT_AICellEquipment, NWO_OT_AICellChoiceConditions, NWO_OT_AISpawnBehaviour, NWO_OT_FrameAIStart,
           NWO_OT_AIPaletteAdd, NWO_OT_AIRetryChanges, NWO_OT_AIReload)


def register():
    from . import ai_spawn_frames, spawn_formations
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Collection.nwo_ai_group = bpy.props.PointerProperty(type=NWO_AIGroup)
    bpy.types.Object.nwo_ai_point = bpy.props.PointerProperty(type=NWO_AIPoint)
    bpy.types.Scene.nwo_ai_authoring = bpy.props.PointerProperty(type=NWO_AIDraft)
    spawn_formations.register()
    bpy.utils.register_class(ai_spawn_frames.NWO_OT_AISpawnFrame)


def unregister():
    from . import ai_spawn_frames, spawn_formations
    bpy.utils.unregister_class(ai_spawn_frames.NWO_OT_AISpawnFrame)
    ai_spawn_frames.saved_frames.cache_clear()
    spawn_formations.unregister()
    del bpy.types.Scene.nwo_ai_authoring
    del bpy.types.Object.nwo_ai_point
    del bpy.types.Collection.nwo_ai_group
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
    _data_cache.clear()
    legacy_loadouts.cache_clear()
    _enum_cache.clear()
