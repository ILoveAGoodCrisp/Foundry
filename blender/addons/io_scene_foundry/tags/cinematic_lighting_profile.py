"""Authored cinematic lighting settings and their game-specific representations."""
from copy import deepcopy
import json
from math import cos, isclose, radians, sin

from .cinematic_sh import ambient_coefficients, basis, linear_color, lobe_coefficients, source_direction, sum_coefficients

NATIVE_GAMES = {'halo3', 'halo3odst', 'reach', 'halo4', 'halo2a'}

DEFAULT_PROFILE = {
    'primary_yaw': 315., 'primary_angle': 70., 'primary_color': (1., .89, .78), 'primary_scale': 1.,
    'secondary_yaw': 120., 'secondary_angle': 100., 'secondary_color': (.59, .74, 1.), 'secondary_scale': .45,
    'ambient_color': (.66, .73, 1.), 'ambient_scale': .2, 'bandwidth': 1.,
    'sampled_vmf': 0., 'sampled_analytical': 0., 'vmf_scale': 1., 'analytical_scale': 1.,
    'dynamic_tag': '', 'dynamic_yaw': 0., 'dynamic_angle': 90., 'dynamic_distance': 1.,
    'dynamic_follow': False, 'dynamic_at_marker': False,
}


def active_assignment(actor, scene, shot):
    if actor.nwo.cinematic_lighting != 'AUTHORED':
        return None
    return max((row for row in actor.nwo.cinematic_authored_lighting
                if row.scene == scene and (row.shot == shot or row.persist and row.shot < shot)),
               key=lambda row: row.shot, default=None)


def scaled_color(profile, light):
    return tuple(channel * profile[f'{light}_scale'] for channel in profile[f'{light}_color'])


def halo2_source_direction(yaw, pitch):
    yaw, pitch = radians(yaw), radians(pitch)
    # HaloScript angles describe the incoming ray.
    return -cos(pitch) * cos(yaw), -cos(pitch) * sin(yaw), -sin(pitch)


def halo2_light_commands(profile):
    def command(name, values):
        return f'(cinematic_lighting_set_{name}_light ' + ' '.join(f'{value:.7f}' for value in values) + ')'

    return [*(command(light, (profile[f'{light}_angle'], profile[f'{light}_yaw'], *scaled_color(profile, light)))
              for light in ('primary', 'secondary')),
            command('ambient', scaled_color(profile, 'ambient'))]


def native_parameters(game, p):
    if game in {'halo3', 'halo3odst'}:
        return {'sh lights': [
            {'Direction': p[f'{name}_yaw'], 'Front-Back': p[f'{name}_angle'],
             'Color': p[f'{name}_color'], 'Intensity': p[f'{name}_scale'], 'Diffusion': diffusion}
            for name, diffusion in (('primary', 1. - p['bandwidth']), ('secondary', 0.))
        ] + [{'Direction': 0., 'Front-Back': 0., 'Color': p['ambient_color'],
              'Intensity': p['ambient_scale'], 'Diffusion': 1.}]}
    if game in {'halo1', 'reach'}:
        return {
            'Direction': p['primary_yaw'], 'Front-Back': p['primary_angle'],
            'Directional Color': p['primary_color'], 'Directional scale': p['primary_scale'],
            'Bandwidth': p['bandwidth'],
            'Direction(A)': p['secondary_yaw'], 'Front-Back(A)': p['secondary_angle'],
            'Analytical color': p['secondary_color'], 'Analytical scale': p['secondary_scale'],
            'Ambient Color': p['ambient_color'], 'Ambient scale': p['ambient_scale'],
            'sampled vmf light weight': p['sampled_vmf'], 'sampled analytical light weight': p['sampled_analytical'],
            'vmf light scale': p['vmf_scale'], 'analytical light scale': p['analytical_scale'],
        }
    if game in {'halo4', 'halo2a'}:
        light = {'Authored Light Probe Intensity Scale': 1., 'Generated Air Probe Intensity Scale': 0.}
        lobes = []
        for i, name in enumerate(('primary', 'secondary'), 1):
            yaw, angle, color, strength = (p[f'{name}_{key}'] for key in ('yaw', 'angle', 'color', 'scale'))
            light.update({f'Direction {i}': yaw, f'Front-Back {i}': angle,
                          f'Direct color {i}': color, f'Direct intensity {i}': strength})
            lobes.append(lobe_coefficients(source_direction(yaw, angle),
                                          tuple(c * strength for c in linear_color(color)),
                                          1. - p['bandwidth'] if i == 1 else 0.))
        ambient = tuple(c * p['ambient_scale'] for c in linear_color(p['ambient_color']))
        sh = sum_coefficients([*lobes, ambient_coefficients(ambient)])
        return {'version': 1, 'Overall weight': 1., 'Direct weight': 1., 'Indirect weight': 1.,
                'Authored Light Probe': [{
                    'Lights': [light], 'Authored Light Probe Intensity Scale': 1.,
                    'Generated Air Probe Intensity Scale': 0.,
                    'raw sh data': [{'sh data': row[channel]} for channel in range(3) for row in sh],
                }]}
    raise ValueError(f'{game} does not use a cinematic lighting tag')


_REACH_FIELDS = {
    'primary_yaw': 'Direction', 'primary_angle': 'Front-Back',
    'primary_color': 'Directional Color', 'primary_scale': 'Directional scale',
    'secondary_yaw': 'Direction(A)', 'secondary_angle': 'Front-Back(A)',
    'secondary_color': 'Analytical color', 'secondary_scale': 'Analytical scale',
    'ambient_color': 'Ambient Color', 'ambient_scale': 'Ambient scale', 'bandwidth': 'Bandwidth',
    'sampled_vmf': 'sampled vmf light weight', 'sampled_analytical': 'sampled analytical light weight',
    'vmf_scale': 'vmf light scale', 'analytical_scale': 'analytical light scale',
}
_SH_FIELDS = {'yaw': 'Direction', 'angle': 'Front-Back', 'color': 'Color', 'scale': 'Intensity'}
_DYNAMIC_FIELDS = {'dynamic_yaw': 'Direction', 'dynamic_angle': 'Front-Back', 'dynamic_distance': 'Distance'}
_DYNAMIC_FLAGS = {'dynamic_follow': 'follow object', 'dynamic_at_marker': 'position at marker'}


def _sh_slots(lights):
    directional = [i for i, light in enumerate(lights) if light.get('Diffusion', 0.) < 1.]
    ambient = next((i for i, light in enumerate(lights) if light.get('Diffusion', 0.) >= 1.), None)
    return dict(zip(('primary', 'secondary', 'ambient'), (directional + [None, None])[:2] + [ambient]))


def _probe_fields(index):
    return {'yaw': f'Direction {index}', 'angle': f'Front-Back {index}',
            'color': f'Direct color {index}', 'scale': f'Direct intensity {index}'}


def dynamic_profile(light):
    reference = light.get('light')
    return {
        **{key: light.get(name, DEFAULT_PROFILE[key]) for key, name in _DYNAMIC_FIELDS.items()},
        **{key: name in light.get('Flags', ()) for key, name in _DYNAMIC_FLAGS.items()},
        'dynamic_tag': reference[1] + '.light' if reference and reference[1] else '',
    }


def profile_from_native(source):
    """Map the native settings to the controls available in the Blender editor."""
    p = source.parameters
    profile = {**DEFAULT_PROFILE, 'primary_scale': 0., 'secondary_scale': 0., 'ambient_scale': 0.}
    if source.game == 'reach':
        profile.update((control, p[field]) for control, field in _REACH_FIELDS.items() if field in p)
    elif source.game in {'halo3', 'halo3odst'}:
        lights = p.get('sh lights', ())
        slots = _sh_slots(lights)
        for prefix, index in slots.items():
            if index is None:
                continue
            light = lights[index]
            profile.update((f'{prefix}_{control}', light[field]) for control, field in _SH_FIELDS.items()
                           if prefix != 'ambient' or control in {'color', 'scale'})
            if prefix == 'primary':
                profile['bandwidth'] = 1. - light.get('Diffusion', 0.)
    elif source.game in {'halo4', 'halo2a'}:
        probes = p.get('Authored Light Probe', ())
        if probes and (lights := probes[0].get('Lights')):
            authored = lights[0]
            for index, prefix in enumerate(('primary', 'secondary'), 1):
                profile.update((f'{prefix}_{control}', authored[field]) for control, field in _probe_fields(index).items())
            raw = probes[0].get('raw sh data', ())
            if len(raw) == 27 and any(row['sh data'] for row in raw):
                rgb = [
                    max(0., raw[channel * 9]['sh data'] / basis((0., 0., 1.))[0]
                        - sum(linear_color(profile[f'{prefix}_color'])[channel] * profile[f'{prefix}_scale']
                              for prefix in ('primary', 'secondary')))
                    for channel in range(3)
                ]
                scale = max(rgb)
                if scale > 1e-6:
                    profile['ambient_scale'] = scale
                    profile['ambient_color'] = tuple(
                        v * 12.92 if v <= .0031308 else 1.055 * v ** (1 / 2.4) - .055
                        for v in (channel / scale for channel in rgb))
    if p.get('dynamic lights'):
        profile.update(dynamic_profile(p['dynamic lights'][0]))
    return profile


def _controls_equal(left, right):
    if isinstance(left, (tuple, list)):
        return all(isclose(a, b, rel_tol=1e-6, abs_tol=1e-7) for a, b in zip(left, right, strict=True))
    if isinstance(left, float):
        return isclose(left, right, rel_tol=1e-6, abs_tol=1e-7)
    return left == right


def _merge_probe(native, profile, baseline, changed):
    probes = native.setdefault('Authored Light Probe', [])
    controls = native_parameters('halo4', profile)['Authored Light Probe'][0]
    if not probes:
        probes.append(controls)
        return
    probe = probes[0]
    lights = probe.setdefault('Lights', [])
    if lights:
        for index, prefix in enumerate(('primary', 'secondary'), 1):
            for control, field in _probe_fields(index).items():
                if f'{prefix}_{control}' in changed:
                    lights[0][field] = profile[f'{prefix}_{control}']
    else:
        lights.extend(controls['Lights'])

    # A compiled probe can contain contributions beyond the editable directional
    # controls. Apply the change in coefficients to the original data.
    raw = probe.get('raw sh data', ())
    previous = native_parameters('halo4', baseline)['Authored Light Probe'][0]['raw sh data']
    current = controls['raw sh data']
    if len(raw) == 27 and any(row['sh data'] for row in raw):
        probe['raw sh data'] = [{'sh data': row['sh data'] + new['sh data'] - old['sh data']}
                                for row, old, new in zip(raw, previous, current, strict=True)]
    elif changed.intersection({'ambient_color', 'ambient_scale', 'bandwidth'}):
        coefficients = [[0., 0., 0.] for _ in range(9)]
        for light in lights[1:]:
            for index in (1, 2):
                fields = _probe_fields(index)
                color = tuple(c * light[fields['scale']] for c in linear_color(light[fields['color']]))
                lobe = lobe_coefficients(source_direction(light[fields['yaw']], light[fields['angle']]), color)
                coefficients = sum_coefficients((coefficients, lobe))
        probe['raw sh data'] = [{'sh data': entry['sh data'] + coefficients[i % 9][i // 9]}
                                for i, entry in enumerate(current)]


def update_native_parameters(source, profile):
    """Apply edited Blender controls to a complete, independent native snapshot."""
    original = source.parameters
    baseline = profile_from_native(source)
    changed = {key for key, value in profile.items() if not _controls_equal(baseline[key], value)}
    result = deepcopy(original)
    appearance = {key for key in changed if not key.startswith('dynamic_')}
    if source.game == 'reach':
        result.update((_REACH_FIELDS[key], profile[key]) for key in appearance)
    elif source.game in {'halo3', 'halo3odst'} and appearance:
        lights = result.setdefault('sh lights', [])
        for slot, (prefix, index) in enumerate(_sh_slots(lights).items()):
            controls = {control for control in _SH_FIELDS if f'{prefix}_{control}' in changed}
            if prefix == 'primary' and 'bandwidth' in changed:
                controls.add('bandwidth')
            if not controls:
                continue
            if index is None:
                lights.append(native_parameters(source.game, profile)['sh lights'][slot])
                continue
            light = lights[index]
            light.update((_SH_FIELDS[control], profile[f'{prefix}_{control}'])
                         for control in controls if control != 'bandwidth')
            if 'bandwidth' in controls:
                light['Diffusion'] = 1. - profile['bandwidth']
    elif source.game in {'halo4', 'halo2a'} and appearance:
        _merge_probe(result, profile, baseline, appearance)

    if changed - appearance:
        lights = result.setdefault('dynamic lights', [])
        if profile['dynamic_tag']:
            if not lights:
                lights.append({'Flags': []})
                changed.update(_DYNAMIC_FIELDS)
                changed.update(_DYNAMIC_FLAGS)
            light = lights[0]
            if 'dynamic_tag' in changed:
                light['light'] = [int.from_bytes(b'ligh', 'big'), profile['dynamic_tag'].removesuffix('.light')]
            light.update((field, profile[key]) for key, field in _DYNAMIC_FIELDS.items() if key in changed)
            flags = set(light.get('Flags', ()))
            for key, flag in _DYNAMIC_FLAGS.items():
                if key in changed:
                    flags.discard(flag)
                    if profile[key]:
                        flags.add(flag)
            light['Flags'] = sorted(flags)
        elif lights and 'dynamic_tag' in changed:
            lights.pop(0)
    return result


def store_imported_assignments(actor, scene, assignments):
    """Keep native tag data in the blend even if preview lamps are disabled."""
    rows = actor.nwo.cinematic_authored_lighting
    first = len(rows)
    for assignment in assignments:
        row = rows.add()
        row.scene = scene
        row.shot = assignment.shot_index + 1
        row.persist = assignment.persist
        row.marker = assignment.marker
        row.source_data = assignment.source.to_json()
        row.settings = json.dumps(profile_from_native(assignment.source))
    actor.nwo.cinematic_lighting = 'AUTHORED' if rows else 'NONE'
    # Adding a row can relocate the collection and invalidate earlier RNA references.
    return [rows[index] for index in range(first, len(rows))]
