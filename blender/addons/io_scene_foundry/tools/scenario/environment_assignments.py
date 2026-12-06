"""Preset usage navigation and undoable assignment batches."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from textwrap import wrap
import json

import bpy

from . import environment
from ...tags import scenario_environment_assignments as assignments
from ...tags import scenario_clusters as tags, scenario_cluster_reconcile as reconcile
from ...tags import scenario_environment_references as references, scenario_environment_removal as removal

_usage_key = None
_enum_key, _enum_items = None, ()
_pending = _navigation = None


def current(context):
    from . import clusters
    state = clusters.browser(context)
    if state is None or not environment.editable(context):
        raise ValueError('Load the scenario’s cluster data first')
    return state, context.scene.nwo_cluster_draft


def snapshot(draft):
    from . import clusters
    return environment.tags.overlay(environment.model(draft), clusters.snapshot(draft))


def identity(scene):
    draft = scene.nwo_cluster_draft
    return scene.as_pointer(), draft.root, draft.source, draft.revision, draft.token


def selected(context):
    state, draft = current(context)
    if not 0 <= state.environment_active < len(draft.presets):
        raise ValueError('Select an environment preset')
    row = draft.presets[state.environment_active]
    if row.category != state.environment_category:
        raise ValueError('Select a preset from this category')
    return row


class NWO_EnvironmentUse(bpy.types.PropertyGroup):
    volume: bpy.props.StringProperty()
    acoustic: bpy.props.StringProperty()
    bsp: bpy.props.StringProperty()
    cluster: bpy.props.IntProperty(default=-1)
    inherited: bpy.props.BoolProperty()


class NWO_UL_EnvironmentUses(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        layout.label(text=item.name, icon='LINKED' if item.inherited else 'MESH_DATA')
        if item.bsp:
            op = layout.operator('nwo.environment_show_use', text='', icon='RESTRICT_SELECT_OFF')
            op.bsp, op.cluster = item.bsp, item.cluster
        elif item.acoustic:
            op=layout.operator('nwo.acoustic_object',text='',icon='RESTRICT_SELECT_OFF')
            op.action='SELECT';op.identity=item.acoustic
        elif item.volume:
            op=layout.operator('nwo.environment_volume',text='',icon='RESTRICT_SELECT_OFF')
            op.action='SELECT';op.identity=item.volume

    def filter_items(self, context, data, propname):
        query = self.filter_name.casefold()
        return [self.bitflag_filter_item if query in row.name.casefold() else 0 for row in data.environment_uses], []


def refresh_usage(context):
    global _usage_key
    state, draft = current(context)
    preset = selected(context)
    key = identity(context.scene), preset.key
    if key != _usage_key:
        model = snapshot(draft)
        uses = assignments.uses(model, preset.category, preset.key)
        state.environment_uses.clear()
        for bsp, index, field, inherited in uses:
            row = state.environment_uses.add()
            row.bsp, row.cluster, row.inherited = bsp, index, inherited
            label = 'BSP default' if index < 0 else f'Cluster {index}' + (' · inherited' if inherited else '')
            row.name = f'{Path(bsp).stem} · {label}'
        index = assignments.preset_index(model, preset.category, preset.key)
        for block, i, field in references.uses(model, preset.category, index):
            row = state.environment_uses.add()
            row.name = f'{references.LABELS[block]} {i} · {field}'
            if block in model.get('volumes',{}):row.volume=model['volumes'][block][i]['key']
            if block in model.get('acoustics',{}):row.acoustic=model['acoustics'][block][i]['key']
        state.environment_use = 0 if state.environment_uses else -1
        _usage_key = key


class NWO_OT_EnvironmentEditPreset(bpy.types.Operator):
    bl_idname = 'nwo.environment_edit_preset'
    bl_label = 'Edit Environment Preset'
    bl_description = 'Open this cluster’s assigned preset in the environment inspector'
    bl_options = {'INTERNAL'}
    preset: bpy.props.StringProperty(options={'HIDDEN'})

    def execute(self, context):
        try:
            state, draft = current(context)
            index = next((i for i, r in enumerate(draft.presets) if r.key == self.preset), None)
            if index is None:
                raise ValueError('This preset is no longer available')
            state.environment_category = draft.presets[index].category
            state.environment_active = index
            state.view = 'PRESETS'
        except ValueError as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_EnvironmentShowUse(bpy.types.Operator):
    bl_idname = 'nwo.environment_show_use'
    bl_label = 'Show Cluster Using Preset'
    bl_description = 'Select this BSP and cluster without changing the live camera'
    bl_options = {'INTERNAL'}
    bsp: bpy.props.StringProperty(options={'HIDDEN'})
    cluster: bpy.props.IntProperty(default=-1, options={'HIDDEN'})

    def execute(self, context):
        try:
            state, _ = current(context)
            show_cluster(context, state, self.bsp, self.cluster)
        except ValueError as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


def show_cluster(context, state, path, index, *, compiled_stamp=None):
    """Open a saved or compiled cluster without moving the viewport camera."""
    global _navigation
    from . import clusters
    bsp = tags.key(path)
    choice = next((row for row in state.bsps if tags.key(clusters._catalog.bsps[row.index].path) == bsp), None)
    if choice is None:
        raise ValueError('This BSP is no longer in the scenario')
    _navigation = (identity(context.scene), bsp, index, compiled_stamp)
    state.view = 'CLUSTERS'
    if state.bsp != choice.name:
        state.bsp = choice.name
    elif clusters._geometry is not None and compiled_stamp in (None, clusters._geometry.stamp):
        finish_navigation(state, clusters._geometry)
    else:
        clusters.bsp_changed(state, context)


def finish_navigation(state, geometry):
    global _navigation
    if _navigation is None:
        return
    expected, bsp, index, compiled_stamp = _navigation
    _navigation = None
    if (state.scene is None or state.view != 'CLUSTERS' or identity(state.scene) != expected
            or tags.key(geometry.path) != bsp):
        return
    if compiled_stamp is not None:
        if geometry.stamp != compiled_stamp or not 0 <= index < len(geometry.clusters):
            state.cluster = -1
            state.status = 'The seam cluster changed. Reload Cluster Data before opening it.'
        else:
            state.cluster = index
        return
    record = snapshot(state.scene.nwo_cluster_draft)['clusters'][bsp]
    if index >= 0 and (record['checksum'] != geometry.checksum or len(record['centroids']) != len(geometry.clusters)):
        centers = [[reconcile.f32(reconcile.f32(a+b)*.5) for a, b in zip(*row.bounds)]
                   if row.bounds else [reconcile.MAX_FLOAT]*3 for row in geometry.clusters]
        mapped = reconcile.mapping(record['centroids'], centers)
        index = next((i for i, old in enumerate(mapped) if old == index), -1)
        if index < 0:
            state.cluster = -1
            state.status = 'This saved cluster has no compiled match. Reconcile Cluster Records to update its uses.'
            return
    state.cluster = min(max(index, 0), len(geometry.clusters)-1)


def replacement_items(operator, context):
    global _enum_key, _enum_items
    if context is None or not environment.editable(context):
        return _enum_items
    draft = context.scene.nwo_cluster_draft
    palette, preset = operator.palette, operator.preset
    if not palette or not preset:
        try:
            row = selected(context)
        except ValueError:
            return [('NONE', 'No override', '')]
        palette, preset = palette or row.category, preset or row.key
    key = identity(context.scene), preset, palette
    if key != _enum_key:
        _enum_items = [('NONE', 'No override / BSP default' if palette == 'acoustics palette' else 'No override', '')]
        for i, row in enumerate(environment.model(draft)['palettes'].get(palette, [])):
            if row['key'] != preset:
                _enum_items.append((row['key'], preset_label(row, palette) + f' [{i}]', ''))
        _enum_key = key
    return _enum_items


def preset_label(row, palette):
    return row['fields']['name'] or next((Path(row['fields'][f.key]).stem for f in environment.tags.fields(palette)
                                         if f.kind == 'tag_reference' and row['fields'][f.key]), 'Unnamed preset')


class NWO_OT_EnvironmentAssign(bpy.types.Operator):
    bl_idname = 'nwo.environment_assign'
    bl_label = 'Edit Environment Assignments'
    bl_description = 'Apply or replace cluster presets as one undoable edit; save with Save Scenario Tag'
    bl_options = {'UNDO'}
    replace: bpy.props.BoolProperty(default=False, options={'SKIP_SAVE'})
    remove: bpy.props.BoolProperty(default=False, options={'SKIP_SAVE'})
    scope: bpy.props.EnumProperty(name='Scope', items=(
        ('CLUSTER', 'Selected Cluster', 'Only the currently selected cluster'),
        ('BSP', 'Selected BSP', 'Every cluster in the selected BSP'),
        ('ZONE', 'Zone Set', 'BSPs in the chosen zone set, including currently unloaded BSPs'),
        ('SCENARIO', 'Entire Scenario', 'Every referenced BSP in this scenario')), default='BSP')
    zone: bpy.props.StringProperty(name='Zone Set')
    as_default: bpy.props.BoolProperty(name='Set BSP Acoustic Default', description='Keep individual cluster overrides and change the acoustic default they inherit')
    include_defaults: bpy.props.BoolProperty(name='Replace BSP Acoustic Defaults', default=True)
    reconcile_stale: bpy.props.BoolProperty(name='Reconcile Outdated Records', description='Rebuild old metadata using the closest saved centroid before assigning presets')
    replacement: bpy.props.EnumProperty(name='Replacement', items=replacement_items)
    palette: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    preset: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    token: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    bsp: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    cluster: bpy.props.IntProperty(default=-1, options={'HIDDEN', 'SKIP_SAVE'})
    preset_name: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        return environment.editable(context) and _pending is None

    def bind(self, context):
        from . import clusters
        state, draft = current(context)
        if self.token and self.token != repr(identity(context.scene)):
            raise ValueError('The environment draft changed; open the action again')
        if not self.preset:
            row = selected(context)
            self.palette, self.preset = row.category, row.key
        model = snapshot(draft)
        index = assignments.preset_index(model, self.palette, self.preset)
        self.preset_name = preset_label(model['palettes'][self.palette][index], self.palette)
        if not self.token:
            bsp = clusters.selected_bsp(state)
            self.bsp, self.cluster = bsp.path if bsp else '', state.cluster
            if not self.zone:
                self.zone = state.zone
            self.token = repr(identity(context.scene))
        return state, draft

    def targets(self, context):
        from . import clusters
        state, draft = self.bind(context)
        if self.scope in {'CLUSTER', 'BSP'}:
            if not self.bsp:
                raise ValueError('Select a BSP first')
            return {tags.key(self.bsp): (self.cluster,) if self.scope == 'CLUSTER' else None}
        if self.scope == 'ZONE':
            row = state.zones.get(self.zone)
            if row is None:
                raise ValueError('Select a zone set')
            included = clusters._catalog.zones[row.index].bsp_indices
        else:
            included = {b.index for b in clusters._catalog.bsps}
        return {tags.key(b.path): None for b in clusters._catalog.bsps if b.index in included}

    def invoke(self, context, event):
        try:
            self.bind(context)
            if self.remove:self.replace=True;self.scope='SCENARIO'
            self.replacement = 'NONE'
        except ValueError as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return context.window_manager.invoke_props_dialog(self, width=460)

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        state = context.window_manager.nwo_cluster_browser
        layout.label(text=('Remove: ' if self.remove else 'Replace: ' if self.replace else 'Apply: ') + self.preset_name)
        if self.remove:
            layout.prop(self, 'replacement', text='Replace Uses With')
            layout.label(text='Updates all cluster, volume and acoustic references.')
            layout.label(text='Only the scenario preset is removed; its tag files are kept.')
            return
        if self.replace:
            layout.prop(self, 'replacement')
        layout.prop(self, 'scope')
        if self.scope == 'ZONE':
            layout.prop_search(self, 'zone', state, 'zones')
        elif self.scope in {'CLUSTER', 'BSP'}:
            layout.label(text=Path(self.bsp).stem + (f' · Cluster {self.cluster}' if self.scope == 'CLUSTER' else ''))
        if self.palette == 'acoustics palette' and self.scope != 'CLUSTER':
            layout.prop(self, 'include_defaults' if self.replace else 'as_default')
        layout.prop(self, 'reconcile_stale')
        if self.replace and self.scope=='SCENARIO':
            layout.label(text='Includes local volumes and acoustic sectors.')
        layout.label(text='All affected BSPs are checked before anything changes.')

    def execute(self, context):
        global _pending
        from . import clusters
        try:
            state, draft = self.bind(context)
            if self.remove:self.replace=True;self.scope='SCENARIO'
            targets = self.targets(context)
            candidate = snapshot(draft)
            missing = set(targets)-candidate['clusters'].keys()
            if missing:
                raise ValueError(f'No unique cluster data for {Path(sorted(missing)[0]).stem}')
            baseline = clusters._catalogs.get((*clusters.draft_key(draft), draft.revision))
            if baseline is None:
                raise ValueError('Reload Cluster Data to restore its baseline')
            environment.tags.check_resources(baseline, targets)
            replacement = self.replacement if self.replace else ''
            options = dict(replace=self.replace, replacement='' if replacement == 'NONE' else replacement,
                           as_default=self.as_default and self.scope != 'CLUSTER', include_defaults=self.include_defaults,
                           reconcile_stale=self.reconcile_stale,include_local=self.replace and self.scope=='SCENARIO')
            self.expected = identity(context.scene)
            if self.remove:
                operation = removal.prepare
                args = (draft.root,candidate,self.palette,self.preset,options['replacement'])
                options = {}
            else:
                operation = assignments.prepare
                args = (draft.root,candidate,targets,self.palette,self.preset)
            if bpy.app.background:
                return self.publish(context, operation(*args, **options))
            if clusters._executor is None:
                clusters._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='Foundry BSP')
            self.future = clusters._executor.submit(operation,*args,**options)
            self.wm = context.window_manager
            self.timer = self.wm.event_timer_add(.1, window=context.window)
            self.wm.modal_handler_add(self)
            _pending = self
            state.environment_status = 'Checking affected BSPs… Esc to cancel.'
            return {'RUNNING_MODAL'}
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

    def publish(self, context, batch):
        from . import clusters
        if identity(context.scene) != self.expected:
            raise ValueError('The environment draft changed during validation; retry the action')
        draft = context.scene.nwo_cluster_draft
        for bsp, signature in batch.signatures.items():
            stat = (Path(draft.root)/bsp).stat()
            if signature != (stat.st_size, stat.st_mtime_ns):
                raise ValueError('A compiled BSP changed during validation; retry the action')
        if not batch.records and batch.references is None and batch.removed is None:
            self.report({'INFO'}, 'No matching assignments need changing')
            return {'FINISHED'}
        repairs = json.loads(draft.repairs or '{}')
        before=snapshot(draft) if batch.references is not None else None
        repairs.update(batch.records)
        draft.mutating = True
        try:
            if batch.removed is not None:
                palette, key = batch.removed
                index = next(i for i,r in enumerate(draft.presets) if r.category==palette and r.key==key)
                draft.presets.remove(index)
                environment.category_changed(context.window_manager.nwo_cluster_browser,context)
            if batch.references is not None:
                draft.environment_references = environment.tags.encode(batch.references)
                from . import environment_volumes
                environment_volumes.remap(draft,before,batch.references)
                from . import acoustics
                acoustics.remap(draft,before,batch.references)
            draft.repairs = environment.tags.encode(repairs)
            for i in range(len(draft.changes)-1, -1, -1):
                if tags.key(draft.changes[i].bsp) in batch.records:
                    draft.changes.remove(i)
        finally:
            draft.mutating = False
        environment.edited(draft, context)
        clusters._bsp_stamps.setdefault(clusters.draft_key(draft), {}).update({b: r['stamp'] for b, r in batch.records.items()})
        clusters.redraw()
        self.report({'INFO'}, f'Removed preset and updated {batch.assignments} uses' if batch.removed is not None else
                    f'Updated {batch.assignments} assignments in {len(batch.records)} BSPs'
                    + (f'; reconciled {batch.reconciled} BSPs' if batch.reconciled else ''))
        return {'FINISHED'}

    def stop(self):
        global _pending
        if _pending is self:
            _pending = None
        try:
            self.wm.event_timer_remove(self.timer)
            self.wm.nwo_cluster_browser.environment_status = ''
        except (ReferenceError, RuntimeError):
            pass

    def modal(self, context, event):
        if _pending is not self:
            return {'CANCELLED'}
        if event.type == 'ESC' and event.value == 'PRESS':
            self.cancel(context)
            return {'CANCELLED'}
        if event.type != 'TIMER':
            return {'PASS_THROUGH'}
        try:
            if identity(context.scene) != self.expected:
                raise ValueError('The environment draft changed during validation; retry the action')
            if not self.future.done():
                return {'PASS_THROUGH'}
            result = self.publish(context, self.future.result())
        except (OSError, ValueError, RuntimeError, ReferenceError) as exc:
            self.report({'ERROR'}, str(exc))
            result = {'CANCELLED'}
        except Exception:
            self.stop()
            raise
        self.stop()
        return result

    def cancel(self, context):
        self.future.cancel()
        self.stop()


def draw_usage(layout, context):
    state, draft = current(context)
    refresh_usage(context)
    box = layout.box()
    box.label(text='Preset Uses', icon='LINKED')
    if state.environment_uses:
        box.template_list('NWO_UL_EnvironmentUses', '', state, 'environment_uses', state, 'environment_use', rows=5)
    else:
        box.label(text='No assignments use this preset.')
    row = box.row(align=True)
    row.operator_context = 'INVOKE_DEFAULT'
    row.operator('nwo.environment_assign', text='Apply to…', icon='IMPORT')
    row.operator('nwo.environment_assign', text='Replace Uses…', icon='FILE_REFRESH').replace = True
    for line in wrap(state.environment_status, width=55):
        box.label(text=line, icon='TIME')


def clear():
    global _usage_key, _enum_key, _enum_items, _navigation
    if _pending is not None:
        _pending.cancel(None)
    _usage_key = _enum_key = _navigation = None
    _enum_items = ()


classes = (NWO_EnvironmentUse, NWO_UL_EnvironmentUses, NWO_OT_EnvironmentEditPreset,
           NWO_OT_EnvironmentShowUse, NWO_OT_EnvironmentAssign)
