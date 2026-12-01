"""Fit Halo 1 cutscene camera moves to Blender samples at 30 Hz."""
from dataclasses import dataclass
from math import atan2, ceil, floor, pi, radians

from mathutils import Euler, Quaternion, Vector


@dataclass
class CameraSample:
    position: Vector
    rotation: Quaternion
    fov: float


def _rotation_vector(rotation):
    rotation = rotation.copy()
    if rotation.w < 0:
        rotation.negate()
    # atan2 retains precision for short transitions.
    axis = Vector((rotation.x, rotation.y, rotation.z))
    length = axis.length
    return axis * (2 * atan2(length, rotation.w) / length) if length else axis


def _rotation(vector):
    angle = vector.length
    return Quaternion(vector, angle) if angle > 1e-8 else Quaternion()


def _weights(t):
    rest = 1 - t
    return (t**3 * (10 + t * (-15 + 6*t)), t * rest**3 * (1 + 3*t), .5 * t*t * rest**3)


def _weight_derivatives(t):
    rest = 1 - t
    return ((30*t*t*rest*rest, 1 - 18*t*t + 32*t**3 - 15*t**4, t * rest*rest * (1 - 2.5*t)),
            (60*t*rest*(1 - 2*t), -36*t + 96*t*t - 60*t**3, rest * (1 - 8*t + 10*t*t)))


def _vector(sample):
    return Vector((*sample.position, sample.fov))


class _Move:
    def __init__(self, start, end, ticks, velocity, acceleration, angular_velocity, angular_acceleration):
        self.start = start
        self.end = end
        self.span = max(1, ticks - 1)
        self.origin = _vector(start)
        self.delta = _vector(end) - self.origin
        self.angle = _rotation_vector(end.rotation @ start.rotation.inverted())
        self.velocity = velocity * self.span
        self.acceleration = acceleration * self.span**2
        self.angular_velocity = angular_velocity * self.span
        self.angular_acceleration = angular_acceleration * self.span**2

    def sample(self, elapsed):
        if elapsed >= self.span:
            return self.end
        ease, speed, accel = _weights(elapsed / self.span)
        value = self.origin + self.delta * ease + self.velocity * speed + self.acceleration * accel
        rotation = _rotation(self.angle * ease + self.angular_velocity * speed + self.angular_acceleration * accel)
        return CameraSample(value.xyz, rotation @ self.start.rotation, value.w)

    def derivatives(self, elapsed):
        if elapsed >= self.span:
            return _stationary()
        d, dd = _weight_derivatives(elapsed / self.span)
        return ((self.delta*d[0] + self.velocity*d[1] + self.acceleration*d[2]) / self.span,
                (self.delta*dd[0] + self.velocity*dd[1] + self.acceleration*dd[2]) / self.span**2,
                (self.angle*d[0] + self.angular_velocity*d[1] + self.angular_acceleration*d[2]) / self.span,
                (self.angle*dd[0] + self.angular_velocity*dd[1] + self.angular_acceleration*dd[2]) / self.span**2)


def _stationary():
    return Vector((0, 0, 0, 0)), Vector((0, 0, 0, 0)), Vector((0, 0, 0)), Vector((0, 0, 0))


def _targets(start, end, span, length, derivatives, expected_velocity, expected_turn, limits):
    if span == length:
        yield end
        return
    t = length / span
    ease, speed, accel = _weights(t)
    velocity, acceleration, turn, turn_acceleration = derivatives
    origin = _vector(start)
    delta = (_vector(end) - origin - velocity*(span*speed) - acceleration*(span**2*accel)) / ease
    angle = _rotation_vector(end.rotation @ start.rotation.inverted())
    delta_angle = (angle - turn*(span*speed) - turn_acceleration*(span**2*accel)) / ease

    # Allow the target to trade a small amount of pose error for a handoff
    # with the velocity of the authored camera.
    ds, dv, da = _weight_derivatives(t)[0]
    speed_delta = (expected_velocity - velocity*dv - acceleration*(span*da)) * (span / ds)
    turn_delta = (expected_turn - turn*dv - turn_acceleration*(span*da)) * (span / ds)
    error = (speed_delta - delta) * ease
    angular_error = (turn_delta - delta_angle).length * ease
    handoff_errors = (error.xyz.length, angular_error, abs(error.w))
    blend = .98 * min((limit / amount for limit, amount in zip(limits, handoff_errors) if amount > limit),
                      default=1.)
    for weight in (0, .5 * blend, blend):
        value = origin + delta.lerp(speed_delta, weight)
        rotation = delta_angle.lerp(turn_delta, weight)
        if rotation.length < pi and 0 < value.w < pi:
            yield CameraSample(value.xyz, _rotation(rotation) @ start.rotation, value.w)


def _within(sample, target, limits):
    distance, angle, fov = limits
    return ((sample.position - target.position).length <= distance
            and abs(sample.fov - target.fov) <= fov
            and _rotation_vector(sample.rotation @ target.rotation.inverted()).length <= angle)


def _key(offset, ticks, sample):
    angles = sample.rotation.to_euler('ZYX')
    return [offset, ticks, list(sample.position), [angles.z, -angles.y, angles.x], sample.fov]


def point_sample(key):
    _, _, position, (yaw, pitch, roll), fov = key
    return CameraSample(Vector(position), Euler((roll, -pitch, yaw), 'ZYX').to_quaternion(), fov)


def _reference_motion(samples):
    """Estimate linear, FOV and angular derivatives along the authored path."""
    values = [_vector(sample) for sample in samples]
    steps = [b - a for a, b in zip(values, values[1:])]
    turns = [_rotation_vector(b.rotation @ a.rotation.inverted()) for a, b in zip(samples, samples[1:])]
    if len(steps) == 1:
        zero = _stationary()
        return [(steps[0], zero[1], turns[0], zero[3])] * 2
    result = []
    for a, b, c, d in zip(steps, steps[1:], turns, turns[1:]):
        result.append(((a + b) * .5, b - a, (c + d) * .5, d - c))
    first = result[0]
    last = result[-1]
    return [(first[0] - first[1], first[1], first[2] - first[3], first[3]),
            *result, (last[0] + last[1], last[1], last[2] + last[3], last[3])]


def _motion_checks(reference, offset, length):
    """Check speed between ticks as well as at the next handoff."""
    ticks = sorted({.5, length * .25, length * .5, length * .75, length - .5, length})
    for tick in ticks:
        index = offset + floor(tick)
        fraction = tick % 1
        values = reference[index]
        if fraction:
            values = tuple(a.lerp(b, fraction) for a, b in zip(values, reference[index + 1]))
        yield tick, values


def _motion_error(move, checks):
    # Keep the same motion weighting across the reduction slider. The slider
    # only relaxes pose tolerances and the preference for fewer points.
    distance, angle, fov = .015, radians(.3), radians(.25)
    scores = []
    for tick, (velocity, acceleration, turn, turn_acceleration) in checks:
        v, a, w, b = move.derivatives(tick)
        speed = v - velocity
        accel = a - acceleration
        scores.append(speed.xyz.length_squared / distance**2 + (speed.w / fov)**2
                      + (w - turn).length_squared / angle**2
                      + 2 * (accel.xyz.length_squared / distance**2 + (accel.w / fov)**2
                             + (b - turn_acceleration).length_squared / angle**2))
    return (sum(scores) / len(scores) + max(scores)) * .5


def _candidate(samples, midpoints, reference, offset, start, length, derivatives, pose_limits, span_limit):
    # Aim past the handoff so the next camera_set can carry the existing
    # motion. Even the last move can be interrupted by the shot cut.
    spans = sorted({length, length+1, ceil(length*1.25), ceil(length*1.5),
                    length*2, length*3})
    handoff = offset + length
    end = samples[handoff]
    limits = pose_limits[handoff]
    checks = tuple(_motion_checks(reference, offset, length))
    expected_velocity, _, expected_turn, _ = checks[-1][1]
    probe_ticks = {length//4, length//2, 3*length//4, length} - {0}
    best = None
    best_error = float('inf')
    for span in spans:
        if span > span_limit:
            continue
        targets = _targets(start, end, span, length, derivatives, expected_velocity, expected_turn, limits)
        for target in targets:
            move = _Move(start, target, span + 1, *derivatives)
            # The angular model is exact for single-axis moves. Avoid long
            # retargets when the incoming turn and destination diverge.
            carry = move.angular_velocity * .2 + move.angular_acceleration * .02
            if length > 1 and move.angle.cross(carry).length > limits[1] * .5:
                continue
            if not all(_within(move.sample(tick), samples[offset + tick], pose_limits[offset + tick]) for tick in probe_ticks):
                continue
            error = _motion_error(move, checks)
            if error >= best_error:
                continue
            if not all(_within(move.sample(tick), samples[offset + tick], pose_limits[offset + tick]) for tick in range(1, length)):
                continue
            if all(_within(move.sample(tick + .5), midpoints[offset + tick], pose_limits[offset + tick + 1]) for tick in range(length)):
                best, best_error = move, error
    return best, best_error


def _choose_move(samples, midpoints, reference, offset, start, motion, pose_limits, reduction):
    span_limit = 32766
    derivatives = _stationary()
    if motion is not None and offset < motion.span:
        derivatives = motion.derivatives(offset)
        # Tiny errors in the game's inherited acceleration can become large
        # framing errors when a very short move is retargeted far ahead.
        span_limit = min(span_limit, 3 * motion.move.span)
    remaining = min(len(samples) - offset - 1, span_limit)
    # Compare short and long moves. A small point-count penalty breaks ties
    # between similarly smooth paths without rewarding stop-and-start motion.
    probes = sorted({1, remaining, *(n for n in (2, 3, 4, 6, 8, 12, 18, 26, 38, 56, 80, 120, 180, 240)
                                    if n < remaining)}, reverse=True)
    best_score = float('inf')
    best_length = 1
    best_move = None

    def consider(length):
        nonlocal best_score, best_length, best_move
        move, error = _candidate(samples, midpoints, reference, offset, start, length, derivatives, pose_limits, span_limit)
        score = error + (.25 + .65 * reduction) / length
        if move is not None and score < best_score:
            best_score, best_length, best_move = score, length, move

    for length in probes:
        consider(length)
    for length in range(max(1, best_length - 2), min(remaining, best_length + 2) + 1):
        if length not in probes:
            consider(length)
    return best_length, best_move


def _pose_limits(reference, reduction):
    base = (.022 + .038 * reduction**2, radians(.18 + 1.02 * reduction**2),
            radians(.22 + .78 * reduction**2))
    rates = [(speed.xyz.length, turn.length, abs(speed.w)) for speed, _, turn, _ in reference]
    limits = []
    for frame in range(len(rates)):
        # Give fast, sustained moves some room to ease into the path.
        # Use nearby rates so a one-frame jump does not widen the tolerance.
        nearby = rates[max(0, frame - 1):frame + 2]
        limits.append(tuple(max(tolerance, .72 * min(channel))
                            for tolerance, channel in zip(base, zip(*nearby))))
    return limits


def fit_camera_points(samples, reduction):
    """Fit a smooth 30 Hz camera path within the selected framing tolerances."""
    start = samples[0]
    keys = [_key(0, 0, start)]
    last = len(samples) - 1
    stationary_limits = (1e-5, radians(.001), radians(.001))
    if all(_within(start, sample, stationary_limits) for sample in samples[1:]):
        return keys

    # Keep a small framing tolerance at zero. Landing on every exact tick
    # would force short eases even when the authored camera is still moving.
    reference = _reference_motion(samples)
    pose_limits = _pose_limits(reference, reduction)
    midpoints = [CameraSample(a.position.lerp(b.position, .5), a.rotation.slerp(b.rotation, .5),
                              (a.fov + b.fov) * .5) for a, b in zip(samples, samples[1:])]
    offset = 0
    motion = None
    while offset < last:
        if motion is not None:
            start = motion.sample(offset)
        if motion is None or offset >= motion.span:
            while offset < last and _within(start, samples[offset + 1], stationary_limits):
                offset += 1
            if offset == last:
                break
        length, candidate = _choose_move(samples, midpoints, reference, offset, start, motion, pose_limits, reduction)
        if candidate is None:
            # Reset the incoming tangents if no continuous transition fits,
            # such as after an abrupt authored change in direction.
            keys.append(_key(offset, 0, start))
            length = 1
            candidate = _Move(start, samples[offset + 1], 2, *_stationary())
        keys.append(_key(offset, candidate.span + 1, candidate.end))
        motion = _ActiveMove(candidate, offset)
        offset += length
    return keys


@dataclass
class _ActiveMove:
    move: _Move
    offset: int

    @property
    def span(self):
        return self.move.span + self.offset

    def sample(self, frame):
        return self.move.sample(frame - self.offset)

    def derivatives(self, frame):
        return self.move.derivatives(frame - self.offset)


def sample_camera_points(keys, count):
    """Recreate the exported path for a Blender import."""
    start = point_sample(keys[0])
    active = None
    moves = iter(keys[1:])
    key = next(moves, None)
    for frame in range(count):
        if active is not None:
            start = active.sample(frame)
        while key is not None and frame == key[0]:
            if key[1] == 0:
                start, active = point_sample(key), None
            else:
                derivatives = _stationary() if active is None else active.derivatives(frame)
                active = _ActiveMove(_Move(start, point_sample(key), key[1], *derivatives), frame)
            key = next(moves, None)
        yield start
