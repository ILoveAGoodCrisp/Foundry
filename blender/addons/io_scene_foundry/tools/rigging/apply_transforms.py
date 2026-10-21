"""Apply an armature's object transform without changing its animated deformation."""

from math import ceil, floor

import bpy
from mathutils import Euler, Matrix, Quaternion

from ... import utils


TRANSFORM_PATHS = {'location', 'rotation_euler', 'rotation_quaternion', 'rotation_axis_angle', 'scale'}


def is_identity(matrix, tolerance=1e-5):
    return all(abs(matrix[row][col] - float(row == col)) <= tolerance
               for row in range(4) for col in range(4))


def armature_transform_warning(context, asset_type):
    if asset_type not in {'model', 'sky', 'animation', 'single_animation'}:
        return None
    arm = utils.get_rig(context)
    if arm is not None and not is_identity(arm.matrix_world):
        return (f'Armature "{arm.name}" has non-identity transforms. This may cause export issues. '
                'Select it and run Apply Armature Transforms (Foundry armature controls or F3) '
                'to apply its transforms and update all its animations.')


def _action_bindings(arm):
    """Resolve active, NLA, Foundry and unassigned compatible action slots once."""
    from ...scene_conversion import _bindings
    from .create_rig import control_rig_action_bakes

    # A single object can be linked to several scenes. Its rest pose changes in
    # all of them, so every track targeting that exact object must follow it.
    bindings = {}
    for source_scene in bpy.data.scenes:
        for owner, assignment, action, slot in _bindings(source_scene, {arm}):
            if owner == arm:
                bindings[assignment.as_pointer()] = assignment, action, slot
    def nla_bindings(strips):
        for strip in strips:
            if strip.action:
                bindings[strip.as_pointer()] = strip, strip.action, strip.action_slot
            nla_bindings(strip.strips)

    if arm.animation_data:
        for track in arm.animation_data.nla_tracks:
            nla_bindings(track.strips)
    # Foundry playback uses the action's active slot, as returned by _bindings.
    # The rig-aware bake resolver also finds unassigned compatible actions.
    resolved = {action: slot for action, slot, _, _ in control_rig_action_bakes(arm, bpy.data.actions)}
    result = []
    for assignment, action, slot in bindings.values():
        if slot is None:
            slot = resolved.get(action, slot)
        if slot is None:
            raise ValueError(f'Cannot resolve the armature slot in action "{action.name}"')
        result.append((assignment, action, slot))
    bound = {(action, slot) for _, action, slot in result}
    for action, slot in resolved.items():
        if (action, slot) not in bound:
            result.append((None, action, slot))
    return result


def _channelbags(action, slot):
    for layer in action.layers:
        for strip in layer.strips:
            bag = strip.channelbag(slot)
            if bag is not None:
                yield bag


def _scale_curve(curve, factor):
    # Preserve interpolation, free handles, samples and modifiers, including cycles.
    for point in curve.keyframe_points:
        point.co.y *= factor
        point.handle_left.y *= factor
        point.handle_right.y *= factor
    for point in curve.sampled_points:
        point.co.y *= factor
    for modifier in curve.modifiers:
        if modifier.type == 'NOISE' and modifier.blend_type != 'MULTIPLY':
            modifier.strength *= factor
        elif modifier.type == 'GENERATOR':
            coefficients = list(modifier.coefficients)
            count = 2 if modifier.mode == 'POLYNOMIAL_FACTORISED' else len(coefficients)
            coefficients[:count] = [value * factor for value in coefficients[:count]]
            modifier.coefficients = coefficients
        elif modifier.type == 'FNGENERATOR':
            modifier.amplitude *= factor
            modifier.value_offset *= factor
        elif modifier.type == 'LIMITS':
            modifier.min_y *= factor
            modifier.max_y *= factor
        elif modifier.type == 'ENVELOPE':
            modifier.reference_value *= factor
            modifier.default_min *= factor
            modifier.default_max *= factor
            for point in modifier.control_points:
                point.min *= factor
                point.max *= factor
        elif modifier.type == 'STEPPED':
            continue
    curve.update()


def _basis(bone, curves, frame, defaults=None):
    """Read local TRS without changing the current action, frame or pose."""
    values = {
        'location': [0., 0., 0.], 'scale': [1., 1., 1.],
        'rotation_euler': [0., 0., 0.], 'rotation_quaternion': [1., 0., 0., 0.],
        'rotation_axis_angle': [0., 0., 1., 0.],
    }
    if defaults:
        values.update({name: list(value) for name, value in defaults.items()})
    for prop, components in curves.items():
        for index, curve in components.items():
            values[prop][index] = curve.evaluate(frame)
    mode = bone.rotation_mode
    if mode == 'QUATERNION':
        rotation = Quaternion(values['rotation_quaternion'])
        rotation.normalize()
    elif mode == 'AXIS_ANGLE':
        angle, *axis = values['rotation_axis_angle']
        rotation = Quaternion(axis, angle)
    else:
        rotation = Euler(values['rotation_euler'], mode).to_quaternion()
    return Matrix.LocRotScale(values['location'], rotation, values['scale'])


def _convert_pose(arm, data, matrix, bases, object_matrix=None):
    """Rebase skinning matrices, respecting bone inheritance and local-location flags."""
    old_pose, new_pose, converted = {}, {}, {}
    inverse = matrix.inverted()
    for bone in arm.data.bones:  # Blender stores parents before their children.
        parent = bone.parent
        kwargs = {} if parent is None else {
            'parent_matrix': old_pose[parent.name], 'parent_matrix_local': parent.matrix_local,
        }
        pose = bone.convert_local_to_pose(bases[bone.name], bone.matrix_local, **kwargs)
        old_pose[bone.name] = pose
        new_bone = data.bones[bone.name]
        # Preserve P * inverse(bind), which is what deforms meshes. The new
        # rest bone has unit axes even when the applied object scale did not.
        target = (object_matrix if object_matrix is not None else matrix) @ pose @ bone.matrix_local.inverted() @ inverse @ new_bone.matrix_local
        new_pose[bone.name] = target
        kwargs = {} if parent is None else {
            'parent_matrix': new_pose[parent.name],
            'parent_matrix_local': data.bones[parent.name].matrix_local,
        }
        converted[bone.name] = new_bone.convert_local_to_pose(target, new_bone.matrix_local, invert=True, **kwargs)
    return converted


def _decompose(matrix):
    location, rotation, scale = matrix.decompose()
    recomposed = Matrix.LocRotScale(location, rotation, scale)
    if any(abs(matrix[r][c] - recomposed[r][c]) > 1e-4 * max(1., abs(matrix[r][c]))
           for r in range(4) for c in range(4)):
        raise ValueError('This non-uniform scale produces animated shear that Blender bone channels cannot represent. '
                         'Use a uniform armature scale before applying transforms')
    return location, rotation, scale


def _bake_action(arm, data, matrix, bag):
    """For a changed bone basis or object motion, resample only transform channels."""
    paths = {pb.path_from_id(prop): (pb.name, prop) for pb in arm.pose.bones for prop in TRANSFORM_PATHS}
    channels = {pb.name: {} for pb in arm.pose.bones}
    object_channels, affected = {}, []
    for curve in bag.fcurves:
        if curve.data_path in paths:
            name, prop = paths[curve.data_path]
            channels[name].setdefault(prop, {})[curve.array_index] = curve
            affected.append(curve)
        elif curve.data_path in TRANSFORM_PATHS:
            object_channels.setdefault(curve.data_path, {})[curve.array_index] = curve
            affected.append(curve)
    if not affected:
        return
    if any(fc.modifiers for fc in affected):
        raise ValueError('Bake animation curve modifiers before applying non-uniform scale or animated object transforms')
    keyed = {p.co.x for fc in affected for p in (*fc.keyframe_points, *fc.sampled_points)}
    if not keyed:
        return
    frames = sorted(keyed | set(range(floor(min(keyed)), ceil(max(keyed)) + 1)))
    defaults = {prop: tuple(getattr(arm, prop)) for prop in TRANSFORM_PATHS}
    # The parent contribution is retained; only the object's animated basis is baked.
    parent = matrix @ arm.matrix_basis.inverted()
    delta_rotation = (arm.delta_rotation_quaternion if arm.rotation_mode == 'QUATERNION'
                      else arm.delta_rotation_euler.to_quaternion())
    samples = {pb.name: [] for pb in arm.pose.bones}
    pose_defaults = {pb.name: {prop: tuple(getattr(pb, prop)) for prop in TRANSFORM_PATHS}
                     for pb in arm.pose.bones}
    previous = {}
    for frame in frames:
        bases = {pb.name: _basis(pb, channels[pb.name], frame, pose_defaults[pb.name]) for pb in arm.pose.bones}
        object_matrix = None
        if object_channels:
            loc, rot, scale = _basis(arm, object_channels, frame, defaults).decompose()
            object_matrix = parent @ Matrix.LocRotScale(loc + arm.delta_location, delta_rotation @ rot,
                                                       [scale[i] * arm.delta_scale[i] for i in range(3)])
        for name, basis in _convert_pose(arm, data, matrix, bases, object_matrix).items():
            location, rotation, scale = _decompose(basis)
            pb = arm.pose.bones[name]
            if pb.rotation_mode == 'QUATERNION':
                if name in previous and rotation.dot(previous[name]) < 0:
                    rotation.negate()
                previous[name] = rotation.copy()
                prop, values = 'rotation_quaternion', rotation
            elif pb.rotation_mode == 'AXIS_ANGLE':
                axis, angle = rotation.to_axis_angle()
                prop, values = 'rotation_axis_angle', (angle, *axis)
            else:
                euler = rotation.to_euler(pb.rotation_mode, previous.get(name, Euler((0, 0, 0), pb.rotation_mode)))
                previous[name] = euler.copy()
                prop, values = 'rotation_euler', euler
            samples[name].append((tuple(location), prop, tuple(values), tuple(scale)))
    for curve in affected:
        bag.fcurves.remove(curve)
    for name, values in samples.items():
        for prop, index_in_sample in (('location', 0), (values[0][1], 2), ('scale', 3)):
            for axis in range(len(values[0][index_in_sample])):
                curve = bag.fcurves.new(arm.pose.bones[name].path_from_id(prop), index=axis)
                curve.keyframe_points.add(len(frames))
                for point, frame, sample in zip(curve.keyframe_points, frames, values):
                    point.co = frame, sample[index_in_sample][axis]
                    point.interpolation = 'LINEAR'
                curve.update()


def _constraint_lengths(arm):
    for pb in arm.pose.bones:
        for constraint in pb.constraints:
            if constraint.type == 'LIMIT_DISTANCE' and constraint.owner_space != 'WORLD':
                yield constraint, 'distance'
            elif constraint.type == 'LIMIT_LOCATION' and constraint.owner_space != 'WORLD':
                for axis in 'xyz':
                    for prefix in ('min_', 'max_'):
                        yield constraint, prefix + axis
            elif constraint.type == 'STRETCH_TO':
                yield constraint, 'rest_length'
            elif constraint.type == 'SHRINKWRAP':
                yield constraint, 'distance'


def _scale_constraints(arm, factor, matrix):
    for pb in arm.pose.bones:
        pb.custom_shape_translation *= factor
        if not pb.use_custom_shape_bone_size:
            pb.custom_shape_scale_xyz *= factor
        for constraint in pb.constraints:
            if constraint.type == 'CHILD_OF':
                # Blender stores a bone Child Of inverse in armature space.
                # Its target bone also loses the applied scale from its axes.
                correction = Matrix.Identity(4)
                if constraint.target == arm:
                    correction = Matrix.Scale(factor, 4) if constraint.subtarget else matrix
                constraint.inverse_matrix = correction @ constraint.inverse_matrix @ matrix.inverted()
    for owner, prop in _constraint_lengths(arm):
        setattr(owner, prop, getattr(owner, prop) * factor)


def _validate_drivers(arm, fast):
    if not arm.animation_data:
        return
    unchanged_paths = {pb.path_from_id(prop) for pb in arm.pose.bones
                       for prop in TRANSFORM_PATHS - {'location'}}
    for curve in arm.animation_data.drivers:
        path = curve.data_path
        if not (path in TRANSFORM_PATHS or path.startswith('delta_')
                or path.startswith('pose.bones[') and path.rsplit('.', 1)[-1] in TRANSFORM_PATHS):
            continue
        # Foundry's foot-roll controls drive rotations from custom properties.
        # Neither the input values nor these dimensionless output channels change.
        if fast and path in unchanged_paths and not curve.driver.use_self and all(
                variable.type == 'SINGLE_PROP' and all(target.data_path.endswith('"]') for target in variable.targets)
                for variable in curve.driver.variables):
            continue
        raise ValueError('Bake transform drivers before applying armature transforms')


def apply_armature_transforms(context, arm):
    context.view_layer.update()
    matrix = arm.matrix_world.copy()
    if is_identity(matrix):
        return 0
    if arm.library or arm.override_library:
        raise ValueError('Make the armature local before applying its transforms')
    if abs(matrix.determinant()) < 1e-12:
        raise ValueError('Cannot apply a zero armature scale')
    if any(abs(child.matrix_basis.determinant()) < 1e-12 for child in arm.children):
        raise ValueError('Give attached objects a non-zero scale before applying armature transforms')
    if any(not con.mute and con.influence for con in arm.constraints):
        raise ValueError('Bake or remove armature object constraints before applying transforms')
    for pb in arm.pose.bones:
        for constraint in pb.constraints:
            if constraint.type == 'CHILD_OF' and (
                    constraint.owner_space != 'POSE' or constraint.target_space != 'WORLD'
                    or not all(getattr(constraint, f'use_{channel}_{axis}')
                               for channel in ('location', 'rotation', 'scale') for axis in 'xyz')):
                raise ValueError('Bake Child Of constraints with partial axes or custom spaces before applying transforms')
    ad = arm.animation_data
    if ad and ad.use_tweak_mode:
        raise ValueError('Leave NLA Tweak Mode before applying armature transforms')
    bindings = _action_bindings(arm)
    data = arm.data.copy()
    copies = {}
    action_count = 0
    try:
        data.transform(matrix)
        factor = matrix.to_scale().x
        gram = matrix.to_3x3().transposed() @ matrix.to_3x3()
        uniform = matrix.determinant() > 0 and all(
            abs(gram[r][c] / (factor * factor) - float(r == c)) < 1e-5
            for r in range(3) for c in range(3))
        fast = uniform and all(b.use_local_location for b in arm.data.bones)
        _validate_drivers(arm, fast)
        constrained = any(not con.mute and con.influence for pb in arm.pose.bones for con in pb.constraints)
        if not uniform and constrained:
            raise ValueError('Bake bone constraints before applying non-uniform armature scale')
        pose = _convert_pose(arm, data, matrix, {pb.name: pb.matrix_basis.copy() for pb in arm.pose.bones})
        for basis in pose.values():
            _decompose(basis)
        done = set()
        for _, action, slot in bindings:
            if (action, slot) in done:
                continue
            done.add((action, slot))
            if action not in copies:
                copies[action] = action.copy()
            copy = copies[action]
            bags = list(_channelbags(copy, copy.slots[slot.identifier]))
            object_motion = any(fc.data_path in TRANSFORM_PATHS for bag in bags for fc in bag.fcurves)
            if any(fc.data_path.startswith('delta_') for bag in bags for fc in bag.fcurves):
                raise ValueError('Bake animated delta transforms before applying armature transforms')
            if fast and not object_motion:
                location_paths = {pb.path_from_id('location') for pb in arm.pose.bones}
                location_paths.update(owner.path_from_id(prop) for owner, prop in _constraint_lengths(arm))
                for bag in bags:
                    for curve in bag.fcurves:
                        if curve.data_path in location_paths:
                            _scale_curve(curve, factor)
            else:
                _validate_drivers(arm, False)
                if len(bags) > 1:
                    raise ValueError('Merge action layers before applying non-uniform scale or animated object transforms')
                if constrained:
                    raise ValueError('Bake bone constraints before applying non-uniform scale or animated object transforms')
                if ad and ad.nla_tracks and object_motion:
                    raise ValueError('Bake object motion from NLA to bones before applying armature transforms')
                if object_motion and any(child.parent_type != 'BONE' and (
                        child.children or not any(mod.type == 'ARMATURE' and mod.object == arm for mod in child.modifiers))
                        for child in arm.children):
                    raise ValueError('Parent rigid attachments to a bone before applying animated armature object transforms')
                for bag in bags:
                    _bake_action(arm, data, matrix, bag)
        snapshots = []
        for animation in (animation for scene in bpy.data.scenes for animation in scene.nwo.animations):
            for snapshot in animation.pose_snapshots:
                if snapshot.armature != arm:
                    continue
                bases = {pb.name: Matrix.Identity(4) for pb in arm.pose.bones}
                for bone in snapshot.bones:
                    if bone.name in bases:
                        values = bone.matrix_basis
                        bases[bone.name] = Matrix([values[i:i + 4] for i in range(0, 16, 4)])
                converted = _convert_pose(arm, data, matrix, bases)
                for basis in converted.values():
                    _decompose(basis)
                snapshots.extend((bone, converted[bone.name]) for bone in snapshot.bones if bone.name in converted)
        action_count = len(copies)
    except Exception:
        bpy.data.armatures.remove(data)
        for copy in copies.values():
            bpy.data.actions.remove(copy)
        raise

    # All validation and action conversion finished before changing the live rig.
    # Correct parent inverses instead of child channels: animated children keep
    # their complete motion, including markers parented to a bone's tail.
    children = {child: child.matrix_world @ child.matrix_basis.inverted() for child in arm.children}
    parent_part = matrix @ arm.matrix_basis.inverted()
    if arm.parent:
        arm.matrix_parent_inverse = arm.matrix_parent_inverse @ parent_part.inverted()
    old_data = arm.data
    arm.data = data
    if old_data.users == 0:
        name = old_data.name
        bpy.data.armatures.remove(old_data)
        data.name = name
    arm.delta_location = (0, 0, 0)
    arm.delta_rotation_euler = (0, 0, 0)
    arm.delta_rotation_quaternion = (1, 0, 0, 0)
    arm.delta_scale = (1, 1, 1)
    arm.matrix_basis = Matrix.Identity(4)
    for pb in arm.pose.bones:
        pb.matrix_basis = pose[pb.name]
    for assignment, action, slot in bindings:
        copy = copies[action]
        if assignment is None:
            copy.use_fake_user = True
        else:
            assignment.action = copy
            if hasattr(assignment, 'action_slot'):
                assignment.action_slot = copy.slots[slot.identifier]
    # Replace actions used only by this rig, including unassigned actions with a
    # fake user. Retain shared originals for their other users.
    for original, copy in copies.items():
        if original.users == int(original.use_fake_user):
            name = original.name
            copy.use_fake_user = original.use_fake_user or copy.use_fake_user
            bpy.data.actions.remove(original)
            copy.name = name
    for bone, basis in snapshots:
        bone.matrix_basis = tuple(value for row in basis for value in row)
    if uniform:
        _scale_constraints(arm, factor, matrix)
    context.view_layer.update()
    for child, old_parent in children.items():
        new_parent = child.matrix_world @ child.matrix_basis.inverted()
        child.matrix_parent_inverse = child.matrix_parent_inverse @ new_parent.inverted() @ old_parent
    context.view_layer.update()
    context.scene.nwo.armature_bad_transforms = False
    return action_count


class NWO_OT_ApplyArmatureTransforms(bpy.types.Operator):
    bl_idname = 'nwo.apply_armature_transforms'
    bl_label = 'Apply Armature Transforms'
    bl_description = ('Apply the selected armature\'s location, rotation and scale, '
                      'updating all its animations and preserving attached objects. '
                      'Changed bone axes and object motion are baked at each frame')
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return (context.object is not None and context.object.type == 'ARMATURE'
                and context.mode in {'OBJECT', 'POSE'})

    def execute(self, context):
        try:
            count = apply_armature_transforms(context, context.object)
        except ValueError as error:
            self.report({'WARNING'}, str(error))
            return {'CANCELLED'}
        self.report({'INFO'}, f'Applied armature transforms and updated {count} animation action(s)')
        return {'FINISHED'}
