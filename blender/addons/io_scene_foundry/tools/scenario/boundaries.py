"""Scene-owned soft-boundary drafts and a compiled ceiling outline preview."""
from uuid import uuid4

import bpy

from ...coordinate_system import CoordinateSystem
from ...tags import scenario_boundaries as tags
from . import ceiling_geometry
from .objective_overlay import Overlay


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
    preview: bpy.props.EnumProperty(name='Live Ceiling', items=(
        ('DEFAULT', 'Engine Default', 'Restore the loaded preview state'),
        ('ENABLED', 'Enabled', 'Enable this boundary in the current Sapien session'),
        ('DISABLED', 'Disabled', 'Disable this boundary in the current Sapien session')),
        default='DEFAULT', update=changed, options={'SKIP_SAVE'})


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
    row = draft.ceilings.add()
    row.boundary, row.kind, row.flags = ceiling.name, ceiling.kind, ceiling.flags
    row.label = ceiling.name or 'Unnamed Boundary'
    row.saved = saved
    for bit, attr in enumerate(FLAG_PROPERTIES):
        setattr(row, attr, bool(ceiling.flags & (1 << bit)))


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
        if row.saved or flags != tags.design_flags(row.kind):
            rows.append(tags.Ceiling(row.boundary, row.kind, flags))
    ceilings = dict(zip(tags.keys(rows), rows))
    authored = tuple(ceilings.pop(key) for key in tags.keys(before.ceilings))
    return before, tags.Settings((*authored, *ceilings.values()), surface_override(draft, before.surfaces))


def preview_settings(draft):
    rows = tuple(draft.ceilings)
    ceiling_keys = tags.keys(tags.Ceiling(row.boundary, row.kind, 0) for row in rows)
    return {key: row.preview == 'ENABLED' for key, row in zip(ceiling_keys, rows) if row.preview != 'DEFAULT'}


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
        if not row.saved and ceiling_flags(row) != tags.design_flags(row.kind):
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
    current = {(row.boundary, row.kind) for row in draft.ceilings}
    for name, kind in outlines:
        if name and (name, kind) not in current:
            append_ceiling(draft, tags.Ceiling(name, kind, tags.design_flags(kind)))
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
        return
    pending = draft.baseline and edit_for(context.scene, draft.source, draft.root)
    if pending and not discard and (reload or current != identity):
        raise ValueError('Save your boundary edits before loading different Boundary Settings.')
    settings, outlines = tags.catalog(path, root)
    _geometry[identity] = outlines
    if not reload and draft.baseline and identity == current:
        ceiling_geometry.choices(draft)
        return
    draft.root, draft.source, draft.baseline = root, path, settings.encode()
    draft.geometry_preview = ''
    ceiling_geometry.choices(draft)
    draft.ceilings.clear()
    authored = {(row.name, row.kind) for row in settings.ceilings}
    additional = tuple(tags.Ceiling(name, kind, tags.design_flags(kind))
                       for name, kind in outlines if (name, kind) not in authored and name)
    for index, ceiling in enumerate((*settings.ceilings, *additional)):
        append_ceiling(draft, ceiling, saved=index < len(settings.ceilings))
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


def draw(layout, context, state):
    from .. import game_view

    draft = context.scene.nwo_boundary_draft
    if (draft.source, draft.root) != (state.source, state.root):
        if state.status:
            layout.label(text=state.status, icon='INFO')
        return
    live = game_view._live
    layout.template_list('NWO_UL_Boundaries', '', draft, 'ceilings', draft, 'index', rows=5)
    if 0 <= draft.index < len(draft.ceilings):
        item = draft.ceilings[draft.index]
        box = layout.box()
        box.operator('nwo.frame_scenario_boundary', icon='ZOOM_SELECTED')
        for prop in FLAG_PROPERTIES:
            box.prop(item, prop)
        sampler = getattr(getattr(live, 'sapien_sync', None), 'boundaries', None)
        if sampler is not None and live.scene == context.scene:
            box.prop(item, 'preview')
            if sampler.settings_error:
                box.label(text=sampler.settings_error, icon='INFO')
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
    flag = OVERLAY_FLAGS.get(draft.overlay_class, 0)
    flags = {}
    if flag:
        for row in draft.ceilings:
            if row.kind == 0:
                flags.setdefault(row.boundary, ceiling_flags(row))
    ignored = frozenset(name for name, value in flags.items() if value & flag)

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
    _geometry.clear()
    _preview_geometry.clear()
    _overlay.clear()
    _all_overlay.clear()


classes = (NWO_CeilingOverride, NWO_BoundaryDraft, NWO_UL_Boundaries, NWO_OT_FrameScenarioBoundary,
           NWO_OT_RestoreSoftSurfaceThreshold)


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
