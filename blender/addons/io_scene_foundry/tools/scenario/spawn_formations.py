"""Reach squad formation markers in the AI Placements workspace."""
import re
from pathlib import Path
from types import SimpleNamespace

import bpy

from ...tags import scenario_ai, scenario_ai_edits as tags
from ...tags.scenario_markers import scenario_schema
from . import ai, ai_authoring as authoring


def owns(context, ob):
    if ob is None or ob.nwo.get('scenario_ai_kind') != 'FORMATION' or ob.nwo.get('scenario_ai_game') != 'reach':
        return False
    draft = context.scene.nwo_ai_authoring
    return (bool(draft.data) and bool(ob.nwo.get('scenario_ai_tags_root'))
            and authoring.belongs_to_draft(ob.nwo, draft))


def native_id(source, squad, row):
    if min(squad['native'], row['native']) >= 0:
        return scenario_ai.identity(source, (('squads', squad['native']), ('spawn formations', row['native'])))
    return ''


def markers(context):
    by_key, by_id = {}, {}
    for ob in context.scene.objects:
        if not owns(context, ob):
            continue
        for mapping, key in ((by_key, ob.nwo.get(authoring.KEY)), (by_id, ob.nwo.get('scenario_ai_id'))):
            if key:
                if key in mapping:
                    raise ValueError('Two formation markers share an identity. Remove the extra Blender copy and use Duplicate Formation.')
                mapping[key] = ob
    return by_key, by_id


def marker_for(context, squad, row, lookup=None):
    by_key, by_id = lookup if lookup is not None else markers(context)
    ob = by_key.get(row['key'])
    if ob is None:
        draft = context.scene.nwo_ai_authoring
        source = Path(draft.source).relative_to(draft.root).as_posix()
        candidate = by_id.get(native_id(source, squad, row))
        if candidate is not None and not candidate.nwo.get(authoring.KEY):
            ob = candidate
    return ob


def entry(context, ob, state=None):
    if not owns(context, ob):
        return None, None
    key, identity = ob.nwo.get(authoring.KEY), ob.nwo.get('scenario_ai_id')
    for squad in (state or authoring.data(context))['squads']:
        for row in squad.get('formations', ()):
            if (key == row['key'] if key else identity == native_id(ob.nwo['scenario_ai_source'], squad, row)):
                return squad, row
    return None, None


def pattern_for(context, ob):
    _, row = entry(context, ob)
    return row['fields']['formation'] if row else ''


def bind(ob, row, squad):
    ob.nwo[authoring.KEY] = row['key']
    ob.nwo['scenario_ai_rotation'] = row['rotation']


def sample_row(context, ob, row, graph=None):
    if ob is None or row['frame'] >= 0 or ob.nwo.get('scenario_ai_local_frame'):
        return row
    position, rotation = ai.sample_spawn(ob, context, graph)
    if not tags.equal(position, row['position']):
        row['position'] = list(position)
    if not tags.rotation_equal(rotation, row['rotation']):
        row['rotation'] = list(rotation)
    return row


def snapshot(context, state):
    if not any(s.get('formations') for s in state['squads']):
        return
    lookup = markers(context)
    graph = context.evaluated_depsgraph_get()
    for squad in state['squads']:
        for row in squad.get('formations', ()):
            sample_row(context, marker_for(context, squad, row, lookup), row, graph)


def duplicate_marker(context, original, row, squad, owner):
    if original is None:
        ob = bpy.data.objects.new(row['fields']['name'] or 'Spawn Formation', None)
        ob.empty_display_type = 'ARROWS'
        ob.empty_display_size = ai.import_transform.distance(.3, scene_nwo=context.scene.nwo)
        pose = SimpleNamespace(position=row['position'], rotation=row['rotation'])
        ob.matrix_world = ai.spawn_matrix(pose, context.scene.nwo)
    else:
        ob = original.copy()
        ob.name = row['fields']['name'] or 'Spawn Formation'
    draft = context.scene.nwo_ai_authoring
    owner.objects.link(ob)
    ob.nwo.export_this = False
    ob.nwo['scenario_ai_id'] = 'draft:' + row['key']
    ob.nwo['scenario_ai_game'], ob.nwo['scenario_ai_kind'] = 'reach', 'FORMATION'
    ob.nwo['scenario_ai_source'] = Path(draft.source).relative_to(draft.root).as_posix()
    ob.nwo['scenario_ai_tags_root'], ob.nwo['scenario_ai_group'] = draft.root, owner['scenario_ai_id']
    ob.nwo.pop('scenario_ai_native_path', None)
    if row['frame'] >= 0:
        ai.set_frame_visibility(context, ob, True)
    bind(ob, row, squad)
    return ob


def owner_squad(context, state):
    owner = authoring.active(context)
    if owner:
        key = owner.get(authoring.KEY)
        for squad in state['squads']:
            if squad['key'] == key or any(c['key'] == key for c in squad['cells']):
                return squad
    return None


def validate_name(squad, name, row=None):
    if row is not None and name == row['fields']['name']:
        return
    if not scenario_ai.valid_placement_name(name):
        raise ValueError('Use up to 31 letters, digits or underscores, including a letter or underscore.')
    if any(other is not row and other['fields']['name'].casefold() == name.casefold()
           for kind in ('formations', 'points') for other in squad.get(kind, ())):
        raise ValueError('Starting points and formations in the same squad need distinct names for Place and Erase.')


def next_name(squad, base):
    used = {r['fields']['name'].casefold() for kind in ('formations','points') for r in squad.get(kind, ())}
    return available_name(base, used)


def available_name(base, used):
    base = re.sub('[^A-Za-z0-9_]', '_', base) or 'formation'
    name = base[:31]
    if name.isdigit(): name = '_' + name[:30]
    count = 1
    while name.casefold() in used:
        count += 1
        suffix = f'_{count}'
        name = base[:31-len(suffix)] + suffix
    return name


def disambiguate_copied_formations(squad):
    """Reserve existing spawn names before resolving conflicts in a copied squad."""
    point_names = {p['fields']['name'].casefold() for p in squad['points']}
    reserved = point_names | {f['fields']['name'].casefold() for f in squad['formations']}
    seen = set(point_names)
    for formation in squad['formations']:
        name = formation['fields']['name']
        if name and name.casefold() in seen:
            name = available_name(name[:26] + '_copy', reserved)
            reserved.add(name.casefold())
            formation['fields']['name'] = name
        seen.add(name.casefold())


def select_marker(context, ob):
    context.view_layer.update()
    if ob.name in context.view_layer.objects and ob.visible_get() and not ob.hide_select and not any(c.hide_select for c in ob.users_collection):
        for other in context.selected_objects:
            other.select_set(False)
        ob.select_set(True)
        context.view_layer.objects.active = ob


def patterns(self, context, edit_text):
    from . import formation_preview
    match = edit_text.casefold()
    return [name for name in formation_preview.pattern_names(context) if match in name.casefold()]


def default_pattern(squad, definitions):
    for row in squad.get('formations', ()):
        name = row['fields']['formation']
        if definitions.get(name):
            return name
    if definitions.get('spawn_tight'):
        return 'spawn_tight'
    return min((name for name, pattern in definitions.items() if pattern), key=str.casefold, default='')


def check_target(operator, context):
    ob = context.active_object
    if operator.marker and (ob is None or operator.marker != str(ob.session_uid)):
        raise ValueError('The active formation changed. Select the displayed formation again.')


def formation_target(operator, context, state):
    """Resolve the selection held by the marker inspector or the squad's row."""
    if operator.formation_key:
        owner = authoring.active(context)
        squad = owner_squad(context, state) if state else None
        if (not squad or squad['key'] != operator.squad_key or owner is None or
                str(owner.session_uid) != operator.owner_id or not owner.is_editable):
            raise ValueError('The selected squad changed. Open the formation properties again.')
        row = next((r for r in squad.get('formations', ()) if r['key'] == operator.formation_key), None)
        ob = marker_for(context, squad, row) if row else None
        return owner, ob, squad, row
    check_target(operator, context)
    ob = context.active_object
    squad, row = entry(context, ob, state)
    return ob, ob, squad, row


class NWO_OT_Formation(bpy.types.Operator):
    bl_idname = 'nwo.ai_formation'
    bl_label = 'Squad Spawn Formation'
    bl_options = {'UNDO'}
    action: bpy.props.EnumProperty(items=(('ADD','Add Formation',''), ('DUPLICATE','Duplicate Formation',''), ('DELETE','Delete Formation','')), options={'HIDDEN','SKIP_SAVE'})
    marker: bpy.props.StringProperty(options={'HIDDEN','SKIP_SAVE'})
    squad_key: bpy.props.StringProperty(options={'HIDDEN','SKIP_SAVE'})
    formation_key: bpy.props.StringProperty(options={'HIDDEN','SKIP_SAVE'})
    owner_id: bpy.props.StringProperty(options={'HIDDEN','SKIP_SAVE'})
    name: bpy.props.StringProperty(name='Name', options={'SKIP_SAVE'})
    pattern: bpy.props.StringProperty(name='Formation Pattern', search=patterns, search_options={'SUGGESTION'}, options={'SKIP_SAVE'})

    def target(self, context, state):
        if self.action == 'ADD':
            return owner_squad(context, state), None
        _, _, squad, row = formation_target(self, context, state)
        return squad, row

    def invoke(self, context, event):
        from . import formation_preview
        try:
            check_target(self, context)
            state = authoring.snapshot(context)
            squad, row = self.target(context, state) if state else (None, None)
        except ValueError as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        if squad is None or self.action != 'ADD' and row is None:
            self.report({'ERROR'}, 'Select the owner squad or one of its cells to add a formation, or select a formation marker to edit it.')
            return {'CANCELLED'}
        draft = context.scene.nwo_ai_authoring
        owner = authoring.collection(context, squad['key'])
        if owner is None:
            return {'CANCELLED'}
        self.original = draft.source, draft.root, owner.session_uid, row and row['key']
        if self.action == 'DELETE':
            return context.window_manager.invoke_confirm(self, event)
        definitions, _ = formation_preview.prepare(draft.root)
        self.name = next_name(squad, (row['fields']['name'][:26] + '_copy') if row else 'formation')
        if not self.properties.is_property_set('pattern'):
            self.pattern = row['fields']['formation'] if row else default_pattern(squad, definitions)
        return context.window_manager.invoke_props_dialog(self)

    def draw(self, context):
        self.layout.prop(self, 'name')
        self.layout.prop(self, 'pattern')

    def execute(self, context):
        from . import formation_preview
        try:
            check_target(self, context)
            state = authoring.snapshot(context)
            squad, row = self.target(context, state) if state else (None, None)
            if squad is None or self.action != 'ADD' and row is None:
                raise ValueError('Select the squad or formation in this scenario.')
            if 'formations' not in squad:
                raise ValueError('Reload the matching scenario to recover its formation definitions.')
            owner = authoring.collection(context, squad['key'])
            draft = context.scene.nwo_ai_authoring
            if owner is None or not owner.is_editable:
                raise ValueError('Select an editable squad in this scenario.')
            if hasattr(self, 'original') and self.original != (draft.source, draft.root, owner.session_uid, row and row['key']):
                raise ValueError('The active squad or formation changed. Open the command again.')
            ob = marker_for(context, squad, row) if row else None
            if self.action == 'DELETE':
                if ob is not None and (not ob.is_editable or len(ob.users_scene) > 1):
                    raise ValueError('Select a local formation marker belonging to this Blender scene.')
                squad['formations'].remove(row)
                if ob is not None:
                    bpy.data.objects.remove(ob, do_unlink=True)
            else:
                if len(squad['formations']) >= 8:
                    raise ValueError('A Reach squad supports eight spawn formations.')
                name = self.name or next_name(squad, row['fields']['name'][:26] + '_copy' if row else 'formation')
                validate_name(squad, name)
                formation = authoring.duplicate_row(row, 'formation') if row else tags.new_formation(authoring.token('formation'), name)
                formation['fields']['name'] = name
                definitions, _ = formation_preview.prepare(draft.root)
                if self.properties.is_property_set('pattern'):
                    formation['fields']['formation'] = self.pattern
                elif row is None:
                    formation['fields']['formation'] = default_pattern(squad, definitions)
                child = duplicate_marker(context, ob, formation, squad, owner)
                if formation['frame'] < 0:
                    pose = child.matrix_world.copy()
                    pose.translation = context.scene.cursor.location
                    child.matrix_world = pose
                squad['formations'].append(formation)
                select_marker(context, child)
            draft.data = tags.encode(state)
            if self.action != 'DELETE' and (self.owner_id or formation['frame'] >= 0):
                if authoring.active(context) != owner:
                    authoring.activate(context, owner)
                owner.nwo_ai_group.inspected_spawn = child
            return {'FINISHED'}
        except (ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


MODES = scenario_schema('reach')['enums_flags']['actor_movement_modes']['options']
MODE_ITEMS = [('KEEP','Keep Saved Mode','')] + [(str(i), n.title(), '') for i,n in enumerate(MODES)]
FIELDS = {'name':'name','pattern':'formation','distance':'initial movement distance','script':'placement script',
          'activity':'activity name','movement_set':'movement set'}


class NWO_OT_FormationSettings(bpy.types.Operator):
    bl_idname = 'nwo.ai_formation_settings'
    bl_label = 'Edit Spawn Formation'
    bl_options = {'UNDO'}
    marker: bpy.props.StringProperty(options={'HIDDEN','SKIP_SAVE'})
    squad_key: bpy.props.StringProperty(options={'HIDDEN','SKIP_SAVE'})
    formation_key: bpy.props.StringProperty(options={'HIDDEN','SKIP_SAVE'})
    owner_id: bpy.props.StringProperty(options={'HIDDEN','SKIP_SAVE'})
    name: bpy.props.StringProperty(name='Name')
    pattern: bpy.props.StringProperty(name='Formation Pattern', search=patterns, search_options={'SUGGESTION'})
    distance: bpy.props.FloatProperty(name='Initial Movement Distance', description='Distance in Halo world units')
    mode: bpy.props.EnumProperty(name='Initial Movement Mode', items=MODE_ITEMS)
    script: bpy.props.StringProperty(name='Placement Script')
    activity: bpy.props.StringProperty(name='Activity')
    movement_set: bpy.props.StringProperty(name='Movement Set')
    difficulties: bpy.props.BoolVectorProperty(size=4, default=(True,)*4)
    rounds: bpy.props.IntVectorProperty(size=2, min=-32768, max=32767)
    sets: bpy.props.IntVectorProperty(size=2, min=-32768, max=32767)

    def invoke(self, context, event):
        try:
            owner, ob, _, row = formation_target(self, context, authoring.data(context))
        except ValueError as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        if row is None or ob is not None and not ob.is_editable:
            return {'CANCELLED'}
        self.original = owner.session_uid, row['key'], tags.encode(row['fields']), row['conditions']
        for prop, field in FIELDS.items():
            setattr(self, prop, row['fields'][field])
        mode = row['fields']['initial movement mode']
        self.mode = str(mode) if 0 <= mode < len(MODES) else 'KEEP'
        flags, _, r0, r1, s0, s1 = tags.condition_fields(row['conditions'])
        self.difficulties = [bool(flags & (1 << i)) for i in range(4)]
        self.rounds, self.sets = (r0, r1), (s0, s1)
        return context.window_manager.invoke_props_dialog(self, width=420)

    def draw(self, context):
        layout = self.layout
        for prop in ('name','pattern','mode','distance','script','activity','movement_set'):
            layout.prop(self, prop)
        layout.label(text='Place On')
        row = layout.row(align=True)
        for i, label in enumerate(('Easy','Normal','Heroic','Legendary')):
            row.prop(self, 'difficulties', index=i, text=label, toggle=True)
        for prop, title in (('rounds','Firefight Rounds'),('sets','Firefight Sets')):
            line = layout.row(align=True)
            line.prop(self, prop, index=0, text=title + ' From')
            line.prop(self, prop, index=1, text='Through')

    def execute(self, context):
        try:
            state = authoring.snapshot(context)
            owner, ob, squad, row = formation_target(self, context, state)
            if row is None or ob is not None and not ob.is_editable:
                raise ValueError('Select an editable formation in this scenario.')
            if hasattr(self, 'original') and self.original != (owner.session_uid, row['key'], tags.encode(row['fields']), row['conditions']):
                raise ValueError('The formation changed. Reopen its properties.')
            fields = row['fields']
            if self.properties.is_property_set('name'):
                validate_name(squad, self.name, row)
            for prop, field in FIELDS.items():
                if self.properties.is_property_set(prop): fields[field] = getattr(self, prop)
            if self.mode != 'KEEP': fields['initial movement mode'] = int(self.mode)
            flags, _, r0, r1, s0, s1 = tags.condition_fields(row['conditions'])
            difficulties = self.difficulties if self.properties.is_property_set('difficulties') else [bool(flags & (1 << i)) for i in range(4)]
            rounds = self.rounds if self.properties.is_property_set('rounds') else (r0, r1)
            sets = self.sets if self.properties.is_property_set('sets') else (s0, s1)
            row['conditions'] = tags.edited_conditions(row['conditions'], difficulties, rounds, sets)
            text = tags.encode(state)
            if self.properties.is_property_set('name') and ob: ob.name = fields['name'] or 'Spawn Formation'
            context.scene.nwo_ai_authoring.data = text
            return {'FINISHED'}
        except (ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


def draw(layout, context, ob, inspector=None):
    from . import ai_spawn_frames, formation_preview
    squad, row = entry(context, ob)
    if row is None:
        return False
    fields = row['fields']
    layout.label(text=squad['fields']['name'], icon='OUTLINER_COLLECTION')
    layout.label(text=fields['name'] or 'Unnamed Formation', icon='EMPTY_ARROWS')
    authoring.draw_live_actions(layout, context, row['key'], suffix=' Formation')
    controls = layout.column()
    controls.enabled = (inspector is not None or ob == context.active_object) and ob.is_editable and len(ob.users_scene) == 1
    edit = controls.operator('nwo.ai_formation_settings', icon='PREFERENCES')
    ai_spawn_frames.draw(controls, ob, inspector)
    if row['frame'] >= 0:
        resolved = formation_preview.draw_frame_status(layout, context, ob)
        authoring.draw_local_pose(controls, ob, inspector, resolved)
    formation_preview.draw(layout, context, ob, fields['formation'])
    actions = controls.row(align=True)
    operators = [edit]
    for action, label, icon in (('DUPLICATE','Duplicate','DUPLICATE'), ('DELETE','Delete','TRASH')):
        op = actions.operator('nwo.ai_formation', text=label, icon=icon)
        op.action = action
        operators.append(op)
    for op in operators:
        if inspector is None:
            op.marker = str(ob.session_uid)
        else:
            op.squad_key, op.formation_key, op.owner_id = squad['key'], row['key'], str(inspector.session_uid)
    return True


class NWO_OT_FrameFormation(bpy.types.Operator):
    bl_idname = 'nwo.frame_ai_formation'
    bl_label = 'Frame Formation'
    bl_description = 'Select the formation marker and fit its pattern in the editor viewport'
    bl_options = {'INTERNAL'}

    squad_key: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    formation_key: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    owner_id: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        if not authoring.can_frame_spawn(context):
            cls.poll_message_set('Switch to Editor View to frame a formation.')
            return False
        return True

    def execute(self, context):
        from ...coordinate_system import CoordinateSystem
        from . import formation_preview, objectives
        try:
            if self.formation_key:
                _, ob, _, row = formation_target(self, context, authoring.data(context))
            else:
                ob = context.active_object
                _, row = entry(context, ob)
            if row is None:
                raise ValueError('This formation is no longer in the selected squad.')
            if ob is None:
                raise ValueError('The formation marker is missing. Reload AI Placements.')
            if row['frame'] >= 0 or ob.nwo.get('scenario_ai_local_frame'):
                matrix, status = formation_preview.preview_pose(context, ob)
                if matrix is None:
                    raise ValueError(status)
            else:
                if ob.name not in context.view_layer.objects or not ob.visible_get():
                    raise ValueError('Show the formation marker and its collection to frame it.')
                matrix = ob.evaluated_get(context.evaluated_depsgraph_get()).matrix_world
            coords = CoordinateSystem.from_scene(context.scene.nwo)
            points = [matrix.translation]
            patterns, _ = formation_preview.prepare(context.scene.nwo_ai_authoring.root)
            pattern = patterns.get(row['fields']['formation'])
            if pattern:
                crosses, guides = formation_preview.geometry(pattern, matrix, coords)
                points.extend(crosses)
                points.extend(guides)
            if not objectives.frame_points(context.screen, points, coords.distance(2., world_units=True)):
                raise ValueError('Open a 3D viewport to frame the formation.')
            if row['frame'] < 0:
                select_marker(context, ob)
            return {'FINISHED'}
        except (ValueError, RuntimeError) as exc:
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}


def draw_squad(layout, owner, squad):
    if squad.get('formations'):
        box = layout.box()
        box.label(text='Spawn Formations')
        for row in squad['formations']:
            line = box.row(align=True)
            focus = line.row(align=True)
            if row['frame'] >= 0:
                inspected = owner.nwo_ai_group.inspected_spawn
                focus.enabled = bool(inspected and inspected.nwo.get(authoring.KEY) == row['key'])
            frame = focus.operator('nwo.frame_ai_formation', text='', icon='VIEWZOOM')
            edit = line.operator('nwo.ai_formation_settings', text=row['fields']['name'] or 'Unnamed Formation',
                                 icon='ORIENTATION_LOCAL' if row['frame'] >= 0 else 'EMPTY_ARROWS')
            duplicate = line.operator('nwo.ai_formation', text='', icon='DUPLICATE')
            delete = line.operator('nwo.ai_formation', text='', icon='TRASH')
            duplicate.action, delete.action = 'DUPLICATE', 'DELETE'
            for op in (frame, edit, duplicate, delete):
                op.squad_key, op.formation_key, op.owner_id = squad['key'], row['key'], str(owner.session_uid)


def register():
    from . import formation_preview
    bpy.utils.register_class(NWO_OT_Formation)
    bpy.utils.register_class(NWO_OT_FormationSettings)
    bpy.utils.register_class(NWO_OT_FrameFormation)
    formation_preview.register()


def unregister():
    from . import formation_preview
    formation_preview.unregister()
    bpy.utils.unregister_class(NWO_OT_FrameFormation)
    bpy.utils.unregister_class(NWO_OT_FormationSettings)
    bpy.utils.unregister_class(NWO_OT_Formation)
