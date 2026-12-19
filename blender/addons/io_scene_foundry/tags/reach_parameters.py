"""Upgrade authored H3 parameter rows in Reach's load order.

A missing override, an explicit zero and an inactive row are distinct. Keep the
ordered rows (including duplicate names) and function records until export.
"""
import math
import struct

from .reach_lighting import power_to_roughness
from .reach_upgrade import f32, upgrade_reach_function


def read_parameters(method):
    rows = []
    for element in method.field('parameters').as_block():
        row = {f.name: f.value for f in element.fields()
               if f.name and f.name != 'animated parameters' and f.value}
        row['functions'] = [
            {'type': f.field('type').value, 'input name': f.field('input name').value,
             'range name': f.field('range name').value, 'time period': f.field('time period').value,
             'data': f.field('function').as_struct().field('data').value}
            for f in element.field('animated parameters').as_block()]
        rows.append(row)
    return rows


def write_parameters(method, rows):
    block = method.field('parameters').as_block()
    block.clear()
    for row in rows:
        element = block[block.add()]
        for name, value in row.items():
            if name == 'functions':
                continue
            field = element.field(name)
            if field is not None and value is not None:
                field.set(tuple(value) if name == 'bitmap' else value)
        functions = element.field('animated parameters').as_block()
        for function in row['functions']:
            target = functions[functions.add()]
            for name in ('type', 'input name', 'range name', 'time period'):
                target.field(name).set(function[name])
            target.field('function').as_struct().field('data').set(function['data'])


def _function(data, kind='value', period=0.):
    return {'type': kind, 'input name': '', 'range name': '', 'time period': period, 'data': data}


def _constant(value):
    return struct.pack('<4B6f4x', 1, 0x24, 0, 0, value, 1., 0., 0., .001, .002)


def function_data(row, kind='value'):
    if row:
        for fn in row['functions']:
            if fn['type'] == kind and len(fn['data']) >= 8:
                return fn['data']
    return b''


def scalar(row, default=0.):
    data = function_data(row)
    if data:
        return struct.unpack_from('<f', data, 4)[0]
    return row.get('real', 0.) if row else default


def edit_constant(rows, name, value):
    """Apply a Blender edit before deriving related controls such as roughness."""
    row = next((r for r in rows if r['parameter name'] == name), None)
    if row is None:
        return False
    kind = row['parameter type']
    if kind in {'int', 'bool'} and isinstance(value, (int, float)):
        row['int/bool'] = int(value)
        return True
    if kind == 'real' and isinstance(value, (int, float)):
        row['functions'] = [_function(_constant(value))]
        if name == 'fresnel_curve_steepness':
            # An explicit Blender edit supersedes both H3 exponent records.
            row['real'] = value
        return True
    if kind in {'color', 'argb color'} and isinstance(value, list):
        rgb = bytes(max(0, min(255, round(x * 255))) for x in reversed(value[:3]))
        data = bytearray(_constant(0.))
        data[2] = 2
        data[4:7] = data[16:19] = rgb
        row['functions'] = [_function(bytes(data), 'color')] + [f for f in row['functions'] if f['type'] != 'color']
        return True
    return False


def _transform(row, transform, offsets=(4,)):
    if row is None:
        return
    for fn in row['functions']:
        if fn['type'] != 'value':
            continue
        data = bytearray(fn['data'])
        for offset in offsets:
            if len(data) >= offset + 4:
                value, = struct.unpack_from('<f', data, offset)
                struct.pack_into('<f', data, offset, transform(value))
        fn['data'] = bytes(data)


def _scale(row, factor):
    # Scale both animation bounds and the two function range values.
    _transform(row, lambda x: x * factor, (4, 8, 20, 24))


def _angle(parameters, model):
    if model == 'two_lobe_phong':
        keys = 'normal_specular_tint', 'glancing_specular_tint'
    elif model in {'cook_torrance', 'organism'}:
        keys = 'specular_tint', 'fresnel_color'
    else:
        return
    exponent = parameters.get('fresnel_curve_steepness')
    if not exponent and not any(k in parameters for k in keys):
        return
    previous = function_data(parameters.get('specular_color_by_angle'), 'color')
    normal, grazing = (function_data(parameters.get(key), 'color')[4:8] or previous[offset:offset + 4] or b'\xff' * 4
                       for key, offset in zip(keys, (4, 16)))
    # The legacy scalar and the authored function are separate exponent
    # records. A zero in the first record is significant on first load.
    raw = exponent.get('real', 0.) if exponent else 5.
    data = struct.pack('<4B4sf4x4s8xI', 9, 0x24, 2, 0, normal, 1., grazing, 12)
    data += b''.join(struct.pack('<3f', 0., 1., e) for e in (raw, scalar(exponent, 5.), 5.))
    if len(previous) == 80:
        # A partially upgraded tag can already have a two-colour graph.
        # Update only authored components and preserve the animation metadata.
        current = bytearray(previous)
        for offset in (4, 16, 40, 52) if exponent else (4, 16):
            current[offset:offset + 4] = data[offset:offset + 4]
        for fn in parameters['specular_color_by_angle']['functions']:
            if fn['type'] == 'color':
                fn['data'] = bytes(current)
                return
    return _function(data + bytes(12), 'color')


def upgrade_parameters(family, rows, model, *, version=0, single_lobe=False):
    """Upgrade detached source rows in place. Model is the destination selection."""
    params = {}
    for row in rows:
        params.setdefault(row['parameter name'], row)
        if row.get('bitmap'):
            group, path = row['bitmap']
            row['bitmap'] = (group, path.lower())
        for fn in row['functions']:
            fn['data'] = upgrade_reach_function(fn['data'])
        if row.get('bitmap flags', 0) & 32:
            row.setdefault('bitmap sharpen mode', 8)

    if family == 'shader_water' and version < 1:
        _transform(params.get('water_murkiness'), lambda value: value * f32(math.log2(math.e)))
    if family not in {'shader', 'shader_custom', 'shader_cortana'}:
        return

    def put(name, function, real=0.):
        row = params.get(name)
        if row is None:
            params[name] = row = {'parameter name': name, 'parameter type': 'color' if function['type'] == 'color' else 'real'}
            rows.append(row)
        row.update(real=real, functions=[function])
        return row

    analytical = 'analytical_specular_contribution'
    area = 'area_specular_contribution'
    environment = 'environment_map_specular_contribution'
    pi = f32(math.pi)
    if version < 1 and single_lobe:
        # This pass precedes both the power conversion and creation of missing
        # contributions. Reach uses the *old* roughness even on dormant lobes.
        r = scalar(params.get('roughness'), 1.)
        fourth = f32(f32(f32(r * r) * r) * r)
        _scale(params.get(analytical), f32(f32(pi * pi) * fourth))

    if version < 2:
        angle = _angle(params, model)
        if angle:
            put('specular_color_by_angle', angle)

        for key, power in (('roughness', params.get('normal_specular_power') or params.get('specular_power')),
                           ('glancing_roughness', params.get('glancing_specular_power'))):
            if power:
                row = put(key, _function(function_data(power) or _constant(scalar(power)), period=1.))
                row['bitmap'] = power.get('bitmap')
                ranged = function_data(row)[1] & 1
                _transform(row, lambda x: power_to_roughness(1. if ranged else x))

    coefficient = params.get('specular_coefficient')
    if version < 3 and coefficient:
        data = function_data(coefficient)
        multiplier = scalar(coefficient)
        if data and data[0] != 1:
            multiplier = 1.
            coefficient['functions'][0]['data'] = b'\x01' + data[1:20] + _constant(1.)[20:]
        _transform(coefficient, lambda _: 1.)
        for name, default in ((analytical, .5), (area, .5), (environment, 0.)):
            row = params.get(name)
            if row is None:
                row = put(name, _function(function_data(coefficient) or _constant(default), period=1.))
                row['bitmap'] = coefficient.get('bitmap')
                _transform(row, lambda _: default)
            _scale(row, multiplier)
    if version < 5:
        _transform(params.get(area), lambda x: x / pi)
        data = function_data(params.get(area))
        if data and data[0] != 1:
            # The area conversion writes a constant even for legacy curves.
            params[area]['functions'][0]['data'] = b'\x01' + data[1:20] + _constant(1.)[20:]

    roughness = params.get('roughness')
    if roughness:
        value = scalar(roughness)
        if version < 3 and 'env_roughness_scale' in params:
            offset = f32((1. - value) * .5)
            if 'env_roughness_offset' in params:
                params['env_roughness_offset']['real'] = offset
            else:
                put('env_roughness_offset', _function(_constant(offset)), offset)
        if version < 4 and 'analytical_roughness' not in params:
            put('analytical_roughness', _function(_constant(value)), value)
    offset = params.get('env_roughness_offset')
    if offset and not offset['functions']:
        offset['functions'].append(_function(_constant(scalar(offset))))
