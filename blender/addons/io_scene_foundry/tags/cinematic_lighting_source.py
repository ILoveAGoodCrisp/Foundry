"""Lossless authored parameters and separate, explicitly approximate light previews.

The versioned JSON snapshot belongs to an imported assignment, not a generated
lamp. It survives saving a blend, disabled light imports, and preview edits.
Export can reconstruct the source lighting tag from this snapshot.
"""
from dataclasses import dataclass
import json
import math

from .cinematic_sh import (Probe, SH_BASIS, SH_LAYOUT, ambient_coefficients,
                          linear_color, lobe_coefficients, source_direction,
                          sum_coefficients)


def _plain(value):
    if all(hasattr(value, name) for name in ('red', 'green', 'blue')):
        rgb = [value.red, value.green, value.blue]
        return [value.alpha, *rgb] if hasattr(value, 'alpha') else rgb
    if hasattr(value, 'to_array'):
        return list(value.to_array())
    if isinstance(value, (tuple, list)):
        return [_plain(v) for v in value]
    if isinstance(value, bytes):
        return {'encoding': 'hex', 'data': value.hex()}
    return value


def snapshot(struct):
    """Retain scalar values, references, flags, and nested blocks/arrays by name."""
    result = {}
    for field in struct.fields():
        if not field.clean_name or field.type_name in {'custom', 'explanation', 'pad', 'skip', 'terminator'}:
            continue
        block, array, nested = field.as_block(), field.as_array(), field.as_struct()
        if block is not None:
            value = [snapshot(e) for e in block]
        elif array is not None:
            value = [snapshot(e) for e in array]
        elif nested is not None:
            value = snapshot(nested)
        else:
            value = _plain(field.value)
        result[field.clean_name] = value
    return result


def _number(record, key, default=0.0):
    value = float(record.get(key, default))
    if not math.isfinite(value):
        raise ValueError(f'Non-finite cinematic lighting value: {key}')
    return value


def _rgb(record, color, intensity, scale=1.0):
    values = tuple(float(c) for c in record.get(color, (0., 0., 0.)))
    if len(values) != 3 or not all(math.isfinite(c) for c in values):
        raise ValueError(f'Invalid cinematic lighting color: {color}')
    strength = max(0., _number(record, intensity) * scale)
    return tuple(c * strength for c in linear_color(values))


@dataclass(frozen=True)
class CinematicLightingSource:
    game: str
    tag: str
    parameters: dict

    def to_json(self):
        return json.dumps({'schema': 'foundry.cinematic_lighting', 'version': 1,
                           'game': self.game, 'tag': self.tag,
                           'parameters': self.parameters}, separators=(',', ':'))

    @classmethod
    def from_json(cls, text):
        data = json.loads(text)
        if data.get('schema') != 'foundry.cinematic_lighting' or data.get('version') != 1:
            raise ValueError('Unsupported cinematic lighting settings')
        return cls(data['game'], data['tag'], data['parameters'])

    def preview_notes(self):
        """Limits travel with the data, so a future exporter cannot mistake a fit
        for the original engine lighting or silently bake an incomplete preview.
        """
        notes = ['Diffuse preview only; Halo material, PRT and specular responses are not reconstructed.']
        if self.game in {'halo3', 'halo3odst'}:
            notes.append('Authored diffusion uses a spherical-cap approximation.')
            if self.parameters.get('environmental lighting scale', 0):
                notes.append('Environmental lighting scale is preserved; the environment probe is not sampled.')
        elif self.game == 'reach':
            notes.append('VMF bandwidth uses a spherical-cap approximation, not the engine lookup table.')
            if any(self.parameters.get(key, 0) for key in ('sampled vmf light weight', 'sampled analytical light weight')):
                notes.append('Sampled environment weights are preserved but their lighting is not reconstructed.')
        elif self.game in {'halo4', 'halo2a'}:
            notes.append('Generated airprobe, sun/environment override weights and hologram lighting are preserved only.')
        return notes

    def probes(self):
        p = self.parameters
        if self.game in {'halo3', 'halo3odst'}:
            sources, directions = [], []
            for light in p.get('sh lights', ()):
                direction = source_direction(_number(light, 'Direction'), _number(light, 'Front-Back'))
                sources.append(lobe_coefficients(direction, _rgb(light, 'Color', 'Intensity'),
                                                 _number(light, 'Diffusion')))
                directions.append(direction)
            return (Probe('SH', sum_coefficients(sources), preferred_directions=tuple(directions),
                          model='h3_spherical_cap_approximation'),) if sources else ()
        if self.game == 'halo2':
            return (Probe('Ambient', ambient_coefficients(tuple(p['ambient_rgb'])), model='halo2_ambient'),)
        if self.game == 'reach':
            direction = source_direction(_number(p, 'Direction'), _number(p, 'Front-Back'))
            scale = _number(p, 'vmf light scale', 1.)
            # Reach evaluates a vMF diffuse lookup table. The cap is a preview
            # approximation preserving the documented ambient/directional endpoints.
            sources = [lobe_coefficients(direction, _rgb(p, 'Directional Color', 'Directional scale', scale),
                                         1. - _number(p, 'Bandwidth', 1.)),
                       ambient_coefficients(_rgb(p, 'Ambient Color', 'Ambient scale', scale))]
            return (Probe('VMF', sum_coefficients(sources), preferred_directions=(direction,),
                          model='reach_vmf_cap_approximation'),)
        if self.game in {'halo4', 'halo2a'}:
            result = []
            for index, probe in enumerate(p.get('Authored Light Probe', ())):
                lights = probe.get('Lights', ())
                # Editable versions store these on Lights; older compiled layouts
                # store them on the probe. Never treat an authored zero as missing.
                settings = lights[0] if lights else probe
                scale = _number(settings, 'Authored Light Probe Intensity Scale', 1.)
                raw = tuple(_number(e, 'sh data') for e in probe.get('raw sh data', ()))
                space = 'CAMERA' if probe.get('Is Camera-space') in ('On', 1) else 'ACTOR'
                directions, sources = [], []
                if any(raw):
                    if len(raw) != 27:
                        raise ValueError('Raw cinematic light probe must contain 27 floats')
                    # real_rgb_lightprobe stores three real_sh_vectors (R, G, B).
                    coefficients = tuple(tuple(raw[channel * 9 + i] * scale for channel in range(3))
                                         for i in range(9))
                    model = 'raw_sh_radiance'
                else:
                    # Shipped editable H4 tags commonly have zero compiled SH.
                    # Reconstruct their two authored sources instead of importing black.
                    for light in lights:
                        for number in (1, 2):
                            direction = source_direction(_number(light, f'Direction {number}'),
                                                         _number(light, f'Front-Back {number}'))
                            sources.append(lobe_coefficients(direction, _rgb(
                                light, f'Direct color {number}', f'Direct intensity {number}', scale)))
                            directions.append(direction)
                    coefficients = sum_coefficients(sources)
                    model = 'authored_directions_sh'
                result.append(Probe(f'Probe {index + 1}', coefficients, space, tuple(directions), model))
            return tuple(result)
        return ()

    def analytical_lights(self):
        """Reach's analytic term is separate from its diffuse vMF contribution."""
        if self.game != 'reach':
            return ()
        p = self.parameters
        return ((source_direction(_number(p, 'Direction(A)'), _number(p, 'Front-Back(A)')),
                 _rgb(p, 'Analytical color', 'Analytical scale', _number(p, 'analytical light scale', 1.))),)


def probe_metadata(probe, fit):
    return {'basis': SH_BASIS, 'layout': SH_LAYOUT, 'quantity': 'incident_radiance',
            'color_space': 'linear', 'space': probe.space, 'model': probe.model,
            'coefficients': probe.coefficients, 'fit_relative_error': fit.relative_error,
            'directions': fit.directions, 'rgb_weights': fit.colors}
