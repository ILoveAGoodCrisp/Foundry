"""Reach BSP selection, cluster display and scene-owned assignment drafts."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path
from textwrap import wrap

import bpy
from bpy_extras import view3d_utils

from ...coordinate_system import CoordinateSystem, axis_rotation
from ...tags import cluster_geometry, scenario_clusters as tags
from . import workspaces
from . import environment
from . import environment_assignments
from . import terrain_painter
from . import structure_designs
from . import environment_volumes, acoustics, airprobes, boundaries, cubemap_build, cubemaps, object_probes, seam_build, seam_clusters, skies, structure_inspection, wetness
from .wetness_brush import NWO_OT_WetnessBrush
from .cluster_overlay import ClusterOverlay
from .navigation import box_lines
from .environment import edited as changed


_catalog = _geometry = _request = _executor = _draw_handle = None
_overlay = ClusterOverlay()
_enum_items = {}
_visible_portals = ()
_catalogs, _saved_catalogs, _bsp_stamps = {}, {}, {}
_display_key = None


def draft_key(draft):
    return tags.key(draft.root), tags.key(draft.source)


def redraw():
    for window in bpy.context.window_manager.windows:
        for area in window.screen.areas:
            if area.type == 'VIEW_3D':
                area.tag_redraw()


def browser(context):
    global _catalog, _display_key
    state = context.window_manager.nwo_cluster_browser
    if state.scene == context.scene and _catalog is not None:
        draft = context.scene.nwo_cluster_draft
        restored = _catalogs.get((*draft_key(draft), draft.revision))
        key = (draft.as_pointer(), draft.token, draft.revision)
        if restored is not None and key != _display_key:
            try:_catalog = environment.tags.visible_catalog(restored, environment.model(draft)) if draft.environment_ready else restored
            except ValueError as exc:state.status=str(exc);return state
            _display_key = key
            _enum_items.clear()
    return state if _catalog is not None and state.scene == context.scene else None


def selected_bsp(state, choice=None):
    row = state.bsps.get(state.bsp if choice is None else choice)
    return _catalog.bsps[row.index] if row is not None else None


def zone_set(state, choice=None):
    row = state.zones.get(state.zone if choice is None else choice)
    return _catalog.zones[row.index] if row is not None else None


def invalidate_geometry(state):
    global _geometry, _request
    if _request is not None:
        _request.cancel()
    _request = _geometry = None
    _overlay.clear()
    wetness.clear_preview()
    wetness.clear_instances(state)
    object_probes.clear(state)
    state.terrain_materials.clear()
    state.terrain_material = ''
    state.clusters.clear()
    state.cluster = -1
    state.portals.clear()
    state.portal = ''


def bsp_changed(state, context):
    global _request, _executor
    invalidate_geometry(state)
    bsp = selected_bsp(state) if _catalog is not None else None
    if bsp is not None:
        if _executor is None:
            _executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='Foundry BSP')
        state.status = 'Loading compiled BSP…'
        _request = _executor.submit(cluster_geometry.read, state.root, bsp.path)
        if not bpy.app.timers.is_registered(finish_geometry):
            bpy.app.timers.register(finish_geometry, first_interval=.1)
    else:
        state.status = ''
    redraw()


def finish_geometry():
    global _geometry, _request
    if _request is None:
        return None
    if not _request.done():
        return .1
    future, _request = _request, None
    state = bpy.context.window_manager.nwo_cluster_browser
    try:
        _geometry = future.result()
    except (OSError, ValueError, RuntimeError, TypeError) as exc:
        state.status = str(exc)
    else:
        bsp = selected_bsp(state)
        if bsp is not None and state.scene is not None:
            _bsp_stamps.setdefault(draft_key(state.scene.nwo_cluster_draft), {})[tags.key(bsp.path)] = _geometry.stamp
        for index in range(len(_geometry.clusters)):
            state.clusters.add().name = f'Cluster {index}'
        for shader in _geometry.terrain_materials:
            state.terrain_materials.add().name = shader
        if state.terrain_materials:
            state.terrain_material = state.terrain_materials[0].name
        state.status = _geometry.surface_error
        state.cluster = 0 if state.clusters else -1
        environment_assignments.finish_navigation(state, _geometry)
    redraw()
    return None


def portal_scope_changed(state, context):
    global _visible_portals
    _visible_portals = ()
    previous = state.portal
    state.portals.clear()
    if _geometry is not None:
        _visible_portals = tuple(portal for portal in _geometry.portals if state.all_portals
                                 or state.cluster >= 0 and state.cluster in (portal.front_cluster, portal.back_cluster))
        for portal in _visible_portals:
            row = state.portals.add()
            row.index = portal.index
            row.name = f'{portal.index} · {portal.back_cluster} ↔ {portal.front_cluster}'
    state.portal = previous if previous and previous in state.portals else ''
    redraw()


def display_changed(state, context):
    if state.view in structure_inspection.VIEWS and _catalog is not None and state.scene == context.scene:
        structure_inspection.request(state)
    if state.view=='ACOUSTICS' and _catalog is not None and state.scene==context.scene:
        try:acoustics.load(context)
        except (ValueError,RuntimeError) as exc:state.status=str(exc)
    if state.view=='VOLUMES' and _catalog is not None and state.scene==context.scene:
        try:environment_volumes.load(context)
        except ValueError as exc:state.status=str(exc)
    if state.view == 'BOUNDARIES' and _catalog is not None and state.scene == context.scene:
        try: boundaries.load(context, state.source, state.root)
        except (OSError, ValueError, RuntimeError) as exc: state.status = str(exc)
    redraw()


class NWO_BspListRow(bpy.types.PropertyGroup):
    index: bpy.props.IntProperty()


class NWO_ClusterBrowser(bpy.types.PropertyGroup):
    terrain_use_bsp: bpy.props.BoolProperty(name='Choose from BSP', description='Paint a saved BSP material independently of the active mesh')
    terrain_materials: bpy.props.CollectionProperty(type=NWO_BspListRow, options={'SKIP_SAVE'})
    terrain_material: bpy.props.StringProperty(name='Terrain Material', options={'SKIP_SAVE'})
    terrain_editor: bpy.props.EnumProperty(name='Paint In', items=(
        ('SURFACE', '3D Viewport', 'Paint directly on faces using the active terrain material'),
        ('IMAGE', 'Image Editor', 'Paint the flat blend map')), default='SURFACE')
    scene: bpy.props.PointerProperty(type=bpy.types.Scene)
    source: bpy.props.StringProperty()
    root: bpy.props.StringProperty()
    status: bpy.props.StringProperty()
    bsps: bpy.props.CollectionProperty(type=NWO_BspListRow)
    bsp: bpy.props.StringProperty(name='BSP', update=bsp_changed)
    clusters: bpy.props.CollectionProperty(type=NWO_BspListRow)
    cluster: bpy.props.IntProperty(default=-1, update=portal_scope_changed)
    portals: bpy.props.CollectionProperty(type=NWO_BspListRow)
    portal: bpy.props.StringProperty(name='Portal', update=display_changed)
    portal_field: bpy.props.EnumProperty(name='Preset', items=tuple(
        (key, label, '') for key, (label, _) in tags.ASSIGNMENTS.items()))
    seams: bpy.props.CollectionProperty(type=NWO_BspListRow)
    seam: bpy.props.StringProperty(name='Seam', update=display_changed)
    seam_bsp: bpy.props.StringProperty(name='BSP Filter', update=structure_inspection.populate_seams)
    seam_triangles: bpy.props.BoolProperty(name='Selected Seam Triangles', update=display_changed)
    seam_centers: bpy.props.BoolProperty(name='Cluster Centers', update=display_changed)
    seam_preview: bpy.props.BoolProperty(name='Show Compiled Preview', update=structure_inspection.populate_seams)
    seam_issues: bpy.props.CollectionProperty(type=NWO_BspListRow)
    seam_issue: bpy.props.StringProperty(name='Placement', update=display_changed)
    structure_issues: bpy.props.CollectionProperty(type=NWO_BspListRow, options={'SKIP_SAVE'})
    structure_issue: bpy.props.StringProperty(name='Structure Issue', options={'SKIP_SAVE'})
    probes: bpy.props.CollectionProperty(type=NWO_BspListRow)
    probe: bpy.props.StringProperty(name='Probe', update=display_changed)
    object_probes: bpy.props.CollectionProperty(type=NWO_BspListRow, options={'SKIP_SAVE'})
    object_probe: bpy.props.IntProperty(min=0, update=display_changed, options={'SKIP_SAVE'})
    airprobe_collection: bpy.props.PointerProperty(type=bpy.types.Collection)
    airprobe_object: bpy.props.StringProperty(name='Airprobe', update=airprobes.select_from_browser)
    cubemap_collection: bpy.props.PointerProperty(type=bpy.types.Collection)
    cubemap_object: bpy.props.StringProperty(name='Cubemap', update=cubemaps.select_from_browser)
    probe_kind: bpy.props.EnumProperty(name='Probe Type', items=(
        ('AIRPROBES', 'Airprobes', 'Inspect scenario lighting samples'),
        ('CUBEMAPS', 'Cubemaps', 'Inspect scenario reflection capture points'),
        ('OBJECTS', 'Object Probes', 'Inspect baked scenery and machine lighting by BSP')),
        update=structure_inspection.populate_probes)
    zones: bpy.props.CollectionProperty(type=NWO_BspListRow)
    zone: bpy.props.StringProperty(name='Zone Set', update=display_changed)
    designs: bpy.props.CollectionProperty(type=NWO_BspListRow, options={'SKIP_SAVE'})
    design_index: bpy.props.IntProperty(default=-1, options={'SKIP_SAVE'})
    design_zone_filter: bpy.props.StringProperty(name='Filter Zone Sets', options={'SKIP_SAVE'})
    view: bpy.props.EnumProperty(name='Display', items=(('CLUSTERS', 'Clusters', 'Select a cluster and edit its presets'),
        ('PRESETS', 'Environment Presets', 'Create and edit atmosphere, acoustics, camera FX and weather presets'),
        ('ACOUSTICS', 'Acoustics', 'Edit acoustic sectors and transition samples'),
        ('VOLUMES', 'Local Environment Volumes', 'Edit local atmosphere and weather boundaries'),
        ('BOUNDARIES', 'Soft Boundaries', 'Inspect compiled soft ceilings and edit scenario boundary settings'),
        ('WETNESS', 'Wetness', 'Inspect and paint BSP wetness exposure'),
        ('PORTALS', 'Portals & Visibility', 'Inspect compiled portals and their adjacent clusters'),
        ('SEAMS', 'BSP Seams', 'Inspect compiled seam geometry and the BSP clusters it connects'),
        ('PROBES', 'Lighting Probes', 'Inspect airprobes, cubemap points and baked object probes'),
        ('DESIGNERS', 'Designer Zones', 'Edit palette membership and streaming definitions'),
        ('ZONES', 'Zone Sets', 'Inspect BSP membership by zone set'),
        ('TERRAIN', 'Structure Painter', 'Paint terrain blend maps from a mesh or a saved structure BSP'),
        ('DESIGNS', 'Structure Designs', 'Inspect shared and local designs and edit their zone-set membership')), default='CLUSTERS', update=display_changed)
    show_surface: bpy.props.BoolProperty(name='Cluster Surface', default=True, update=display_changed)
    wetness_radius: bpy.props.FloatProperty(name='Radius (World Units)', default=1., min=.01, soft_max=10.)
    wetness_target: bpy.props.EnumProperty(name='Wetness Target', items=(
        ('CLUSTER', 'Clusters', 'Paint the vertices of a BSP cluster'),
        ('INSTANCE', 'Instances', 'Paint a BSP instance or set its single-probe exposure'),
        ('AIR', 'Airprobes', 'Inspect baked exposure and edit its scenario airprobe')), update=display_changed)
    wetness_all_clusters: bpy.props.BoolProperty(
        name='All Clusters in BSP', description='Paint across clusters in one stroke', update=display_changed)
    wetness_include_instances: bpy.props.BoolProperty(
        name='Include Instances', description='Include instances with per-vertex wetness in the brush', update=display_changed)
    wetness_instances: bpy.props.CollectionProperty(type=NWO_BspListRow)
    wetness_instance: bpy.props.IntProperty(default=0, update=display_changed)
    wetness_airprobes: bpy.props.CollectionProperty(type=NWO_BspListRow)
    wetness_airprobe: bpy.props.IntProperty(default=0, update=display_changed)
    show_bounds: bpy.props.BoolProperty(name='Bounds', description='Show the compiled bounds as a framing aid', update=display_changed)
    show_portals: bpy.props.BoolProperty(name='Portals', default=True, update=display_changed)
    all_portals: bpy.props.BoolProperty(name='All BSP Portals', update=portal_scope_changed)
    xray: bpy.props.BoolProperty(name='Show Through Geometry', update=display_changed)
    environment_category: bpy.props.EnumProperty(name='Category', items=tuple((p,p.replace(' palette','').title(),'') for p in environment.tags.PALETTES), update=environment.category_changed)
    environment_active: bpy.props.IntProperty(default=-1)
    environment_uses: bpy.props.CollectionProperty(type=environment_assignments.NWO_EnvironmentUse)
    environment_use: bpy.props.IntProperty(default=-1)
    environment_status: bpy.props.StringProperty(options={'SKIP_SAVE'})


class NWO_ClusterChange(bpy.types.PropertyGroup):
    bsp: bpy.props.StringProperty(update=changed)
    stamp: bpy.props.StringProperty(update=changed)
    cluster: bpy.props.IntProperty(update=changed)
    field: bpy.props.StringProperty(update=changed)
    value: bpy.props.IntProperty(update=changed)


class NWO_ClusterDraft(bpy.types.PropertyGroup):
    source: bpy.props.StringProperty()
    root: bpy.props.StringProperty()
    revision: bpy.props.StringProperty(update=changed)
    changes: bpy.props.CollectionProperty(type=NWO_ClusterChange)
    presets: bpy.props.CollectionProperty(type=environment.NWO_EnvironmentPreset)
    base_model: bpy.props.StringProperty()
    repairs: bpy.props.StringProperty(update=changed)
    environment_references: bpy.props.StringProperty(update=changed)
    environment_ready: bpy.props.BoolProperty()
    volumes_ready: bpy.props.BoolProperty()
    acoustics_ready: bpy.props.BoolProperty()
    mutating: bpy.props.BoolProperty(options={'SKIP_SAVE'})
    token: bpy.props.StringProperty()


def load_browser(context, path, root, *, reload=False, discard=False):
    global _catalog
    from . import zone_sets
    state = context.window_manager.nwo_cluster_browser
    same_source = state.scene == context.scene and state.source == str(path) and state.root == str(root)
    if _catalog is not None and same_source and not reload:
        return
    draft = context.scene.nwo_cluster_draft
    same_draft = draft.source == str(path) and draft.root == str(root)
    pending = environment.pending(draft)
    if pending and (reload or not same_draft) and not discard:
        raise ValueError('Save the staged cluster assignments before loading another version.')
    if state.view == 'BOUNDARIES':
        boundaries.load(context, path, root, reload=reload, discard=discard)
    data = tags.read(path, root)
    same_revision = data.matches_revision(draft.revision)
    preserve_volumes=same_draft and draft.volumes_ready and same_revision and not discard
    preserve_acoustics=same_draft and draft.acoustics_ready and same_revision and not discard
    if preserve_volumes or preserve_acoustics:
        # The saved draft keeps stable UUIDs and Blender-only marker names.
        # Disk rows have ordinal keys; adopting those would orphan the curves.
        data=replace(data,model=draft.base_model)
    if pending and not discard and not same_revision:
        raise ValueError('Cluster settings changed on disk. Reload Cluster Data to discard the stale draft.')
    from . import designer_zones
    dd = designer_zones.draft_for(context.scene)
    if (dd and dd.baseline and not discard and (reload or (dd.source, dd.tags_root) != (str(path), str(root)))
            and designer_zones.edit_for(context, dd.source, dd.tags_root)):
        raise ValueError('Save designer-zone edits before reloading their workspace.')
    zone_sets.load(context, path, root, reload=reload, discard=discard)
    designer_zones.load(context, path, root, reload=reload, discard=discard)
    if not pending or discard:
        reset_acoustics=draft.acoustics_ready and same_draft
        draft.acoustics_ready=False
        reset_volumes=draft.volumes_ready and same_draft
        draft.volumes_ready=False
        draft.changes.clear()
        draft.source, draft.root, draft.revision = str(path), str(root), data.revision
        environment.hydrate(draft, environment.json.loads(data.model))
        if preserve_volumes:draft.volumes_ready=True
        elif reset_volumes:environment_volumes.load(context,reset=True)
        if preserve_acoustics:draft.acoustics_ready=True
        elif reset_acoustics:acoustics.load(context,reset=True)
    else:
        if not draft.environment_ready:
            environment.hydrate(draft, environment.json.loads(data.model))
        _catalogs[(*draft_key(draft), draft.revision)] = data
        draft.revision = data.revision
    structure_inspection.clear(state)
    _catalog = data
    _catalogs[(*draft_key(draft), data.revision)] = data
    _saved_catalogs[draft_key(draft)] = data
    _bsp_stamps.setdefault(draft_key(draft), {}).update({tags.key(row.bsp): row.stamp for row in draft.changes})
    _enum_items.clear()
    state.scene, state.source, state.root = context.scene, str(path), str(root)
    state.airprobe_collection = airprobes.collection_for(context.scene, path)
    state.cubemap_collection = cubemaps.collection_for(context.scene, path)
    environment.category_changed(state, context)
    state.bsps.clear()
    for index, bsp in enumerate(data.bsps):
        row = state.bsps.add()
        row.index, row.name = index, f'{bsp.index} · {bsp.name}'
    state.zones.clear()
    for index, zone in enumerate(data.zones):
        row = state.zones.add()
        row.index, row.name = index, f'{index} · {zone.name}'
    state.zone = state.zone if state.zone in state.zones else state.zones[0].name if state.zones else ''
    state.bsp = state.bsp if state.bsp in state.bsps else state.bsps[0].name if state.bsps else ''
    if state.seam_bsp not in state.bsps:
        state.seam_bsp = ''
    structure_inspection.request(state)


def snapshot(draft):
    return tuple(tags.Change(row.bsp, row.stamp, row.cluster, row.field, row.value) for row in draft.changes)


def edit_for(scene, path, root):
    draft = getattr(scene, 'nwo_cluster_draft', None)
    if draft is None or not draft.source or Path(draft.source) != path:
        return None
    if Path(draft.root) != root or scene.library is not None or scene.override_library is not None:
        raise ValueError('Save cluster assignments from a local scene in their original project.')
    edit = tags.Edit(draft.revision, snapshot(draft))
    key = draft_key(draft)
    saved = _saved_catalogs.get(key)
    if draft.environment_ready:
        environment._cache.clear()  # Save also captures pending Edit Mode geometry.
        model = environment.tags.overlay(environment.model(draft), edit.changes)
        if saved is not None and saved.model:
            saved_model=environment.json.loads(saved.model)
            for palette, rows in model['palettes'].items():
                indices={row['key']:i for i,row in enumerate(saved_model['palettes'][palette])}
                for row in rows:row['native']=indices.get(row['key'],-1)
            for category in ('volumes','acoustics'):
                for block,rows in model.get(category,{}).items():
                    indices={row['key']:i for i,row in enumerate(saved_model.get(category,{}).get(block,()))}
                    for row in rows:row['native']=indices.get(row['key'],-1)
        # Older undo checkpoints predate the stamp stored by a later save.
        # Reuse only geometry already verified by this scene's browser.
        for bsp, record in model['clusters'].items():
            if not record['stamp']:
                record['stamp'] = _bsp_stamps.get(key, {}).get(bsp, '')
        return tags.Edit(saved.revision if saved is not None else draft.revision, (), environment.tags.encode(model))
    if saved is not None and saved.revision != edit.revision:
        before = _catalogs.get((*key, edit.revision))
        if before is None: raise ValueError('The cluster undo baseline is unavailable; reload Cluster Data')
        stamps = dict(_bsp_stamps.get(key, {}))
        stamps.update({tags.key(change.bsp): change.stamp for change in edit.changes})
        edit = tags.rebase(edit, before, saved, stamps)
    return edit


def stale_geometry(draft, bsp, stamp=None):
    stamp = _geometry.stamp if stamp is None else stamp
    key = tags.key(bsp.path)
    return any(tags.key(row.bsp) == key and row.stamp != stamp for row in draft.changes)


def change_id(bsp, cluster, field):
    return f'{bsp.index}:{cluster}:{field}'


def stage_row(draft, bsp, stamp, cluster, field, value, current):
    name = change_id(bsp, cluster, field)
    index = draft.changes.find(name)
    if value == current:
        if index >= 0:
            draft.changes.remove(index)
            changed(draft)
        return
    row = draft.changes[index] if index >= 0 else draft.changes.add()
    row.name, row.bsp, row.stamp = name, bsp.path, stamp
    row.cluster, row.field, row.value = cluster, field, value


def accept_saved(scene, saved):
    global _catalog
    if saved is None:
        return lambda: None
    if saved.model:
        saved=replace(saved,catalog=replace(saved.catalog,model=saved.model))
    draft = scene.nwo_cluster_draft
    previous, old_revision = snapshot(draft), draft.revision
    old_catalog = _catalog
    old_model = environment.model(draft) if draft.environment_ready else None
    old_base, old_repairs, old_references = draft.base_model, draft.repairs, draft.environment_references
    key = draft_key(draft)
    old_saved = _saved_catalogs.get(key)
    _catalogs[(*key, saved.catalog.revision)] = saved.catalog
    _saved_catalogs[key] = saved.catalog
    _bsp_stamps.setdefault(key, {}).update({tags.key(row.bsp): row.stamp for row in previous})
    draft.changes.clear()
    draft.revision = saved.catalog.revision
    if saved.model:
        environment.hydrate(draft, environment.json.loads(saved.model))
    state = bpy.context.window_manager.nwo_cluster_browser
    update_browser = state.scene == scene and state.source == draft.source
    if update_browser:
        _catalog = saved.catalog
        _enum_items.clear()
    redraw()

    def rollback():
        global _catalog
        if old_saved is None: _saved_catalogs.pop(key, None)
        else: _saved_catalogs[key] = old_saved
        draft.changes.clear()
        draft.revision = old_revision
        if old_model is not None:
            environment.hydrate(draft, old_model)
            draft.base_model, draft.repairs = old_base, old_repairs
            draft.environment_references = old_references
            changed(draft)
        by_path = {tags.key(bsp.path): bsp for bsp in saved.catalog.bsps}
        for edit in previous:
            stage_row(draft, by_path[tags.key(edit.bsp)], edit.stamp, edit.cluster, edit.field, edit.value, None)
        if update_browser:
            _catalog = old_catalog
            _enum_items.clear()
        redraw()

    return rollback


def enum_items(operator, context):
    if context is not None:
        browser(context)
    field = operator.field
    if _catalog is None or field not in tags.FIELDS:
        return []
    if field not in _enum_items:
        _enum_items[field] = [(f'p{index}', label, '', index + 1) for index, label in tags.choices(_catalog, field)]
    return _enum_items[field]


class NWO_OT_ClusterAssignment(bpy.types.Operator):
    bl_idname = 'nwo.cluster_assignment'
    bl_label = 'Set Cluster Preset'
    bl_description = 'Preview this preset in Reach Sapien Live View and stage it for Save Scenario Tag'
    bl_options = {'UNDO', 'INTERNAL'}
    field: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    cluster: bpy.props.IntProperty(options={'HIDDEN', 'SKIP_SAVE'})
    stamp: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    source: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    bsp_path: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    revision: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    preset: bpy.props.EnumProperty(name='Preset', items=enum_items, options={'SKIP_SAVE'})

    def target(self, context):
        state = browser(context)
        bsp = selected_bsp(state) if state is not None else None
        draft = context.scene.nwo_cluster_draft
        if bsp is None or _geometry is None or _geometry.stamp != self.stamp or state.source != self.source:
            raise ValueError('The selected BSP or scenario changed. Open the preset again.')
        if not self.bsp_path:
            self.bsp_path = bsp.path
        if not self.revision:
            self.revision = _catalog.revision
        if tags.key(self.bsp_path) != tags.key(bsp.path) or self.revision != _catalog.revision:
            raise ValueError('The selected BSP or its presets changed. Open the preset again.')
        if draft.revision != _catalog.revision:
            raise ValueError('Reload Cluster Data before making more edits.')
        if stale_geometry(draft, bsp):
            raise ValueError('The compiled BSP changed. Reload Cluster Data to discard its stale assignments.')
        value, restriction = tags.read_assignment(_catalog, bsp.path, len(_geometry.clusters), self.cluster, self.field)
        if restriction:
            raise ValueError(restriction)
        return bsp, draft, value

    def invoke(self, context, event):
        try:
            bsp, draft, current = self.target(context)
            change = draft.changes.get(change_id(bsp, self.cluster, self.field))
            self.preset = f'p{change.value if change is not None else current}'
        except ValueError as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return context.window_manager.invoke_props_dialog(self)

    def draw(self, context):
        self.layout.prop(self, 'preset')

    def execute(self, context):
        try:
            bsp, draft, current = self.target(context)
            value = int(self.preset[1:])
            if value not in dict(tags.choices(_catalog, self.field)):
                raise ValueError('Choose a supported preset.')
            stage_row(draft, bsp, self.stamp, self.cluster, self.field, value, current)
        except ValueError as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        redraw()
        return {'FINISHED'}


def draw_overlay():
    context = bpy.context
    if workspaces.mode(context.workspace) != 'BSP' or not context.space_data.overlay.show_overlays:
        return
    state = browser(context)
    if (state is None or not workspaces.editing_source(context.workspace, state.source)
            or state.view in {'ZONES', 'DESIGNERS', 'PRESETS', 'TERRAIN'}):
        return
    if state.view in structure_inspection.VIEWS:
        structure_inspection.draw_overlay(context, state)
        return
    if state.view == 'WETNESS':
        wetness.draw_exposure(context, state, selected_bsp(state))
        return
    if state.view == 'BOUNDARIES':
        boundaries.draw_overlay(context, xray=state.xray)
        return
    if _geometry is None:
        return
    portal = state.portals.get(state.portal) if state.view == 'PORTALS' else None
    coordinates = CoordinateSystem.from_scene(context.scene.nwo)
    _overlay.draw(_geometry, state.cluster, _visible_portals if state.show_portals else (),
                  portal.index if portal is not None else -1, coordinates,
                  surface=state.show_surface, bounds=state.show_bounds, xray=state.xray)


class NWO_OT_FrameCluster(bpy.types.Operator):
    bl_idname = 'nwo.frame_bsp_cluster'
    bl_label = 'Frame Cluster'

    def execute(self, context):
        from .objectives import frame_points
        from .. import game_view
        state = browser(context)
        if state is None or _geometry is None or not 0 <= state.cluster < len(_geometry.clusters):
            return {'CANCELLED'}
        coordinates = CoordinateSystem.from_scene(context.scene.nwo)
        cluster = _geometry.clusters[state.cluster]
        if cluster.positions is not None:
            bounds = tuple(tuple(map(float, corner)) for corner in (cluster.positions.min(axis=0), cluster.positions.max(axis=0)))
        else:
            bounds = cluster.bounds
        points = box_lines(bounds, coordinates)
        if not points:
            self.report({'WARNING'}, 'This cluster has no valid bounds.')
            return {'CANCELLED'}
        live = game_view._live
        if live is not None and live.window == context.window and live.camera_source == 'GAME':
            live.set_camera_source('BLENDER')
        return {'FINISHED'} if frame_points(context.screen, points, coordinates.distance(2, world_units=True)) else {'CANCELLED'}


def selected_portal(state):
    if state and state.view == 'PORTALS' and _geometry is not None:
        row = state.portals.get(state.portal)
        if row and 0 <= row.index < len(_geometry.portals):
            return _geometry.portals[row.index]


class NWO_OT_InspectClusterPortal(bpy.types.Operator):
    bl_idname = 'nwo.inspect_cluster_portal'
    bl_label = 'Inspect Cluster Portal'
    bl_options = {'INTERNAL'}
    action: bpy.props.EnumProperty(items=(
        ('FRAME', 'Frame Portal', 'Fit the portal outline in the viewport'),
        ('BACK', 'Edit Back Cluster', 'Open the back cluster’s assignments at the current camera position'),
        ('FRONT', 'Edit Front Cluster', 'Open the front cluster’s assignments at the current camera position')))

    @classmethod
    def poll(cls, context):
        state = browser(context)
        return bool(workspaces.mode(context.workspace) == 'BSP' and selected_portal(state)
                    and workspaces.editing_source(context.workspace, state.source))

    def execute(self, context):
        from .objectives import frame_points
        from .. import game_view
        state = browser(context)
        portal = selected_portal(state)
        if portal is None:
            return {'CANCELLED'}
        if self.action == 'FRAME':
            coordinates = CoordinateSystem.from_scene(context.scene.nwo)
            points = tuple(coordinates.position(p, world_units=True) for p in portal.vertices)
            if not frame_points(context.screen, points, coordinates.distance(.25, world_units=True)):
                return {'CANCELLED'}
            live = game_view._live
            if live and live.window == context.window and live.camera_source == 'GAME':
                live.set_camera_source('BLENDER')
        else:
            index = portal.back_cluster if self.action == 'BACK' else portal.front_cluster
            if not 0 <= index < len(_geometry.clusters):
                return {'CANCELLED'}
            state.cluster = index
            state.view = 'CLUSTERS'
        return {'FINISHED'}


@dataclass(frozen=True)
class ClusterPreset:
    cluster: int
    baseline: int
    value: int
    label: str


def cluster_preset(draft, bsp, cluster, field, *, stamp, checksum, count):
    if draft.revision != _catalog.revision or stale_geometry(draft, bsp, stamp):
        raise ValueError('Reload Cluster Data before copying a preset.')
    record = _catalog.main.get(tags.key(bsp.path))
    if record is None:
        raise ValueError(f'No unique scenario cluster record for {bsp.name}.')
    if record.checksum != checksum:
        raise ValueError(f'Reconcile the cluster records for {bsp.name} before copying a preset.')
    base, restriction = tags.read_assignment(_catalog, bsp.path, count, cluster, field)
    if restriction:
        raise ValueError(restriction)
    pending = draft.changes.get(change_id(bsp, cluster, field))
    value = pending.value if pending else base
    choices = dict(tags.choices(_catalog, field))
    if value not in choices:
        raise ValueError('Choose a valid cluster preset before copying it.')
    return ClusterPreset(cluster, base, value, choices[value])


def portal_assignments(state, draft, bsp, portal):
    """Read both sides against the same compiled geometry and the current Blender draft."""
    count = len(_geometry.clusters)
    sides = portal.back_cluster, portal.front_cluster
    if sides[0] == sides[1] or not all(0 <= i < count for i in sides):
        raise ValueError('Copying a preset requires two distinct clusters.')
    return [cluster_preset(draft, bsp, cluster, state.portal_field, stamp=_geometry.stamp,
                           checksum=_geometry.checksum, count=count) for cluster in sides]


def portal_selection(state, draft, bsp, portal):
    return repr((state.scene.session_uid, state.root, state.source, bsp.path, _geometry.stamp,
                 portal.index, draft.revision, draft.token, state.portal_field))


class NWO_OT_CopyPortalPreset(bpy.types.Operator):
    bl_idname = 'nwo.copy_portal_preset'
    bl_label = 'Copy Preset Across Portal'
    bl_description = 'Stage the source cluster’s selected preset on the opposite side of this portal'
    bl_options = {'UNDO', 'INTERNAL'}
    from_front: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})
    selection: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        return NWO_OT_InspectClusterPortal.poll(context) and environment.editable(context)

    def execute(self, context):
        state = browser(context)
        portal = selected_portal(state)
        if portal is None or not environment.editable(context):
            return {'CANCELLED'}
        draft = context.scene.nwo_cluster_draft
        bsp = selected_bsp(state)
        if bsp is None:
            return {'CANCELLED'}
        try:
            if self.selection and self.selection != portal_selection(state, draft, bsp, portal):
                raise ValueError('The cluster selection or draft changed. Choose the copy direction again.')
            back, front = portal_assignments(state, draft, bsp, portal)
            source, target = (front, back) if self.from_front else (back, front)
            if source.value == target.value:
                self.report({'INFO'}, 'Both clusters already use this preset.')
                return {'CANCELLED'}
            stage_row(draft, bsp, _geometry.stamp, target.cluster, state.portal_field, source.value, target.baseline)
        except ValueError as exc:
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}
        redraw()
        return {'FINISHED'}


class NWO_OT_PickCluster(bpy.types.Operator):
    bl_idname = 'nwo.pick_bsp_cluster'
    bl_label = 'Pick Cluster'
    bl_description = 'Click a compiled BSP surface in the main viewport to select its cluster'
    portal: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def description(cls, context, properties):
        if properties.portal:
            return 'Click inside a portal outline. Enable Show Through Geometry to pick through compiled cluster surfaces'
        return cls.bl_description

    def invoke(self, context, event):
        self.viewport = workspaces.main_view(context.screen)
        state = browser(context)
        if self.viewport is None or _geometry is None or state is None:
            return {'CANCELLED'}
        if self.portal:
            if (state.view != 'PORTALS' or not state.show_portals or not _visible_portals
                    or not self.viewport.spaces.active.overlay.show_overlays):
                return {'CANCELLED'}
            self.scope = _visible_portals
        elif not any(cluster.triangles is not None for cluster in _geometry.clusters):
            return {'CANCELLED'}
        self.geometry = _geometry
        self.workspace = context.workspace
        self.scene = context.scene
        context.window.cursor_modal_set('EYEDROPPER')
        context.window_manager.modal_handler_add(self)
        return {'RUNNING_MODAL'}

    def modal(self, context, event):
        if (context.workspace != self.workspace or context.scene != self.scene or self.geometry is not _geometry
                or self.viewport not in tuple(context.screen.areas) or event.type in {'ESC', 'RIGHTMOUSE'}):
            self.cancel(context)
            return {'CANCELLED'}
        state = browser(context)
        if state is None or (self.portal and (self.scope is not _visible_portals or state.view != 'PORTALS'
                             or not state.show_portals or not self.viewport.spaces.active.overlay.show_overlays)):
            self.cancel(context)
            return {'CANCELLED'}
        if event.type != 'LEFTMOUSE' or event.value != 'PRESS':
            return {'PASS_THROUGH'}
        region = next((r for r in self.viewport.regions if r.type == 'WINDOW'), None)
        if region is None:
            self.cancel(context)
            return {'CANCELLED'}
        xy = event.mouse_x - region.x, event.mouse_y - region.y
        if not (0 <= xy[0] < region.width and 0 <= xy[1] < region.height):
            return {'PASS_THROUGH'}
        self.cancel(context)
        rv = self.viewport.spaces.active.region_3d
        coordinates = CoordinateSystem.from_scene(context.scene.nwo)
        rotation = axis_rotation(coordinates.to_halo_rotation).to_3x3()
        origin = rotation @ view3d_utils.region_2d_to_origin_3d(region, rv, xy) * coordinates.to_world_scale
        direction = rotation @ view3d_utils.region_2d_to_vector_3d(region, rv, xy)
        if self.portal:
            index = _overlay.pick_portal(self.geometry, self.scope, origin, direction, xray=state.xray)
            row = next((r for r in state.portals if r.index == index), None)
            if row is None:
                self.report({'INFO'}, 'No visible portal under the cursor.')
                return {'CANCELLED'}
            state.portal = row.name
            return {'FINISHED'}
        index = _overlay.pick(self.geometry, origin, direction)
        if index is None:
            self.report({'INFO'}, 'No compiled surface from this BSP under the cursor.')
            return {'CANCELLED'}
        state.cluster = index
        return {'FINISHED'}

    def cancel(self, context):
        if context.window is not None:
            context.window.cursor_modal_restore()


def draw(layout, context, workspace_source):
    state = browser(context)
    draft = context.scene.nwo_cluster_draft
    source = state.source if state is not None else draft.source or workspace_source
    if state is None:
        layout.operator('nwo.scenario_editing', text='Load Cluster Data', icon='FILE_REFRESH').scenario = source
        structure_inspection.draw_structure_check(layout, context, source)
        return
    row = layout.row(align=True)
    row.label(text=Path(source).name, icon='FILE_BLEND')
    row.operator_context = 'INVOKE_DEFAULT'
    reload = row.operator('nwo.scenario_editing', text='', icon='FILE_REFRESH')
    reload.scenario, reload.reload = source, True
    if environment.pending(draft):
        layout.label(text='Environment changes staged', icon='DOT')
    layout.prop(state, 'view')
    structure_inspection.draw_structure_check(layout, context, source)
    if state.view == 'TERRAIN':
        terrain_painter.draw(layout, context)
        return
    if state.view == 'PRESETS':
        environment.draw_list(layout, context)
        return
    if state.view == 'ACOUSTICS':
        acoustics.draw_list(layout,context)
        return
    if state.view == 'VOLUMES':
        environment_volumes.draw_list(layout,context)
        return
    if state.view == 'BOUNDARIES':
        layout.prop(state, 'xray')
        boundaries.draw(layout, context, state)
        return
    if state.view == 'DESIGNERS':
        from . import designer_zones
        designer_zones.draw_list(layout, context)
        return
    if state.view == 'ZONES':
        from . import zone_sets
        zone_sets.draw_list(layout, context)
        return
    if state.view in structure_inspection.VIEWS:
        structure_inspection.draw_browser(layout, context, state)
        return
    layout.prop_search(state, 'bsp', state, 'bsps')
    if state.view == 'WETNESS':
        wetness.draw_inspector(layout, state, selected_bsp(state))
        return
    if _geometry is None:
        if state.status:
            layout.label(text=state.status[:80], icon='INFO')
        return
    layout.template_list('UI_UL_list', 'foundry_bsp_clusters', state, 'clusters', state, 'cluster', rows=7)
    row = layout.row(align=True)
    row.operator('nwo.frame_bsp_cluster', icon='VIEWZOOM')
    pick = row.row(align=True)
    pick.enabled = any(cluster.triangles is not None for cluster in _geometry.clusters)
    pick.operator_context = 'INVOKE_DEFAULT'
    pick.operator('nwo.pick_bsp_cluster', icon='EYEDROPPER')
    if state.view == 'PORTALS':
        layout.prop(state, 'all_portals')
        row = layout.row(align=True)
        row.prop_search(state, 'portal', state, 'portals')
        pick = row.row(align=True)
        pick.enabled = state.show_portals and bool(_visible_portals)
        pick.operator_context = 'INVOKE_DEFAULT'
        pick.operator('nwo.pick_bsp_cluster', text='', icon='EYEDROPPER').portal = True
    for field in ('show_surface', 'show_bounds', 'show_portals', 'xray'):
        layout.prop(state, field)
    if state.status:
        layout.label(text='Some compiled surfaces could not be displayed.', icon='INFO')


def draw_assignment(layout, context, state, bsp, index, field):
    value, restriction = tags.read_assignment(_catalog, bsp.path, len(_geometry.clusters), index, field)
    label, _ = tags.FIELDS[field]
    draft = context.scene.nwo_cluster_draft
    if stale_geometry(draft, bsp):
        restriction = 'The compiled BSP changed. Reload Cluster Data before editing.'
    change = draft.changes.get(change_id(bsp, index, field))
    selected = change.value if change is not None else value
    name = dict(tags.choices(_catalog, field)).get(selected, 'Unavailable' if selected is None else f'Index {selected}')
    row = layout.row(align=True)
    row.label(text=label)
    if restriction or draft.revision != _catalog.revision:
        row.label(text=name, icon='LOCKED')
        for line in wrap(restriction or 'Reload Cluster Data before editing.', width=55):
            layout.label(text=line)
    else:
        row.operator_context = 'INVOKE_DEFAULT'
        operator = row.operator('nwo.cluster_assignment', text=name, icon='DOT' if change else 'DOWNARROW_HLT')
        operator.field, operator.cluster = field, index
        operator.stamp, operator.source = _geometry.stamp, state.source
        operator.bsp_path, operator.revision = bsp.path, _catalog.revision
    if selected is not None and selected >= 0 and draft.environment_ready:
        palette = tags.FIELDS[field][1]
        presets = [item for item in draft.presets if item.category == palette]
        if selected < len(presets):
            row.operator('nwo.environment_edit_preset', text='', icon='PREFERENCES').preset = presets[selected].key


def draw_zone_set(layout, state, bsp):
    zone = zone_set(state)
    if zone is None:
        layout.label(text='Select a zone set.')
        return
    layout.label(text=zone.name, icon='GROUP')
    for entry in _catalog.bsps:
        if entry.index in zone.bsp_indices:
            layout.label(text=f'{entry.index} · {entry.name}', icon='RADIOBUT_ON' if entry == bsp else 'CHECKMARK')
    if not zone.bsp_indices:
        layout.label(text='This zone set loads no referenced BSPs.')
    if bsp is not None and bsp.index not in zone.bsp_indices:
        layout.label(text=f'{bsp.name} is outside this zone set.', icon='INFO')


class NWO_PT_ClusterInspector(bpy.types.Panel):
    bl_label = 'BSP & Cluster Inspector'
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = workspaces.INSPECTOR_TAB

    @classmethod
    def poll(cls, context):
        state = context.window_manager.nwo_cluster_browser
        return workspaces.mode(context.workspace) == 'BSP' and (state.scene != context.scene or state.view not in {'WETNESS', 'TERRAIN'})

    def draw(self, context):
        layout = self.layout
        state = browser(context)
        if state is None:
            layout.label(text='Load the scenario’s cluster data.')
            return
        bsp = selected_bsp(state)
        if state.view == 'ACOUSTICS':
            acoustics.draw_inspector(layout,context)
            self.draw_error(layout,context)
            return
        if state.view == 'VOLUMES':
            environment_volumes.draw_inspector(layout,context)
            self.draw_error(layout,context)
            return
        if state.view == 'PRESETS':
            environment.draw_inspector(layout, context)
            self.draw_error(layout, context)
            return
        if state.view == 'DESIGNERS':
            from . import designer_zones
            designer_zones.draw_inspector(layout, context)
            return
        if state.view == 'ZONES':
            from . import zone_sets
            zone_sets.draw_inspector(layout, context)
            return
        if state.view in structure_inspection.VIEWS:
            structure_inspection.draw_inspector(layout, context, state)
            if state.view == 'SEAMS':
                self.draw_live_visibility(layout, context, state, (('SEAM_EDGES', 'Seam Edges'),
                    ('SEAM_TRIANGLES', 'Seam Triangles'), ('SEAM_TRIANGLE_STATUS', 'Seam Triangle Status')))
            return
        if bsp is None or _geometry is None:
            layout.label(text=state.status[:100] if state.status else 'Select a BSP.')
            return
        layout.label(text=bsp.name, icon='MESH_DATA')
        if state.view == 'PORTALS':
            self.draw_portal(layout, context, state, bsp)
            self.draw_live_visibility(layout, context, state)
            self.draw_error(layout, context)
            return
        record = _catalog.main.get(tags.key(bsp.path))
        if record is not None and (record.checksum != _geometry.checksum or len(record.fields['acoustics']) != len(_geometry.clusters)):
            box = layout.box()
            box.label(text='Scenario cluster metadata is outdated.', icon='INFO')
            box.operator_context = 'INVOKE_DEFAULT'
            box.operator('nwo.reconcile_clusters', icon='FILE_REFRESH')
        draw_assignment(layout.box(), context, state, bsp, -1, tags.DEFAULT_ACOUSTICS)
        if not 0 <= state.cluster < len(_geometry.clusters):
            layout.label(text='Select a cluster.')
            return
        cluster = _geometry.clusters[state.cluster]
        box = layout.box()
        box.label(text=f'Cluster {state.cluster}')
        for field in tags.ASSIGNMENTS:
            draw_assignment(box, context, state, bsp, state.cluster, field)
        self.draw_error(box, context)
        sky_draft = skies.draft_for(context.scene)
        palette, default = _catalog.skies, bsp.default_sky
        if sky_draft and (sky_draft.source, sky_draft.root) == (state.source, state.root):
            palette = tuple(row.scenery for row in sky_draft.skies)
            if bsp.index < len(sky_draft.bsps):
                default = sky_draft.bsps[bsp.index].default
        sky_index = skies.tags.resolve_bsp_default(cluster.sky, default, len(palette))
        sky = palette[sky_index] if 0 <= sky_index < len(palette) else ''
        label = 'BSP Default Sky' if sky_index != cluster.sky else 'Compiled Sky'
        box.label(text=f'{label} · ' + (Path(sky.replace('\\', '/')).stem if sky else 'Unassigned'), icon='LOCKED')
        if state.status:
            for line in wrap(state.status, width=55):
                layout.label(text=line)

    @staticmethod
    def draw_error(layout, context):
        from .. import game_view
        live = game_view._live
        controller = getattr(live, 'sapien_sync', None)
        if controller is not None and live.scene == context.scene and hasattr(controller, 'clusters'):
            for line in wrap(controller.clusters.error, width=55):
                layout.label(text=line, icon='ERROR')

    @staticmethod
    def draw_portal(layout, context, state, bsp):
        portal = selected_portal(state)
        if portal is None:
            if not _visible_portals:
                layout.label(text='No portals touch this cluster.' if _geometry.portals else 'This BSP has no compiled portals.')
                return
            neighbours = {i for p in _geometry.portals if state.cluster in (p.back_cluster, p.front_cluster)
                          for i in (p.back_cluster, p.front_cluster) if 0 <= i < len(_geometry.clusters) and i != state.cluster}
            layout.label(text=f'{len(_visible_portals)} portal records in view')
            if neighbours:
                layout.label(text='Adjacent clusters: ' + ', '.join(map(str, sorted(neighbours))))
            return
        row = layout.row(align=True)
        row.label(text=f'Portal {portal.index} · Compiled', icon='LOCKED')
        frame = row.row(align=True)
        frame.enabled = bool(portal.vertices)
        frame.operator('nwo.inspect_cluster_portal', text='Frame', icon='VIEWZOOM').action = 'FRAME'
        row = layout.row(align=True)
        for side, index in (('BACK', portal.back_cluster), ('FRONT', portal.front_cluster)):
            item = row.row(align=True)
            item.enabled = 0 <= index < len(_geometry.clusters)
            text = f'{side.title()} · Cluster {index}' if item.enabled else f'{side.title()} · No cluster'
            item.operator('nwo.inspect_cluster_portal', text=text, icon='FORWARD').action = side
        labels = ('One-way', 'No-way', 'AI deafening', 'Blocks sound', 'Door')
        flags = (portal.one_way, portal.no_way, portal.ai_deafening, portal.blocks_sounds, portal.is_door)
        for label, flag in zip(labels, flags):
            if flag:
                layout.label(text=label, icon='CHECKMARK')
        if not any(flags):
            layout.label(text='No special portal flags')
        if not environment.editable(context):
            return
        box = layout.box()
        box.prop(state, 'portal_field')
        draft = context.scene.nwo_cluster_draft
        try:
            back, front = portal_assignments(state, draft, bsp, portal)
        except ValueError as exc:
            for line in wrap(str(exc), width=55):
                box.label(text=line, icon='INFO')
            record = _catalog.main.get(tags.key(bsp.path))
            if record is not None and record.checksum != _geometry.checksum:
                box.operator_context = 'INVOKE_DEFAULT'
                box.operator('nwo.reconcile_clusters', icon='FILE_REFRESH')
            return
        box.label(text=f'Back · {back.label}')
        box.label(text=f'Front · {front.label}')
        row = box.row(align=True)
        row.enabled = back.value != front.value
        selection = portal_selection(state, draft, bsp, portal)
        for reverse, text in ((False, 'Copy Back to Front'), (True, 'Copy Front to Back')):
            op = row.operator('nwo.copy_portal_preset', text=text)
            op.from_front, op.selection = reverse, selection

    @staticmethod
    def draw_live_visibility(layout, context, state, controls=(('VISIBLE_CLUSTERS', 'Visible Clusters'),
                                                              ('PORTALS_VISIBLE', 'Visible Cluster Portals'))):
        from .. import game_view, haloscript_toggle
        live = game_view._live
        source = Path(state.source).relative_to(state.root).with_suffix('')
        if (live is None or live.scene != context.scene or live.suspended or live.session.protocol.game != 'reach'
                or tags.key(live.map[0]).removesuffix('.scenario') != tags.key(source)):
            return
        box = layout.box()
        box.label(text='Live Visibility', icon='HIDE_OFF')
        for action, label in controls:
            haloscript_toggle.draw(box, context, f'QUICK:{action}', label, live.session)


def clear():
    global _catalog, _geometry, _request, _visible_portals, _display_key
    from . import zone_build
    zone_build.shutdown()
    cubemap_build.shutdown()
    seam_build.shutdown()
    structure_inspection.shutdown()
    boundaries.clear()
    wetness.wetness_build.shutdown()
    wetness.clear_preview()
    wetness.clear_instances()
    object_probes.clear()
    _display_key = None
    environment._cache.clear()
    environment._pending_cache.clear()
    environment_assignments.clear()
    if bpy.app.timers.is_registered(finish_geometry):
        bpy.app.timers.unregister(finish_geometry)
    if _request is not None:
        _request.cancel()
    _catalog = _geometry = _request = None
    _visible_portals = ()
    _enum_items.clear()
    _catalogs.clear(); _saved_catalogs.clear(); _bsp_stamps.clear()
    _overlay.clear()


classes = (*environment.classes, *environment_assignments.classes, NWO_BspListRow, NWO_ClusterBrowser, NWO_ClusterChange, NWO_ClusterDraft,
           NWO_OT_ClusterAssignment, NWO_OT_FrameCluster, NWO_OT_InspectClusterPortal, NWO_OT_CopyPortalPreset,
           *seam_clusters.classes,
           *structure_designs.classes,
           NWO_OT_PickCluster, NWO_PT_ClusterInspector,
           structure_inspection.NWO_OT_FrameBspInspection, structure_inspection.NWO_OT_CursorToReviewedFloor,
           structure_inspection.NWO_OT_CheckStructureTags, structure_inspection.NWO_OT_FrameStructureLight,
           object_probes.NWO_OT_LoadBspObjectProbes,
           cubemap_build.NWO_CubemapBuildZone, cubemap_build.NWO_OT_BuildScenarioCubemaps,
           seam_build.NWO_OT_CompileSeamPreview,
           cubemaps.NWO_OT_EditScenarioCubemaps,
           terrain_painter.NWO_OT_TerrainBlendChannel, terrain_painter.NWO_OT_SaveTerrainBlendChannel,
           terrain_painter.NWO_OT_ReloadTerrainBlendChannel, terrain_painter.NWO_OT_ReimportTerrainBitmap,
           terrain_painter.NWO_OT_SaveTerrainPaint,
           terrain_painter.NWO_OT_FinishTerrainSurface,
           wetness.NWO_OT_InspectWetnessMask, wetness.NWO_OT_PreviewClusterWetness, wetness.NWO_OT_SetSurfaceWetness,
           wetness.NWO_OT_LoadWetnessInstances, wetness.NWO_OT_SetWetnessProbe, wetness.NWO_OT_FrameWetnessInstance,
           wetness.NWO_OT_LoadWetnessAirprobes, wetness.NWO_OT_EditWetnessAirprobe, wetness.NWO_OT_SetWetnessAirprobe,
           wetness.NWO_MT_AirprobeGroupExposure,
           wetness.NWO_OT_DiscardWetnessEdits, wetness.NWO_OT_RetryLiveWetness, NWO_OT_WetnessBrush)


def register():
    global _draw_handle
    from . import zone_sets
    zone_sets.register()
    from . import designer_zones
    designer_zones.register()
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.WindowManager.nwo_cluster_browser = bpy.props.PointerProperty(type=NWO_ClusterBrowser)
    bpy.types.Scene.nwo_cluster_draft = bpy.props.PointerProperty(type=NWO_ClusterDraft)
    environment_volumes.register()
    acoustics.register()
    boundaries.register()
    airprobes.register()
    bpy.app.handlers.undo_post.append(cubemaps.restore_browser)
    bpy.app.handlers.redo_post.append(cubemaps.restore_browser)
    skies.register()
    wetness.register_history()
    bpy.types.IMAGE_HT_header.append(terrain_painter.image_header)
    bpy.types.VIEW3D_HT_header.append(terrain_painter.surface_header)
    bpy.app.handlers.save_pre.append(terrain_painter.pack_canvases)
    if not bpy.app.background:
        _draw_handle = bpy.types.SpaceView3D.draw_handler_add(draw_overlay, (), 'WINDOW', 'POST_VIEW')


def unregister():
    global _draw_handle, _executor
    from . import zone_sets
    zone_sets.unregister()
    from . import designer_zones
    designer_zones.unregister()
    if _draw_handle is not None:
        bpy.types.SpaceView3D.draw_handler_remove(_draw_handle, 'WINDOW')
        _draw_handle = None
    clear()
    acoustics.unregister()
    skies.unregister()
    wetness.unregister_history()
    bpy.types.IMAGE_HT_header.remove(terrain_painter.image_header)
    bpy.types.VIEW3D_HT_header.remove(terrain_painter.surface_header)
    bpy.app.handlers.save_pre.remove(terrain_painter.pack_canvases)
    boundaries.unregister()
    airprobes.unregister()
    bpy.app.handlers.undo_post.remove(cubemaps.restore_browser)
    bpy.app.handlers.redo_post.remove(cubemaps.restore_browser)
    environment_volumes.unregister()
    if _executor is not None:
        _executor.shutdown(wait=False, cancel_futures=True)
        _executor = None
    del bpy.types.Scene.nwo_cluster_draft
    del bpy.types.WindowManager.nwo_cluster_browser
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
