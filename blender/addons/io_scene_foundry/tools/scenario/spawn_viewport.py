"""Viewport guides for Reach world settings and player spawn influences."""
from math import atan2, cos, hypot, isfinite, sin

import bpy
from mathutils import Vector

from ...coordinate_system import CoordinateSystem, axis_rotation
from . import objective_overlay, workspaces


_overlay = objective_overlay.Overlay()
_world_overlay = objective_overlay.Overlay()
_draw_handler = None


def redraw(self, context):
    if context is None or context.window_manager is None:
        return
    for window in context.window_manager.windows:
        if window.scene == self.id_data and workspaces.mode(window.workspace) == 'MISSION':
            for area in window.screen.areas:
                if area.type == 'VIEW_3D':
                    area.tag_redraw()


def cursor_world(context, coordinates):
    rotation = axis_rotation(coordinates.to_halo_rotation).to_3x3()
    return tuple(rotation @ context.scene.cursor.location * coordinates.to_world_scale)


def selected(context):
    from . import spawn_settings

    draft = spawn_settings.draft_for(context.scene)
    if (not draft or not draft.source or workspaces.mode(context.workspace) != 'MISSION'
            or not workspaces.editing_source(context.workspace, draft.source)):
        return None
    return draft


def dimensions(draft):
    from . import spawn_settings

    if len(draft.players) != len(spawn_settings.ROLES):
        raise ValueError('Reload the scenario to show its player spawn influence guide.')
    index = int(draft.role)
    row = draft.players[index]
    if row.enabled:
        values = row.values
    else:
        defaults = spawn_settings.baseline(draft.object_defaults).players if draft.object_defaults else ()
        inherited = defaults[index] if index < len(defaults) else None
        if inherited is None:
            raise ValueError('The selected influence has no global default in this project.')
        values = inherited.values
    inner, outer, upper, lower, _ = values
    if not all(map(isfinite, (inner, outer, upper, lower))) or not 0 <= inner <= outer or lower > upper:
        raise ValueError('Use ordered radii and height offsets to show this influence guide.')
    return inner, outer, lower, upper


def editor_view(context, draft):
    from .. import game_view, game_view_play

    view = game_view._live
    if view is None or view.scene != context.scene or view.window != context.window:
        return True
    sampler = getattr(getattr(view, 'sapien_sync', None), 'spawn_settings', None)
    return (view.camera_source == 'BLENDER' and not game_view_play.active(view) and sampler is not None
            and sampler.identity == (draft.source, draft.root))


def rings(center, radius, lower, upper, coordinates):
    from .multiplayer_placements import boundary_lines

    if not radius:
        return []
    x, y, z = center
    return [coordinates.position((x + dx, y + dy, z + dz), world_units=True)
            for dx, dy, dz in boundary_lines(('cylinder', radius, upper, -lower))]


def geometry(center, bounds, coordinates):
    from .structure_inspection import marker_lines

    inner, outer, lower, upper = bounds
    x, y, z = center
    anchor = coordinates.position(center, world_units=True)
    axis = list(marker_lines(anchor, coordinates.distance(.12, world_units=True)))
    if lower != upper:
        axis.extend(coordinates.position((x, y, z + n), world_units=True) for n in (lower, upper))
    inner_lines = rings(center, inner, lower, upper, coordinates)
    outer_lines = rings(center, outer, lower, upper, coordinates) if outer != inner else []
    return axis, inner_lines, outer_lines


def world_geometry(center, size, north, sea_level, altitude_cap, coordinates):
    x, y, _ = center
    forward = Vector((cos(north), sin(north), 0.))
    right = Vector((-forward.y, forward.x, 0.))
    start = Vector(center)
    tip = start + forward * size * .5
    shoulder = tip - forward * size * .12
    arrow = (start, tip, tip, shoulder + right * size * .07, tip, shoulder - right * size * .07)

    def plane(height):
        half = size * .5
        a, b = (x - half, y - half, height), (x + half, y - half, height)
        c, d = (x + half, y + half, height), (x - half, y + half, height)
        return (a, b, b, c, c, d, d, a,
                (x - half, y, height), (x + half, y, height), (x, y - half, height), (x, y + half, height))

    altitude = plane(altitude_cap) if altitude_cap != sea_level else ()
    return tuple(tuple(coordinates.position(point, world_units=True) for point in lines)
                 for lines in (arrow, plane(sea_level), altitude))


def draw_world(draft, center, coordinates):
    values = (draft.world_guide_size, draft.local_north, draft.sea_level, draft.altitude_cap)
    if not all(map(isfinite, values)) or not values[0] > 0.:
        return
    _world_overlay.draw_geometry((center, values, coordinates), lambda: world_geometry(center, *values, coordinates),
                                 (True,) * 3, ((.8, .96, .34, .95), (.24, .73, 1., .86), (1., .61, .27, .86)),
                                 (2.5, 1.6, 1.6), xray=draft.world_guide_in_front)


def draw():
    context = bpy.context
    draft = selected(context)
    if not (draft and (draft.show_world_guide or draft.show_influence_guide)
            and context.space_data.overlay.show_overlays and editor_view(context, draft)):
        return
    coordinates = CoordinateSystem.from_scene(context.scene.nwo)
    if draft.show_world_guide:
        draw_world(draft, cursor_world(context, coordinates), coordinates)
    if not draft.show_influence_guide:
        return
    try:
        bounds = dimensions(draft)
    except ValueError:
        return
    center = tuple(draft.influence_origin) if draft.influence_origin_pinned else cursor_world(context, coordinates)
    _overlay.draw_geometry((center, bounds, coordinates), lambda: geometry(center, bounds, coordinates),
                           (True,) * 3, ((.77, .8, .82, .85), (.2, .74, .98, .95), (.96, .64, .25, .9)),
                           (1.5, 2.3, 2.), xray=False)


def draw_controls(layout, context, draft):
    header, box = layout.panel('FOUNDRY_spawn_influence_guide', default_closed=True)
    header.label(text='Influence Guide')
    if box is None:
        return
    box.prop(draft, 'show_influence_guide')
    if not draft.show_influence_guide:
        return
    try:
        inner, outer, _, _ = dimensions(draft)
    except ValueError as exc:
        box.label(text=str(exc), icon='INFO')
        return
    if not draft.players[int(draft.role)].enabled:
        box.label(text='Showing Global Defaults')
    if inner and inner != outer:
        box.label(text='Blue Full Weight · Amber Falloff')
    elif outer > inner:
        box.label(text='Amber Falloff')
    elif inner:
        box.label(text='Blue Full Weight')
    controls = box.row(align=True)
    if draft.influence_origin_pinned:
        controls.operator('nwo.spawn_influence_guide', text='Move to Cursor', icon='CURSOR').action = 'PIN'
        controls.operator('nwo.spawn_influence_guide', text='Follow Cursor', icon='UNPINNED').action = 'CURSOR'
        coordinates = CoordinateSystem.from_scene(context.scene.nwo)
        dx, dy, dz = Vector(cursor_world(context, coordinates)) - Vector(draft.influence_origin)
        box.label(text=f'Cursor Distance {hypot(dx, dy):.2f} WU · Height {dz:+.2f} WU')
    else:
        controls.operator('nwo.spawn_influence_guide', text='Pin Origin at Cursor', icon='PINNED').action = 'PIN'
    frame = box.row()
    frame.enabled = editor_view(context, draft)
    frame.operator('nwo.spawn_influence_guide', text='Frame Influence', icon='VIEWZOOM').action = 'FRAME'


def draw_world_controls(layout, draft):
    for field, action, icon in (('local_north', 'NORTH', 'VIEW_CAMERA'),
                                ('sea_level', 'SEA_LEVEL', 'CURSOR'),
                                ('altitude_cap', 'ALTITUDE_CAP', 'CURSOR')):
        row = layout.row(align=True)
        row.prop(draft, field)
        row.operator('nwo.world_guide_action', text='', icon=icon).action = action
    header, content = layout.panel('foundry_scenario_world_guide', default_closed=True)
    header.label(text='World Guides')
    if content is not None:
        content.prop(draft, 'show_world_guide')
        if draft.show_world_guide:
            content.prop(draft, 'world_guide_size')
            content.prop(draft, 'world_guide_in_front')
            legend = ('Green North · Blue Sea Level and Altitude Cap' if draft.sea_level == draft.altitude_cap else
                      'Green North · Blue Sea Level · Amber Altitude Cap')
            content.label(text=legend)


class NWO_OT_WorldGuideAction(bpy.types.Operator):
    bl_idname = 'nwo.world_guide_action'
    bl_label = 'Set World Value from Viewport'
    bl_options = {'UNDO', 'INTERNAL'}

    action: bpy.props.EnumProperty(items=(
        ('NORTH', 'Set North from View', 'Use the 3D viewport’s horizontal direction as Local North'),
        ('SEA_LEVEL', 'Set Sea Level at Cursor', 'Set Local Sea Level to the 3D cursor’s world Z'),
        ('ALTITUDE_CAP', 'Set Altitude Cap at Cursor', 'Set Altitude Cap to the 3D cursor’s world Z')),
        options={'SKIP_SAVE'})

    @classmethod
    def description(cls, _context, properties):
        return cls.bl_rna.properties['action'].enum_items[properties.action].description

    @classmethod
    def poll(cls, context):
        from .spawn_settings import NWO_PT_WorldSettings

        return NWO_PT_WorldSettings.poll(context) and selected(context) is not None

    def execute(self, context):
        draft = selected(context)
        coordinates = CoordinateSystem.from_scene(context.scene.nwo)
        if self.action == 'NORTH':
            viewport = context.region_data or getattr(context.space_data, 'region_3d', None)
            if viewport is None or not editor_view(context, draft):
                self.report({'INFO'}, 'Use a 3D viewport in Editor View to set Local North.')
                return {'CANCELLED'}
            axes = axis_rotation(coordinates.to_halo_rotation).to_3x3()
            direction = axes @ (viewport.view_rotation @ Vector((0., 0., -1.)))
            length = direction.xy.length
            if not isfinite(length) or length <= 1e-4:
                self.report({'INFO'}, 'Tilt the viewport to give it a horizontal direction.')
                return {'CANCELLED'}
            draft.local_north = atan2(direction.y, direction.x)
        else:
            height = cursor_world(context, coordinates)[2]
            if not isfinite(height):
                self.report({'INFO'}, 'Place the 3D cursor at a finite height.')
                return {'CANCELLED'}
            if self.action == 'SEA_LEVEL':
                draft.sea_level = height
            else:
                draft.altitude_cap = height
        return {'FINISHED'}


class NWO_OT_SpawnInfluenceGuide(bpy.types.Operator):
    bl_idname = 'nwo.spawn_influence_guide'
    bl_label = 'Spawn Influence Guide'

    action: bpy.props.EnumProperty(items=(
        ('PIN', 'Pin Origin at Cursor', 'Keep the guide centered on the current 3D cursor position'),
        ('CURSOR', 'Follow Cursor', 'Move the guide with the 3D cursor'),
        ('FRAME', 'Frame Influence', 'Fit the 3D viewport to the guide')), options={'SKIP_SAVE'})

    @classmethod
    def description(cls, _context, properties):
        return cls.bl_rna.properties['action'].enum_items[properties.action].description

    @classmethod
    def poll(cls, context):
        from . import spawn_settings

        draft = selected(context)
        return bool(draft and draft.show_influence_guide and len(draft.players) == len(spawn_settings.ROLES))

    def execute(self, context):
        from .objectives import frame_points

        draft = selected(context)
        coordinates = CoordinateSystem.from_scene(context.scene.nwo)
        if self.action == 'FRAME':
            if not editor_view(context, draft):
                self.report({'INFO'}, 'Open this scenario in Sapien Editor View to frame the influence guide.')
                return {'CANCELLED'}
            try:
                _, outer, lower, upper = dimensions(draft)
            except ValueError as exc:
                self.report({'INFO'}, str(exc))
                return {'CANCELLED'}
            x, y, z = draft.influence_origin if draft.influence_origin_pinned else cursor_world(context, coordinates)
            limits = tuple(coordinates.position(p, world_units=True) for p in (
                (x - outer, y - outer, z + lower), (x + outer, y + outer, z + upper)))
            distance = coordinates.distance(1., world_units=True)
            return {'FINISHED'} if frame_points(context.screen, limits, distance) else {'CANCELLED'}
        if self.action == 'PIN':
            draft.influence_origin = cursor_world(context, coordinates)
        draft.influence_origin_pinned = self.action == 'PIN'
        redraw(draft, context)
        return {'FINISHED'}


def register():
    global _draw_handler
    bpy.utils.register_class(NWO_OT_SpawnInfluenceGuide)
    bpy.utils.register_class(NWO_OT_WorldGuideAction)
    _draw_handler = bpy.types.SpaceView3D.draw_handler_add(draw, (), 'WINDOW', 'POST_VIEW')


def unregister():
    global _draw_handler
    if _draw_handler is not None:
        bpy.types.SpaceView3D.draw_handler_remove(_draw_handler, 'WINDOW')
        _draw_handler = None
    _overlay.clear()
    _world_overlay.clear()
    bpy.utils.unregister_class(NWO_OT_WorldGuideAction)
    bpy.utils.unregister_class(NWO_OT_SpawnInfluenceGuide)
