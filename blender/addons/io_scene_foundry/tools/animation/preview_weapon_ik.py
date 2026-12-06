"""Bake game IK against weapon and vehicle markers in an animation preview."""

from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass
from math import sqrt

import bpy
from mathutils import Matrix, Quaternion, Vector

from ... import import_transform, marker_axis, utils
from ...tags.animation import AnimationTag, AnimationType
from ...tags.animation_names import animation_name_key
from ...tags.backend import read_only_tags


WEAPON_IK_PREVIEW = 'foundry_weapon_ik_preview'


@dataclass
class _Grip:
    chain: tuple[str, ...]
    target: bpy.types.Object
    source: bpy.types.Object | None = None
    weights: tuple[float, ...] = ()
    offsets: tuple[Matrix, ...] = ()
    poles: tuple[Vector, ...] = ()
    source_bone: str = ''
    pole_target: bpy.types.Object | None = None
    pole_bone: str = ''
    effector_bone: str = ''
    overlay_delta: bool = False
    base_grip: _Grip | None = None
    from_marker_pair: bool = False
    on_vehicle: bool = False

    def _marker_to_effector(self, frame, depsgraph, actor, marker_basis, game):
        if self.source is not None:
            source = _reference_matrix(self.source, self.source_bone, depsgraph, marker_basis, game)
            effector = actor.pose.bones[self.effector_bone or self.chain[-1]]
            return source.inverted_safe() @ actor.matrix_world @ effector.matrix
        offset = _track_sample(self.offsets, frame, None)
        return offset if offset is not None else Matrix.Identity(4)

    def sample(self, frame, depsgraph, actor, marker_basis, game, *, base_frame=0, fallback_bases=None):
        weight = _track_sample(self.weights, frame, 1.0)
        marker = _reference_matrix(self.target, '', depsgraph, marker_basis, game)
        offset = self._marker_to_effector(frame, depsgraph, actor, marker_basis, game)
        effector = actor.pose.bones[self.effector_bone or self.chain[-1]]
        if self.overlay_delta:
            if self.base_grip is not None:
                base = self.base_grip._marker_to_effector(base_frame, depsgraph, actor, marker_basis, game).decompose()
            elif fallback_bases is not None and self.chain in fallback_bases:
                base = fallback_bases[self.chain]
            else:
                # Infer the neutral offset from the first evaluated pose when
                # the graph supplies no base grip for this marker.
                actual = marker.inverted_safe() @ actor.matrix_world @ effector.matrix
                base = _remove_overlay_offset(actual, offset)
                if fallback_bases is not None:
                    fallback_bases[self.chain] = base
            location, rotation, scale = offset.decompose()
            base_location, base_rotation, base_scale = base
            offset = Matrix.LocRotScale(base_location + location, base_rotation @ rotation,
                                        Vector(a * b for a, b in zip(base_scale, scale)))

        target = marker @ offset
        if self.from_marker_pair:
            # Some old markers have a grip position the limb can reach only
            # with a different rotation. In that case keep the authored rotation.
            joints = [actor.pose.bones[name].matrix.translation for name in self.chain]
            reach = sum((end - start).length for start, end in zip(joints, joints[1:]))
            inverse = actor.matrix_world.inverted_safe()
            distance = (inverse @ target.translation - joints[0]).length
            if distance > reach:
                positional = actor.matrix_world @ effector.matrix
                source_position = (positional @ offset.inverted_safe()).translation
                positional.translation += marker.translation - source_position
                if (inverse @ positional.translation - joints[0]).length < distance:
                    target = positional
        if effector.name != self.chain[-1]:
            # FK controls share joint positions with the deform bones, but
            # their axes follow the control rig convention.
            driver = actor.pose.bones[self.chain[-1]]
            target = target @ effector.matrix.inverted_safe() @ driver.matrix
        pole = _track_sample(self.poles, frame, None)
        if self.pole_target is not None:
            position = _object_matrix(self.pole_target, self.pole_bone, depsgraph).translation
            pole = actor.matrix_world.inverted_safe() @ position
        return target, pole, weight


def _remove_overlay_offset(actual, offset):
    location, rotation, scale = actual.decompose()
    delta_location, delta_rotation, delta_scale = offset.decompose()
    return (location - delta_location, rotation @ delta_rotation.inverted(),
            Vector(a / b if abs(b) > 1e-8 else a for a, b in zip(scale, delta_scale)))


def _track_sample(samples, frame, default):
    if not samples:
        return default
    last = len(samples) - 1
    if isinstance(frame, tuple):
        start, end, factor = frame
        a, b = samples[min(start, last)], samples[min(end, last)]
        return a.lerp(b, factor) if isinstance(a, (Matrix, Vector)) else a + (b - a) * factor
    return samples[min(frame, last)]


def _object_matrix(obj, bone_name, depsgraph):
    evaluated = obj.evaluated_get(depsgraph)
    bone = evaluated.pose.bones.get(bone_name) if bone_name and evaluated.pose else None
    return evaluated.matrix_world @ bone.matrix if bone is not None else evaluated.matrix_world


def _reference_matrix(obj, bone_name, depsgraph, marker_basis, game):
    matrix = _object_matrix(obj, bone_name, depsgraph)
    # Imported markers rotate their local axes to scene forward. IK offsets
    # and pose bones use Halo axes locally, so undo only the marker's local rotation.
    return matrix @ marker_basis if marker_axis.uses_scene_axes(obj, game) else matrix


def _pose_bone(armature, name):
    bone = armature.pose.bones.get(name)
    if bone is not None:
        return bone
    stripped = utils.remove_node_prefix(name).casefold()
    return next((bone for bone in armature.pose.bones
                 if utils.remove_node_prefix(bone.name).casefold() == stripped), None)


def _driver_bone(armature, bone):
    from ..rigging import is_fk_control_bone

    return next((constraint.subtarget for constraint in bone.constraints
                 if constraint.type == 'COPY_TRANSFORMS' and constraint.target == armature
                 and not constraint.mute and is_fk_control_bone(constraint.subtarget)), bone.name)


def _chain(armature, definition):
    start = _pose_bone(armature, definition.start_node)
    bone = _pose_bone(armature, definition.effector_node)
    chain = []
    while start is not None and bone is not None:
        chain.append(_driver_bone(armature, bone))
        if bone == start:
            if len(chain) < 2:
                break
            return tuple(reversed(chain))
        bone = bone.parent
    return ()


def _weapon_grip_marker(name, markers):
    if name in markers:
        return markers[name]
    # Older weapons may have a generic grip in place of the biped-specific grip.
    hand = name.replace('_', ' ').split()[:2]
    if hand in (['left', 'hand'], ['right', 'hand']):
        return markers.get('_'.join(hand)) or markers.get(' '.join(hand))
    return None


def _marker_grips(pairs, armature, sources, targets, chains_by_effector, *, on_vehicle):
    grips = {}
    for source_name, target_name in pairs.items():
        source = sources.get(source_name)
        target = targets.get(target_name) if on_vehicle else _weapon_grip_marker(target_name, targets)
        if source is None or target is None:
            continue
        effector = armature.pose.bones.get(source.parent_bone)
        if effector is None:
            continue
        chain = chains_by_effector.get(effector.name)
        if chain is None:
            # Direct IK on older graphs uses the limb ending at the source marker.
            joint = effector.parent
            if joint is None or joint.parent is None:
                continue
            chain = tuple(_driver_bone(armature, bone) for bone in (joint.parent, joint, effector))
        grips[chain] = _Grip(chain, target, source, effector_bone=effector.name, from_marker_pair=True,
                             on_vehicle=on_vehicle)
    return grips


def _clip_grips(graph, clip, settings, armature, chains, targets, sources, mode_targets, usages, *,
                allow_weapon=True, allow_mode=True, allow_weapon_grip=True):
    if settings.disable_ik_chains:
        return {}
    mode_points, weapon_points = graph.direct_ik_points(clip.name)
    chains_by_effector = {_pose_bone(armature, definition.effector_node).name: chain
                          for definition, chain in chains.values()}
    grips = {}
    if allow_mode and not settings.disable_mode_ik and mode_targets:
        grips.update(_marker_grips(mode_points, armature, sources, mode_targets, chains_by_effector, on_vehicle=True))
    if not allow_weapon or settings.disable_weapon_ik:
        return grips
    if allow_weapon_grip and 'primary_weapon' in usages and (targets or graph.game != 'halo2'):
        grips.update(_marker_grips(weapon_points, armature, sources, targets or mode_targets, chains_by_effector,
                                   on_vehicle=not targets))
    if not targets or not chains:
        return grips
    if allow_weapon_grip and not settings.disable_ik_sets:
        points = (point for usage in usages for point in graph.weapon_ik_points(clip.name, clip.index, usage))
        for point in points:
            source = sources.get(point.source_marker.casefold())
            target = targets.get(point.destination_marker.casefold())
            if source is None or target is None:
                continue
            chain = chains_by_effector.get(source.parent_bone)
            if chain:
                pole = Vector(point.pole) * 100.0
                poles = (import_transform.armature_bone_matrix(Matrix.Translation(pole), root=True).translation,) if pole.length else ()
                grips[chain] = _Grip(chain, target, source, poles=poles, effector_bone=source.parent_bone)

    events = graph._collect_regular_animation_events(
        clip, scalar_events=False, ik_chain_names=chains.keys(), ik_target_usages=usages,
    )
    for event in events:
        target = targets.get(event['ik_game_marker_name'].casefold())
        if target is None:
            continue
        definition, chain = chains[event['ik_chain']]
        effector = _pose_bone(armature, definition.effector_node)
        weights = graph._event_influence_values_for_range(event['values'], event['default_value'], 0, clip.frame_count)
        offsets = tuple(graph._relative_ik_sample_matrix(sample) for sample in event['ik_effector_transforms'] or ())
        poles = tuple(graph._object_space_ik_sample_matrix(sample).translation for sample in event['ik_pole_transforms'] or ())
        grips[chain] = _Grip(chain, target, weights=tuple(weights), offsets=offsets, poles=poles,
                             effector_bone=effector.name, overlay_delta=clip.animation_type == AnimationType.OVERLAY)
    return grips


# Automatic grips follow the Halo 2 action and base state checks (retail
# Xbox 0x1112f0), including the equivalent dash and lunge names in later games.
_WEAPON_IK_ACTIONS = {
    'chamber_1', 'chamber_2', 'fire_1', 'fire_2', 'charged_1', 'charged_2',
    'melee', 'melee_airborne', 'leap_melee', 'melee_1sthit', 'melee_2ndhit',
    'melee_3rdhit', 'melee_1sthit2idle', 'melee_2ndhit2idle', 'melee_strike_1',
    'melee_strike_2', 'melee_strike_3', 'melee_strike_4', 'melee_off_hand',
    'melee_lunge', 'melee_lunge_airborne', 'melee_dash', 'melee_dash_airborne',
    'melee_back', 'melee_flurry', 'melee_tackle',
    'melee_strike_dash', 'melee_strike_dash_airborne', 'melee_lunge_unaimed',
}
_NO_WEAPON_IK_BASE_STATES = {
    'exit', 'h_ping', 'leap_start', 'leap_airborne', 'flying_back', 'flying_left',
    'flying_front', 'flying_right', 'landing_dead', 'airborne_dead', 'resurrect_back',
    'resurrect_front', 'user_animation', 'melee_continuous',
}
_HALO2_NO_MODE_IK_BASE_STATES = {
    'exit', 'board', 'ejection', 'h_ping', 'landing_dead', 'airborne_dead',
    'surprise_back', 'surprise_front', 'resurrect_back', 'resurrect_front',
    'shake_fist', 'cheer', 'taunt', 'brace', 'point', 'hold', 'wave', 'advance', 'fallback',
}


def _preview_ik_gates(clip, flags, game, *, force_weapon=False):
    name = clip.name
    state = name.destination_state if name.type == utils.AnimationStateType.TRANSITION else name.state
    state = state.casefold().replace('-', '_')
    layered = clip.animation_type in (AnimationType.OVERLAY, AnimationType.REPLACEMENT)
    if layered:
        # Aim screens are sampled separately from the action channel.
        action = (name.type == utils.AnimationStateType.ACTION and not clip.is_pose_overlay
                  and not state.startswith(('aim_still', 'aim_move', 'look_still', 'look_move')))
        allow_grip = not action or state in _WEAPON_IK_ACTIONS
    else:
        allow_grip = state not in _NO_WEAPON_IK_BASE_STATES

    weapon = (not flags.disable_weapon_ik and (force_weapon or flags.force_weapon_ik_on
                                               or (name.weapon_class.casefold() != 'dual' and allow_grip)))
    mode = (not flags.disable_mode_ik
            and (game != 'halo2' or layered or state not in _HALO2_NO_MODE_IK_BASE_STATES))
    return weapon, mode


def _graph_grips(graph_path, name, base_name, armature, weapon, usages, animation, mode_target=None):
    from ..importer import _armature_attachment_markers, _attachment_markers
    from .preview import _tag_project, preview_clip_sources

    resolved, _ = preview_clip_sources(graph_path)
    source = resolved.get(animation_name_key(name))
    if source is None:
        return None, None, False, {}, {}
    sources = {name.casefold(): marker for name, marker in _armature_attachment_markers(armature).items()}
    targets = ({name.casefold(): marker for name, marker in _armature_attachment_markers(weapon).items()}
               if weapon is not None else {})
    mode_targets = ({name.casefold(): marker for name, marker in _attachment_markers(mode_target.children_recursive).items()}
                    if mode_target is not None else {})
    with _tag_project(graph_path), read_only_tags(), ExitStack() as stack:
        graph = stack.enter_context(AnimationTag(path=source.path))
        clips = graph.get_animations()
        clip = graph._preview_clip(clips, source.name)
        settings = graph.animation_import_settings()
        flags = animation if animation is not None else settings[clip.name.tag_name]
        if flags.disable_ik_chains:
            return None, None, False, {}, {}
        def graph_chains(owner):
            return {definition.name: (definition, chain) for definition in owner.ik_chains()
                    if (chain := _chain(armature, definition))}

        chains = graph_chains(graph)
        allow_weapon = not flags.disable_weapon_ik
        allow_grip, allow_mode = _preview_ik_gates(clip, flags, graph.game)
        if clip.animation_type not in (AnimationType.OVERLAY, AnimationType.REPLACEMENT):
            base_name = ''
        base = None
        base_graph = graph
        base_source = resolved.get(animation_name_key(base_name)) if base_name else None
        if base_source is not None and base_source.animation_type in (AnimationType.BASE, AnimationType.NONE):
            if base_source.path != source.path:
                base_graph = stack.enter_context(AnimationTag(path=base_source.path))
            base = base_graph._preview_clip(clips if base_graph is graph else base_graph.get_animations(),
                                           base_source.name)
            base_settings = settings if base_graph is graph else base_graph.animation_import_settings()
            base_flags = base_settings[base.name.tag_name]
            base_grip, base_mode = _preview_ik_gates(base, base_flags, graph.game, force_weapon=flags.force_weapon_ik_on)
            allow_grip &= base_grip
            if graph.game == 'halo2':
                allow_mode &= base_mode
            allow_weapon &= not base_flags.disable_weapon_ik

        def grips_for(clip, clip_flags, owner=graph, *, inherit=False):
            return _clip_grips(owner, clip, clip_flags, armature, chains if owner is graph else graph_chains(owner),
                               targets, sources, mode_targets, usages,
                               allow_weapon=allow_weapon and (allow_grip or not inherit), allow_mode=allow_mode,
                               allow_weapon_grip=allow_grip)

        # Explicit weapon IK events are authored for their own clip. The state
        # gate suppresses automatic grips and inherited weapon IK during reload.
        grips = grips_for(clip, flags)
        base_grips = {} if base is None else grips_for(base, base_flags, base_graph, inherit=True)
        if any(grip.overlay_delta for grip in grips.values()):
            reference_grips = base_grips
            if base is None:
                # Use the same reference clip that reconstructs the standalone overlay.
                reference = graph._best_overlay_base_animation(clip, graph.to_dict(clips), clips)
                if reference is not None:
                    reference_grips = grips_for(reference, settings[reference.name.tag_name])
            for chain, grip in grips.items():
                reference_grip = reference_grips.get(chain)
                if grip.overlay_delta and reference_grip is not None and reference_grip.target == grip.target:
                    grip.base_grip = reference_grip
        loop = base is not None and graph._preview_base_loops(base.name)
        return clip, base, loop, grips, base_grips


def _authored_grips(armature, weapon, animation, usages, action, slot, start, end):
    from ...ui.panel.animation import (_event_influence_fcurve, _event_influence_property_name,
                                       _root_pose_bone)
    from ..importer import _armature_attachment_markers

    chains = {definition.name: (definition, chain) for definition in utils.get_scene_props().ik_chains
              if definition.start_node and definition.effector_node and (chain := _chain(armature, definition))}
    targets = {name.casefold(): marker for name, marker in _armature_attachment_markers(weapon).items()}
    root = _root_pose_bone(armature)
    grips = {}
    for event in animation.animation_events:
        if not event.event_type.startswith('_connected_geometry_animation_event_type_ik') or event.ik_target_usage not in usages:
            continue
        entry = chains.get(event.ik_chain)
        target = targets.get(event.ik_game_marker_name.casefold())
        if entry is None or target is None:
            continue
        definition, chain = entry
        property_name = _event_influence_property_name(event)
        curve = (_event_influence_fcurve(action, slot.identifier, root, property_name)
                 if root is not None and property_name in root else None)
        event_start, event_end = (event.frame_frame, event.frame_range) if event.multi_frame == 'range' else (start, end)
        weights = tuple(max(0.0, min(1.0, curve.evaluate(frame) if curve is not None else event.event_value))
                        if event_start <= frame <= event_end else 0.0 for frame in range(start, end + 1))
        effector = _pose_bone(armature, definition.effector_node)
        grips[chain] = _Grip(chain, target, event.ik_target_marker, weights=weights,
                             source_bone=event.ik_target_marker_bone, pole_target=event.ik_pole_vector,
                             pole_bone=event.ik_pole_vector_bone, effector_bone=effector.name)
    return grips


def _pose_basis(bone, matrix, parent_matrix):
    parent = bone.parent
    parent_matrices = (dict(parent_matrix=parent_matrix, parent_matrix_local=parent.bone.matrix_local)
                       if parent else {})
    return bone.bone.convert_local_to_pose(matrix, bone.bone.matrix_local,
                                           invert=True, **parent_matrices)


def _weapon_mount(armature, weapon):
    while weapon is not None and weapon != armature:
        for constraint in reversed(weapon.constraints):
            if constraint.type != 'COPY_TRANSFORMS' or constraint.target is None:
                continue
            target = constraint.target
            while target.parent is not None and target.parent != armature:
                target = target.parent
            if target.parent == armature and target.parent_type == 'BONE':
                bone = armature.pose.bones.get(target.parent_bone)
                if bone is not None:
                    return _driver_bone(armature, bone)
        weapon = weapon.parent
    return ''


def _write_bone_samples(curves, bone, start, matrices):
    mode = bone.rotation_mode
    rotation_path = ('rotation_quaternion' if mode == 'QUATERNION' else
                     'rotation_axis_angle' if mode == 'AXIS_ANGLE' else 'rotation_euler')
    samples = []
    previous = None
    for matrix in matrices:
        loc, rot, scale = matrix.decompose()
        if mode == 'QUATERNION':
            if previous is not None:
                rot.make_compatible(previous)
            rotation = rot
        elif mode == 'AXIS_ANGLE':
            axis, angle = rot.to_axis_angle()
            rotation = (angle, *axis)
        else:
            rotation = rot.to_euler(mode, previous) if previous is not None else rot.to_euler(mode)
        previous = rotation
        samples.append((*loc, *rotation, *scale))
    width = len(previous)
    for prop, offset, size in (('location', 0, 3), (rotation_path, 3, width), ('scale', 3 + width, 3)):
        path = bone.path_from_id(prop)
        for index in range(size):
            curve = curves.find(path, index=index)
            if curve is not None:
                curves.remove(curve)
            curve = curves.new(path, index=index)
            points = curve.keyframe_points
            points.add(len(samples))
            points.foreach_set('co', [coordinate for frame, values in enumerate(samples, start)
                                      for coordinate in (frame, values[offset + index])])
            for key in points:
                key.interpolation = 'LINEAR'
            curve.update()


def _joint_positions(rest, target, pole):
    """Solve with the actual joint positions. Blender display tails can be elsewhere."""
    root = rest[0]
    lengths = [(end - start).length for start, end in zip(rest, rest[1:])]
    direction = target - root
    if min(lengths) < 1e-8 or direction.length < 1e-8:
        return rest
    axis = direction.normalized()
    if len(rest) == 2:
        return [root, root + axis * lengths[0]]
    if len(rest) == 3:
        upper, lower = lengths
        distance = max(abs(upper - lower) + 1e-8, min(direction.length, upper + lower))
        along = (upper**2 - lower**2 + distance**2) / (2 * distance)
        bend = (pole if pole is not None else rest[1]) - root
        bend -= axis * bend.dot(axis)
        if bend.length_squared < 1e-12:
            bend = axis.orthogonal()
        elbow = root + axis * along + bend.normalized() * sqrt(max(0, upper**2 - along**2))
        return [root, elbow, root + axis * distance]
    if direction.length >= sum(lengths):
        return [root + axis * sum(lengths[:index]) for index in range(len(rest))]

    joints = rest[:]
    for _ in range(24):
        joints[-1] = target
        for index in reversed(range(len(lengths))):
            joints[index] = joints[index + 1] + (joints[index] - joints[index + 1]).normalized() * lengths[index]
        joints[0] = root
        for index, length in enumerate(lengths):
            joints[index + 1] = joints[index] + (joints[index + 1] - joints[index]).normalized() * length
        if (joints[-1] - target).length_squared < 1e-12:
            break
    return joints


def _solve_grip(bones, target, pole, influence):
    original = [bone.matrix.decompose() for bone in bones]
    rest = [loc for loc, _, _ in original]
    end, last_rotation, _ = original[-1]
    bend_point = rest[1].lerp(pole, influence) if pole is not None and len(rest) == 3 else pole
    positions = _joint_positions(rest, end.lerp(target.translation, influence), bend_point)
    rotation = Quaternion()
    solved = {}
    for index, (bone, (loc, source_rotation, scale)) in enumerate(zip(bones, original)):
        if index + 1 < len(bones):
            previous = rotation @ (rest[index + 1] - loc)
            current = positions[index + 1] - positions[index]
            if previous.length_squared > 1e-16 and current.length_squared > 1e-16:
                rotation = previous.rotation_difference(current) @ rotation
            orientation = rotation @ source_rotation
        else:
            orientation = last_rotation.slerp(target.to_quaternion(), influence)
        solved[bone.name] = Matrix.LocRotScale(positions[index], orientation, scale)
    return solved


def _sample_solved_pose(context, armature, frames, grips_at_frame, chain_bones, mounts):
    marker_basis = import_transform.rotation_matrix(context.scene.nwo)
    game = utils.get_game(use_external=False)
    drivers = {bone.name: _driver_bone(armature, bone) for bone in armature.pose.bones}
    samples = {name: [] for name in chain_bones}
    for mount in mounts:
        if any(drivers[bone.name] in chain_bones for bone in armature.pose.bones[mount].parent_recursive):
            samples[mount] = []
    touched = set()
    fallback_bases = {}
    for frame in frames:
        context.scene.frame_set(frame)
        depsgraph = context.evaluated_depsgraph_get()
        actor = armature.evaluated_get(depsgraph)
        bones = actor.pose.bones
        inverse = actor.matrix_world.inverted_safe()
        solved = {}
        # Read all grips from the original evaluated pose before writing any curves.
        for chain, (grip, index, base_index) in grips_at_frame(frame).items():
            if not grip.on_vehicle and not mounts.isdisjoint(chain):
                continue
            target, pole, influence = grip.sample(index, depsgraph, actor, marker_basis, game,
                                                  base_frame=base_index, fallback_bases=fallback_bases)
            if influence > 0.0:
                solved.update(_solve_grip([bones[name] for name in chain], inverse @ target, pole, influence))
        if solved:
            # Preserve weapon placement unless vehicle IK moved its holding hand.
            for mount in mounts:
                if mount in samples and mount not in solved:
                    solved[mount] = bones[mount].matrix.copy()
        touched.update(solved)

        def pose_matrix(bone):
            if bone is None:
                return None
            driver_name = drivers[bone.name]
            if (matrix := solved.get(driver_name)) is not None:
                if driver_name == bone.name:
                    return matrix
                return matrix @ bones[driver_name].matrix.inverted_safe() @ bone.matrix
            if bone.parent is None:
                return bone.matrix
            return pose_matrix(bone.parent) @ bone.parent.matrix.inverted_safe() @ bone.matrix

        for name, values in samples.items():
            bone = bones[name]
            matrix = solved.get(name)
            values.append(bone.matrix_basis.copy() if matrix is None else
                          _pose_basis(bone, matrix, pose_matrix(bone.parent)))
    return {name: samples[name] for name in sorted(touched)}


def bake_weapon_ik(context, armature, weapon, graph_path, name, *, base_name='', animation=None,
                   usages=('primary_weapon',), draw_frame=None, enabled=True, off_hand_weapon=None,
                   mode_target=None):
    """Bake into the temporary preview, copying the source action for panel playback."""
    from ..rigging.create_rig import control_rig_bake_state

    data = armature.animation_data
    if data is None or data.action is None or data.action_slot is None:
        return False
    if graph_path is None and animation is None:
        return False
    action, slot = data.action, data.action_slot
    if animation is not None:
        from ...ui.panel.animation import _event_influence_action

        original, identifier = _event_influence_action(animation, armature, False)
        if original is not None and (original_slot := original.slots.get(identifier)) is not None:
            if action != original and action.get(WEAPON_IK_PREVIEW):
                data.action, data.action_slot = original, original_slot
                if not action.users:
                    bpy.data.actions.remove(action)
                context.scene.frame_set(context.scene.frame_current, subframe=context.scene.frame_subframe)
            action, slot = original, original_slot
        if animation.disable_ik_chains:
            return False
    if not enabled:
        return False
    curves = utils.get_fcurves(action, slot)
    if curves is None:
        return False
    start = int(animation.frame_start if animation is not None else action.frame_start)
    end = int(animation.frame_end if animation is not None else action.frame_end)
    # Layering can key a return pose just past the range. Bake that sample too.
    if animation is None:
        end = max(end, int(max((curve.range()[1] for curve in curves), default=end)))
    if end < start:
        return False
    clip, base, loop, grips, base_grips = (None, None, False, {}, {})
    if graph_path is not None:
        clip, base, loop, grips, base_grips = _graph_grips(
            graph_path, name, base_name, armature, weapon, usages, animation, mode_target)
    authored = (_authored_grips(armature, weapon, animation, usages, action, slot, start, end)
                if animation is not None and weapon is not None and not animation.disable_weapon_ik else {})
    if not (grips or base_grips or authored):
        return False
    return_index = None
    if loop and clip.animation_type == AnimationType.REPLACEMENT:
        return_frame = int(action.frame_end) + 1
        end = max(end, return_frame)
        return_index = return_frame - start

    def grips_at_frame(frame):
        if draw_frame is not None and frame < draw_frame:
            return {}
        index = frame - start
        if animation is not None:
            index = max(0, utils.game_frame(index))
        if base is None:
            return ({chain: (grip, index, 0) for chain, grip in grips.items()}
                    | {chain: (grip, frame - start, 0) for chain, grip in authored.items()})
        base_index = index % base.frame_count if loop else min(index, base.frame_count - 1)
        layer_index = index if index < clip.frame_count else 0
        if return_index is not None and clip.frame_count <= index < return_index:
            last = clip.frame_count - 1
            layer_index = last, 0, (index - last) / (return_index - last)
        return ({chain: (grip, base_index, 0) for chain, grip in base_grips.items()}
                | {chain: (grip, layer_index, base_index) for chain, grip in grips.items()})

    mounts = {_weapon_mount(armature, weapon)}
    if off_hand_weapon is not None:
        mounts.add(_weapon_mount(armature, off_hand_weapon))
    mounts.discard('')
    chain_bones = {name for grip_set in (grips, base_grips, authored) for chain, grip in grip_set.items()
                   if grip.on_vehicle or mounts.isdisjoint(chain) for name in chain}
    if not chain_bones:
        return False
    with control_rig_bake_state(context, armature):
        data.action, data.action_slot = action, slot
        samples = _sample_solved_pose(context, armature, range(start, end + 1), grips_at_frame, chain_bones, mounts)
    if not samples:
        return False
    if animation is not None:
        action = action.copy()
        slot = action.slots.get(slot.identifier)
        curves = utils.get_fcurves(action, slot)
        action.use_fake_user = False
        action[WEAPON_IK_PREVIEW] = True
    for name, matrices in samples.items():
        _write_bone_samples(curves, armature.pose.bones[name], start, matrices)
    if animation is not None:
        data.action = action
        data.action_slot = slot
    context.scene.frame_set(context.scene.frame_current, subframe=context.scene.frame_subframe)
    return True
