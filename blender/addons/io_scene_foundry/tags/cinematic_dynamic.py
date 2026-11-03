"""Reversible Halo cinematic dynamic-light orbit controls (degrees/world units).

Direction is azimuth around camera forward; Front-Back is polar, not elevation.
The engine's incoming ray is (cos(b), sin(b)*sin(a), -sin(b)*cos(a)).
Its light position is the assignment origin minus distance times that ray.
These controls have the opposite sign to authored SH source directions.

Verified against ODST atlas_tag_test.exe (SHA256
354ec94158aecce3e9d0f6463023ad5fa6d2afe49b390e6067ebc17465c63c2d):
RVA 0x7779c0 chooses the assignment marker/bounding-sphere centre, 0x778540 uses
the first shot camera frame, and 0x59cdb0 creates the dynamic light. Flag 4
uses the marker's full transform instead of the orbit; flag 2 stores the
initialized world transform relative to the marker node (or node zero).
RVA 0xab6950 transforms the object tag's bounding offset by node zero to
produce the fallback centre (object datum +0x1c, not its position).
Bonobo's TagFieldCustomCinematicDynamicLightPanel.UpdateModelLight agrees
with the incoming-ray formula above.
"""
import math


def source_direction(direction, front_back):
    a, b = math.radians(direction), math.radians(front_back)
    return -math.cos(b), -math.sin(b) * math.sin(a), math.sin(b) * math.cos(a)


def orbit_parameters(offset, *, pole_direction=0., distance_sign=1.):
    """Recover canonical controls from a camera-frame offset in world units.

The azimuth at a pole and both angles at zero distance are underdetermined;
callers retain the original angles for zero distance.
"""
    x, y, z = offset
    distance = math.sqrt(x*x + y*y + z*z)
    if not math.isfinite(distance) or distance < 1e-12:
        raise ValueError('A zero or non-finite light offset has no orbit direction')
    distance = math.copysign(distance, distance_sign)
    x, y, z = x / distance, y / distance, z / distance
    azimuth = math.degrees(math.atan2(-y, z)) % 360 if math.hypot(y, z) > 1e-8 else pole_direction
    return azimuth, math.degrees(math.acos(max(-1., min(1., -x)))), distance
