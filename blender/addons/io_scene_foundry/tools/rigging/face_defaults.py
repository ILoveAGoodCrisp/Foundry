"""Procedural expressions for rigs with facial FK bones."""

from math import radians
import re

from mathutils import Matrix, Quaternion, Vector

from ...coordinate_system import CoordinateSystem


# Per joint: lateral and vertical displacement as a fraction of face width,
# and pitch about the character's right axis in degrees.
EXPRESSIONS = {
    'SMILE': {'mouth': (.045, .05, 0), 'cheek': (.025, .028, 0), 'upper_lip': (0, .012, 0)},
    'FROWN': {'mouth': (-.018, -.052, 0), 'inner_brow': (-.012, .03, 0), 'lower_lip': (0, -.016, 0)},
    'ANGER': {'brow': (-.016, -.035, 0), 'inner_brow': (-.035, -.055, 0),
              'mouth': (-.025, -.016, 0), 'upper_lip': (0, .04, 0), 'jaw': (0, 0, -6)},
    'BLINK': {'upper_lid': (0, -.026, -28), 'lower_lid': (0, .012, 12)},
    'JAW_OPEN': {'jaw': (0, 0, -16)},
    'SURPRISE': {'brow': (0, .066, 0), 'upper_lid': (0, .018, 12), 'jaw': (0, -.02, -16)},
    'FEAR': {'brow': (0, .035, 0), 'inner_brow': (-.025, .06, 0),
             'mouth': (.03, -.025, 0), 'upper_lid': (0, .012, 9), 'jaw': (0, 0, -9)},
    'DISGUST': {'nose': (0, .028, 0), 'upper_lip': (0, .045, 0), 'cheek': (0, .022, 0),
                'brow': (-.018, -.02, 0), 'jaw': (0, 0, -5)},
    'PAIN': {'inner_brow': (-.02, .04, 0), 'mouth': (-.015, -.029, 0),
             'upper_lid': (0, -.012, -18), 'lower_lid': (0, .009, 8), 'jaw': (0, 0, -10)},
}


def facial_control_role(bone):
    parts = set(re.findall(r'[a-z]+', bone.name.casefold()))
    if parts & {'eyelid', 'lid'}:
        return 'lower_lid' if 'lower' in parts else 'upper_lid'
    if parts & {'brow', 'eyebrow'}:
        return 'inner_brow' if 'inner' in parts else 'brow'
    if parts & {'cheek', 'cheekbone'}:
        return 'cheek'
    if parts & {'jaw', 'mandible'}:
        return 'jaw'
    if 'tongue' in parts:
        return 'tongue'
    if parts & {'nose', 'nostril'}:
        return 'nose'
    if 'mouth' in parts or {'lip', 'corner'} <= parts:
        return 'mouth'
    if 'lip' in parts:
        if 'upper' in parts:
            return 'upper_lip'
        if 'lower' in parts:
            return 'lower_lip'


def default_face_pose(controls, expression, forward):
    """Return absolute local transforms for the controls driven by a preset."""
    if expression == 'NEUTRAL':
        return {control: Matrix.Identity(4) for control, _ in controls}

    profile = EXPRESSIONS[expression]
    front = CoordinateSystem(forward=forward).direction((1, 0, 0))
    up = Vector((0, 0, 1))
    right = front.cross(up)
    offsets = [control.bone.head_local.dot(right) for control, _ in controls]
    middle = (max(offsets) + min(offsets)) * .5
    size = max(offsets) - min(offsets)
    if size < 1e-6:
        size = max(control.bone.length for control, _ in controls)

    poses = {}
    affected = False
    for (control, _), lateral in zip(controls, offsets):
        role = facial_control_role(control)
        motion = profile.get(role, profile.get('brow') if role == 'inner_brow' else None)
        if motion is None:
            if expression not in {'BLINK', 'JAW_OPEN'}:
                poses[control] = Matrix.Identity(4)
            continue
        affected |= role != 'jaw' or expression == 'JAW_OPEN'
        outward, height, pitch = motion
        side = 0 if abs(lateral - middle) < size * .02 else (1 if lateral > middle else -1)
        basis = control.bone.matrix_local.to_3x3().inverted_safe()
        translation = basis @ ((right * (side * outward) + up * height) * size)
        rotation = Quaternion((basis @ right).normalized(), radians(pitch))
        poses[control] = Matrix.LocRotScale(translation, rotation, None)
    return poses if affected else {}
