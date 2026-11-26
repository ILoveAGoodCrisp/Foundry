"""Projection from the camera constants captured with an engine depth frame."""
import numpy as np
import struct


def source_size(frame):
    return getattr(frame, 'source_size', frame[:2])


def depth_sample_uv(x, y, size, source):
    # Match the integer centre-sampling rule used by the capture shader.
    width, height = size
    sw, sh = source
    return (((2*x+1)*sw//(2*width)+.5)/sw, ((2*y+1)*sh//(2*height)+.5)/sh)


def matrices(values):
    values = np.asarray(values, dtype=np.float64)
    if values.shape != (32,) or not np.isfinite(values).all():
        raise ValueError('Invalid engine camera constants')
    # Capture profiles normalize to world-to-clip rows and transposed camera-to-world.
    projection = values[:16].reshape(4, 4)
    camera = values[16:].reshape(4, 4).T
    if abs(np.linalg.det(projection)) < 1e-12 or abs(camera[3, 3]-1) > 1e-4:
        raise ValueError('Engine frame has no perspective camera')
    origin_clip = projection @ camera[:, 3]
    if np.linalg.norm(origin_clip[[0, 1, 3]]) > .01:
        raise ValueError('Engine depth and camera do not describe the same view')
    return projection, camera, np.linalg.inv(projection)


def crop(engine_projection, viewport_projection):
    """Match the actual rendered lens, including Reach's FOV adjustment."""
    x = np.linalg.norm(engine_projection[0, :3]) / abs(viewport_projection[0][0])
    y = np.linalg.norm(engine_projection[1, :3]) / abs(viewport_projection[1][1])
    if not np.isfinite((x, y)).all() or min(x, y) <= 0:
        raise ValueError('Invalid live view lens')
    ox, oy = viewport_projection[0][2], viewport_projection[1][2]
    return (1-x+x*ox)/2, (1-y-y*oy)/2, (1+x+x*ox)/2, (1+y-y*oy)/2


def fit_projection(engine_projection, view_size):
    """Viewport horizontal scale that fits the whole game image with bars."""
    width, height = view_size
    if min(width, height) <= 0: raise ValueError('Invalid live view dimensions')
    x, y = np.linalg.norm(engine_projection[:2, :3], axis=1)
    if not np.isfinite((x, y)).all() or min(x, y) <= 0:
        raise ValueError('Invalid game camera lens')
    return float(min(x, y * height / width))


def ray(values, uv):
    """Top-left texture coordinates -> the captured game's world-space ray."""
    _, camera, inverse = matrices(values)
    u, v = uv
    if not 0 <= u <= 1 or not 0 <= v <= 1: raise ValueError('Click inside the rendered game image')
    near = inverse @ np.array((2*u-1, 1-2*v, .5, 1))
    near = near[:3] / near[3]
    origin = camera[:3, 3]
    direction = near-origin
    length = np.linalg.norm(direction)
    if length < 1e-9: raise ValueError('Invalid engine picking ray')
    return tuple(map(float, origin)), tuple(map(float, direction/length))


def view_plane_point(values, uv, distance):
    """Intersect the captured ray with a fixed plane ahead of its camera.

    Distance measures camera-forward depth, not distance along the oblique ray.
    This is an explicit free-space authoring plane, independent of scene depth.
    """
    if not np.isfinite(distance) or not 0 < distance <= 10000:
        raise ValueError('Use a positive floating brush depth, up to 10,000 world units')
    origin, direction = ray(values, uv)
    _, camera, _ = matrices(values)
    forward = -camera[:3, 2]
    length = np.linalg.norm(forward)
    if not np.isfinite(length) or length < 1e-9:raise ValueError('Invalid engine camera direction')
    alignment = np.dot(direction, forward/length)
    if not np.isfinite(alignment) or alignment < 1e-8:raise ValueError('The floating brush plane is behind the camera')
    point = np.asarray(origin)+np.asarray(direction)*(distance/alignment)
    return tuple(map(float, point))


def depth_values(raw, format):
    if format in (44, 45):
        return (np.frombuffer(raw, dtype='<u4') & 0xffffff).astype(np.float32) / 0xffffff
    if format not in (19, 20, 39, 40): raise ValueError('Unsupported engine depth format')
    # The native bridge strips the stencil/padding from 64-bit D32S8 rows.
    return np.frombuffer(raw, dtype='<f4')


def object_at(frame, uv):
    """An ID image stores datum+1; zero is unrepresented geometry/background."""
    if len(frame) < 9: raise ValueError('This frame has no rendered object IDs')
    width, height = frame[:2]
    u, v = uv
    if not np.isfinite(uv).all() or not 0 <= u < 1 or not 0 <= v < 1: return None
    if len(frame[8]) != width*height*4: raise ValueError('Invalid object-ID frame size')
    encoded = struct.unpack_from('<I', frame[8], (int(v*height)*width+int(u*width))*4)[0]
    return encoded-1 if encoded else None


def visible(frame, point, uv):
    """Test a game-space gizmo point against the depth at a clicked pixel."""
    width, height, _, raw, _, format, values, _ = frame[:8]
    u, v = uv
    if not 0 <= u < 1 or not 0 <= v < 1: return False
    offset = (int(v*height)*width+int(u*width))*4
    z = ((struct.unpack_from('<I', raw, offset)[0] & 0xffffff)/0xffffff if format in (44,45)
         else struct.unpack_from('<f', raw, offset)[0])
    if not np.isfinite(z): return False
    if z <= 0: return True  # Reach's reversed-depth clear value.
    original = source_size(frame)
    if original != (width, height):
        u, v = depth_sample_uv(int(u*width), int(v*height), (width, height), original)
    projection, camera, inverse = matrices(values)
    surface = inverse @ np.array((2*u-1, 1-2*v, z, 1))
    if abs(surface[3]) < 1e-12: return True
    surface = surface[:3]/surface[3]
    forward = -camera[:3,2]
    surface_distance = np.dot(surface-camera[:3,3], forward)
    point_distance = np.dot(np.asarray(point)-camera[:3,3], forward)
    return 0 < point_distance <= surface_distance + max(.0001, abs(surface_distance)*.00001)
