"""Maintain typed squad/formation references in Reach scenario script sources."""
from collections import Counter
from functools import lru_cache
import re

from . import scenario_script_point_sources


@lru_cache(maxsize=8)
def ai_operands(path, stamp):
    # Standalone tag projects can have no hs_doc. These signatures are from
    # the Reach kit. The source rewriter refuses ambiguous unknown operands.
    result = {
        'ai_place': {1: (0,), 2: (0,)}, 'ai_place_wave': {2: (1,), 3: (1,)},
        'ai_place_in_vehicle': {2: (0, 1)}, 'ai_living_count': {1: (0,)},
        'ai_spawn_count': {1: (0,)}, 'ai_erase': {1: (0,)}, 'ai_kill': {1: (0,)},
        'ai_vehicle_get': {1: (0,)}, 'ai_magically_see': {2: (0, 1)},
        'ai_set_task': {3: (0,)}, 'ai_set_objective': {2: (0,)},
    }
    if stamp is None:
        return result
    for line in path.read_text(encoding='utf8', errors='replace').splitlines():
        signature = re.fullmatch(r'\(<[^>]+> (\w+)((?: <[^>]+>)*)\)', line.strip())
        if signature:
            arguments = re.findall(r'<([^>]+)>', signature[2])
            indices = tuple(i for i, kind in enumerate(arguments) if kind == 'ai')
            if indices:
                result.setdefault(signature[1], {})[len(arguments)] = indices
    return result


def spawn_labels(state):
    # Starting points and formations share the squad/name source spelling.
    return Counter(f"{squad['fields']['name']}/{row['fields']['name']}".casefold()
                   for squad in state['squads'] for row in (*squad['points'], *squad['formations'])
                   if row['fields']['name'])


def stage_sources(document, before, after):
    changes = {}
    squads = {s['key']: s for s in after['squads']}
    for original in before['squads']:
        squad = squads.get(original['key'])
        retained = {f['key']: f['fields']['name'] for f in squad['formations']} if squad else {}
        for form in original['formations']:
            if not form['fields']['name']:
                continue
            old = f"{original['fields']['name']}/{form['fields']['name']}"
            name = retained.get(form['key'])
            new = f"{squad['fields']['name']}/{name}" if name else None
            if old != new:
                changes[old.casefold()] = new
    if not changes:
        return
    old_labels, new_labels = spawn_labels(before), spawn_labels(after)
    # An ambiguous spelling can only be retired after the source has stopped
    # using it. It cannot be rewritten to an arbitrary surviving row.
    renames = {old: new if old_labels[old] == 1 and new and new_labels[new.casefold()] == 1 else None
               for old, new in changes.items()}
    documentation = document.tags_root.parent / 'hs_doc.txt'
    stamp = documentation.stat().st_mtime_ns if documentation.is_file() else None
    scenario_script_point_sources.stage_renames(document, renames, reference_type='ai',
                                                positions=ai_operands(documentation, stamp))
