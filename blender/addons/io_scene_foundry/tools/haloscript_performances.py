"""Mantini performance editor and cast controls for Reach scenarios."""
import json
import textwrap
from pathlib import Path

import bpy

from . import mantini_help

from ..mantini import mantini_performances as performances, remote_mantini as runtime
from .. import utils

_syncing = False
_enum_items = {}
_tag_items = {}


def props(context): return context.window_manager.nwo_mantini.performances


def _project():
    from . import haloscript_mantini as ui
    project = ui._project()
    if project.game != 'reach':
        raise ValueError('Scenario performance editing currently requires Reach')
    return project


def document(context):
    p = props(context)
    doc = performances.documents.get(p.document)
    project = _project()
    if doc is None: raise ValueError('Open a scenario in the performance editor first')
    if project is None or Path(project.project_path).resolve() != doc.project: raise ValueError('Project changed; open the scenario again')
    if (doc.tags / p.scenario).resolve() != doc.doc.system_path: raise ValueError('Open the selected scenario before editing or saving it')
    return doc


def extension(target):
    if target in {'SCENARIO', 'COPY'}: return 'scenario'
    if target.removeprefix('PALETTE_') in {'CHARACTER', 'WEAPON', 'VEHICLE'}: return target.removeprefix('PALETTE_').lower()
    return 'sound'


def field_changed(field, context):
    if _syncing: return
    try:
        doc = document(context)
        if field.document != doc.key: raise ValueError('Editor changed; refresh the fields')
        values = dict(TEXT=field.text, REFERENCE=field.text, INT=field.integer, FLOAT=field.real,
                      FLAG=field.enabled, CHOICE=field.choice, VECTOR=tuple(field.vector[:field.components]))
        doc.set(json.loads(field.path), field.index, field.name, field.kind, values[field.kind], field.bit)
        p = props(context)
        field.error = ''
        p.error = '; '.join(item.error for item in p.fields if item.error)
        if field.name in {'name', 'Actor name'} and 0 <= p.index < len(p.items):
            p.items[p.index].name = doc.label(doc.row(json.loads(p.path), p.index), p.index)
        if field.name == 'objective': refresh(context)
    except Exception as exc:
        field.error = str(exc)
        props(context).error = str(exc)


def choices(field, context):
    key = field.options
    if key not in _enum_items:
        _enum_items[key] = [(str(a), str(b), '') for a, b in json.loads(key or '[]')] or [('__NONE__', 'None', '')]
    return _enum_items[key]


class NWO_PerformanceField(bpy.types.PropertyGroup):
    name: bpy.props.StringProperty()
    label: bpy.props.StringProperty()
    kind: bpy.props.StringProperty()
    path: bpy.props.StringProperty()
    document: bpy.props.StringProperty()
    index: bpy.props.IntProperty()
    bit: bpy.props.IntProperty(default=-1)
    components: bpy.props.IntProperty(default=3)
    options: bpy.props.StringProperty(default='[]')
    error: bpy.props.StringProperty()
    text: bpy.props.StringProperty(description='Edit this scenario field in memory; Save Scenario writes the change to disk', update=field_changed)
    integer: bpy.props.IntProperty(description='Integer value for this scenario field; edits are saved with Save Scenario', update=field_changed)
    real: bpy.props.FloatProperty(description='Numeric value for this scenario field; edits are saved with Save Scenario', update=field_changed)
    enabled: bpy.props.BoolProperty(description='Toggle this scenario flag in memory; edits are saved with Save Scenario', update=field_changed)
    vector: bpy.props.FloatVectorProperty(description='Components of this scenario field; edits are saved with Save Scenario', size=4, update=field_changed)
    choice: bpy.props.EnumProperty(description='Choose a value supported by this scenario field; edits are saved with Save Scenario', items=choices, update=field_changed)


class NWO_PerformanceItem(bpy.types.PropertyGroup):
    name: bpy.props.StringProperty()
    count: bpy.props.IntProperty(description='Number of actors in this squad, sharing its start point. One vehicle per squad; the whole preview supports up to 16 actors', )


class NWO_PerformanceCast(bpy.types.PropertyGroup):
    name: bpy.props.StringProperty()
    character: bpy.props.StringProperty(description='Character tag for this squad. Its biped, animation and equipment resources must be available in the loaded map zone', name='Character')
    weapon: bpy.props.StringProperty(description="Optional primary weapon tag; leave empty to use the character's default loadout", name='Weapon')
    vehicle: bpy.props.StringProperty(description='Optional vehicle tag. Mantini creates one vehicle per squad; use vehicle-entry tasks to assign seats', name='Vehicle')
    source_character: bpy.props.StringProperty()
    source_weapon: bpy.props.StringProperty()
    source_vehicle: bpy.props.StringProperty()
    use_scenario: bpy.props.BoolProperty(description='Use an existing scenario squad for this role instead of creating a Mantini preview actor. Place the scenario squad before playback', name='Use Scenario Squad')
    squad: bpy.props.StringProperty(description='Existing named squad in the loaded scenario, separate from Mantini preview squads', name='Scenario Squad')


def selected(self, context):
    if not _syncing and self.document in performances.documents:
        try: refresh(context)
        except Exception as exc: self.error = str(exc)


class NWO_PerformanceEditor(bpy.types.PropertyGroup):
    scenario: bpy.props.StringProperty(description='Scenario whose performance definitions you want to edit. Open it before making changes; Save Scenario writes edits with a backup', name='Scenario')
    document: bpy.props.StringProperty(options={'SKIP_SAVE'})
    path: bpy.props.StringProperty(default='["thespian"]', options={'SKIP_SAVE'})
    index: bpy.props.IntProperty(min=0, update=selected, options={'SKIP_SAVE'})
    items: bpy.props.CollectionProperty(type=NWO_PerformanceItem, options={'SKIP_SAVE'})
    fields: bpy.props.CollectionProperty(type=NWO_PerformanceField, options={'SKIP_SAVE'})
    blocks: bpy.props.CollectionProperty(type=NWO_PerformanceItem, options={'SKIP_SAVE'})
    casts: bpy.props.CollectionProperty(type=NWO_PerformanceCast, options={'SKIP_SAVE'})
    squads: bpy.props.CollectionProperty(type=NWO_PerformanceItem, options={'SKIP_SAVE'})
    cast_index: bpy.props.IntProperty(min=0, options={'SKIP_SAVE'})
    active_performance: bpy.props.IntProperty(min=0, options={'SKIP_SAVE'})
    squad: bpy.props.StringProperty(description='Existing named squad in the loaded scenario, separate from Mantini preview squads', name='Scenario Squad')
    camera: bpy.props.BoolProperty(description='Spawn preview cast at the game camera. When disabled, use role debug spawn points where assigned, otherwise the performance ground XY. Reach assigns roles by character type', name='Spawn Cast at Game Camera', default=True)
    error: bpy.props.StringProperty(options={'SKIP_SAVE'})
    status: bpy.props.StringProperty(options={'SKIP_SAVE'})


def performance_index(context):
    p = props(context)
    path = json.loads(p.path)
    return (path[1] if len(path) > 1 else p.index) if path[0] == 'thespian' else p.active_performance


def refresh(context):
    global _syncing
    p, doc = props(context), document(context)
    path = json.loads(p.path)
    block = doc.block(path)
    _syncing = True
    try:
        p.index = min(p.index, max(0, len(block) - 1))
        if path[0] == 'thespian': p.active_performance = path[1] if len(path) > 1 else p.index
        p.items.clear()
        p.fields.clear()
        p.blocks.clear()
        for index, row in enumerate(block): p.items.add().name = doc.label(row, index)
        if not len(block): return
        fields, blocks = doc.fields(path, p.index)
        for info in fields:
            field = p.fields.add()
            field.name, field.label, field.kind = info['name'], info['label'], info['kind']
            field.path, field.index, field.document = p.path, p.index, doc.key
            field.bit = info.get('bit', -1)
            value = info['value']
            if field.kind in {'TEXT', 'REFERENCE'}: field.text = value
            elif field.kind == 'INT': field.integer = value
            elif field.kind == 'FLOAT': field.real = value
            elif field.kind == 'FLAG': field.enabled = value
            elif field.kind == 'VECTOR':
                field.components = len(value)
                field.vector = (*value, *([0] * (4 - len(value))))
            elif field.kind == 'CHOICE':
                field.options = json.dumps(info['choices'])
                field.choice = value
        for name, count in blocks:
            row = p.blocks.add()
            row.name, row.count = name, count
        p.error = ''
    finally: _syncing = False


def refresh_cast(context):
    p, doc = props(context), document(context)
    old = {row.name: {name: getattr(row, name) for name in ('character', 'weapon', 'vehicle', 'source_character', 'source_weapon', 'source_vehicle', 'use_scenario', 'squad')} for row in p.casts}
    p.casts.clear()
    for role in doc.roles(performance_index(context)):
        row = p.casts.add()
        row.name = role['name']
        previous = old.get(row.name, {})
        for key in ('character', 'weapon', 'vehicle'):
            source = role[key]
            value = previous.get(key, source)
            if value == previous.get('source_' + key, source): value = source
            setattr(row, key, value)
            setattr(row, 'source_' + key, source)
        row.use_scenario, row.squad = previous.get('use_scenario', False), previous.get('squad', '')
    p.squads.clear()
    for row in doc.doc.block(doc.doc.tag.root(), 'squads'):
        name = str(doc.doc.value(row, 'name') or '')
        if name: p.squads.add().name = name


def plan(context):
    p, doc = props(context), document(context)
    roles = doc.roles(performance_index(context))
    if tuple(role['name'] for role in roles) != tuple(row.name for row in p.casts):
        raise ValueError('Refresh Cast after changing the performance or its roles')
    own = [row for row in p.casts if not row.use_scenario]
    if not own: raise ValueError('Use Activate Existing Cast for a performance using only scenario actors')
    if len(own) > 16: raise ValueError('Preview casting supports up to 16 created actors; bind other roles to scenario squads')
    perf = doc.block(['thespian'])[performance_index(context)]
    position = doc.doc.value(perf, 'position')
    facing = doc.doc.value(perf, 'template facing')
    def origin(row):
        role = next(role for role in roles if role['name'] == row.name)
        return runtime.Point(position.x, position.y, facing.yaw, facing.pitch, from_camera=p.camera,
                             scenario_reference=role['spawn_point'] if not p.camera else '', z=position.z, use_xyz=not p.camera)
    first = own[0]
    spec = runtime.PreviewSpec(first.character, first.weapon, origin=origin(first), vehicle=first.vehicle,
        squads=tuple(runtime.SquadSpec('performance_role_' + str(index), row.character, row.weapon, vehicle=row.vehicle, origin=origin(row))
                     for index, row in enumerate(own[1:])))
    names = tuple(dict.fromkeys(row.squad for row in p.casts if row.use_scenario))
    if any(not name or name not in p.squads for name in names): raise ValueError('Choose valid scenario squads for the existing cast')
    return spec, names


class NWO_OT_PerformanceEdit(bpy.types.Operator):
    bl_idname = 'nwo.mantini_performance_edit'
    description = classmethod(mantini_help.operator_description)
    bl_label = 'Edit Scenario Performance'
    bl_options = {'INTERNAL'}
    action: bpy.props.EnumProperty(items=[(name, name.title(), '') for name in
        ('OPEN', 'DISCARD', 'BACK', 'HOME', 'POINTS', 'REFRESH', 'ADD', 'DUPLICATE', 'DELETE', 'UP', 'DOWN', 'SAVE', 'CAST', 'PREVIEW', 'PLAY', 'STOP', 'ACTIVATE', 'STOP_SELECTED', 'SPAWN_SQUAD', 'ERASE_SQUAD', 'LOAD_MAP', 'RECOMPILE')])
    block: bpy.props.StringProperty()

    def execute(self, context):
        from . import haloscript_mantini as ui, haloscript
        global _syncing
        p = props(context)
        try:
            if self.action in {'OPEN', 'DISCARD'}:
                old = performances.documents.get(p.document)
                if old is not None and old.dirty and self.action != 'DISCARD':
                    raise ValueError('Save Scenario or use Discard Changes before reopening')
                new = performances.Document(_project().project_path, p.scenario)
                if old is not None:
                    old.close()
                    performances.documents.pop(old.key, None)
                _syncing = True
                p.document, p.path, p.index = new.key, '["thespian"]', 0
                _syncing = False
                refresh(context)
                if p.items: refresh_cast(context)
                p.status = 'Scenario opened. Edits remain in memory until Save Scenario.'
                return {'FINISHED'}
            doc = document(context)
            path = json.loads(p.path)
            if self.action == 'SAVE':
                if any(field.error for field in p.fields): raise ValueError('Refresh Fields or correct the invalid edit before saving')
                backup = doc.save()
                p.status = 'Scenario saved; reload the map before playback. Backup: ' + backup
            elif self.action == 'CAST': refresh_cast(context)
            elif self.action in {'HOME', 'POINTS'}:
                _syncing = True
                if self.action == 'HOME':
                    p.path, p.index = '["thespian"]', p.active_performance
                else:
                    rows = doc.doc.block(doc.doc.tag.root(), 'scripting data')
                    if not len(rows):
                        rows.add()
                        doc.changed()
                    p.path, p.index = '["scripting data",0,"point sets"]', 0
                _syncing = False
                refresh(context)
            elif self.action == 'BACK':
                _syncing = True
                if len(path) <= 1: raise ValueError('Already at the performance list')
                if path[0] == 'scripting data' and len(path) == 3:
                    p.path, p.index = '["thespian"]', p.active_performance
                else:
                    p.index = path[-2]
                    p.path = json.dumps(path[:-2])
                _syncing = False
                refresh(context)
            elif self.block:
                _syncing = True
                p.path, p.index = json.dumps([*path, p.index, self.block]), 0
                _syncing = False
                refresh(context)
            elif self.action == 'REFRESH': refresh(context)
            elif self.action in {'ADD', 'DUPLICATE', 'DELETE', 'UP', 'DOWN'}:
                index = doc.edit(path, p.index, self.action)
                _syncing = True
                p.index = index
                _syncing = False
                refresh(context)
            elif self.action in {'PREVIEW', 'PLAY', 'STOP', 'ACTIVATE', 'STOP_SELECTED', 'SPAWN_SQUAD', 'ERASE_SQUAD', 'LOAD_MAP', 'RECOMPILE'}:
                session = ui._session(context)
                if haloscript._busy(session.pid): raise ValueError('Stop the current operation before controlling a performance')
                if self.action == 'LOAD_MAP':
                    if doc.dirty: raise ValueError('Save the scenario before loading the edited map')
                    future = runtime.control(session, 'LOAD_MAP', scenario=doc.scenario)
                elif self.action == 'RECOMPILE':
                    if doc.dirty: raise ValueError('Save and load the scenario before recompiling scripts')
                    future = session.submit('(script_recompile)', timeout=30)
                elif self.action == 'PREVIEW':
                    spec, _ = plan(context)
                    future = runtime.start(session, 'CREATE', spec=spec, owner=doc.owner)
                    doc.cast_spec = spec
                elif self.action == 'PLAY':
                    if doc.dirty: raise ValueError('Save the scenario and reload the map before playing edited definitions')
                    spec, names = plan(context)
                    if spec != doc.cast_spec: raise ValueError('Create the preview cast after changing its setup')
                    future = runtime.start(session, 'PERFORMANCE_PLAY', owner=doc.owner,
                        performance=doc.performance_names()[performance_index(context)], scenario_cast=names)
                elif self.action == 'STOP':
                    future = runtime.start(session, 'PERFORMANCE_STOP', owner=doc.owner)
                else:
                    from ..game.reach_model import quote
                    if self.action in {'ACTIVATE', 'STOP_SELECTED'}:
                        if doc.dirty: raise ValueError('Save the scenario and reload the map first')
                        function = 'thespian_performance_activate' if self.action == 'ACTIVATE' else 'thespian_performance_kill_by_name'
                        expression = f'({function} {quote(doc.performance_names()[performance_index(context)])})'
                    else:
                        if not p.squad or p.squad not in p.squads: raise ValueError('Select a scenario squad')
                        expression = f'({"ai_place" if self.action == "SPAWN_SQUAD" else "ai_erase"} {quote(p.squad)})'
                    future = session.submit(expression)
                return ui.track(context, session, future)
            p.error = ''
        except Exception as exc:
            _syncing = False
            p.error = str(exc)
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_PerformanceBrowse(bpy.types.Operator):
    bl_idname = 'nwo.mantini_performance_browse'
    description = classmethod(mantini_help.operator_description)
    bl_label = 'Choose Performance Tag'
    bl_options = {'INTERNAL'}
    target: bpy.props.StringProperty(default='SCENARIO')
    field_index: bpy.props.IntProperty(default=-1)
    filepath: bpy.props.StringProperty(description='File to load or save for this operation', subtype='FILE_PATH')
    filter_glob: bpy.props.StringProperty(options={'HIDDEN'})
    captured_document: bpy.props.StringProperty(options={'HIDDEN'})
    captured_revision: bpy.props.IntProperty()
    captured_target: bpy.props.StringProperty(options={'HIDDEN'})
    project: bpy.props.StringProperty(options={'HIDDEN'})

    def invoke(self, context, event):
        self.project = str(Path(utils.get_project().project_path).resolve())
        self.filepath = str(Path(self.project) / 'tags') + '\\'
        self.filter_glob = '*.' + extension(self.target)
        if self.target != 'SCENARIO':
            doc = document(context)
            self.captured_document, self.captured_revision = doc.key, doc.revision
            self.captured_target = capture_target(context, self.target, self.field_index)
            if self.target == 'COPY': self.filepath = str(doc.doc.system_path.with_stem(doc.doc.system_path.stem + '_mantini'))
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        try:
            p = props(context)
            project = str(Path(utils.get_project().project_path).resolve())
            if self.project and self.project != project: raise ValueError('Project changed; reopen the picker')
            path = runtime.tag_path(Path(project) / 'tags', self.filepath, extension(self.target)) if self.target != 'COPY' else self.filepath
            if self.target == 'SCENARIO': p.scenario = path
            else:
                doc = document(context)
                if self.captured_document and (doc.key != self.captured_document or doc.revision != self.captured_revision):
                    raise ValueError('Performance changed; reopen the picker')
                if self.captured_target and self.captured_target != capture_target(context, self.target, self.field_index):
                    raise ValueError('Editor selection changed; reopen the picker')
                if self.target == 'COPY':
                    if any(field.error for field in p.fields): raise ValueError('Refresh Fields or correct the invalid edit before saving')
                    p.status = 'Scenario copy saved: ' + doc.save(path)
                    return {'FINISHED'}
                if self.target.startswith('PALETTE_'):
                    field = p.fields[self.field_index]
                    doc.palette_tag(json.loads(field.path), field.index, field.name, path)
                    refresh(context)
                elif self.target in {'CHARACTER', 'WEAPON', 'VEHICLE'}:
                    setattr(p.casts[self.field_index], self.target.lower(), path)
                else: p.fields[self.field_index].text = path
        except Exception as exc:
            props(context).error = str(exc)
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


def capture_target(context, target, index):
    p = props(context)
    if target in {'CHARACTER', 'WEAPON', 'VEHICLE'}: return p.casts[index].name
    if target == 'REFERENCE' or target.startswith('PALETTE_'):
        row = p.fields[index]
        return json.dumps([row.document, row.path, row.index, row.name])
    return ''


class NWO_OT_PerformanceTagSearch(bpy.types.Operator):
    bl_idname = 'nwo.mantini_performance_tag_search'
    bl_label = 'Search Performance Tags'
    bl_description = 'Search tags matching this performance field'
    bl_property = 'tag_list'
    bl_options = {'INTERNAL'}
    target: bpy.props.StringProperty(default='SCENARIO')
    field_index: bpy.props.IntProperty(default=-1)
    filepath: bpy.props.StringProperty(description='File to load or save for this operation', )
    captured_document: bpy.props.StringProperty(options={'HIDDEN'})
    captured_revision: bpy.props.IntProperty()
    captured_target: bpy.props.StringProperty(options={'HIDDEN'})
    project: bpy.props.StringProperty(options={'HIDDEN'})

    def items(self, context):
        project = self.project or str(Path(utils.get_project().project_path).resolve())
        suffix = '.' + extension(self.target)
        key = project, suffix
        if key not in _tag_items:
            from .get_tag_list import walk_tags_dir
            _tag_items[key] = [(path, path, '') for path in walk_tags_dir(str(Path(project) / 'tags'), (suffix,))]
        return _tag_items[key]

    tag_list: bpy.props.EnumProperty(items=items)

    def invoke(self, context, event):
        self.project = str(Path(utils.get_project().project_path).resolve())
        _tag_items.pop((self.project, '.' + extension(self.target)), None)
        if self.target != 'SCENARIO':
            doc = document(context)
            self.captured_document, self.captured_revision = doc.key, doc.revision
            self.captured_target = capture_target(context, self.target, self.field_index)
        context.window_manager.invoke_search_popup(self)
        return {'FINISHED'}

    def execute(self, context):
        self.filepath = self.tag_list
        return NWO_OT_PerformanceBrowse.execute(self, context)


def tag_buttons(row, target='SCENARIO', index=-1):
    for name, icon in (('nwo.mantini_performance_tag_search', 'VIEWZOOM'), ('nwo.mantini_performance_browse', 'FILE_FOLDER')):
        op = row.operator(name, text='', icon=icon)
        op.target, op.field_index = target, index


def draw(layout, context, connected):
    project = utils.get_project()
    if project is None or project.game != 'reach':
        layout.label(text='Scenario performance editing requires Reach', icon='INFO')
        return
    p = props(context)
    box = layout.box()
    row = box.row(align=True)
    row.prop(p, 'scenario')
    tag_buttons(row)
    box.operator('nwo.mantini_performance_edit', text='Open / Reload Performances', icon='FILE_REFRESH').action = 'OPEN'
    doc = performances.documents.get(p.document)
    if doc is None:
        if p.error:
            for line in textwrap.wrap(p.error, 48): box.label(text=line, icon='ERROR')
        return
    if doc.dirty: box.operator('nwo.mantini_performance_edit', text='Discard Changes').action = 'DISCARD'
    if utils.get_project() is None or Path(utils.get_project().project_path).resolve() != doc.project:
        box.label(text='Open the scenario for the selected project')
        return
    if (doc.tags / p.scenario).resolve() != doc.doc.system_path:
        box.label(text='Open the selected scenario to switch editors')
        return
    path = json.loads(p.path)
    row = box.row(align=True)
    if len(path) > (3 if path[0] == 'scripting data' else 1): row.operator('nwo.mantini_performance_edit', text='Back', icon='BACK').action = 'BACK'
    if path != ['thespian']: row.operator('nwo.mantini_performance_edit', text='Performances').action = 'HOME'
    row.label(text=' / '.join(str(part) for part in path if isinstance(part, str)))
    box.operator('nwo.mantini_performance_edit', text='Edit Map Point Sets').action = 'POINTS'
    box.template_list('UI_UL_list', 'mantini_performances', p, 'items', p, 'index', rows=4)
    row = box.row(align=True)
    for action, label in (('ADD', 'Add'), ('DUPLICATE', 'Copy'), ('DELETE', 'Delete')):
        row.operator('nwo.mantini_performance_edit', text=label).action = action
    if len(path) > 1:
        for action, icon in (('UP', 'TRIA_UP'), ('DOWN', 'TRIA_DOWN')):
            row.operator('nwo.mantini_performance_edit', text='', icon=icon).action = action
    for index, field in enumerate(p.fields):
        row = box.row(align=True)
        if field.kind == 'VECTOR':
            row.label(text=field.label)
            for component in range(field.components): row.prop(field, 'vector', index=component, text='')
            if path[-1] == 'points' and field.name.casefold() == 'position' and field.components == 3:
                from . import haloscript_mantini_spatial as spatial
                picking = box.row(align=True)
                spatial.viewport_button(picking, 'PERFORMANCE')
                spatial.pick_button(picking, 'PERFORMANCE')
        else:
            key = {'TEXT': 'text', 'REFERENCE': 'text', 'INT': 'integer', 'FLOAT': 'real', 'FLAG': 'enabled', 'CHOICE': 'choice'}[field.kind]
            row.prop(field, key, text=field.label)
            if field.kind == 'REFERENCE':
                tag_buttons(row, 'REFERENCE', index)
            elif field.kind == 'CHOICE' and len(path) == 3 and path[-1] == 'Actors' and field.name in {'Actor type', 'Weapon type', 'Vehicle type'}:
                target = {'Actor type': 'CHARACTER', 'Weapon type': 'WEAPON', 'Vehicle type': 'VEHICLE'}[field.name]
                tag_buttons(row, 'PALETTE_' + target, index)
    for block in p.blocks:
        op = box.operator('nwo.mantini_performance_edit', text=f'{block.name} ({block.count})', icon='DISCLOSURE_TRI_RIGHT')
        op.action, op.block = 'REFRESH', block.name
    row = box.row(align=True)
    row.operator('nwo.mantini_performance_edit', text='Refresh Fields').action = 'REFRESH'
    row.operator('nwo.mantini_performance_edit', text='Save Scenario' + (' *' if doc.dirty else ''), icon='FILE_TICK').action = 'SAVE'
    box.operator('nwo.mantini_performance_browse', text='Save Scenario Copy').target = 'COPY'
    if p.error:
        for line in textwrap.wrap(p.error, 48): box.label(text=line, icon='ERROR')
    if p.status:
        for line in textwrap.wrap(p.status, 48): box.label(text=line)
    row = box.row(align=True)
    row.enabled = connected
    row.operator('nwo.mantini_performance_edit', text='Load Saved Scenario').action = 'LOAD_MAP'
    row.operator('nwo.mantini_performance_edit', text='Recompile Scripts').action = 'RECOMPILE'
    if not doc.performance_names(): return
    casting = box.box()
    casting.label(text='Performance Cast')
    casting.operator('nwo.mantini_performance_edit', text='Read / Refresh Cast').action = 'CAST'
    casting.template_list('UI_UL_list', 'mantini_performance_cast', p, 'casts', p, 'cast_index', rows=3)
    if 0 <= p.cast_index < len(p.casts):
        role = p.casts[p.cast_index]
        casting.prop(role, 'use_scenario')
        if role.use_scenario: casting.prop_search(role, 'squad', p, 'squads')
        else:
            for key in ('character', 'weapon', 'vehicle'):
                row = casting.row(align=True)
                row.prop(role, key)
                tag_buttons(row, key.upper(), p.cast_index)
    casting.prop(p, 'camera')
    row = casting.row(align=True)
    row.enabled = connected
    row.operator('nwo.mantini_performance_edit', text='Create Preview Cast').action = 'PREVIEW'
    row.operator('nwo.mantini_performance_edit', text='Play Performance', icon='PLAY').action = 'PLAY'
    row = casting.row(align=True)
    row.enabled = connected
    row.operator('nwo.mantini_performance_edit', text='Stop Preview Performance').action = 'STOP'
    row.operator('nwo.mantini_performance_edit', text='Activate Existing Cast').action = 'ACTIVATE'
    row = casting.row()
    row.enabled = connected
    row.operator('nwo.mantini_performance_edit', text='Stop Selected Performance by Name').action = 'STOP_SELECTED'
    casting.prop_search(p, 'squad', p, 'squads')
    row = casting.row(align=True)
    row.enabled = connected
    row.operator('nwo.mantini_performance_edit', text='Spawn Selected Squad').action = 'SPAWN_SQUAD'
    row.operator('nwo.mantini_performance_edit', text='Erase Selected Squad').action = 'ERASE_SQUAD'


property_classes = (NWO_PerformanceField, NWO_PerformanceItem, NWO_PerformanceCast, NWO_PerformanceEditor)
operator_classes = (NWO_OT_PerformanceEdit, NWO_OT_PerformanceBrowse, NWO_OT_PerformanceTagSearch)
