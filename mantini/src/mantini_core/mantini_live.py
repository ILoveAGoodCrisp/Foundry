"""Scalar Mantini debug snapshots and shared loaded-map discovery exports."""
import math
import struct
import time

from foundry_runtime.reach_model import quote
from foundry_runtime.reach_remote_command import encode_expression
from mantini_core.remote_mantini import DEBUG_FLAGS


# Retain these names for existing Mantini callers.
from foundry_runtime.scenario_live import LoadedMap, MapProfile, MAP_PROFILES, loaded_map


DEBUG_FIELDS = tuple('debug_' + key for key in DEBUG_FLAGS) + ('motion_blur', 'debug_character_only')
ANIMATION_FIELDS = ('animation_debug_enabled', 'animation_debug_view', 'blend_screen', 'blend_horizontal', 'blend_vertical')
FIELDS = ('speed', 'camera', *DEBUG_FIELDS, *ANIMATION_FIELDS)


def debug_snapshot(session, blend_names=()):
    """A bounded, serialized read. Channel names are resolved by scalar comparisons."""
    names = tuple(dict.fromkeys(n for n in blend_names if n))[:256]
    for name in names: quote(name)
    rig = getattr(getattr(session, '_mantini_state', None), 'rig', None)
    actor = rig.object_expression if rig is not None and rig.actor_handle is not None else None
    generation = session.info().connections

    def operation(client, deadline):
        def query(expression, kind):
            if session.info().connections != generation: raise ConnectionError('Connection changed during refresh')
            encode_expression(expression, session.protocol)
            remaining = deadline - time.monotonic()
            if remaining <= 0: raise TimeoutError('Debug refresh timed out')
            result = client.request(expression, remaining)
            if result.type_id != kind: raise ValueError('The tool did not return a supported debug value')
            return result.value

        result = {}
        flags = [('debug_' + key, variable) for key, (_, variable) in DEBUG_FLAGS.items()]
        flags += [('motion_blur', '(motion_blur_enabled)'), ('animation_debug_enabled', 'g_animation_debug_rendering_on')]
        bits = query('(+ ' + ' '.join(f'(if {variable} {1 << i} 0)' for i, (_, variable) in enumerate(flags)) + ')', 6)
        if not math.isfinite(bits) or bits != int(bits) or not 0 <= bits < 1 << len(flags):
            raise ValueError('Invalid debug flags returned by the tool')
        for i, (field, _) in enumerate(flags): result[field] = bool(int(bits) & (1 << i))
        for field, variable, low, high in (
                ('speed', 'game_speed', 0, 10),
                ('blend_horizontal', 'debug_animation_blend_test_horizontal', -1, 1),
                ('blend_vertical', 'debug_animation_blend_test_vertical', -1, 1)):
            value = query(f'(begin {variable})', 6)
            if not math.isfinite(value) or not low <= value <= high: raise ValueError(f'Unsupported live value for {field}')
            result[field] = value
        view = query('(begin g_animation_debug_view_type_selected)', 8)
        if not 0 <= view <= 4: raise ValueError('Unsupported live animation debug view')
        result['animation_debug_view'] = str(view)
        no_filter = query('(= debug_objects_object NONE)', 5)
        ours = not no_filter and actor is not None and query(f'(= debug_objects_object {actor})', 5)
        result['debug_character_only'] = bool(ours)
        result['_filter'] = 'Debug filter targets another object' if not no_filter and not ours else ''
        if query('(= debug_animation_override_blend_channel_input NONE)', 5):
            result['blend_screen'] = ''
        else:
            # Each batch fits the 1020-byte remote packet, even with long names.
            batches, batch = [], []
            for index, name in enumerate(names):
                clause = f'((= debug_animation_override_blend_channel_input {quote(name)}) {index})'
                if len(' '.join(batch + [clause])) > 850:
                    if batch: batches.append(batch)
                    batch = []
                if len(clause) > 850: continue
                batch.append(clause)
            if batch: batches.append(batch)
            for batch in batches:
                value = query('(+ 0 (cond ' + ' '.join(batch) + ' (TRUE -1)))', 6)
                if value == -1: continue
                if not math.isfinite(value) or value != int(value) or not 0 <= value < len(names):
                    raise ValueError('Invalid live blend channel')
                result['blend_screen'] = names[int(value)]
                break
            else: result['_channel'] = 'Live blend channel is outside the loaded character options'
        from mantini_core import mantini_camera
        try: result.update(mantini_camera.settings(session, query))
        except (OSError, ValueError, RuntimeError, AttributeError) as exc:
            result['_camera'] = 'Camera readback: ' + str(exc)
        return result
    return session._submit_operation(operation, 10.0)


def blend_input(session, channel, horizontal, vertical):
    if not channel: raise ValueError('Select a blend screen first')
    if not all(math.isfinite(v) and -1 <= v <= 1 for v in (horizontal, vertical)):
        raise ValueError('Blend inputs must be between -1 and 1')
    expression = (f'(begin (set debug_animation_override_blend_channel_input {quote(channel)}) '
                  f'(set debug_animation_blend_test_horizontal {horizontal:.2f}) '
                  f'(set debug_animation_blend_test_vertical {vertical:.2f}))')
    encode_expression(expression, session.protocol)
    generation = session.info().connections
    def operation(client, deadline):
        if session.info().connections != generation: raise ConnectionError('Connection changed; reopen the blend pad')
        remaining = deadline - time.monotonic()
        if remaining <= 0: raise TimeoutError('Blend input timed out')
        return client.request(expression, remaining)
    return session._submit_operation(operation, 3.0)


def blend_point(rect, x, y):
    """Bonobo uses top=-1, bottom=+1, hundredths with a 0.03 snap to tenths."""
    left, bottom, size = rect
    def snap(v):
        v = round(max(-1.0, min(1.0, v)), 2)
        tenth = round(v, 1)
        return tenth if abs(v-tenth) < .030000001 else v
    return snap((x-left)/size*2-1), snap(1-(y-bottom)/size*2)
