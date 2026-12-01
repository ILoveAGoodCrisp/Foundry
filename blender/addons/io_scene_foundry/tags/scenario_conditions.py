"""Objective condition source authoring. Saving never compiles HaloScript."""
from copy import deepcopy

from .scenario_ai import block, value


def snapshot(task):
    return [dict(name=value(row, 'script name'), source=value(row, 'script source'),
                 state=value(row, 'compile state')) for row in block(task, 'activation script')]


def complete(data, baseline=()):
    result = deepcopy(data)
    for oi, objective in enumerate(result):
        old = baseline[oi]['tasks'] if oi < len(baseline) else ()
        for ti, task in enumerate(objective['tasks']):
            task.setdefault('conditions', deepcopy(old[ti].get('conditions', [])) if ti < len(old) else [])
    return result


def patch(task, before, after):
    if before == after:
        return
    if len(after) > 1:
        raise ValueError('A task supports one activation expression; combine tests with and/or.')
    for entry in after:
        if set(entry) != {'name', 'source', 'state'}:
            raise ValueError('The activation condition draft has an incompatible format.')
        source = entry['source']
        if not isinstance(source, str) or '\0' in source or len(source.encode('utf-8')) >= 256:
            raise ValueError('An activation condition must fit 255 UTF-8 bytes.')
    rows = block(task, 'activation script')
    if not after:
        # Keep the old binding until an explicit compile. Removing source must
        # not silently turn a previously conditional task into an active one.
        if before:
            after = [dict(before[0], source='')]
        else:
            return
    if not len(rows):
        rows.add()
    for row, entry in zip(rows, after):
        row.field('script source').set(entry['source'])
        row.field('compile state').set('edited')
    # Names and compiled indices belong to the compiler, never the draft.


def player_volume(name, *, outside=False):
    if not name or any(c in name for c in '\r\n\0"'):
        raise ValueError('Choose a named trigger volume.')
    source = f'(volume_test_players "{name}")'
    return f'(not {source})' if outside else source
