"""Contextual resource catalogs; tag reads never modify the selected project."""
from dataclasses import replace
from mantini_core import mantini_tasks as tasks, remote_mantini as runtime


def scenario_tag(value):
    value = value.strip().strip('"')
    if not value: raise ValueError('Choose a scenario in Map Setup first.')
    return value if value.lower().endswith('.scenario') else value + '.scenario'


def squad_setup(setup, item, name):
    if name == 'User Squad':
        return dict(setup, count=item.main_count)
    squad = next((s for s in item.squads if s.name == name), None)
    if squad is None:
        raise ValueError('Configure the referenced squad first: ' + name)
    if squad.inherit_user:
        return dict(setup, count=item.main_count)
    return dict(character=squad.character, vehicle=squad.vehicle, count=squad.count)


def marker_source(setup, item, point):
    point.validate()
    if point.space not in {'ACTOR', 'VEHICLE'}:
        return ''
    source = squad_setup(setup, item, point.object_name)
    if point.space == 'ACTOR' and point.actor_index > source['count']:
        raise ValueError('The actor number is outside the configured squad.')
    tag = source.get('character' if point.space == 'ACTOR' else 'vehicle', '')
    if not tag:
        raise ValueError('Choose the reference character or vehicle tag first.')
    return tag


def scenario_names(project, scenario, block):
    from foundry_runtime.tags.backend import TagDocument, read_only_tags
    path = runtime.tag_path(project.tags_root, scenario_tag(scenario), 'scenario')
    with read_only_tags(), TagDocument(path, tags_root=project.tags_root, game=project.game, must_exist=True) as doc:
        root = doc.tag.root()
        if root.field(block) is None:
            raise ValueError('This scenario has no ' + block + '.')
        return tuple(sorted({str(doc.value(row, 'name')) for row in doc.block(root, block) if doc.value(row, 'name')}))


def variants(project, character, vehicle):
    result = {}
    if character:
        result['variant'] = runtime.read_character(project.tags_root, character, game=project.game).variants
    if vehicle:
        from foundry_runtime.tags.backend import read_only_tags
        from foundry_runtime.tags.object import ObjectDocument
        from foundry_runtime.tags.model import ModelDocument
        kwargs = dict(tags_root=project.tags_root, game=project.game, must_exist=True)
        with read_only_tags():
            with ObjectDocument(vehicle, **kwargs) as doc: model = doc.reference_model.Path
            if model:
                with ModelDocument(model, **kwargs) as doc: result['vehicle_variant'] = tuple(doc.get_model_variants())
    return result


def reference_options(project, setup, item, space, scenario):
    squads = ('User Squad', *(s.name for s in item.squads))
    if space == 'ACTOR': return squads
    if space == 'VEHICLE': return tuple(n for n in squads if squad_setup(setup, item, n).get('vehicle'))
    if space == 'PLAYER': return ('',)
    if space == 'OBJECT':
        if project is None: raise ValueError('Select a project first.')
        return scenario_names(project, scenario, 'object names')
    raise ValueError('Choose an object-relative coordinate frame first.')


def options(task, name, setup, item, info=None):
    squads = ('User Squad', *(s.name for s in item.squads))
    vehicles = tuple(n for n in squads if squad_setup(setup, item, n).get('vehicle'))
    if name == 'target': return vehicles if task.kind in tasks.VEHICLE_TARGET_TASKS else squads
    if name == 'vehicle': return vehicles
    if name == 'other': return squads
    if name in {'point', 'facing'}: return ('', *(p.name for p in item.points))
    if name == 'animation' and info and (task.target == 'User Squad' or any(s.name == task.target and s.inherit_user for s in item.squads)):
        return info.animations
    if name == 'value':
        if task.kind == 'TEAM': return runtime.TEAMS
        if task.kind == 'MOVEMENT_MODE': return tasks.MOVEMENT_MODES
        if task.kind in {'ACTION_POINT', 'ACTION_SQUAD', 'ACTION_PLAYER'}: return tasks.AI_ACTIONS
        if task.kind == 'STANCE' and info and task.target == 'User Squad': return info.stances
    return ()


def lookup(project, setup, item, task, name):
    if project is None: raise ValueError('Select a project first.')
    if name in {'animation', 'value'} and (name == 'animation' or task.kind == 'STANCE'):
        source = squad_setup(setup, item, task.target)
        info = runtime.read_character(project.tags_root, source.get('character', ''), game=project.game)
        return dict(values=info.animations if name == 'animation' else info.stances, graph=info.graph)
    if name == 'seat' or name=='value' and task.kind=='BOARD_VEHICLE':
        alias = task.vehicle if task.kind in tasks.VEHICLE_ACTOR_TASKS else task.target
        source = squad_setup(setup, item, alias)
        return dict(values=('', *runtime.read_vehicle_seats(project.tags_root, source.get('vehicle', ''), game=project.game)))
    scenario = item.objective_scenario or item.scenario if name in {'objective', 'scenario_task'} else item.scenario
    if name in {'point', 'facing'}:
        points = runtime.read_points(project.tags_root, scenario_tag(scenario), game=project.game)
        return dict(values=tuple(dict.fromkeys((*options(task, name, setup, item), *(p.name for p in points)))),
            points={p.name:p for p in points})
    if name in {'objective', 'scenario_task'}:
        scenario = scenario_tag(scenario)
        objectives = runtime.read_objectives(project.tags_root, scenario, game=project.game)
        if name == 'scenario_task' and task.objective not in objectives:
            raise ValueError('Choose an objective from this scenario first.')
        return dict(values=tuple(objectives) if name == 'objective' else objectives[task.objective], scenario=scenario)
    if name == 'value' and task.kind == 'EQUIPMENT_PROFILE':
        return dict(values=scenario_names(project, scenario, 'player starting profile'))
    return dict(values=options(task, name, setup, item))


def supports(task, name):
    return name in {'target', 'vehicle', 'other', 'point', 'facing', 'animation', 'seat', 'objective', 'scenario_task'} or (
        name == 'value' and task.kind in {'TEAM','MOVEMENT_MODE','ACTION_POINT','ACTION_SQUAD','ACTION_PLAYER','STANCE','EQUIPMENT_PROFILE','BOARD_VEHICLE'})


def commit(window, index, name, value, payload):
    rows = list(window.item.tasks)
    if not 0 <= index < len(rows): return
    task = rows[index]
    values = {name:value}
    if name == 'animation' and value in payload.get('values', ()) and payload.get('graph'):
        values['graph'] = payload['graph']
    # Keep dependent fields visible/editable; never silently substitute a seat,
    # animation or objective task when its parent resource changes.
    rows[index] = replace(task, **values)
    changes = dict(tasks=tuple(rows))
    if name in {'point', 'facing'} and value in payload.get('points', {}) and not any(p.name == value for p in window.item.points):
        changes['points'] = (*window.item.points, payload['points'][value])
    if name in {'objective', 'scenario_task'} and payload.get('scenario'):
        changes['objective_scenario'] = payload['scenario']
    window.change('Choose ' + name.replace('_', ' '), **changes)
    if name in {'target', 'vehicle', 'objective'} or 'graph' in values:
        window.render_arguments()
