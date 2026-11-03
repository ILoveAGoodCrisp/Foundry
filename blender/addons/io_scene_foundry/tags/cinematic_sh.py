"""Renderer-independent cinematic lighting and a positive directional-light fit.

Coefficients are linear RGB, coefficient-major, in the real D3DX SH basis
(l=0..2, m=-l..l). They describe incident radiance, not irradiance. Cosine
convolution happens exactly once in diffuse_irradiance(). Keep original tag
parameters separately: the fitted lights are a lossy, editable preview.
"""
from dataclasses import dataclass
from functools import lru_cache
import math


SH_BASIS = 'real_sh_d3dx_l2'
SH_LAYOUT = 'coefficient_major_rgb'


def source_direction(direction, front_back):
    """Source vector for the authored-probe editor's orbit controls, in degrees.

    Front-Back is polar about X, not elevation about Z. This is the opposite
    of the incoming DirectionalLight vector in Bonobo's authored-probe preview.
    """
    azimuth, polar = math.radians(direction), math.radians(front_back)
    return (math.cos(polar), math.sin(polar) * math.sin(azimuth),
            -math.sin(polar) * math.cos(azimuth))


def basis(direction):
    x, y, z = direction
    return (0.28209479177387814, -0.4886025119029199 * y,
            0.4886025119029199 * z, -0.4886025119029199 * x,
            1.0925484305920792 * x * y, -1.0925484305920792 * y * z,
            0.31539156525252005 * (3 * z * z - 1),
            -1.0925484305920792 * x * z, 0.5462742152960396 * (x * x - y * y))


def linear_color(color):
    # Authored UI colors are sRGB; raw SH coefficients must never pass here.
    return tuple(c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in color)


def lobe_coefficients(direction, rgb, diffusion=0.0):
    """Project a unit-integral spherical cap; diffusion 0=point, 1=ambient.

    This is an explicit approximation for authored H3 diffusion, not a claim
    that the engine's authoring kernel is a spherical cap. Preserve diffusion
    in the source snapshot so a future calibrated kernel/export can replace it.
    """
    cosine = math.cos(math.pi * min(1.0, max(0.0, diffusion)))
    bands = (1.0, (1 + cosine) / 2, cosine * (1 + cosine) / 2)
    return tuple(tuple(c * y * bands[0 if i == 0 else 1 if i < 4 else 2] for c in rgb)
                 for i, y in enumerate(basis(direction)))


def ambient_coefficients(rgb):
    # RGB is integrated incoming energy. Its diffuse irradiance is RGB / 4.
    return (tuple(c * basis((0, 0, 1))[0] for c in rgb),) + ((0., 0., 0.),) * 8


def sum_coefficients(coefficients):
    result = [[0.0] * 3 for _ in range(9)]
    for source in coefficients:
        for row, values in zip(result, source, strict=True):
            for channel, value in enumerate(values):
                row[channel] += value
    return tuple(tuple(row) for row in result)


def diffuse_irradiance(coefficients, normals):
    """Evaluate radiance SH with the clamped-cosine band factors, no albedo/pi."""
    import numpy as np
    coefficients = np.asarray(coefficients, dtype=float)
    if coefficients.shape != (9, 3) or not np.isfinite(coefficients).all():
        raise ValueError('Cinematic SH requires nine finite RGB coefficients')
    factors = np.array([math.pi] + [2 * math.pi / 3] * 3 + [math.pi / 4] * 5)
    values = np.array([basis(normal) for normal in normals]) @ (coefficients * factors[:, None])
    # Signed coefficients are essential. Clamp only the reconstructed signal.
    return np.maximum(values, 0.0)


@lru_cache(maxsize=8)
def sphere_directions(count):
    """Deterministic antipodal directions; balanced even with a small light rig."""
    if count < 6 or count % 2:
        raise ValueError('A spherical light rig needs an even count of at least six')
    result = []
    for i in range(count // 2):
        z = (i + 0.5) / (count // 2)
        phi = i * math.pi * (3 - math.sqrt(5))
        r = math.sqrt(1 - z * z)
        d = (r * math.cos(phi), r * math.sin(phi), z)
        result.extend((d, tuple(-v for v in d)))
    return tuple(result)


@dataclass(frozen=True)
class Probe:
    name: str
    coefficients: tuple
    space: str = 'ACTOR'
    preferred_directions: tuple = ()
    model: str = 'raw_sh'


@dataclass(frozen=True)
class LightFit:
    directions: tuple
    colors: tuple
    relative_error: float


@lru_cache(maxsize=256)
def fit_probe(probe, light_count=24):
    """Fit RGB irradiance using non-negative coordinate descent, without SciPy.

    A Sun's response is max(N.L, 0). RGB weights therefore have Sun energy
    units, before material albedo/pi. Fixed directions make the result stable
    across imports; authored peak directions improve narrow-lobe fits.
    """
    import numpy as np
    directions = sphere_directions(light_count) + tuple(probe.preferred_directions)
    normals = np.asarray(sphere_directions(512))
    target = diffuse_irradiance(probe.coefficients, normals)
    scale = float(np.max(target))
    if scale <= 0:
        return LightFit((), (), 0.0)
    matrix = np.maximum(normals @ np.asarray(directions).T, 0.0)
    gram, rhs = matrix.T @ matrix, matrix.T @ (target / scale)
    weights = np.zeros((len(directions), 3))
    for _ in range(800):
        previous = weights.copy()
        for i in range(len(directions)):
            weights[i] = np.maximum(0., weights[i] + (rhs[i] - gram[i] @ weights) / gram[i, i])
        if np.max(np.abs(weights - previous)) < 1e-8:
            break
    weights *= scale
    error = float(np.linalg.norm(matrix @ weights - target) / np.linalg.norm(target))
    keep = np.max(weights, axis=1) > scale * 1e-7
    return LightFit(tuple(d for d, active in zip(directions, keep) if active),
                    tuple(tuple(float(c) for c in row) for row in weights[keep]), error)


def project_sun_lights(directions, colors):
    """Common representation for a future exporter; does not write any tags."""
    return sum_coefficients(lobe_coefficients(d, rgb)
                            for d, rgb in zip(directions, colors, strict=True))


def assignment_shots(assignment, assignments, shot_indices):
    """Persist until a later assignment replaces lighting at the same marker."""
    start = assignment.shot_index
    stop = min((a.shot_index for a in assignments
                if a.shot_index > start and a.marker == assignment.marker), default=math.inf)
    return tuple(i for i in shot_indices if i == start or
                 (assignment.persist and start < i < stop))
