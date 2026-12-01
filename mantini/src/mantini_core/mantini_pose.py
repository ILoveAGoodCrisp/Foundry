"""Mantini point frames in game units and radians (X forward, Y left, Z up)."""
import math

SPACES = (
    ('WORLD', 'World', 'Game coordinates, with the map origin offset'),
    ('OBJECT', 'Scenario Object', 'Local coordinates relative to a named game object or its marker'),
    ('PLAYER', 'Player', 'Local coordinates relative to the first player or their marker'),
    ('ACTOR', 'Preview Actor', 'Reference a numbered actor in User Squad or a named Mantini squad'),
    ('VEHICLE', 'Preview Vehicle', 'Reference the owned vehicle of User Squad or a named Mantini squad'),
)


def validate(space, object_name, from_camera=False, scenario=False, *, marker='', actor_index=1, follow=False):
    if space not in {item[0] for item in SPACES}: raise ValueError('Unknown point coordinate space')
    if not isinstance(object_name, str) or len(object_name) > 255: raise ValueError('Invalid reference object name')
    if space != 'WORLD' and (from_camera or scenario):
        raise ValueError('Object-relative points use local coordinates or the point pickers; disable spawn-time camera capture and authored scenario references')
    if type(actor_index) is not int or not 1 <= actor_index <= 8: raise ValueError('Reference actor number must be 1 to 8')
    if type(follow) is not bool: raise ValueError('Invalid continuous-follow option')
    if not isinstance(marker, str) or len(marker) > 255: raise ValueError('Invalid marker name')
    from foundry_runtime.reach_model import quote
    quote(marker)
    if space == 'WORLD' and (marker or follow): raise ValueError('Markers and continuous following need an object reference')
    if space in {'OBJECT', 'ACTOR', 'VEHICLE'}:
        from foundry_runtime.reach_model import quote
        if not object_name.strip(): raise ValueError('Choose a reference object or preview squad')
        quote(object_name)


def cross(a, b):
    return (a[1]*b[2]-a[2]*b[1], a[2]*b[0]-a[0]*b[2], a[0]*b[1]-a[1]*b[0])


def unit(v):
    length = math.sqrt(sum(x*x for x in v))
    if not math.isfinite(length) or length < 1e-8: raise ValueError('Reference object has an invalid orientation')
    return tuple(x/length for x in v)


def basis(yaw, pitch, roll=0):
    cy, sy, cp, sp, cr, sr = math.cos(yaw), math.sin(yaw), math.cos(pitch), math.sin(pitch), math.cos(roll), math.sin(roll)
    forward = (cy*cp, sy*cp, sp)
    left, up = (-sy, cy, 0), (-cy*sp, -sy*sp, cp)
    return forward, tuple(cr*u-sr*l for u, l in zip(up, left))


def angles(forward, up):
    forward = unit(forward)
    yaw, pitch = math.atan2(forward[1], forward[0]), math.atan2(forward[2], math.hypot(*forward[:2]))
    _, zero_up = basis(yaw, pitch)
    left = cross(zero_up, forward)
    roll = math.atan2(-sum(a*b for a, b in zip(up, left)), sum(a*b for a, b in zip(up, zero_up)))
    return yaw, pitch, roll


def relative(position, yaw, pitch, roll, parent):
    origin, forward, up = parent
    forward = unit(forward)
    left = unit(cross(up, forward))
    up = cross(forward, left)
    def rotate(v): return tuple(sum(v[j]*axis[i] for j, axis in enumerate((forward, left, up))) for i in range(3))
    offset = rotate(position)
    local_forward, local_up = basis(yaw, pitch, roll)
    facing = angles(rotate(local_forward), rotate(local_up))
    return tuple(a+b for a, b in zip(origin, offset)), facing


def local_position(position, parent):
    """Inverse of relative(), retaining game-unit offsets rather than model scale."""
    origin, forward, up = parent
    forward = unit(forward)
    left = unit(cross(up, forward))
    up = cross(forward, left)
    delta = tuple(a-b for a, b in zip(position, origin))
    return tuple(sum(a*b for a, b in zip(delta, axis)) for axis in (forward, left, up))


def matrix_pose(matrix):
    """Native real_matrix4x3: scale, forward, left, up, translation."""
    if len(matrix) != 13 or not all(math.isfinite(v) for v in matrix): raise ValueError('Invalid object frame')
    if abs(matrix[0]) < 1e-8: raise ValueError('Reference object has zero scale')
    return tuple(matrix[10:13]), unit(matrix[1:4]), unit(matrix[7:10])


def local_pose(position, forward, up, matrix):
    """Convert a world pose to the animated attachment node's coordinates."""
    origin, f, u = matrix_pose(matrix)
    left = unit(cross(u, f))
    u = cross(f, left)
    def inverse(v): return tuple(sum(a*b for a,b in zip(v, axis)) for axis in (f, left, u))
    delta = tuple((a-b)/matrix[0] for a,b in zip(position,origin))
    return inverse(delta), (unit(inverse(forward)), unit(inverse(up)))


def preview_reference(point):
    return point.object_name if point.space in {'ACTOR', 'VEHICLE'} else ''
