"""Personal/shared Bonobo libraries, XML bundle export and settings import."""
from dataclasses import fields
from pathlib import Path

import bpy

from . import mantini_help

from ..mantini import mantini_exchange as exchange, mantini_settings, mantini_library, mantini_tasks, mantini_spatial, remote_mantini

KINDS = (('TASKS', 'Task Sets', ''), ('POINTS', 'Point Sets', ''), ('SQUADS', 'Squads', ''))


def state(context):
    from . import haloscript_mantini as ui
    project = str(Path(ui._project().project_path).resolve())
    return ui._props(context), project


def editable(context):
    from . import haloscript, haloscript_mantini as ui
    try:
        session = haloscript._selected(context)
    except (OSError, ValueError):
        session = None  # Library editing is available without a running tool.
    if session and ui.busy(session.pid): raise ValueError('Stop Mantini playback before changing its libraries or settings')


def refresh(context):
    props, project = state(context)
    p = props.exchange
    entries, errors = exchange.catalog(project, p.kind)
    p.entries.clear()
    for entry in entries:
        row = p.entries.add()
        row.name, row.path, row.scope = entry.name, str(entry.path), entry.scope
    p.project, p.list_kind, p.index = project, p.kind, 0
    p.status = f'{len(entries)} files' + (f'; {len(errors)} unreadable: {errors[0]}' if errors else '')


def selected(context):
    props, project = state(context)
    p = props.exchange
    if p.project != project or p.list_kind != p.kind or not 0 <= p.index < len(p.entries): raise ValueError('Refresh the Bonobo library first')
    row = p.entries[p.index]
    return exchange.Entry(p.kind, row.scope, row.name, Path(row.path))


def editor_files(context, kind):
    from . import haloscript_mantini as ui
    props, project = state(context)
    if kind == 'TASKS':
        item = ui._task_set(props)
        def graph(task):
            character = props.character if task.target == 'User Squad' else next((props.character if s.inherit_user else s.character for s in item.squads if s.name == task.target), '')
            return remote_mantini.read_character(Path(project) / 'tags', character, game=ui._project().game).graph
        return exchange.bundle(item, graph)
    squads = tuple(mantini_tasks.Squad(**{f.name: getattr(p, f.name) for f in fields(mantini_tasks.Squad)})
                   for p in props.squads)
    if kind == 'POINTS':
        if not 0 <= props.point_index < len(props.task_points): raise ValueError('Select a task point to export its set')
        name = props.task_points[props.point_index].name.partition('/')[0]
        rows = tuple(mantini_tasks.NamedPoint(**{f.name: getattr(p, f.name) for f in fields(mantini_tasks.NamedPoint)})
                     for p in props.task_points if p.name.startswith(name + '/'))
        from ..mantini.mantini_pose import preview_reference
        files = exchange.squad_files(squads, {preview_reference(row) for row in rows})
        files['point_sets/' + exchange.filename(name)] = exchange.point_xml(name, rows)
        return files
    if not 0 <= props.squad_index < len(props.squads): raise ValueError('Select a squad to export')
    return exchange.squad_files(squads, {props.squads[props.squad_index].name})


class NWO_MantiniLibraryEntry(bpy.types.PropertyGroup):
    name: bpy.props.StringProperty()
    path: bpy.props.StringProperty()
    scope: bpy.props.StringProperty()


class NWO_MantiniExchange(bpy.types.PropertyGroup):
    show: bpy.props.BoolProperty(description='Expand Bonobo library browsing, XML exchange and settings import', name='Bonobo Libraries & Settings')
    kind: bpy.props.EnumProperty(description='Choose task sets, point sets or squads to browse in personal and shared Bonobo libraries', name='Library', items=KINDS)
    entries: bpy.props.CollectionProperty(type=NWO_MantiniLibraryEntry, options={'SKIP_SAVE'})
    index: bpy.props.IntProperty(min=0)
    project: bpy.props.StringProperty(options={'SKIP_SAVE'})
    list_kind: bpy.props.StringProperty(options={'SKIP_SAVE'})
    status: bpy.props.StringProperty(options={'SKIP_SAVE'})


class NWO_UL_MantiniLibrary(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index=0, flt_flag=0):
        layout.label(text=item.name, icon='WORLD' if item.scope == 'SHARED' else 'USER')
        layout.label(text=item.scope.title())


class NWO_OT_MantiniLibraryAction(bpy.types.Operator):
    bl_idname = 'nwo.mantini_bonobo_library'
    description = classmethod(mantini_help.operator_description)
    bl_label = 'Bonobo Library'
    bl_options = {'INTERNAL'}
    action: bpy.props.EnumProperty(items=(('REFRESH', 'Refresh', ''), ('LOAD', 'Load Selected', '')))
    replace_existing: bpy.props.BoolProperty(description='Replace definitions with matching names; leave off to preserve existing editor entries', name='Replace Matching Definitions', default=False)

    def invoke(self, context, event):
        if self.action == 'LOAD': return context.window_manager.invoke_props_dialog(self, width=400)
        return self.execute(context)

    def draw(self, context):
        self.layout.label(text='Load the selected file into the Mantini editor.')
        self.layout.label(text='Task sets replace the current task editor.')
        if state(context)[0].exchange.kind != 'TASKS': self.layout.prop(self, 'replace_existing')

    def execute(self, context):
        from . import haloscript_mantini as ui
        try:
            if self.action == 'REFRESH': refresh(context)
            else:
                editable(context)
                props, project = state(context)
                entry = selected(context)
                if entry.kind == 'TASKS': ui._load_task_set(props, mantini_tasks.read(entry.path), project)
                else:
                    definitions = mantini_library.read(entry.path, entry.kind)
                    parents = exchange.reference_squads(entry.path, definitions)
                    collection = props.task_points if entry.kind == 'POINTS' else props.squads
                    if len(collection) + sum(collection.get(d.name) is None for d in definitions) > (512 if entry.kind == 'POINTS' else 128): raise ValueError('Library exceeds editor limit')
                    incoming = {d.name for d in parents} | ({d.name for d in definitions} if entry.kind == 'SQUADS' else set())
                    if len(props.squads) + sum(props.squads.get(name) is None for name in incoming) > 128: raise ValueError('Reference squads exceed editor limit')
                    for destination, rows in ((collection, definitions), (props.squads, parents)):
                        for definition in rows:
                            row = destination.get(definition.name)
                            if row is not None and not self.replace_existing: continue
                            if row is None: row = destination.add()
                            for field in fields(definition): setattr(row, field.name, getattr(definition, field.name))
                self.report({'INFO'}, f'Loaded {entry.name}')
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_MantiniXMLWrite(bpy.types.Operator):
    bl_idname = 'nwo.mantini_xml_write'
    description = classmethod(mantini_help.operator_description)
    bl_label = 'Write Bonobo XML'
    bl_options = {'INTERNAL'}
    action: bpy.props.EnumProperty(items=(('PERSONAL', 'Save Personal XML', ''), ('EXPORT', 'Export XML Bundle', ''),
        ('PUBLISH', 'Publish', ''), ('UNPUBLISH', 'Unpublish', '')))
    directory: bpy.props.StringProperty(description='Destination folder for the exported XML bundle and referenced resources', name='Export Folder', subtype='DIR_PATH')
    filter_folder: bpy.props.BoolProperty(default=True, options={'HIDDEN'})
    replace_existing: bpy.props.BoolProperty(name='Replace Matching Files', default=False,
        description='Back up and replace different files with matching names, including referenced resources')
    captured_project: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    captured_kind: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    def prepare(self, context):
        editable(context)
        props, project = state(context)
        self.captured_project, self.captured_kind = project, props.exchange.kind
        self._source = None
        self._expected = None
        if self.action in {'PUBLISH', 'UNPUBLISH'}:
            entry = selected(context)
            self._source, self._expected = entry.path, exchange.read_bytes(entry.path)
            self._base, self._files = exchange.transfer(project, entry, 'SHARED' if self.action == 'PUBLISH' else 'PERSONAL')
            if self._files[exchange.KINDS[entry.kind][0] + '/' + exchange.filename(entry.name)] != self._expected:
                raise ValueError('Source changed; refresh and try again')
        else:
            self._files = editor_files(context, self.captured_kind)
            self._base = dict(exchange.roots(project))['PERSONAL']

    def invoke(self, context, event):
        try:
            self.prepare(context)
            if self.action == 'EXPORT':
                self.directory = str(Path(self.captured_project) / 'user/all/mantini/foundry/exports') + '\\'
                context.window_manager.fileselect_add(self)
                return {'RUNNING_MODAL'}
            return context.window_manager.invoke_props_dialog(self, width=560)
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

    def draw(self, context):
        layout = self.layout
        layout.prop(self, 'replace_existing')
        files = getattr(self, '_files', {})
        layout.label(text=f'{len(files)} XML files, including referenced point sets and squads')
        if self.action != 'EXPORT': layout.label(text=str(getattr(self, '_base', '')))
        for name in list(files)[:8]: layout.label(text=name)
        if len(files) > 8: layout.label(text=f'And {len(files) - 8} more files')
        if self.action in {'PUBLISH', 'UNPUBLISH'}:
            layout.label(text='Move the selected saved file; keep source dependencies.')
            layout.label(text='Unsaved editor changes are not included.')
        else:
            layout.label(text='Bonobo ignores Foundry-only playback options.')
        layout.label(text='Object-relative coordinates in XML require Foundry.')
        layout.label(text='Changed files are backed up; source control is manual.')

    def execute(self, context):
        try:
            editable(context)
            props, project = state(context)
            if self.captured_project and project != self.captured_project: raise ValueError('Project changed; reopen this action')
            if not hasattr(self, '_files'): self.prepare(context)
            base = Path(bpy.path.abspath(self.directory)) if self.action == 'EXPORT' else self._base
            if self.action == 'EXPORT' and not self.directory: raise ValueError('Choose an export folder')
            backup = exchange.write_files(base, self._files, overwrite=self.replace_existing, remove=self._source, expected=self._expected)
            refresh(context)
            props.catalog_project = ''  # The main preset list also needs refreshing.
            message = f'{len(self._files)} XML files written to {base}'
            if backup: message += f'; backup: {backup}'
            props.exchange.status = message
            self.report({'INFO'}, message)
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_MantiniSettingsImport(bpy.types.Operator):
    bl_idname = 'nwo.mantini_settings_import'
    description = classmethod(mantini_help.operator_description)
    bl_label = 'Import Mantini Settings'
    bl_options = {'INTERNAL'}
    filepath: bpy.props.StringProperty(description='File to load or save for this operation', subtype='FILE_PATH')
    filter_glob: bpy.props.StringProperty(default='*.dat;*.xml', options={'HIDDEN'})
    captured_project: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    import_selections: bpy.props.BoolProperty(name='Character, Weapons & Vehicle', default=True)
    import_origins: bpy.props.BoolProperty(name='Map Origin Profiles', default=True)
    replace_origins: bpy.props.BoolProperty(name='Replace Existing Map Origins', default=False)
    import_view: bpy.props.BoolProperty(name='Mantini2 Camera, Action & Scenario', default=False,
        description='Set editor selections only; importing a scenario disables Follow Loaded Map until re-enabled')

    def invoke(self, context, event):
        try:
            editable(context)
            _, self.captured_project = state(context)
            self.filepath = str(Path(self.captured_project) / 'prefs/Foundation/Bonobo.Plugins.Mantini.MantiniPlugin.dat')
            context.window_manager.fileselect_add(self)
            return {'RUNNING_MODAL'}
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

    def draw(self, context):
        for name in ('import_selections', 'import_origins', 'replace_origins', 'import_view'): self.layout.prop(self, name)
        self.layout.label(text='Import selections only; no map or game commands run.')

    def execute(self, context):
        from . import haloscript_mantini_spatial as spatial_ui
        try:
            editable(context)
            props, project = state(context)
            if self.captured_project and project != self.captured_project: raise ValueError('Project changed; reopen settings import')
            settings = mantini_settings.read(self.filepath)
            selections = mantini_settings.selections_for_project(settings, project) if self.import_selections else {}
            scenario = mantini_spatial.scenario_key(settings.scenario) if self.import_view else ''
            origins_before = mantini_spatial.profiles(project) if self.import_origins else {}
            count = mantini_settings.merge_origins(project, settings.origins, overwrite=self.replace_origins) if self.import_origins else 0
            for key, value in selections.items(): setattr(props, key, value)
            if selections:
                props.loaded_character = props.loaded_project = props.graph = ''
                for name in ('animations', 'variants', 'blend_screens', 'stances'): getattr(props, name).clear()
            if self.import_view:
                if settings.camera: props.camera = settings.camera
                if settings.action: props.action = settings.action
                if scenario:
                    props.auto_map = False
                    props.spatial.scenario = scenario
            current = props.spatial.scenario.replace('\\', '/').casefold().removesuffix('.scenario')
            current_changed = count and current in settings.origins and (self.replace_origins or current not in origins_before)
            if current_changed or scenario:
                props.spatial.scope = ''
                spatial_ui.sync(context)
            message = f'Imported {len(selections)} selections and {count} map origins'
            if settings.notes: message += '. ' + ' '.join(settings.notes)
            props.exchange.status = message
            self.report({'INFO'}, message)
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


def draw(layout, context, busy, *, expanded=False):
    from . import haloscript_mantini as ui
    props, project = state(context)
    p = props.exchange
    box = layout.box()
    if not expanded:
        box.prop(p, 'show', icon='TRIA_DOWN' if p.show else 'TRIA_RIGHT', emboss=False)
        if not p.show: return
    body = box.column()
    body.enabled = not busy
    row = body.row(align=True)
    row.prop(p, 'kind', text='')
    row.operator('nwo.mantini_bonobo_library', text='', icon='FILE_REFRESH').action = 'REFRESH'
    valid = p.project == project and p.list_kind == p.kind
    if valid:
        body.template_list('NWO_UL_MantiniLibrary', '', p, 'entries', p, 'index', rows=4)
        entry = p.entries[p.index] if 0 <= p.index < len(p.entries) else None
        row = body.row(align=True)
        row.enabled = entry is not None
        row.operator('nwo.mantini_bonobo_library', text='Load Selected').action = 'LOAD'
        if entry and entry.scope in {'PERSONAL', 'SHARED'}:
            row.operator('nwo.mantini_xml_write', text='Publish' if entry.scope == 'PERSONAL' else 'Unpublish').action = 'PUBLISH' if entry.scope == 'PERSONAL' else 'UNPUBLISH'
    else: body.label(text='Refresh to list this library.')
    body.label(text='Current task set' if p.kind == 'TASKS' else 'Selected task point’s set' if p.kind == 'POINTS' else 'Selected squad')
    row = body.row(align=True)
    row.operator('nwo.mantini_xml_write', text='Save Personal XML').action = 'PERSONAL'
    row.operator('nwo.mantini_xml_write', text='Export XML…').action = 'EXPORT'
    body.operator('nwo.mantini_settings_import', text='Import Settings…', icon='IMPORT')
    if p.status: ui._text(body, p.status)


property_classes = (NWO_MantiniLibraryEntry, NWO_MantiniExchange)
operator_classes = (NWO_UL_MantiniLibrary, NWO_OT_MantiniLibraryAction, NWO_OT_MantiniXMLWrite, NWO_OT_MantiniSettingsImport)
