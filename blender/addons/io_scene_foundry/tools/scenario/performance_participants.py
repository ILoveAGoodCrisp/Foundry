"""Match authored Thespian roles to the selected action's graph entries."""
import json
from pathlib import PurePosixPath

from ...tags import scenario_performance_actions as tags
from ...tags.scenario_ai import block, value


def annotate(scene, draft, choices):
    from blam_tags import TagReadError
    from . import performances

    path = json.loads(draft.path)
    if len(path) != 7 or path[-3] not in tags.BLOCKS or path[-1] != 'Actors':
        return choices, ()
    match_units, matching_roles = set(), set()
    with performances.open_editor(draft) as (editor, _):
        action_path, ordinal = path[:-2], path[-2]
        action = editor.row(action_path, ordinal)
        name, stance = (value(action, field, '') or '' for field in (tags.ACTION, tags.STANCE))
        if not name:
            return choices, ()
        line_actor, assets, notes = performances.sync_action_assets(scene, editor, action_path, ordinal)
        assigned = {value(row, 'Actor type', -1) for i, row in enumerate(block(action, 'Actors')) if i != draft.index}
        roles = block(editor.row(path[:1], path[1]), 'Actors')
        accepts_any = False
        found_initiator = False
        for (owner, kind), asset in assets.items():
            try:
                for definition in tags.definitions(asset, draft.root):
                    entry = definition.action
                    if (entry.name.casefold() != name.casefold() or stance and entry.stance.casefold() != stance.casefold()
                            or not any('Initiator' in part.flags for part in definition.participants)):
                        continue
                    found_initiator = True
                    for part in definition.participants:
                        if 'Initiator' not in part.flags:
                            accepts_any |= 'Supports any type' in part.flags
                            if part.unit:
                                match_units.add(part.unit.casefold())
            except (OSError, ValueError, RuntimeError, TagReadError) as exc:
                notes.append(f'{owner} ({kind}) · {exc}')

        if match_units:
            resolved = {}
            for slot, role in enumerate(roles):
                if slot == line_actor or (asset := performances.actor_reference(editor.doc, role)) is None:
                    continue
                relative = tags.relative_path(asset).casefold()
                if relative not in resolved:
                    try:
                        resolved[relative] = tags.relative_path(tags.character_unit(asset, draft.root)).casefold()
                    except (OSError, ValueError, RuntimeError, TagReadError) as exc:
                        notes.append(f'{value(role, "Actor name") or asset.ShortName} · {exc}')
                        resolved[relative] = ''
                if resolved[relative] in match_units:
                    matching_roles.add(slot)
            names = ', '.join(sorted({PurePosixPath(unit).name for unit in match_units}))
            notes.insert(0, f'Graph participant types · {names}')
        if accepts_any:
            notes.insert(0, 'The graph accepts any participant type.')

    unassigned, matches, remaining = [], [], []
    for key, label in choices:
        role = int(key)
        if role < 0:
            unassigned.append((key, label))
        elif role in assigned:
            remaining.append((key, f'{label} · Already assigned'))
        elif role == line_actor:
            remaining.append((key, f'{label} · Line actor'))
        elif role in matching_roles:
            matches.append((key, f'{label} · Graph match'))
        else:
            remaining.append((key, label))
    if not notes:
        notes.append('The graph lists only the initiator.' if found_initiator else
                     'Check the action and stance on the initiating actor or scenery graph.')
    return tuple((*unassigned, *matches, *remaining)), tuple(dict.fromkeys(notes))
