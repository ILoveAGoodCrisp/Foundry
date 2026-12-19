"""Lighting units from the H2 MCC photon mapper and H3/ODST faux/runtime.

These are relative scene-linear values; game exposure and BRDFs are separate.
Distances and areas passed here are in world units and square world units.
"""
from math import cos, exp, pi, sqrt


H3_SOURCE_RADIUS = 0.02
H3_TYPE_SCALE = {'POINT': 0.003, 'SPOT': 0.025, 'SUN': 0.005}
H3_FAR_FIELD = {kind: 100000 * pi * H3_SOURCE_RADIUS ** 2 * scale
                for kind, scale in H3_TYPE_SCALE.items()}


def h3_solid_angle(distance):
    ratio = (H3_SOURCE_RADIUS / max(distance, 0.0202)) ** 2
    # Rationalized 1-sqrt(1-x) avoids cancellation for distant lights.
    return 2 * pi * ratio / (1 + sqrt(1 - ratio))


def h3_baked_energy(intensity, kind, scene_units_per_wu):
    if kind == 'SUN':
        return intensity * 100000 * H3_TYPE_SCALE[kind] * h3_solid_angle(1)
    return intensity * H3_FAR_FIELD[kind] * 4 * pi * scene_units_per_wu ** 2


def h3_baked_intensity(energy, kind, scene_units_per_wu):
    return energy / h3_baked_energy(1, kind, scene_units_per_wu)


def corinth_light_energy(intensity, kind, scene_scale, physically_correct=False):
    """H4/H2AMP authoring-power conversion, independent of the falloff window.

    Keep the established Blender-scale calibration (physical=1, artistic=10).
    Scene scale is scene units per metre, so point/spot power scales as area.
    This is a reversible authoring convention, not an absolute photometric claim.
    """
    if kind == 'SUN':
        return intensity
    return intensity * scene_scale ** 2 * (1 if physically_correct else 10)


def corinth_light_intensity(energy, kind, scene_scale, physically_correct=False):
    return energy / corinth_light_energy(1, kind, scene_scale, physically_correct)


def h3_dynamic_attenuation(distance, maximum_distance, diffusion):
    radius = maximum_distance if maximum_distance > 0 else 5.0
    return max(0.0, 1 - distance ** 2 / radius ** 2) / (distance ** 2 + max(diffusion, 1e-6))


def h3_dynamic_cone(cos_theta, fov, smoothness, spherical):
    smoothness = smoothness if smoothness > 0 else 1.0
    spherical = min(1.0, max(0.0, spherical))
    edge = cos((fov if fov > 0 else 0.5) * 0.5)
    scale = (1 - spherical) ** (1 / smoothness) / max(1e-8, 1 - edge)
    return min(1.0, max(0.0, scale * (cos_theta - edge)) ** smoothness + spherical)


def linear_window(distance, start, end):
    if end <= start:
        return float(distance <= end)
    return min(1.0, max(0.0, (end - distance) / (end - start)))


def _h2_color_scale(color):
    luminance = sum(c * w for c, w in zip(color, (0.2126, 0.7152, 0.0722)))
    # Cancel luminance below the clamp so the scale is defined even for black.
    return 1.0 / (4.5 - 3.5 * luminance) if luminance <= 1.0 else 1.0 / luminance


def h2_color_curve(linear_color):
    """Input has already been gamma-2.2 decoded by the tag importer."""
    color = tuple(max(0.0, c) for c in linear_color[:3])
    multiplier = _h2_color_scale(color)
    return tuple(c * multiplier for c in color)


def emissive_power_scale(game):
    """Surface strength per unit of authored power in the Foundry Node."""
    if game == 'halo1':
        return .1524
    if game == 'halo2':
        return 24.
    if game in {'halo3', 'halo3odst'}:
        return 1.
    return .5  # Reach and Corinth


def convert_emissive_power(power, linear_color, source_game, target_game):
    """Match emission per unit area before distance attenuation, keeping the editable RGB."""
    scale = emissive_power_scale(source_game) / emissive_power_scale(target_game)
    # H2's photon color curve is a uniform gain across all three channels.
    if source_game == 'halo2':
        scale *= _h2_color_scale(linear_color)
    if target_game == 'halo2':
        scale /= _h2_color_scale(linear_color)
    return power * scale


def h2_half_life(distance, half_life):
    return exp(-0.693 * max(0.0, distance) / half_life) if half_life > 0 else 1.0


def h3_emissive_density(power, area, per_unit_area, frustum_blend=0):
    return power * (1 if per_unit_area else 0.3 / max(area, 1e-8)) * (1 - frustum_blend)
