"""Scene-owned soft-boundary drafts and a compiled ceiling outline preview."""
from collections import defaultdict
from pathlib import Path
from textwrap import wrap
from time import monotonic
from uuid import uuid4

import bpy
from bpy_extras import view3d_utils
from mathutils import Vector
from mathutils.bvhtree import BVHTree

from ...coordinate_system import CoordinateSystem, axis_rotation
from ...tags import scenario_boundaries as tags
from . import ceiling_geometry
from .objective_overlay import Overlay


LIVE_PROBE = 'LIVE_SOFT_BOUNDARY'
_probe_key = None
_sharing_preview = False
_geometry = {}
# The scene keeps the preview key in its undo history. The overlays use the
# mesh snapshot until Save Scenario Tag publishes the compiled geometry.
_preview_geometry = {}
_overlay = Overlay()
_all_overlay = Overlay()


def changed(self, context):
    from .. import game_view
    controller = getattr(game_view._live, 'sapien_sync', None)
    sampler = getattr(controller, 'boundaries', None)
    if sampler and self.id_data == controller.view.scene:
        sampler.dirty = True


def overlay_changed(_draft, _context):
    from .clusters import redraw
    redraw()


def preview_changed(self, context):
    global _sharing_preview
    if _sharing_preview:
        return
    _sharing_preview = True
    try:
        for row in self.id_data.nwo_boundary_draft.ceilings:
            if row.boundary == self.boundary and row.preview != self.preview:
                row.preview = self.preview
    finally:
        _sharing_preview = False
    changed(self, context)


class NWO_CeilingOverride(bpy.types.PropertyGroup):
    label: bpy.props.StringProperty()
    boundary: bpy.props.StringProperty()
    kind: bpy.props.IntProperty()
    saved: bpy.props.BoolProperty()
    flags: bpy.props.IntProperty()
    ignore_bipeds: bpy.props.BoolProperty(name=tags.FLAGS[0], update=changed)
    ignore_vehicles: bpy.props.BoolProperty(name=tags.FLAGS[1], update=changed)
    ignore_camera: bpy.props.BoolProperty(name=tags.FLAGS[2], update=changed)
    ignore_huge_vehicles: bpy.props.BoolProperty(name=tags.FLAGS[3], update=changed)
    preview: bpy.props.EnumProperty(name='Live Group Preview', description='Boundaries with the same name share this preview', items=(
        ('DEFAULT', 'Engine Default', 'Restore the loaded preview state'),
        ('ENABLED', 'Enabled', 'Enable this group of boundaries in the current Sapien session'),
        ('DISABLED', 'Disabled', 'Disable this group of boundaries in the current Sapien session')),
        default='DEFAULT', update=preview_changed, options={'SKIP_SAVE'})


FLAG_PROPERTIES = ('ignore_bipeds', 'ignore_vehicles', 'ignore_camera', 'ignore_huge_vehicles')


class NWO_BoundaryDraft(bpy.types.PropertyGroup):
    source: bpy.props.StringProperty()
    root: bpy.props.StringProperty()
    baseline: bpy.props.StringProperty()
    ceilings: bpy.props.CollectionProperty(type=NWO_CeilingOverride)
    index: bpy.props.IntProperty(default=0)
    design: bpy.props.StringProperty()
    designs: bpy.props.CollectionProperty(type=ceiling_geometry.NWO_CeilingDesignChoice)
    geometry_preview: bpy.props.StringProperty(options={'HIDDEN'})
    overlays_expanded: bpy.props.BoolProperty(name='Boundary Overlays')
    show_acceleration: bpy.props.BoolProperty(name='Acceleration', description='Draw acceleration ceilings in blue', update=overlay_changed)
    show_soft_kill: bpy.props.BoolProperty(name='Soft Kill', description='Draw Soft Kill surfaces in red', update=overlay_changed)
    show_slip_surface: bpy.props.BoolProperty(name='Slip Surface', description='Draw Slip Surfaces in green', update=overlay_changed)
    show_face_direction: bpy.props.BoolProperty(name='Face Direction', description='Show the front direction of each triangle',
                                                update=overlay_changed)
    overlay_class: bpy.props.EnumProperty(name='Acceleration Class', items=(
        ('ALL', 'All', 'Show all acceleration ceilings'),
        ('BIPED', 'Bipeds', 'Hide acceleration ceilings that ignore bipeds'),
        ('VEHICLE', 'Vehicles', 'Hide acceleration ceilings that ignore vehicles'),
        ('CAMERA', 'Camera', 'Hide acceleration ceilings that ignore the camera'),
        ('HUGE_VEHICLE', 'Huge Vehicles', 'Hide acceleration ceilings that ignore huge vehicles')), update=overlay_changed)
    surfaces_enabled: bpy.props.BoolProperty(name='Soft-Surface Thresholds',
        description='Override the default thresholds for this scenario', update=changed)
    unclamped_thresholds: bpy.props.BoolProperty(options={'HIDDEN'})
    biped: bpy.props.FloatProperty(name=tags.SURFACES[0][1], soft_min=0, soft_max=tags.SURFACES[0][2], precision=4, update=changed)
    dead_biped: bpy.props.FloatProperty(name=tags.SURFACES[1][1], soft_min=0, soft_max=tags.SURFACES[1][2], precision=4, update=changed)
    vehicle: bpy.props.FloatProperty(name=tags.SURFACES[2][1], soft_min=0, soft_max=tags.SURFACES[2][2], precision=4, update=changed)
    debris: bpy.props.FloatProperty(name=tags.SURFACES[3][1], soft_min=0, soft_max=tags.SURFACES[3][2], precision=4, update=changed)


SURFACE_PROPERTIES = ('biped', 'dead_biped', 'vehicle', 'debris')
OVERLAY_PROPERTIES = ('show_acceleration', 'show_soft_kill', 'show_slip_surface')
OVERLAY_COLOURS = ((.28, .68, 1., .92), (1., .27, .21, .92), (.26, .93, .65, .92))
OVERLAY_FLAGS = {'BIPED': 1, 'VEHICLE': 2, 'CAMERA': 4, 'HUGE_VEHICLE': 8}


def append_ceiling(draft, ceiling, *, saved=False):
    preview = next((row.preview for row in draft.ceilings if row.boundary == ceiling.name), 'DEFAULT')
    row = draft.ceilings.add()
    row.boundary, row.kind, row.flags = ceiling.name, ceiling.kind, ceiling.flags
    row.label = ceiling.name or 'Unnamed Boundary'
    row.saved = saved
    for bit, attr in enumerate(FLAG_PROPERTIES):
        setattr(row, attr, bool(ceiling.flags & (1 << bit)))
    if preview != 'DEFAULT':
        row.preview = preview


def append_design_boundaries(draft, outlines):
    listed = {(row.boundary, row.kind) for row in draft.ceilings}
    for name, kind in outlines:
        if (name, kind) not in listed:
            append_ceiling(draft, tags.Ceiling(name, kind, tags.design_flags(kind)))


def threshold_inputs(draft, previous):
    values = tuple(getattr(draft, prop) for prop in SURFACE_PROPERTIES)
    if previous is None or draft.unclamped_thresholds:
        return values
    # Older .blend files stored the slider's clipped display value. Recover
    # each untouched class independently, preserving edits to the other three.
    clipped = tags.surface_values(tuple(min(limit, max(0., v)) for v, (_, _, limit) in zip(previous, tags.SURFACES)))
    return tuple(old if v == clip else v for old, v, clip in zip(previous, values, clipped))


def surface_override(draft, saved):
    return tags.surface_values(threshold_inputs(draft, saved), saved) if draft.surfaces_enabled else None


def read_draft(draft):
    before = tags.Settings.decode(draft.baseline)
    rows = []
    for row in draft.ceilings:
        flags = ceiling_flags(row)
        if row.saved or (row.boundary and flags != tags.design_flags(row.kind)):
            rows.append(tags.Ceiling(row.boundary, row.kind, flags))
    ceilings = dict(zip(tags.keys(rows), rows))
    authored = tuple(ceilings.pop(key) for key in tags.keys(before.ceilings))
    return before, tags.Settings((*authored, *ceilings.values()), surface_override(draft, before.surfaces))


def ceiling_keys(draft):
    return tags.keys(tags.Ceiling(row.boundary, row.kind, 0) for row in draft.ceilings)


def preview_settings(draft):
    return {key: row.preview == 'ENABLED' for key, row in zip(ceiling_keys(draft), draft.ceilings)
            if row.preview != 'DEFAULT'}


def ceiling_flags(row):
    return (row.flags & ~0xf) | sum(1 << i for i, prop in enumerate(FLAG_PROPERTIES) if getattr(row, prop))


def edit_for(scene, path, root):
    draft = getattr(scene, 'nwo_boundary_draft', None)
    if draft is None or not draft.baseline or (draft.source, draft.root) != (str(path), str(root)):
        return None
    before, after = read_draft(draft)
    return (before, after) if before != after else None


def accept_saved(scene, result):
    if result is None:
        return lambda: None
    draft = scene.nwo_boundary_draft
    baseline = draft.baseline
    saved_flags = tuple(row.saved for row in draft.ceilings)
    for row in draft.ceilings:
        if not row.saved and row.boundary and ceiling_flags(row) != tags.design_flags(row.kind):
            row.saved = True
    draft.baseline = result.encode()

    def restore():
        draft.baseline = baseline
        for row, saved in zip(draft.ceilings, saved_flags):
            row.saved = saved

    return restore


def reconcile_catalog(draft, outlines):
    fields = ('label', 'boundary', 'kind', 'saved', 'flags', *FLAG_PROPERTIES, 'preview')
    original = tuple(tuple(getattr(row, field) for field in fields) for row in draft.ceilings)
    index = draft.index
    selected = index
    for i in reversed(range(len(draft.ceilings))):
        row = draft.ceilings[i]
        if not row.saved and (row.boundary, row.kind) not in outlines:
            draft.ceilings.remove(i)
            if i < selected:
                selected -= 1
    append_design_boundaries(draft, outlines)
    draft.index = max(0, min(selected, len(draft.ceilings) - 1))
    changed(draft, None)

    def restore():
        draft.ceilings.clear()
        for values in original:
            row = draft.ceilings.add()
            for field, value in zip(fields, values):
                setattr(row, field, value)
        draft.index = index
        changed(draft, None)

    return restore


def refresh_designs(scene, path, root, updates):
    """Update compiled outlines and names when Save publishes a design."""
    draft = scene.nwo_boundary_draft
    identity = str(root), str(path)
    if (draft.root, draft.source) != identity:
        return lambda: None
    _, outlines = tags.catalog(path, root, design_updates=updates)
    original_geometry = _geometry.get(identity)
    original_preview = draft.geometry_preview
    _geometry[identity] = outlines
    draft.geometry_preview = ''
    restore_catalog = reconcile_catalog(draft, outlines)

    def restore():
        if original_geometry is None:
            _geometry.pop(identity, None)
        else:
            _geometry[identity] = original_geometry
        draft.geometry_preview = original_preview
        restore_catalog()

    return restore


def refresh_draft_geometry(scene, source, root, surfaces):
    draft = scene.nwo_boundary_draft
    if (draft.source, draft.root) == (source, root):
        _, outlines = tags.catalog(source, root, draft_surfaces=surfaces)
        revision = uuid4().hex
        reconcile_catalog(draft, outlines)
        _preview_geometry[revision] = outlines
        draft.geometry_preview = revision


def load(context, path, root, *, reload=False, discard=False):
    draft = context.scene.nwo_boundary_draft
    path, root = str(path), str(root)
    identity = root, path
    current = draft.root, draft.source
    if draft.baseline and not draft.unclamped_thresholds:
        values = threshold_inputs(draft, tags.Settings.decode(draft.baseline).surfaces)
        for attr, value in zip(SURFACE_PROPERTIES, values):
            setattr(draft, attr, value)
        draft.unclamped_thresholds = True
    if not reload and draft.baseline and identity == current and identity in _geometry:
        append_design_boundaries(draft, boundary_outlines(draft))
        return
    pending = draft.baseline and edit_for(context.scene, draft.source, draft.root)
    if pending and not discard and (reload or current != identity):
        raise ValueError('Save your boundary edits before loading different Boundary Settings.')
    settings, outlines = tags.catalog(path, root)
    _geometry[identity] = outlines
    if not reload and draft.baseline and identity == current:
        append_design_boundaries(draft, outlines)
        ceiling_geometry.choices(draft)
        return
    draft.root, draft.source, draft.baseline = root, path, settings.encode()
    draft.geometry_preview = ''
    ceiling_geometry.choices(draft)
    draft.ceilings.clear()
    for ceiling in settings.ceilings:
        append_ceiling(draft, ceiling, saved=True)
    append_design_boundaries(draft, outlines)
    draft.surfaces_enabled = settings.surfaces is not None
    draft.unclamped_thresholds = True
    for attr, value in zip(SURFACE_PROPERTIES, settings.surfaces or (0.,) * 4):
        setattr(draft, attr, value)
    draft.index = 0


class NWO_UL_Boundaries(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        row = layout.row()
        row.label(text=item.label, icon='MOD_PHYSICS')
        if 0 <= item.kind < len(tags.KINDS):
            row.label(text=tags.KINDS[item.kind])


def boundary_outlines(draft):
    return _preview_geometry.get(draft.geometry_preview, _geometry.get((draft.root, draft.source), {}))


def hidden_acceleration(draft):
    flag = OVERLAY_FLAGS.get(draft.overlay_class, 0)
    flags = {}
    if flag:
        for row in draft.ceilings:
            if row.kind == 0:
                flags.setdefault(row.boundary, ceiling_flags(row))
    return frozenset(name for name, value in flags.items() if value & flag)


def pickable_boundaries(context, draft, outlines):
    hidden = hidden_acceleration(draft)
    visible = tuple(getattr(draft, prop) for prop in OVERLAY_PROPERTIES)
    keys = {identity for identity in outlines if 0 <= identity[1] < len(visible) and visible[identity[1]]
            and (identity[1] != 0 or identity[0] not in hidden)}
    if 0 <= draft.index < len(draft.ceilings) and ceiling_geometry.visible_edit_mesh(context) is None:
        row = draft.ceilings[draft.index]
        keys.add((row.boundary, row.kind))
    return keys


def pick_trees(outlines, keys):
    sources = defaultdict(list)
    for path, identity, triangles in getattr(outlines, 'sources', ()):
        if identity in keys and triangles:
            sources[path].append((identity, triangles))
    trees = {}
    for path, parts in sources.items():
        points, faces, owners = [], [], []
        for identity, triangles in parts:
            for triangle in triangles:
                first = len(points)
                points.extend(triangle)
                faces.append((first, first + 1, first + 2))
                owners.append(identity)
        trees[path] = BVHTree.FromPolygons(points, faces, all_triangles=True), owners
    return trees


def pick_boundary(trees, origin, direction, preferred=None):
    best = None
    for path, (tree, owners) in trees.items():
        position, _, index, distance = tree.ray_cast(origin, direction)
        if index is None:
            continue
        if (best is None or distance < best[3] - .0001
                or (abs(distance - best[3]) <= .0001 and path == preferred)):
            best = path, owners[index], position, distance
    return best


class NWO_OT_PickScenarioBoundary(bpy.types.Operator):
    bl_idname = 'nwo.pick_scenario_boundary'
    bl_label = 'Pick Boundary'
    bl_description = 'Click inside a visible boundary outline to select its structure design and list entry'
    bl_options = {'INTERNAL'}

    @classmethod
    def poll(cls, context):
        from . import clusters, workspaces

        state = clusters.browser(context)
        if not state or state.view != 'BOUNDARIES' or workspaces.mode(context.workspace) != 'BSP':
            return False
        draft = context.scene.nwo_boundary_draft
        return (draft.root, draft.source) == (state.root, state.source)

    def invoke(self, context, _event):
        from .. import game_view, game_view_play
        from . import workspaces

        self.viewport = workspaces.main_view(context.screen)
        if self.viewport is None or not self.viewport.spaces.active.overlay.show_overlays:
            self.report({'INFO'}, 'Show viewport overlays to pick a boundary.')
            return {'CANCELLED'}
        self.view = game_view._live
        if self.view and (self.view.scene != context.scene or self.view.area != self.viewport):
            self.view = None
        if self.view and (self.view.camera_source != 'BLENDER' or game_view_play.active(self.view)):
            self.report({'INFO'}, 'Switch to Editor View to pick a boundary.')
            return {'CANCELLED'}
        draft, self.preferred, _ = ceiling_geometry.chosen(context.scene)
        self.outlines = boundary_outlines(draft)
        self.keys = pickable_boundaries(context, draft, self.outlines)
        self.trees = pick_trees(self.outlines, self.keys) if self.outlines else {}
        if not self.trees:
            self.report({'INFO'}, 'Enable a boundary overlay to pick its surfaces.')
            return {'CANCELLED'}
        self.scene, self.workspace = context.scene, context.workspace
        self.map_token = (self.view.map, self.view.connections) if self.view else None
        self.pixel = self.future = self.timer = None
        context.window.cursor_modal_set('EYEDROPPER')
        context.window_manager.modal_handler_add(self)
        return {'RUNNING_MODAL'}

    def cancel(self, context):
        if self.timer is not None:
            context.window_manager.event_timer_remove(self.timer)
            self.timer = None
        if self.future is not None:
            self.future.cancel()
        if context.window is not None:
            context.window.cursor_modal_restore()

    def modal(self, context, event):
        from .. import game_view, game_view_placement, game_view_play
        from . import clusters
        from ...game import game_view_geometry as geometry
        from ...game.game_view_display import contains, content_rect

        state = clusters.browser(context)
        draft = context.scene.nwo_boundary_draft
        if (event.type in {'ESC', 'RIGHTMOUSE', 'WINDOW_DEACTIVATE'} or context.scene != self.scene
                or context.workspace != self.workspace or not state or state.view != 'BOUNDARIES'
                or (draft.root, draft.source) != (state.root, state.source)
                or not context.screen or self.viewport not in tuple(context.screen.areas)
                or not self.viewport.spaces.active.overlay.show_overlays or boundary_outlines(draft) is not self.outlines
                or (self.view and (game_view._live is not self.view or self.view.camera_source != 'BLENDER'
                                   or game_view_play.active(self.view)
                                   or self.map_token != (self.view.map, self.view.connections)))):
            self.cancel(context)
            return {'CANCELLED'}
        region = next((r for r in self.viewport.regions if r.type == 'WINDOW'), None)
        if region is None:
            self.cancel(context)
            return {'CANCELLED'}
        if self.pixel is None:
            if event.type != 'LEFTMOUSE' or event.value != 'PRESS':
                return {'PASS_THROUGH'}
            pixel = event.mouse_x - region.x, event.mouse_y - region.y
            if not contains(content_rect(self.viewport, region), pixel):
                return {'PASS_THROUGH'}
            self.pixel = pixel
            self.deadline = monotonic() + 1.5
        elif event.type != 'TIMER':
            return {'RUNNING_MODAL'}
        if pickable_boundaries(context, draft, self.outlines) != self.keys:
            self.cancel(context)
            return {'CANCELLED'}
        if self.view and not state.xray:
            try:
                if self.future is None:
                    self.future = game_view_placement.depth_frame(self.view)
                if not self.future.done():
                    raise game_view_placement.SurfaceCameraPending('Waiting for game depth.')
                frame, stamp = self.future.result()
                if monotonic() - stamp > .5:
                    raise ValueError('Wait for a fresh game frame.')
                with context.temp_override(area=self.viewport, region=region):
                    uv = game_view_placement.surface_uv(bpy.context, frame, self.pixel)
                if not 0 <= uv[0] < 1 or not 0 <= uv[1] < 1:
                    raise ValueError('Click inside the rendered game image.')
                x, y = int(uv[0] * frame[0]), int(uv[1] * frame[1])
                sample = geometry.depth_sample_uv(x, y, frame[:2], geometry.source_size(frame))
                origin, direction = map(Vector, geometry.ray(frame[6], sample))
            except (OSError, RuntimeError, ValueError) as exc:
                if self.future is not None and self.future.done():
                    self.future = None
                if monotonic() < self.deadline:
                    if self.timer is None:
                        self.timer = context.window_manager.event_timer_add(.05, window=context.window)
                    return {'RUNNING_MODAL'}
                self.cancel(context)
                self.report({'INFO'}, str(exc))
                return {'CANCELLED'}
            hit = pick_boundary(self.trees, origin, direction, self.preferred)
            if hit is not None and not geometry.visible(frame, hit[2], uv):
                hit = None
        else:
            rv = self.viewport.spaces.active.region_3d
            cs = CoordinateSystem.from_scene(context.scene.nwo)
            rotation = axis_rotation(cs.to_halo_rotation).to_3x3()
            origin = view3d_utils.region_2d_to_origin_3d(region, rv, self.pixel)
            direction = view3d_utils.region_2d_to_vector_3d(region, rv, self.pixel)
            hit = pick_boundary(self.trees, rotation @ origin * cs.to_world_scale, rotation @ direction, self.preferred)
            if hit is not None and not state.xray:
                limit = hit[3] / cs.to_world_scale - .005
                if limit > 0 and context.scene.ray_cast(context.evaluated_depsgraph_get(), origin, direction, distance=limit)[0]:
                    hit = None
        self.cancel(context)
        if hit is None:
            self.report({'INFO'}, 'No visible boundary under the cursor.')
            return {'CANCELLED'}
        path, identity, _, _ = hit
        index = draft.index
        if not 0 <= index < len(draft.ceilings) or (draft.ceilings[index].boundary, draft.ceilings[index].kind) != identity:
            index = next((i for i, row in enumerate(draft.ceilings) if (row.boundary, row.kind) == identity), None)
            if index is None:
                return {'CANCELLED'}
            draft.index = index
        draft.design = next((choice.name for choice in draft.designs if Path(choice.path) == path), '')
        if not draft.design:
            self.report({'INFO'}, f'{path.name} is outside this project’s editable structure designs.')
        clusters.redraw()
        return {'FINISHED'}


class NWO_OT_FrameScenarioBoundary(bpy.types.Operator):
    bl_idname = 'nwo.frame_scenario_boundary'
    bl_label = 'Frame Boundary'
    bl_description = 'Fit the editor view to the selected boundary outline across structure designs'

    @classmethod
    def poll(cls, context):
        from .. import game_view, game_view_play
        from . import workspaces

        draft = context.scene.nwo_boundary_draft
        if (workspaces.mode(context.workspace) != 'BSP' or not 0 <= draft.index < len(draft.ceilings)
                or not context.screen or not any(area.type == 'VIEW_3D' for area in context.screen.areas)):
            return False
        view = game_view._live
        if view and view.scene == context.scene and (view.camera_source != 'BLENDER' or game_view_play.active(view)):
            cls.poll_message_set('Switch to Editor View to frame a boundary.')
            return False
        row = draft.ceilings[draft.index]
        if not boundary_outlines(draft).get((row.boundary, row.kind)):
            cls.poll_message_set('This boundary has no surface outline to frame.')
            return False
        return True

    def execute(self, context):
        from .objectives import frame_points

        draft = context.scene.nwo_boundary_draft
        row = draft.ceilings[draft.index]
        coordinates = CoordinateSystem.from_scene(context.scene.nwo)
        triangles = boundary_outlines(draft).get((row.boundary, row.kind), ())
        vertices = {point for tri in triangles for point in tri}
        points = [coordinates.position(point, world_units=True) for point in vertices]
        if frame_points(context.screen, points, coordinates.distance(2., world_units=True)):
            return {'FINISHED'}
        return {'CANCELLED'}


def draw_display(layout, draft):
    box = layout.box()
    box.prop(draft, 'overlays_expanded', emboss=False, icon='TRIA_DOWN' if draft.overlays_expanded else 'TRIA_RIGHT')
    if not draft.overlays_expanded:
        return
    for option in OVERLAY_PROPERTIES:
        box.prop(draft, option)
    if draft.show_acceleration:
        box.prop(draft, 'overlay_class')
    box.prop(draft, 'show_face_direction')


class NWO_OT_RestoreSoftSurfaceThreshold(bpy.types.Operator):
    bl_idname = 'nwo.restore_soft_surface_threshold'
    bl_label = 'Restore Saved Threshold'
    bl_description = 'Restore this class’s saved soft-surface threshold'
    bl_options = {'UNDO', 'INTERNAL'}

    kind: bpy.props.EnumProperty(items=tuple(
        (prop, label, '') for prop, (_, label, _) in zip(SURFACE_PROPERTIES, tags.SURFACES)))

    @classmethod
    def poll(cls, context):
        draft = context.scene.nwo_boundary_draft
        return bool(draft.source and draft.baseline and draft.surfaces_enabled)

    def execute(self, context):
        draft = context.scene.nwo_boundary_draft
        saved = tags.Settings.decode(draft.baseline).surfaces
        index = SURFACE_PROPERTIES.index(self.kind)
        if saved is None or threshold_inputs(draft, saved)[index] == saved[index]:
            return {'CANCELLED'}
        setattr(draft, self.kind, saved[index])
        return {'FINISHED'}


def live_controller(context, draft):
    from .. import game_view

    view = game_view._live
    controller = getattr(view, 'sapien_sync', None)
    sampler = getattr(controller, 'boundaries', None)
    if sampler and view.scene == context.scene and sampler.identity == (draft.root, draft.source):
        return controller


def probe_key(controller, identity):
    view, sampler = controller.view, controller.boundaries
    return id(controller), view.map, view.connections, sampler.serial, sampler.sent, identity


class NWO_OT_InspectSapienBoundary(bpy.types.Operator):
    bl_idname = 'nwo.inspect_sapien_boundary'
    bl_label = 'Check Sapien State'
    bl_description = 'Read the selected boundary group and soft-surface thresholds from the running Sapien session'
    bl_options = {'INTERNAL'}

    def execute(self, context):
        global _probe_key
        from ...game.sapien_boundaries import Boundaries
        from . import structure_inspection

        draft = context.scene.nwo_boundary_draft
        controller = live_controller(context, draft)
        if controller is None or not 0 <= draft.index < len(draft.ceilings):
            self.report({'INFO'}, 'Select a boundary for the running Sapien scenario.')
            return {'CANCELLED'}
        if controller.failed or controller.future is not None or LIVE_PROBE in structure_inspection._pending:
            self.report({'INFO'}, 'Wait for the current Sapien operation to finish.')
            return {'CANCELLED'}
        session, source = controller.session, controller.source
        identity = tuple(ceiling_keys(draft))[draft.index]

        def inspect(_client, deadline):
            writer = controller.state.get('boundaries') or Boundaries(session, source)
            return writer.inspect(identity, deadline)

        _probe_key = probe_key(controller, identity)
        structure_inspection.track(LIVE_PROBE, session._submit_operation(inspect, timeout=10))
        return {'FINISHED'}


def draw_live_state(layout, draft, item, controller):
    from . import structure_inspection

    layout.prop(item, 'preview')
    if controller.boundaries.settings_error:
        layout.label(text=controller.boundaries.settings_error, icon='INFO')
    pending = LIVE_PROBE in structure_inspection._pending
    button = layout.row()
    button.enabled = not pending and not controller.failed and controller.future is None
    button.operator('nwo.inspect_sapien_boundary', icon='VIEWZOOM', text='Checking Sapien…' if pending else '')
    if _probe_key is None or pending or _probe_key != probe_key(controller, tuple(ceiling_keys(draft))[draft.index]):
        return
    if error := structure_inspection._errors.get(LIVE_PROBE):
        for line in wrap(error, 52):
            layout.label(text=line, icon='INFO')
        return
    reading = structure_inspection._catalogs.get(LIVE_PROBE)
    if reading is None:
        return
    if reading.flags is None:
        layout.label(text='Sapien has no matching registration.', icon='INFO')
    if reading.enabled is not None:
        layout.label(text='Group Preview · Enabled' if reading.enabled else 'Group Preview · Disabled', icon='INFO')
    if reading.flags is not None:
        for i, label in enumerate(tags.FLAGS):
            if reading.flags & (1 << i):
                layout.label(text=label)
    if item.kind == 2 and reading.thresholds is not None:
        thresholds = layout.column(align=True)
        thresholds.label(text='Live Soft-Surface Thresholds')
        for (_, name, _), value in zip(tags.SURFACES, reading.thresholds):
            thresholds.label(text=f'{name}   {value:.4g}')


def draw(layout, context, state):
    draft = context.scene.nwo_boundary_draft
    if (draft.source, draft.root) != (state.source, state.root):
        if state.status:
            layout.label(text=state.status, icon='INFO')
        return
    layout.template_list('NWO_UL_Boundaries', '', draft, 'ceilings', draft, 'index', rows=5)
    pick = layout.row()
    pick.operator_context = 'INVOKE_DEFAULT'
    pick.operator('nwo.pick_scenario_boundary', icon='EYEDROPPER')
    if 0 <= draft.index < len(draft.ceilings):
        item = draft.ceilings[draft.index]
        box = layout.box()
        box.operator('nwo.frame_scenario_boundary', icon='ZOOM_SELECTED')
        if item.saved or item.boundary:
            for prop in FLAG_PROPERTIES:
                box.prop(item, prop)
        else:
            box.label(text='Name the mesh to edit scenario overrides.', icon='INFO')
        if controller := live_controller(context, draft):
            draw_live_state(box, draft, item, controller)
    box = layout.box()
    box.prop(draft, 'surfaces_enabled')
    if draft.surfaces_enabled:
        saved = tags.Settings.decode(draft.baseline).surfaces
        pending = threshold_inputs(draft, saved)
        for index, prop in enumerate(SURFACE_PROPERTIES):
            row = box.row(align=True)
            row.prop(draft, prop)
            if saved is not None and pending[index] != saved[index]:
                row.operator('nwo.restore_soft_surface_threshold', text='', icon='LOOP_BACK').kind = prop
    ceiling_geometry.draw(layout, context)
    draw_display(layout, draft)


def triangle_lines(triangles, coordinates, *, face_direction=False):
    points = []
    for tri in triangles:
        a, b, c = (coordinates.position(v, world_units=True) for v in tri)
        points.extend((a, b, b, c, c, a))
        if face_direction:
            normal = (b - a).cross(c - a)
            if normal.length_squared:
                center = (a + b + c) / 3
                length = min((b - a).length, (c - a).length) * .22
                points.extend((center, center + normal.normalized() * length))
    return points


def draw_all(draft, outlines, coordinates, visible, *, xray):
    ignored = hidden_acceleration(draft)

    def vertices():
        by_kind = ([], [], [])
        for (name, kind), triangles in outlines.items():
            if 0 <= kind < len(by_kind) and (kind != 0 or name not in ignored):
                by_kind[kind].extend(triangle_lines(triangles, coordinates, face_direction=draft.show_face_direction))
        return by_kind

    key = id(outlines), coordinates, ignored, draft.show_face_direction
    _all_overlay.draw_geometry(key, vertices, visible, OVERLAY_COLOURS, (1.5, 1.5, 1.5), xray=xray)


def draw_overlay(context, *, xray=False):
    draft = context.scene.nwo_boundary_draft
    outlines = boundary_outlines(draft)
    visible = tuple(getattr(draft, option) for option in OVERLAY_PROPERTIES)
    coordinates = None
    if outlines and any(visible):
        coordinates = CoordinateSystem.from_scene(context.scene.nwo)
        draw_all(draft, outlines, coordinates, visible, xray=xray)
    if ceiling_geometry.draw_overlay(context, xray=xray):
        return
    if not 0 <= draft.index < len(draft.ceilings):
        return
    row = draft.ceilings[draft.index]
    triangles = outlines.get((row.boundary, row.kind))
    if not triangles:
        return
    if coordinates is None:
        coordinates = CoordinateSystem.from_scene(context.scene.nwo)
    _overlay.draw_geometry((id(triangles), coordinates), lambda: (triangle_lines(triangles, coordinates),),
                           (True,), ((.94, .72, .26, .92),), (2.2,), xray=xray)


def clear():
    global _probe_key
    _probe_key = None
    _geometry.clear()
    _preview_geometry.clear()
    _overlay.clear()
    _all_overlay.clear()


classes = (NWO_CeilingOverride, NWO_BoundaryDraft, NWO_UL_Boundaries, NWO_OT_FrameScenarioBoundary,
           NWO_OT_RestoreSoftSurfaceThreshold, NWO_OT_PickScenarioBoundary, NWO_OT_InspectSapienBoundary)


def register():
    ceiling_geometry.register()
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Scene.nwo_boundary_draft = bpy.props.PointerProperty(type=NWO_BoundaryDraft)


def unregister():
    clear()
    del bpy.types.Scene.nwo_boundary_draft
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
    ceiling_geometry.unregister()
