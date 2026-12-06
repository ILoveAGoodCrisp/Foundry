"""Apply facial poses from game tags, Blender actions, or built-in expressions."""

import re

import bpy
from bpy_extras import anim_utils
from mathutils import Euler, Matrix, Quaternion

from ... import utils
from . import create_rig as rig
from .face import face_fk_additive, face_fk_source
from .face_defaults import default_face_pose, facial_control_role


# Zero-based authored frames. The retail overlays have a longer prefix before
# the repeating 20-frame expression blocks and additional frames at the end.
# https://learn.microsoft.com/en-us/halo-master-chief-collection/h3/art/animation/facialanimation
PRESETS = (
    ('NEUTRAL', "Neutral", 3, 5),
    ('SMILE', "Smile", 23, 25),
    ('FROWN', "Frown", 43, 45),
    ('ANGER', "Anger", 63, 65),
    ('BLINK', "Eyes Closed", 2, 4),
    ('SURPRISE', "Surprise", 123, 125),
    ('FEAR', "Fear", 103, 105),
    ('DISGUST', "Disgust", 83, 85),
    ('PAIN', "Pain", 143, 145),
)
EXPRESSION_INDICES = {expression: index for index, (expression, *_) in enumerate(PRESETS)}
FACE_ACTION = re.compile(r'(?:^|[: ])(emotions|facial[ _]animation[ _]overlay)(?:\.\d{3,})?$', re.IGNORECASE)


def face_controls(arm):
    """Yield the generated control and its matching game bone."""
    for control in arm.pose.bones:
        source_name = control.bone.get(face_fk_source)
        if source_name and (source := arm.pose.bones.get(source_name)):
            yield control, source


def face_source(context, arm):
    if source := arm.nwo.face_animation.source:
        return source

    candidates = {
        track.action
        for animation in context.scene.nwo.animations
        for track in animation.action_tracks
        if track.object == arm and track.action and not track.is_shape_key_action
        and (FACE_ACTION.search(animation.name) or FACE_ACTION.search(track.action.name))
    }
    if len(candidates) == 1:
        return candidates.pop()


def preset_frames(layout, action, bounds, game=None):
    """Find candidate frames in a complete overlay or a preview without its reference."""
    if layout == 'CUSTOM':
        return {}
    if layout == 'AUTO':
        name = FACE_ACTION.search(action.name)
        if not name or name.group(1).casefold() == 'emotions':
            return {}
        game = game or utils.get_game(use_external=False)

    first, last = bounds
    count = last - first + 1
    if layout == 'AUTO' and game == 'halo4' and count in {36, 37}:
        # Storm Marine's short overlay uses the first pose as a neutral and
        # opens the jaw furthest at authored frame 18. It has no emotion banks.
        return {'NEUTRAL': (first,), 'JAW_OPEN': (first + 18 - (37 - count),)}

    use_halo3 = layout == 'HALO3' or game in {'halo3', 'halo3odst'}
    reach = layout == 'AUTO' and game == 'reach'
    if use_halo3 and count in {179, 180}:
        offsets = {expression: (documented,) for expression, _, documented, _ in PRESETS}
        reference_offset = 180 - count
    elif (use_halo3 and count in {200, 201}) or (reach and count in {201, 202}):
        offsets = {expression: (retail,) for expression, _, _, retail in PRESETS}
        reference_offset = (202 if reach else 201) - count
        if reach:
            offsets['SMILE'] += (2,)  # The early mouth-corner lift survives in the stock marine.
    else:
        return {}

    return {expression: tuple(first + offset - reference_offset for offset in candidates)
            for expression, candidates in offsets.items()}


def sample_local_pose(bone, curves, frame):
    def sample(channel, defaults):
        path = bone.path_from_id(channel)
        channels = [curves.get((path, index)) for index in range(len(defaults))]
        if any(channels):
            return tuple(curve.evaluate(frame) if curve else default
                         for curve, default in zip(channels, defaults))

    location = sample('location', (0.0, 0.0, 0.0))
    scale = sample('scale', (1.0, 1.0, 1.0))
    if values := sample('rotation_quaternion', (1.0, 0.0, 0.0, 0.0)):
        rotation = Quaternion(values).normalized()
    elif values := sample('rotation_euler', (0.0, 0.0, 0.0)):
        order = bone.rotation_mode if bone.rotation_mode not in {'AXIS_ANGLE', 'QUATERNION'} else 'XYZ'
        rotation = Euler(values, order).to_quaternion()
    elif values := sample('rotation_axis_angle', (0.0, 0.0, 1.0, 0.0)):
        angle, *axis = values
        rotation = Quaternion(axis, angle)
    else:
        rotation = None

    if location is not None or rotation is not None or scale is not None:
        return Matrix.LocRotScale(location, rotation, scale)


def _sample_face_pose(control, source, curves, frame):
    control_pose = sample_local_pose(control, curves, frame)
    if not control.bone.get(face_fk_additive):
        return (control_pose if control_pose is not None else sample_local_pose(source, curves, frame)), False

    source_pose = sample_local_pose(source, curves, frame)
    if source_pose is None:
        return control_pose, False

    target = source_pose if control_pose is None else source_pose @ control_pose
    return target, True


def _face_offset(control, source, target):
    if not control.bone.get(face_fk_additive):
        return target

    # The additive constraint appends the FK control to the existing game bone pose.
    parent = source.parent
    parent_matrices = (dict(parent_matrix=parent.matrix, parent_matrix_local=parent.bone.matrix_local)
                       if parent else {})
    evaluated_local = source.bone.convert_local_to_pose(
        source.matrix, source.bone.matrix_local, invert=True, **parent_matrices,
    )
    base = evaluated_local @ control.matrix_basis.inverted_safe()
    return base.inverted_safe() @ target


def _expression_changes(expression, samples, neutral, *, mouth_corner_lift=False):
    if mouth_corner_lift:
        # The alternate Reach Smile is a mouth-corner lift. A change in jaw
        # pitch or brow position alone is not enough to identify it as a smile.
        lifts = [
            (control.bone.matrix_local.to_3x3() @ (pose.translation - neutral[control].translation)).z
            > max(control.bone.length * .001, 1e-6)
            for control, _, role, pose, _ in samples if role == 'mouth' and neutral.get(control) is not None
        ]
        return bool(lifts) and all(lifts)

    for control, _, role, pose, _ in samples:
        if role in {'jaw', 'tongue'} and expression != 'JAW_OPEN':
            continue
        base = neutral.get(control)
        if base is not None and any(
            abs(value - neutral_value) > 1e-4
            for row, neutral_row in zip(pose, base)
            for value, neutral_value in zip(row, neutral_row)
        ):
            return True
    return False


def _action_poses(controls, settings, expression, action, slot, start, end, *, game=None):
    if expression == 'FRAME':
        frame = settings.source_frame
    elif expression == 'JAW_OPEN':
        frame = settings.jaw_open_frame
    else:
        frame = settings.expression_frames[EXPRESSION_INDICES[expression]]

    neutral_frame = None
    if expression != 'FRAME' and frame == -1:
        automatic = preset_frames(settings.layout, action, (start, end), game)
        frames = automatic.get(expression)
        if not frames:
            raise ValueError('No automatic frame for this expression. Assign a frame or use Default Poses')
        if expression != 'NEUTRAL':
            neutral_frame = automatic['NEUTRAL'][0]
    else:
        if not start <= frame <= end:
            raise ValueError(f'The source animation spans frames {start} to {end}')
        frames = (frame,)

    bag = anim_utils.action_get_channelbag_for_slot(action, slot)
    curves = {(curve.data_path, curve.array_index): curve for curve in bag.fcurves
              if not curve.mute and (curve.keyframe_points or curve.sampled_points)}
    targets = [(control, bone, facial_control_role(control)) for control, bone in controls]
    if expression == 'BLINK':
        targets = [target for target in targets if target[2] in {'upper_lid', 'lower_lid'}]
    elif expression == 'JAW_OPEN':
        targets = [target for target in targets if target[2] == 'jaw']

    neutral = ({control: _sample_face_pose(control, bone, curves, neutral_frame)[0]
                for control, bone, _ in targets} if neutral_frame is not None else None)
    found_channels = False
    for index, frame in enumerate(frames):
        samples = []
        for control, bone, role in targets:
            pose, compensate = _sample_face_pose(control, bone, curves, frame)
            if pose is not None:
                samples.append((control, bone, role, pose, compensate))
        if not samples:
            continue
        found_channels = True
        if neutral is not None and not _expression_changes(expression, samples, neutral, mouth_corner_lift=index > 0):
            continue
        return ({control: _face_offset(control, bone, pose) if compensate else pose
                 for control, bone, _, pose, compensate in samples}, frame)

    if not found_channels:
        raise ValueError('This source animation has no matching facial control channels')
    raise ValueError('No distinct authored pose for this expression. Assign a frame or use Default Poses')


def _tag_poses(arm, controls, settings, expression):
    from ...tags.animation import AnimationTag
    from ...tags.backend import read_only_tags
    from ..animation.preview import _tag_project, preview_clip_sources, resolve_preview_graph

    root, render = resolve_preview_graph(arm, settings.graph_path, prefer_original=True)
    clips, _ = preview_clip_sources(root)
    source = next((clip for clip in clips.values() if FACE_ACTION.search(clip.name)), None)
    if source is None:
        raise ValueError('No emotions or facial overlay animation found in the graph or its parents')
    with _tag_project(root) as game, read_only_tags(), AnimationTag(path=source.path) as graph:
        result = graph.to_blender(
            render, arm, '', metadata=graph.import_metadata(), preview_name=source.name,
            preview_include_reference=True, preview_apply_object_space_offsets=False,
        )
    if not result or not result[0]:
        raise ValueError('Could not decode the facial animation in the graph')
    action = result[0][0]
    try:
        poses, frame = _action_poses(controls, settings, expression, action, action.slots[0],
                                    int(action.frame_start), int(action.frame_end), game=game)
        return poses, f'{source.path.name} (frame {frame})'
    finally:
        bpy.data.actions.remove(action)


def _resolve_poses(context, arm, controls, settings, expression, insert_keys):
    source = face_source(context, arm) if settings.source_kind in {'AUTO', 'ACTION'} else None
    error = None
    if source is not None:
        if insert_keys and arm.animation_data.action == source:
            raise ValueError('Activate a separate destination animation before inserting face keys')
        try:
            bakes = rig.control_rig_action_bakes(arm, (source,))
            if not bakes:
                raise ValueError('The source action has no compatible animation slot for this rig')
            _, slot, start, end = bakes[0]
            poses, frame = _action_poses(controls, settings, expression, source, slot, start, end)
            return poses, f'{source.name} (frame {frame})'
        except ValueError as exc:
            if settings.source_kind == 'ACTION':
                raise
            error = exc
    elif settings.source_kind == 'ACTION':
        raise ValueError('Choose a facial source action for this character')

    if settings.source_kind in {'AUTO', 'TAG'}:
        from ..animation.preview import TAG_ERRORS

        try:
            return _tag_poses(arm, controls, settings, expression)
        except TAG_ERRORS as exc:
            if settings.source_kind == 'TAG':
                raise
            error = exc

    if expression == 'FRAME':
        raise ValueError(str(error) if error else 'Choose a source action or animation graph to apply a frame')
    poses = default_face_pose(controls, expression, context.scene.nwo.forward_direction)
    if not poses:
        raise ValueError('This rig has no compatible facial controls for the default expression')
    return {control: _face_offset(control, bone, poses[control])
            for control, bone in controls if control in poses}, 'Default Poses'


class NWO_OT_ApplyFacePose(bpy.types.Operator):
    bl_idname = 'nwo.apply_face_pose'
    bl_label = 'Apply Face Pose'
    bl_description = 'Apply the selected facial expression to the rig'
    bl_options = {'UNDO', 'INTERNAL'}

    expression: bpy.props.EnumProperty(
        items=[('FRAME', "Source Frame", ""), ('JAW_OPEN', "Jaw Open", "")]
        + [(key, label, "") for key, label, *_ in PRESETS],
        options={'HIDDEN', 'SKIP_SAVE'},
    )

    @classmethod
    def poll(cls, context):
        arm = context.object
        return bool(arm and arm.type == 'ARMATURE' and arm.mode in {'OBJECT', 'POSE'}
                    and arm.is_editable and not arm.nwo.invert_control_rig
                    and not (arm.animation_data and arm.animation_data.use_tweak_mode)
                    and any(face_controls(arm)))

    def execute(self, context):
        arm = context.object
        settings = arm.nwo.face_animation
        scene = context.scene
        insert_keys = settings.insert_keys or scene.tool_settings.use_keyframe_insert_auto
        current_action = arm.animation_data.action if arm.animation_data else None
        if insert_keys and (current_action is None or not current_action.is_editable):
            self.report({'WARNING'}, 'Activate an editable destination animation before inserting face keys')
            return {'CANCELLED'}

        context.view_layer.update()
        controls = list(face_controls(arm))
        try:
            poses, source = _resolve_poses(context, arm, controls, settings, self.expression, insert_keys)
        except (OSError, ValueError, RuntimeError, TypeError, KeyError) as exc:
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}

        for control, pose in poses.items():
            control.matrix_basis = control.matrix_basis.lerp(pose, settings.strength)
            if insert_keys:
                rig.keyframe_pose_bone_transform(control, scene.frame_current + scene.frame_subframe)
        self.report({'INFO'}, f'Applied face pose from {source}')
        return {'FINISHED'}


def draw_face_animation(layout, context, arm):
    settings = arm.nwo.face_animation
    kind = settings.source_kind
    layout.prop(settings, 'source_kind')
    source = None
    if kind in {'AUTO', 'ACTION'}:
        source = face_source(context, arm)
        layout.prop(settings, 'source')
        if source is not None and not settings.source:
            layout.label(text=source.name, icon='ACTION')
    if kind in {'AUTO', 'TAG'}:
        layout.prop(settings, 'graph_path', placeholder='Use original animation graph')

    layout.prop(settings, 'strength', slider=True)
    layout.prop(settings, 'insert_keys')
    automatic = {}
    if kind != 'DEFAULT':
        layout.prop(settings, 'layout')
        if source is not None:
            automatic = preset_frames(settings.layout, source, source.curve_frame_range)
        row = layout.row(align=True)
        row.enabled = kind != 'ACTION' or source is not None
        row.prop(settings, 'source_frame')
        row.operator(NWO_OT_ApplyFacePose.bl_idname, text="Apply Frame").expression = 'FRAME'

        layout.prop(settings, 'show_expression_frames', toggle=True)
        if settings.show_expression_frames:
            column = layout.column(align=True)
            for index, (_, label, *_) in enumerate(PRESETS):
                column.prop(settings, 'expression_frames', index=index, text=label)
            column.prop(settings, 'jaw_open_frame')

    grid = layout.grid_flow(columns=3, align=True)
    for index, (key, label, *_) in enumerate(PRESETS):
        row = grid.row()
        row.enabled = kind != 'ACTION' or (source is not None and (
            key in automatic or settings.expression_frames[index] != -1))
        row.operator(NWO_OT_ApplyFacePose.bl_idname, text=label).expression = key
    jaw = layout.row()
    jaw.enabled = kind != 'ACTION' or (source is not None and (
        'JAW_OPEN' in automatic or settings.jaw_open_frame != -1))
    jaw.operator(NWO_OT_ApplyFacePose.bl_idname, text="Jaw Open").expression = 'JAW_OPEN'
