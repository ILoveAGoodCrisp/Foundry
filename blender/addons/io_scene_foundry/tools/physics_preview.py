"""Build an isolated rigid-body preview from the asset's physics geometry."""

from collections import defaultdict
from math import isfinite

import bpy
from mathutils import Matrix, Vector

from .. import utils
from ..constraint_frames import (
    PHYSICS, body_binding, constraint_child, constraint_parent, is_physics_body, physical_parent_body,
    uses_child_frame, uses_cone_minimum,
)
from ..coordinate_system import CoordinateSystem, METERS_PER_WORLD_UNIT, axis_rotation
from ..marker_axis import is_joint_frame


CONSTRAINT = '_connected_geometry_marker_type_physics_constraint'
PREVIEW_SOURCE = '_foundry_physics_preview_source'
PREVIEW_OBJECT = '_foundry_physics_preview_object'
PREVIEW_MARKER = '_foundry_physics_preview_marker'
PREVIEW_ENDPOINTS = '_foundry_physics_preview_endpoints'
PREVIEW_GAME = '_foundry_physics_preview_game'
INITIAL_SETTINGS = '_foundry_physics_preview_initial'
# Only these fields can travel back to the asset. Endpoints, frames, transforms
# and export settings belong to the original marker.
JOINT_SETTINGS = (
    'rigid_body_type', 'physics_constraint_type', 'havok_constraint_type',
    'physics_constraint_uses_limits', 'hinge_constraint_minimum', 'hinge_constraint_maximum',
    'twist_constraint_start', 'twist_constraint_end', 'cone_angle_minimum', 'cone_angle',
    'plane_constraint_minimum', 'plane_constraint_maximum', 'point_change_rest_length',
    'prismatic_change_min', 'prismatic_limit_min', 'prismatic_change_max', 'prismatic_limit_max',
)
SHAPES = {'box': 'BOX', 'sphere': 'SPHERE', 'pill': 'CAPSULE', 'none': 'CONVEX_HULL'}


def physics_objects(context):
    return [ob for ob in context.view_layer.objects if is_physics_body(ob)]


def body_name(binding):
    if binding is None:
        return 'World'
    target, bone = binding
    return bone or target.name


def remove_preview(scene):
    """Only dispose of preview-owned data; never delete shared source data."""
    objects = [ob for ob in scene.objects if ob.get(PREVIEW_OBJECT)]
    meshes = {ob.data for ob in objects if ob.type == 'MESH'}
    world = scene.rigidbody_world
    collections = {world.collection, world.constraints} if world else set()
    bpy.data.scenes.remove(scene)
    for ob in objects:
        if not ob.users_scene:
            bpy.data.objects.remove(ob, do_unlink=True)
    for collection in collections - {None}:
        if not collection.users:
            bpy.data.collections.remove(collection)
    for mesh in meshes:
        if not mesh.users:
            bpy.data.meshes.remove(mesh)


def new_object(scene, name, mesh=None):
    ob = bpy.data.objects.new(name, mesh)
    scene.collection.objects.link(ob)
    ob[PREVIEW_OBJECT] = True
    ob.nwo.export_this = False
    return ob


def add_body(context, ob, shape, mass=1.0, passive=False):
    context.view_layer.update()
    context.view_layer.objects.active = ob
    with context.temp_override(object=ob, active_object=ob, selected_objects=[ob],
                               selected_editable_objects=[ob]):
        bpy.ops.rigidbody.object_add(type='PASSIVE' if passive else 'ACTIVE')
    body = ob.rigid_body
    body.collision_shape = shape
    body.mass = max(0.001, mass)
    body.use_margin = True
    body.collision_margin = 0.001
    return body


def add_joint(context, ob, kind, parent, child):
    context.view_layer.update()
    context.view_layer.objects.active = ob
    with context.temp_override(object=ob, active_object=ob, selected_objects=[ob],
                               selected_editable_objects=[ob]):
        bpy.ops.rigidbody.constraint_add(type=kind)
    joint = ob.rigid_body_constraint
    joint.object1 = parent
    joint.object2 = child
    joint.disable_collisions = True
    return joint


def world_anchor(context, matrix):
    """Bullet needs two rigid bodies, including for a joint fixed to the world."""
    mesh = bpy.data.meshes.new('Physics World Anchor')
    mesh.from_pydata([(x * 0.001, y * 0.001, z * 0.001)
                      for x in (-1, 1) for y in (-1, 1) for z in (-1, 1)], [],
                     [(0, 1, 3, 2), (4, 6, 7, 5), (0, 4, 5, 1),
                      (2, 3, 7, 6), (0, 2, 6, 4), (1, 5, 7, 3)])
    ob = new_object(context.scene, 'Physics World Anchor', mesh)
    ob.matrix_world = matrix
    ob.display_type = 'WIRE'
    ob.hide_render = True
    body = add_body(context, ob, 'BOX', passive=True)
    body.collision_collections = (False,) * 20
    return ob


def joint_kind(nwo, corinth):
    if corinth and nwo.rigid_body_type == 'HAVOK':
        if nwo.havok_constraint_type == 'hkNodeBallAndSocketConstraint' and nwo.point_change_rest_length:
            return None
        return {'hkNodeHingeConstraint': 'HINGE', 'hkNodeRagDollConstraint': 'GENERIC',
                'hkNodeBallAndSocketConstraint': 'POINT',
                'hkNodePrismaticConstraint': 'SLIDER'}.get(nwo.havok_constraint_type)
    return ('HINGE' if nwo.physics_constraint_type.endswith('hinge_constraint')
            else 'GENERIC')


def validate_limits(marker, kind, game=None):
    nwo = marker.nwo
    if kind == 'HINGE' and nwo.physics_constraint_uses_limits:
        ranges = [(nwo.hinge_constraint_minimum, nwo.hinge_constraint_maximum)]
    elif kind == 'GENERIC' and nwo.physics_constraint_uses_limits:
        ranges = [(nwo.twist_constraint_start, nwo.twist_constraint_end),
                  (nwo.cone_angle_minimum if uses_cone_minimum(game, nwo) else -nwo.cone_angle, nwo.cone_angle),
                  (nwo.plane_constraint_minimum, nwo.plane_constraint_maximum)]
    elif kind == 'SLIDER':
        # These are raw tag distances, unlike geometry in scene authoring units.
        ranges = [(nwo.prismatic_limit_min * METERS_PER_WORLD_UNIT if nwo.prismatic_change_min else -1e6,
                   nwo.prismatic_limit_max * METERS_PER_WORLD_UNIT if nwo.prismatic_change_max else 1e6)]
    else:
        ranges = []
    if any(not isfinite(low) or not isfinite(high) or low > high for low, high in ranges):
        raise ValueError(f'{marker.name}: minimum joint limits must not exceed maximum limits')
    return ranges


def configure_joint(joint, nwo, ranges):
    if joint.type == 'HINGE':
        joint.use_limit_ang_z = nwo.physics_constraint_uses_limits
        if ranges:
            joint.limit_ang_z_lower, joint.limit_ang_z_upper = ranges[0]
    elif joint.type == 'GENERIC':
        # Blender has independent Euler limits, an approximation of Havok's cone.
        for index, axis in enumerate('xyz'):
            setattr(joint, f'use_limit_lin_{axis}', True)
            setattr(joint, f'limit_lin_{axis}_lower', 0)
            setattr(joint, f'limit_lin_{axis}_upper', 0)
            setattr(joint, f'use_limit_ang_{axis}', nwo.physics_constraint_uses_limits)
            if ranges:
                setattr(joint, f'limit_ang_{axis}_lower', ranges[index][0])
                setattr(joint, f'limit_ang_{axis}_upper', ranges[index][1])
    elif joint.type == 'SLIDER':
        joint.use_limit_lin_x = nwo.prismatic_change_min or nwo.prismatic_change_max
        joint.limit_lin_x_lower, joint.limit_lin_x_upper = ranges[0]


def build_preview(context, *, add_ground=True, default_mass=1.0, anchor_unattached=False):
    source = context.scene
    active = context.object
    sources = physics_objects(context)
    if not sources:
        raise ValueError('No exportable physics meshes in the active view layer')
    coordinates = CoordinateSystem.from_scene(utils.get_scene_props())
    factor = coordinates.meters_per_unit
    game = utils.get_game()
    corinth = game in {'halo4', 'halo2a'}
    groups = defaultdict(list)
    for ob in sources:
        groups[body_binding(ob)].append(ob)

    # Unset parents have always meant world. Body B requires an explicit choice.
    def resolve(marker, side):
        if side == 'parent':
            target, bone = constraint_parent(marker.nwo)
            if target is None:
                return None
        else:
            if marker.nwo.physics_constraint_child_is_world:
                return None
            target, bone = constraint_child(marker.nwo)
        key = body_binding(target, bone)
        if key not in groups:
            raise ValueError(f'{marker.name}: {side} must reference an exported physics mesh '
                             'or a bone with physics meshes in this view layer')
        return key

    joints = []
    attached_bodies = set()
    warnings = []
    for marker in context.view_layer.objects:
        if not utils.is_marker(marker) or marker.nwo.marker_type != CONSTRAINT or marker.nwo.ignore_for_export:
            continue
        kind = joint_kind(marker.nwo, corinth)
        if kind is None:
            warnings.append(f'{marker.name}: spring/rest-length constraints are not supported by this preview')
            continue
        parent, child = resolve(marker, 'parent'), resolve(marker, 'child')
        if parent is None and child is None:
            raise ValueError(f'{marker.name}: a world constraint requires a parent physics body')
        if game == 'reach' and child is None and marker.nwo.physics_constraint_is_physical_child:
            child = physical_parent_body(marker.nwo)
            if child not in groups:
                if not anchor_unattached:
                    warnings.append(f'{marker.name}: no attached parent physics body. Leaving the child free')
                    continue
                child = None
            else:
                attached_bodies.add(parent)
        if parent == child:
            raise ValueError(f'{marker.name}: both endpoints resolve to the same rigid body')
        ranges = validate_limits(marker, kind, game)
        if kind == 'SLIDER' and marker.nwo.prismatic_limit_friction:
            warnings.append(f'{marker.name}: prismatic friction torque is not supported by this preview')
        matrix = marker.matrix_world.copy()
        if not is_joint_frame(marker.nwo.physics_constraint_type, game):
            matrix = matrix @ axis_rotation(-coordinates.to_halo_rotation)
        child_frame = marker.nwo.physics_constraint_child_frame
        if uses_child_frame(game, child is None) and child_frame is not None:
            if any(abs(matrix[r][c] - child_frame.matrix_world[r][c]) > 1e-5
                   for r in range(4) for c in range(4)):
                warnings.append(f'{marker.name}: Blender preview uses the parent joint frame; the independent child frame is used on export')
        matrix = Matrix.LocRotScale(matrix.translation * factor, matrix.to_quaternion(), Vector((1, 1, 1)))
        joints.append((marker, kind, parent, child, ranges, matrix))

    depsgraph = context.evaluated_depsgraph_get()
    preview = bpy.data.scenes.new(f'{source.name} - Physics Preview')
    preview[PREVIEW_SOURCE] = source
    preview[PREVIEW_GAME] = game
    preview.nwo.asset_type = 'model'
    preview.nwo.scale = 'blender'
    preview.nwo.forward_direction = coordinates.forward
    preview.nwo.scene_project = utils.get_scene_props().scene_project
    preview.unit_settings.system = 'METRIC'
    preview.render.fps = source.render.fps
    preview.render.fps_base = source.render.fps_base
    preview.frame_start = 1
    preview.frame_end = max(250, source.frame_end - source.frame_start + 1)
    preview.gravity = (0, 0, -9.81)
    bodies = {}
    shape_objects = []
    try:
        # Capture evaluated shapes in the source depsgraph before changing scene.
        for key, objects in groups.items():
            copies = []
            for original in objects:
                evaluated = original.evaluated_get(depsgraph)
                mesh = bpy.data.meshes.new_from_object(evaluated, depsgraph=depsgraph)
                ob = new_object(preview, original.name + ' [Physics]', mesh)
                if not mesh.vertices or not mesh.polygons:
                    raise ValueError(f'{original.name}: physics shape has no faces')
                world = Matrix.Scale(factor, 4) @ evaluated.matrix_world
                low = Vector(tuple(min(v.co[i] for v in mesh.vertices) for i in range(3)))
                high = Vector(tuple(max(v.co[i] for v in mesh.vertices) for i in range(3)))
                center = world @ ((low + high) * 0.5)
                transform = Matrix.LocRotScale(center, world.to_quaternion(), Vector((1, 1, 1)))
                mesh.transform(transform.inverted() @ world)
                mesh.update()
                ob.matrix_world = transform
                ob.color = (1.0, 0.49, 0.14, 1.0) if key in attached_bodies else (0.25, 0.65, 1.0, 1.0)
                copies.append((original, ob))
                shape_objects.append(ob)
            bodies[key] = copies

        context.window.scene = preview
        for key, copies in list(bodies.items()):
            for original, ob in copies:
                nwo = original.nwo
                shape = SHAPES[nwo.mesh_primitive_type.rsplit('_', 1)[-1]]
                havok = corinth and nwo.rigid_body_type == 'HAVOK'
                if havok and nwo.mopp_physics:
                    shape = 'MESH'
                mass = nwo.havok_mass if havok and nwo.havok_change_mass else default_mass
                body = add_body(context, ob, shape, mass)
                if havok:
                    body.friction = max(0, nwo.havok_friction)
                    body.restitution = min(1, max(0, nwo.havok_restitution))
                    if nwo.havok_change_linear_damping:
                        body.linear_damping = min(1, nwo.havok_linear_damping)
                    if nwo.havok_change_angular_damping:
                        body.angular_damping = min(1, nwo.havok_angular_damping)
                    if nwo.havok_change_center_of_mass or nwo.havok_change_inertia_tensor or nwo.havok_scale_inertia_tensor:
                        warnings.append(f'{original.name}: custom mass center/inertia is not supported by this preview')
            if len(copies) == 1:
                bodies[key] = copies[0][1]
            else:
                # Compound collision retains each primitive without hull-filling gaps.
                mesh = bpy.data.meshes.new('Physics Compound')
                parent = new_object(preview, key[1] + ' [Rigid Body]', mesh)
                parent.location = sum((ob.location for _, ob in copies), Vector()) / len(copies)
                context.view_layer.update()
                # Imported subshapes repeat their owner's mass; do not sum it.
                overrides = [original.nwo.havok_mass for original, _ in copies
                             if corinth and original.nwo.rigid_body_type == 'HAVOK'
                             and original.nwo.havok_change_mass]
                add_body(context, parent, 'COMPOUND', overrides[0] if overrides else default_mass)
                if len(set(overrides)) > 1:
                    warnings.append(f'{key[1]}: conflicting mass overrides; using the first shape\'s mass')
                parent.rigid_body.friction = copies[0][1].rigid_body.friction
                parent.rigid_body.restitution = copies[0][1].rigid_body.restitution
                parent.rigid_body.linear_damping = copies[0][1].rigid_body.linear_damping
                parent.rigid_body.angular_damping = copies[0][1].rigid_body.angular_damping
                for _, ob in copies:
                    world = ob.matrix_world.copy()
                    ob.parent = parent
                    ob.matrix_world = world
                bodies[key] = parent

        active_joint = None
        for marker, kind, parent, child, ranges, matrix in joints:
            ob = new_object(preview, marker.name + ' [Joint]')
            ob[PREVIEW_MARKER] = marker
            # The second body exists only in this preview. Keep external joint
            # settings (including asymmetric cone limits) on the editable copy.
            ob.nwo.physics_constraint_child_is_world = marker.nwo.physics_constraint_child_is_world
            ob.nwo.physics_constraint_is_physical_child = marker.nwo.physics_constraint_is_physical_child
            if ob.nwo.physics_constraint_child_is_world and child:
                ob[PREVIEW_ENDPOINTS] = f'{parent[0].name} → {child[0].name}'
            else:
                ob[PREVIEW_ENDPOINTS] = f'{body_name(parent)} → {body_name(child)}'
            settings = {key: getattr(marker.nwo, key) for key in JOINT_SETTINGS}
            ob[INITIAL_SETTINGS] = settings
            for key, value in settings.items():
                setattr(ob.nwo, key, value)
            if active_joint is None or marker == active:
                active_joint = ob
            ob.empty_display_type = 'ARROWS'
            ob.empty_display_size = 0.15
            ob.show_in_front = True
            ob.matrix_world = matrix
            parent_body = bodies[parent] if parent else world_anchor(context, matrix)
            child_body = bodies[child] if child else world_anchor(context, matrix)
            joint = add_joint(context, ob, kind, parent_body, child_body)
            configure_joint(joint, ob.nwo, ranges)

        context.view_layer.update()
        if add_ground:
            points = [ob.matrix_world @ Vector(corner) for ob in shape_objects for corner in ob.bound_box]
            low = Vector(tuple(min(p[i] for p in points) for i in range(3)))
            high = Vector(tuple(max(p[i] for p in points) for i in range(3)))
            half = max(2.0, (high - low).length)
            center = (low + high) * 0.5
            mesh = bpy.data.meshes.new('Physics Preview Ground')
            mesh.from_pydata([(-half, -half, 0), (half, -half, 0), (half, half, 0), (-half, half, 0)], [], [(0, 1, 2, 3)])
            ground = new_object(preview, 'Physics Preview Ground', mesh)
            ground.location = (center.x, center.y, min(0, low.z - 0.05))
            add_body(context, ground, 'MESH', passive=True)

        world = preview.rigidbody_world
        world.substeps_per_frame = 10
        world.solver_iterations = 50
        world.point_cache.frame_start = preview.frame_start
        world.point_cache.frame_end = preview.frame_end
        preview.frame_set(preview.frame_start)
        for ob in shape_objects:
            ob.select_set(True)
        context.view_layer.objects.active = shape_objects[0]
        if context.area and context.area.type == 'VIEW_3D':
            region = next((region for region in context.area.regions if region.type == 'WINDOW'), None)
            if region:
                with context.temp_override(region=region):
                    bpy.ops.view3d.view_selected(use_all_regions=False)
        if active_joint:
            for ob in context.selected_objects:
                ob.select_set(False)
            active_joint.select_set(True)
            context.view_layer.objects.active = active_joint
    except Exception:
        context.window.scene = source
        remove_preview(preview)
        raise
    for old in list(bpy.data.scenes):
        if old != preview and old.get(PREVIEW_SOURCE) == source:
            remove_preview(old)
    return len(bodies), len(joints), warnings


def joint_changes(ob):
    original = ob[INITIAL_SETTINGS]
    return {key: getattr(ob.nwo, key) for key in JOINT_SETTINGS
            if getattr(ob.nwo, key) != original[key]}


def preview_joints(scene):
    return (ob for ob in scene.objects if ob.get(PREVIEW_OBJECT) and INITIAL_SETTINGS in ob)


def edited_preview(source):
    return next((scene for scene in bpy.data.scenes if scene.get(PREVIEW_SOURCE) == source
                 and any(joint_changes(ob) for ob in preview_joints(scene))), None)


def checked_joints(scene):
    """Validate all edits before changing any Bullet joint or asset marker."""
    game = scene.get(PREVIEW_GAME)
    for ob in preview_joints(scene):
        kind = joint_kind(ob.nwo, game in {'halo4', 'halo2a'})
        if kind is None:
            raise ValueError(f'{ob.name}: spring/rest-length constraints cannot be previewed')
        if ob.rigid_body_constraint is None:
            raise ValueError(f'{ob.name}: missing rigid body constraint')
        yield ob, kind, validate_limits(ob, kind, game)


def apply_joint_changes(scene):
    source = scene[PREVIEW_SOURCE]
    changes = []
    for ob, _, _ in checked_joints(scene):
        values = joint_changes(ob)
        if not values:
            continue
        marker = ob.get(PREVIEW_MARKER)
        if (marker is None or source.objects.get(marker.name) != marker
                or marker.nwo.marker_type != CONSTRAINT):
            raise ValueError(f'{ob.name}: original constraint is no longer in the asset')
        if not marker.is_editable or any(marker.nwo.is_property_readonly(key) for key in values):
            raise ValueError(f'{marker.name}: original constraint is read-only')
        if any(getattr(marker.nwo, key) != ob[INITIAL_SETTINGS][key] for key in JOINT_SETTINGS):
            raise ValueError(f'{marker.name}: original settings changed since starting the preview')
        changes.append((marker, values))
    for marker, values in changes:
        for key, value in values.items():
            setattr(marker.nwo, key, value)
    return len(changes)


class NWO_OT_ResetPhysicsJoint(bpy.types.Operator):
    bl_idname = 'nwo.reset_physics_joint'
    bl_label = 'Reset Joint'
    bl_description = 'Restore the selected joint to its settings at the start of this preview'
    bl_options = {'UNDO'}

    @classmethod
    def poll(cls, context):
        return (context.scene.get(PREVIEW_SOURCE) is not None and context.object is not None
                and INITIAL_SETTINGS in context.object)

    def execute(self, context):
        ob = context.object
        for key in JOINT_SETTINGS:
            setattr(ob.nwo, key, ob[INITIAL_SETTINGS][key])
        return {'FINISHED'}


class NWO_OT_RestartPhysicsPreview(bpy.types.Operator):
    bl_idname = 'nwo.restart_physics_preview'
    bl_label = 'Update and Replay'
    bl_description = 'Test all edited constraints from the start of the simulation without changing the asset'
    bl_options = {'UNDO'}

    @classmethod
    def poll(cls, context):
        return (context.mode == 'OBJECT' and context.scene.get(PREVIEW_SOURCE) is not None
                and PREVIEW_GAME in context.scene and context.scene.rigidbody_world is not None)

    def execute(self, context):
        scene = context.scene
        if scene.rigidbody_world.point_cache.is_baked:
            self.report({'WARNING'}, 'Free the baked rigid body cache before replaying')
            return {'CANCELLED'}
        try:
            joints = list(checked_joints(scene))
        except ValueError as error:
            self.report({'WARNING'}, str(error))
            return {'CANCELLED'}
        for ob, kind, ranges in joints:
            joint = ob.rigid_body_constraint
            if joint.type != kind:
                joint.type = kind
            configure_joint(joint, ob.nwo, ranges)
        scene.frame_set(scene.frame_start)
        if not bpy.app.background and not context.screen.is_animation_playing:
            bpy.ops.screen.animation_play()
        return {'FINISHED'}


class NWO_OT_PreviewPhysics(bpy.types.Operator):
    bl_idname = 'nwo.preview_physics'
    bl_label = 'Preview Physics'
    bl_description = 'Create a separate Blender simulation of the physics shapes and constraint markers at the current pose'
    bl_options = {'UNDO'}

    add_ground: bpy.props.BoolProperty(name='Add Ground', default=True,
                                      description='Add a passive ground plane below the physics shapes')
    default_mass: bpy.props.FloatProperty(name='Default Body Mass', default=1, min=0.001,
                                         description='Mass in kilograms when no Havok mass override is set')
    anchor_unattached: bpy.props.BoolProperty(
        name='Anchor Unattached Children', default=False, options={'SKIP_SAVE'},
        description='Test a physical child by itself against a fixed world anchor when its parent is missing')

    @classmethod
    def poll(cls, context):
        return (context.window is not None and context.mode == 'OBJECT'
                and not context.scene.get(PREVIEW_SOURCE)
                and utils.get_scene_props().asset_type == 'model')

    def invoke(self, context, event):
        if edited_preview(context.scene):
            return self.execute(context)
        self.show_anchor_unattached = False
        if utils.get_game() == 'reach':
            bindings = {body_binding(ob) for ob in physics_objects(context)}
            self.show_anchor_unattached = any(
                utils.is_marker(ob) and ob.nwo.marker_type == CONSTRAINT and not ob.nwo.ignore_for_export
                and ob.nwo.physics_constraint_child_is_world and ob.nwo.physics_constraint_is_physical_child
                and physical_parent_body(ob.nwo) not in bindings for ob in context.view_layer.objects)
        return context.window_manager.invoke_props_dialog(self)

    def draw(self, context):
        self.layout.prop(self, 'add_ground')
        self.layout.prop(self, 'default_mass')
        if getattr(self, 'show_anchor_unattached', False):
            self.layout.prop(self, 'anchor_unattached')
        self.layout.label(text='Preview physics shapes at the current pose.')
        self.layout.label(text='Test constraint edits before applying them to the asset.')
        self.layout.label(text='Blender approximates game physics and socket limits.')

    def execute(self, context):
        # The user may have switched scenes directly, leaving in-progress edits.
        previous = edited_preview(context.scene)
        if previous:
            context.window.scene = previous
            self.report({'INFO'}, 'Resumed the preview with unapplied joint edits')
            return {'FINISHED'}
        try:
            bodies, joints, warnings = build_preview(context, add_ground=self.add_ground, default_mass=self.default_mass,
                                                     anchor_unattached=self.anchor_unattached)
        except (ValueError, RuntimeError) as error:
            self.report({'WARNING'}, str(error))
            return {'CANCELLED'}
        for warning in dict.fromkeys(warnings):
            self.report({'WARNING'}, warning)
        body_label = 'body' if bodies == 1 else 'bodies'
        joint_label = 'joint' if joints == 1 else 'joints'
        self.report({'INFO'}, f'Physics preview ready: {bodies} {body_label}, {joints} {joint_label}. Play the timeline to simulate')
        return {'FINISHED'}


class NWO_OT_ClearPhysicsPreview(bpy.types.Operator):
    bl_idname = 'nwo.clear_physics_preview'
    bl_label = 'Return to Asset'
    bl_description = 'Return to the original asset and remove this generated physics preview'
    bl_options = {'UNDO'}

    apply_changes: bpy.props.BoolProperty(
        name='Apply Constraint Changes', options={'SKIP_SAVE'},
        description='Copy edited joint types and limits to the original markers before returning')

    @classmethod
    def description(cls, context, properties):
        if properties.apply_changes:
            return 'Apply all edited joint settings to the original markers and remove this preview'
        return 'Remove this preview and leave all original markers unchanged'

    @classmethod
    def poll(cls, context):
        return context.window is not None and bool(context.scene.get(PREVIEW_SOURCE))

    def execute(self, context):
        preview = context.scene
        source = preview.get(PREVIEW_SOURCE)
        if self.apply_changes:
            try:
                count = apply_joint_changes(preview)
            except ValueError as error:
                self.report({'WARNING'}, str(error))
                return {'CANCELLED'}
            self.report({'INFO'}, f'Updated {count} physics constraints')
        if context.screen and context.screen.is_animation_playing:
            bpy.ops.screen.animation_cancel(restore_frame=False)
        context.window.scene = source
        remove_preview(preview)
        return {'FINISHED'}
