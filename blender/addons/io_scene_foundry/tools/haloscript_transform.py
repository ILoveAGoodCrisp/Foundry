"""Send a selected Scenario Object or prefab's evaluated world transform."""
from dataclasses import dataclass
import math

import bpy

from ..game import object_transform, prefab_transform
from .. import utils

SCENARIO_OBJECT = '_connected_geometry_marker_type_scenario_object'
GAME_INSTANCE = '_connected_geometry_marker_type_game_instance'


class NWO_HaloScriptTransformProperties(bpy.types.PropertyGroup):
    continuous: bpy.props.BoolProperty(name='Continuous Sync', default=False, options={'SKIP_SAVE'},
        description='Continuously move the active selected Scenario Object or prefab in game, including rotation and uniform scale')
    by_uid: bpy.props.BoolProperty(name='Address by Scenario UID', default=False, options={'SKIP_SAVE'},
        description='Use object_set_orientation_direct_by_id with the UID from the scenario tag, instead of its object name')
    status: bpy.props.StringProperty(options={'SKIP_SAVE'})


def matrix_components(matrix):
    """Match marker export units/axes, retaining dimensionless object scale."""
    scale = matrix.to_scale()
    if (not all(math.isfinite(v) for row in matrix for v in row)
            or matrix.determinant() <= 0 or min(scale) <= 0):
        raise ValueError('Object sync requires a finite transform with positive scale')
    if max(scale) - min(scale) > .0001:
        raise ValueError('Object and prefab sync requires uniform scale')
    axes = [matrix.col[i].to_3d().normalized() for i in range(3)]
    if any(abs(axes[a].dot(axes[b])) > .0001 for a, b in ((0,1), (0,2), (1,2))):
        raise ValueError('Object sync cannot represent a sheared transform')
    world = utils.halo_transforms_matrix(matrix, marker=True)
    position, orientation, _ = world.decompose()
    return position, orientation.normalized(), scale.x


def matrix_transform(matrix):
    position, orientation, scale = matrix_components(matrix)
    euler = orientation.to_euler('ZYX')
    return tuple(position), (euler.z, -euler.y, euler.x), scale


def is_prefab(ob):
    return (ob is not None and ob.type == 'EMPTY' and ob.nwo.marker_type == GAME_INSTANCE
            and ob.nwo.marker_game_instance_tag_name.strip().lower().endswith('.prefab'))


def sample(context, *, by_uid=False):
    ob = context.view_layer.objects.active
    if is_prefab(ob) and ob.select_get():
        if utils.get_game() not in prefab_transform.GAMES:
            raise ValueError('Prefab transform sync requires Halo 4 or Halo 2AMP')
        matrix = ob.evaluated_get(context.evaluated_depsgraph_get()).matrix_world.copy()
        position, quaternion, scale = matrix_components(matrix)
        if quaternion.w < 0: quaternion.negate()
        transform = prefab_transform.Transform(ob.name, utils.relative_path(ob.nwo.marker_game_instance_tag_name.strip()),
            tuple(position), (quaternion.x, quaternion.y, quaternion.z, quaternion.w), scale, utils.true_region(ob.nwo))
        transform.validate()
        return transform
    if ob is None or not ob.select_get() or ob.type != 'EMPTY' or ob.nwo.marker_type != SCENARIO_OBJECT:
        raise ValueError('Select a named Scenario Object or prefab to sync')
    if not ob.nwo.scenario_object_unique_name:
        raise ValueError('Enable Unique Name and export this Scenario Object first')
    matrix = ob.evaluated_get(context.evaluated_depsgraph_get()).matrix_world.copy()
    position, rotation, scale = matrix_transform(matrix)
    tag = ob.nwo.marker_game_instance_tag_name.strip()
    transform = object_transform.Transform(ob.name, utils.relative_path(tag) if tag else '',
                                          position, rotation, scale, by_uid)
    transform.validate()
    return transform


@dataclass
class Resources:
    operator: object
    wm: object
    window: object
    scene: object
    stream: object
    continuous: bool
    timer: object = None


_resources = None


def close():
    global _resources
    resources, _resources = _resources, None
    if resources is None: return
    resources.stream.close()
    if resources.timer is not None:
        try: resources.wm.event_timer_remove(resources.timer)
        except (ReferenceError, RuntimeError, ValueError): pass


def active():
    if _resources is not None:
        r = _resources
        try:
            valid = (bool(r.operator.as_pointer()) and r.window in tuple(r.wm.windows)
                     and r.window.scene == r.scene)
        except (ReferenceError, RuntimeError): valid = False
        if not valid: close()
    return _resources


def busy(pid):
    r = active()
    return r is not None and r.stream.session.pid == int(pid) and not r.continuous


class NWO_OT_HaloScriptTransform(bpy.types.Operator):
    bl_idname = 'nwo.haloscript_transform'
    bl_label = 'Sync Object or Prefab'
    bl_description = 'Apply the selected Scenario Object or prefab’s Blender position, rotation and uniform scale to its loaded game placement'
    bl_options = {'INTERNAL'}

    def execute(self, context):
        global _resources
        props = context.window_manager.nwo_haloscript.transform
        if active():
            close()
            props.status = 'Object sync stopped'
            return {'FINISHED'}
        from . import haloscript, haloscript_quick
        try:
            session = haloscript._selected(context)
            if haloscript._busy(session.pid):
                raise ValueError('Finish the current command before syncing objects')
            stream = object_transform.Sync(session, scenario=haloscript_quick.default_scenario())
            continuous = props.continuous
            # Continuous mode may start while no eligible object is selected.
            try: transform = sample(context, by_uid=props.by_uid)
            except ValueError:
                if not continuous: raise
                transform = None
            _resources = Resources(self, context.window_manager, context.window, context.scene, stream, continuous)
            stream.tick(transform)
            props.status = 'Syncing selected objects and prefabs' if continuous else 'Updating object…'
            _resources.timer = context.window_manager.event_timer_add(object_transform.INTERVAL, window=context.window)
            context.window_manager.modal_handler_add(self)
            return {'RUNNING_MODAL'}
        except Exception as exc:
            close()
            props.status = str(exc)
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

    def modal(self, context, event):
        r = active()
        if r is None or r.operator is not self: return {'CANCELLED'}
        if event.type != 'TIMER': return {'PASS_THROUGH'}
        from . import haloscript, haloscript_quick
        props = r.wm.nwo_haloscript.transform
        try:
            with context.temp_override(window=r.window):
                if haloscript._selected(context) is not r.stream.session:
                    raise ValueError('The selected tool changed; restart object sync')
                scenario = haloscript_quick.default_scenario()
                if scenario and object_transform.key(scenario).removesuffix('.scenario') != object_transform.key(r.stream.context[0]):
                    raise ValueError('The Blender scenario changed; restart object sync')
                if not r.continuous:
                    if r.stream.future.done():
                        props.status = r.stream.future.result()
                        close()
                        return {'FINISHED'}
                    return {'PASS_THROUGH'}
                try:
                    transform, message = sample(context, by_uid=props.by_uid), ''
                except ValueError as exc:
                    transform, message = None, str(exc)
                r.stream.tick(transform, blocked=haloscript._busy(r.stream.session.pid))
                props.status = message or r.stream.status or 'Syncing selected objects and prefabs'
            return {'PASS_THROUGH'}
        except Exception as exc:
            close()
            props.status = str(exc)
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}

    def cancel(self, context):
        if _resources is not None and _resources.operator is self: close()


def draw(layout, context, session=None, busy=False):
    game = session.protocol.game if session is not None else utils.get_game()
    if game not in object_transform.GAMES:
        layout.label(text='Live object transforms require Reach, Halo 4 or Halo 2AMP')
        return
    props = context.window_manager.nwo_haloscript.transform
    box = layout.box()
    box.label(text='Object / Prefab Transform' if game in prefab_transform.GAMES else 'Scenario Object Transform', icon='OBJECT_ORIGIN')
    ob = context.view_layer.objects.active
    prefab = is_prefab(ob)
    if prefab or ob is not None and ob.type == 'EMPTY' and ob.nwo.marker_type == SCENARIO_OBJECT:
        box.label(text=ob.name)
    else:
        box.label(text='Select a Scenario Object or prefab' if game in prefab_transform.GAMES else 'Select a named Scenario Object')
    running = active() is not None
    settings = box.column()
    settings.enabled = not running
    settings.prop(props, 'continuous')
    if game != 'reach' and not prefab: settings.prop(props, 'by_uid')
    row = box.row()
    row.enabled = running or session is not None and session.info().state == 'connected' and not busy
    row.operator('nwo.haloscript_transform', text='Stop Object Sync' if running else
                 'Start Object Sync' if props.continuous else 'Blender to Game', icon='PAUSE' if running else 'EXPORT')
    if game == 'reach': box.label(text='Requires Foundry-connected Reach TagTest')
    if props.status: box.label(text=props.status)


property_classes = (NWO_HaloScriptTransformProperties,)
operator_classes = (NWO_OT_HaloScriptTransform,)
