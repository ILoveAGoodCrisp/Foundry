"""Reach task behaviour and bindings to already-compiled scenario scripts."""
from copy import deepcopy
from dataclasses import dataclass
from math import isfinite

from .scenario_ai import block, value
from .scenario_markers import scenario_schema


SCALARS = {'follow': 'follow', 'follow_squad': 'follow squad', 'follow_radius': 'follow radius',
           'follow_z': 'follow Z clamp', 'front_radius': 'player front radius',
           'dialogue': 'dialogue type', 'kungfu': 'Kungfu count'}
MASKS = {'inhibit': 'inhibit groups', 'difficulty': 'inhibit on difficulty', 'players': 'follow players'}
ENUMS = {'follow': 'task_follow_enum', 'dialogue': 'task_dialogue_enum',
         'inhibit': 'inhibit_behavior_flags', 'difficulty': 'global_campaign_difficulty_enum',
         'players': 'task_follow_player_flags', 'objective_flags': 'objective_flags'}
SCRIPTS = {'entry': ('Entry Script', 'Script index', 'static'),
           'command': ('Command Script', 'Command script index', 'command_script'),
           'exhaustion': ('Exhaustion Script', 'Exhaustion script index', 'static')}


def options(key):
    names = tuple(n.split('{')[0] for n in scenario_schema('reach')['enums_flags'][ENUMS[key]]['options'])
    # The MCC tag definition exposes four campaign players. The extracted
    # development schema also contains unused player 4–7 flags.
    return names[:4] if key == 'players' else names


def defaults():
    return dict(follow='NONE', follow_squad=-1, follow_radius=0., follow_z=0., front_radius=0.,
                dialogue='none', kungfu=0, inhibit=[], difficulty=[], players=[],
                entry='', entry_index=-1, command='', command_index=-1, exhaustion='', exhaustion_index=-1)


def objective_defaults():
    return dict(zone=-1, flags=[], opposing=[])


def task_snapshot(row):
    result = {key: value(row, name) for key, name in SCALARS.items()}
    result.update({key: sorted(value(row, name)) for key, name in MASKS.items()})
    for key, (name, index, _) in SCRIPTS.items():
        result[key], result[key + '_index'] = value(row, name), value(row, index)
    return result


def objective_snapshot(row):
    return dict(zone=value(row, 'zone index'), flags=sorted(value(row, 'objective flags')),
                opposing=[dict(index=i, objective=value(link, 'objective')) for i, link in enumerate(block(row, 'opposing objectives'))])


def complete(data, baseline=()):
    """Upgrade earlier scene drafts without replacing their staged edits."""
    from .scenario_conditions import complete as condition_defaults
    result = condition_defaults(data, baseline)
    for oi, objective in enumerate(result):
        old = baseline[oi] if oi < len(baseline) else {}
        objective.setdefault('settings', deepcopy(old.get('settings', objective_defaults())))
        for ti, task in enumerate(objective['tasks']):
            tasks = old.get('tasks', ())
            original = tasks[ti] if ti < len(tasks) else {}
            task.setdefault('behaviour', deepcopy(original.get('behaviour', defaults())))
            task.setdefault('directions', deepcopy(original.get('directions')))
    return result


@dataclass(frozen=True)
class Script:
    index: int
    name: str
    kind: str
    returns: str
    parameters: int
    compiled: bool

    def accepts(self, hook):
        return self.compiled and self.kind == SCRIPTS[hook][2] and self.returns == 'void' and not self.parameters


def scripts(document):
    return tuple(Script(i, value(row, 'name'), value(row, 'script type'), value(row, 'return type'),
                        len(block(row, 'parameters')), value(row, 'root expression index') != -1)
                 for i, row in enumerate(block(document.tag.root(), 'scripts')))


def resolve_script(catalog, key, name):
    if not name:
        return -1
    matches = [s for s in catalog if s.name.casefold() == name.casefold() and s.accepts(key)]
    if len(matches) != 1:
        kind = 'command script' if key == 'command' else 'static void script'
        raise ValueError(f'{name}: choose one compiled {kind} with no parameters for the {key} hook. Compile scripts separately first.')
    return matches[0].index


def patch_task(document, row, old, new, *, created=False, follow_count=None):
    if set(new) != set(defaults()):
        raise ValueError('The task behaviour draft has an incompatible format. Reload the objectives.')
    for key in ('follow', 'dialogue'):
        if (created or new[key] != old[key]) and new[key] not in options(key):
            raise ValueError(f'Choose a valid {key} setting.')
    for key in ('follow_radius', 'follow_z', 'front_radius'):
        if created or new[key] != old[key]:
            if not isinstance(new[key], (int, float)) or not isfinite(new[key]) or not 0 <= new[key] <= 3.4028234e38:
                raise ValueError('Follow distances must be finite, non-negative Halo world units.')
    if (created or new['kungfu'] != old['kungfu']) and (type(new['kungfu']) is not int or not 0 <= new['kungfu'] <= 32767):
        raise ValueError('The simultaneous attacker limit must be between 0 and 32767.')
    if created or new['follow_squad'] != old['follow_squad'] or (new['follow']=='squad' and old['follow']!='squad'):
        count = follow_count if follow_count is not None else len(block(document.tag.root(), 'squads'))
        if type(new['follow_squad']) is not int or not -1 <= new['follow_squad'] < count:
            raise ValueError('Choose an existing follow squad.')
    for key, native in SCALARS.items():
        if created or new[key] != old[key]:
            row.field(native).set(new[key])
    for key, native in MASKS.items():
        if created or new[key] != old[key]:
            if set(new[key]) - set(options(key)):
                raise ValueError(f'Unknown {native} flag.')
            for flag in options(key):
                row.field(native).set_flag(flag, flag in new[key])
    catalog = None
    for key, (native, index, _) in SCRIPTS.items():
        if new[key + '_index'] != old[key + '_index']:
            raise ValueError('Choose scripts by name; their compiled indices are managed by Save Scenario Tag.')
        if created or new[key] != old[key]:
            catalog = catalog if catalog is not None else scripts(document)
            resolved = resolve_script(catalog, key, new[key])
            row.field(native).set(catalog[resolved].name if resolved >= 0 else '')
            row.field(index).set(resolved)


def patch_objective(document, row, old, new, oi, after):
    if set(new) != set(objective_defaults()):
        raise ValueError('The objective settings draft has an incompatible format.')
    if new['zone'] != old['zone']:
        if type(new['zone']) is not int or not -1 <= new['zone'] < len(block(document.tag.root(), 'zones')):
            raise ValueError('Choose an existing default AI zone.')
        row.field('zone index').set(new['zone'])
    if new['flags'] != old['flags']:
        if set(new['flags']) - set(options('objective_flags')):
            raise ValueError('Unknown objective flag.')
        for flag in options('objective_flags'):
            row.field('objective flags').set_flag(flag, flag in new['flags'])
    if new['opposing'] != old['opposing']:
        if len(new['opposing']) > 4:
            raise ValueError('An objective supports at most four opposing objectives.')
        sources, targets = set(), set()
        for entry in new['opposing']:
            source, target = entry['index'], entry['objective']
            if (type(source) is not int or not -1 <= source < len(old['opposing']) or (source >= 0 and source in sources)
                    or (source >= 0 and target != old['opposing'][source]['objective'])):
                raise ValueError('An opposing objective has an invalid source identity.')
            sources.add(source)
            if source == -1 and (type(target) is not int or not 0 <= target < len(after) or target == oi
                                 or after[target].get('deleted') or target in targets):
                raise ValueError('Choose a different, existing objective without duplicate assignments.')
            targets.add(target)
        links = block(row, 'opposing objectives')
        retained = {e['index']: links.snapshot(e['index']) for e in new['opposing'] if e['index'] >= 0}
        links.clear()
        for entry in new['opposing']:
            index = links.paste(len(links), retained[entry['index']]) if entry['index'] >= 0 else links.add()
            links[index].field('objective').set(entry['objective'])


def validate_follow(document, edit, saved=None, ai_edit=None):
    """Reject follow-self cycles after squad and objective indices are remapped."""
    import json
    before, after = (json.loads(edit.before), json.loads(edit.after)) if edit else ((), ())
    reassigned = set()
    if ai_edit:
        old_ai, new_ai = json.loads(ai_edit.before), json.loads(ai_edit.after)
        original = {s['key']: s['fields'] for s in old_ai['squads']}
        for si, squad in enumerate(new_ai['squads']):
            old = original.get(squad['key'], {})
            if any(old.get(k) != squad['fields'][k] for k in ('initial objective', 'initial task')):
                reassigned.add(si)
    targets = set()
    for oi, objective in enumerate(after):
        if objective.get('deleted'):
            continue
        previous = before[oi]['tasks'] if oi < len(before) else ()
        for ti, task in enumerate(objective['tasks']):
            if task.get('deleted') or 'behaviour' not in task:
                continue
            old = previous[ti].get('behaviour', {}) if ti < len(previous) else {}
            if all(old.get(k) == task['behaviour'][k] for k in ('follow', 'follow_squad')):
                continue
            obj = saved.objective_indices.get(oi, oi) if saved and saved.objective_indices is not None else oi
            index = saved.task_indices[oi].get(ti, ti) if saved and saved.task_indices is not None else ti
            targets.add((obj, index))
    root = document.tag.root()
    squads = block(root, 'squads')
    for oi, objective in enumerate(block(root, 'ai objectives')):
        for ti, task in enumerate(block(objective, 'tasks')):
            if value(task, 'follow') != 'squad':
                continue
            si = value(task, 'follow squad')
            if (oi, ti) not in targets and si not in reassigned:
                continue
            if not 0 <= si < len(squads):
                raise ValueError(f'{value(task, "name")}: select a follow squad, or change the follow mode.')
            followed = squads[si]
            assigned = value(followed, 'initial task')
            rows = block(objective, 'tasks')
            ancestors = set()
            while 0 <= assigned < len(rows) and assigned not in ancestors:
                ancestors.add(assigned)
                assigned = value(rows[assigned], 'parent')
            if value(followed, 'initial objective') == oi and ti in ancestors:
                raise ValueError(f'{value(task, "name")}: the followed squad starts on this task and would follow itself. Choose another squad.')
