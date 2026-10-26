"""Mantini task data, project presets and a polled, cancellable Reach runner.

No raw script from a preset is executed. Each task is a typed operation, and
waits use game ticks so pause and game speed behave like the original Mantini.
"""
from dataclasses import asdict, dataclass, replace
import json
import math
from pathlib import Path
import re
import uuid

from . import remote_mantini as runtime

MAX_TASKS = 256
MAX_FILE_BYTES = 1024 * 1024
TASK_LABELS = {
    'ANIMATION': 'Play Animation', 'WAIT': 'Sleep', 'TELEPORT_START': 'Teleport to Start',
    'TELEPORT_DESTINATION': 'Teleport to Destination', 'WEAPON_UP': 'Weapon Up',
    'TELEPORT': 'Teleport to Point', 'AIM': 'Aim at Point', 'FACE': 'Face Point',
    'LOOK': 'Look at Point', 'SHOOT_POINT': 'Shoot Point', 'STOP_AIM': 'Stop Aiming',
    'STOP_FACE': 'Stop Facing', 'STOP_LOOK': 'Stop Looking', 'STOP_SHOOT': 'Stop Shooting',
    'FACE_PLAYER': 'Face Player', 'CROUCH': 'Crouch', 'WALK': 'Walk', 'STOW': 'Stow Weapon',
    'LOWER_WEAPON': 'Lower Weapon', 'RELOAD': 'Reload', 'AIM_STILL': 'Aim Without Turning',
    'ACTIVITY': 'Activity Set', 'ACTIVITY_STOP': 'Activity Abort', 'POSTURE': 'Posture',
    'POSTURE_EXIT': 'Posture Exit', 'INVULNERABLE': 'Cannot Die', 'BRAINDEAD': 'Braindead',
    'TEAM': 'Set Team', 'COMBAT_STATUS': 'Combat Status', 'SHIELD': 'Set Shields',
    'PRINT': 'Print', 'STOP_ANIMATION': 'Stop Animation', 'EXIT_VEHICLE': 'Exit Vehicle',
    'SPAWN_SQUAD': 'Spawn / Respawn Squad', 'ENTER_VEHICLE': 'Enter Vehicle',
    'ENTER_IMMEDIATE': 'Enter Vehicle Immediately', 'LOAD_VEHICLE': 'Load Vehicle',
    'ENTER_UNIT': 'Enter Boarding Seat', 'BOARD_VEHICLE': 'Board Vehicle Seat',
    'UNLOAD_VEHICLE': 'Unload Vehicle', 'RESERVE_VEHICLE': 'Reserve Vehicle',
    'RESERVE_SEAT': 'Reserve Vehicle Seat', 'VEHICLE_HOVER': 'Vehicle Hover',
    'VEHICLE_OPEN': 'Open Vehicle', 'VEHICLE_CLOSE': 'Close Vehicle', 'VEHICLE_BOOST': 'Vehicle Boost',
    'TELEPORT_VEHICLE': 'Teleport Vehicle', 'SEE_SQUAD': 'See Squad', 'SHOOT_SQUAD': 'Shoot Squad',
    'SET_OBJECTIVE': 'Set Scenario Objective', 'SET_TASK': 'Set Scenario Task',
    'GO_TO': 'Move to Point', 'GO_BY': 'Drive By', 'MOVE_DIRECTION': 'Move in Direction',
    'FLY_TO': 'Fly to Point', 'GO_TO_POSTURE': 'Move to Posture',
    'UNSUPPORTED': 'Unsupported Legacy Task',
}
KINDS, LABELS = tuple(TASK_LABELS), tuple(TASK_LABELS.values())
MOVEMENT_TASKS = frozenset({'GO_TO', 'GO_BY', 'MOVE_DIRECTION', 'FLY_TO', 'GO_TO_POSTURE'})
POINT_TASKS = frozenset({'TELEPORT', 'AIM', 'FACE', 'LOOK', 'SHOOT_POINT', 'TELEPORT_VEHICLE', 'GO_TO', 'GO_BY', 'FLY_TO', 'GO_TO_POSTURE'})
VEHICLE_ACTOR_TASKS = frozenset({'ENTER_VEHICLE', 'ENTER_IMMEDIATE', 'LOAD_VEHICLE', 'ENTER_UNIT', 'BOARD_VEHICLE'})
VEHICLE_TARGET_TASKS = frozenset({'UNLOAD_VEHICLE', 'RESERVE_VEHICLE', 'RESERVE_SEAT', 'VEHICLE_HOVER',
                                   'VEHICLE_OPEN', 'VEHICLE_CLOSE', 'TELEPORT_VEHICLE'})
SEAT_TASKS = VEHICLE_ACTOR_TASKS | {'UNLOAD_VEHICLE', 'RESERVE_SEAT', 'EXIT_VEHICLE'}
BOOL_TASKS = frozenset({'WEAPON_UP', 'CROUCH', 'WALK', 'STOW', 'LOWER_WEAPON', 'VEHICLE_BOOST',
                        'AIM_STILL', 'INVULNERABLE', 'BRAINDEAD', 'RESERVE_VEHICLE', 'RESERVE_SEAT', 'VEHICLE_HOVER'})
TEXT_TASKS = frozenset({'ACTIVITY', 'POSTURE', 'TEAM', 'PRINT'})


@dataclass(frozen=True)
class Task:
    kind: str = 'WAIT'
    animation: str = ''
    ticks: int = 30
    enabled: bool = True
    note: str = ''
    point: str = ''
    facing: str = ''
    value: str = ''
    number: float = 0.0
    graph: str = ''
    target: str = 'User Squad'
    legacy_xml: str = ''
    vehicle: str = ''
    seat: str = ''
    other: str = ''
    wait: bool = False
    timeout_ticks: int = 900
    objective: str = ''
    scenario_task: str = ''
    tolerance: float = 0.5
    direction: float = 0.0
    distance: float = 1.0
    facing_angle: float = 0.0

    def validate(self):
        if self.kind not in KINDS:
            raise ValueError('Unknown task type')
        if type(self.ticks) is not int or not 0 <= self.ticks <= 18000:
            raise ValueError('Sleep must be between 0 and 18000 game ticks')
        if type(self.enabled) is not bool or not isinstance(self.animation, str) or not isinstance(self.note, str):
            raise ValueError('Invalid task values')
        if len(self.animation) > 512 or len(self.note) > 1024:
            raise ValueError('Task text is too long')
        for key in ('point', 'facing', 'value', 'graph', 'target', 'vehicle', 'seat', 'other', 'objective', 'scenario_task'):
            text = getattr(self, key)
            if not isinstance(text, str) or len(text) > 512:
                raise ValueError(f'Invalid task {key}')
        if type(self.wait) is not bool or type(self.timeout_ticks) is not int or not 1 <= self.timeout_ticks <= 18000:
            raise ValueError('Wait timeout must be between 1 and 18000 ticks')
        if not isinstance(self.legacy_xml, str) or len(self.legacy_xml) > 32768:
            raise ValueError('Legacy task source is too long')
        if type(self.number) not in (int, float) or not math.isfinite(self.number):
            raise ValueError('Task number must be finite')
        if type(self.tolerance) not in (int, float) or not math.isfinite(self.tolerance) or not 0.05 <= self.tolerance <= 5:
            raise ValueError('Arrival distance must be between 0.05 and 5 game units')
        if self.kind == 'SHIELD' and not 0 <= self.number <= 1:
            raise ValueError('Shields must be between 0 and 1')
        if self.kind == 'COMBAT_STATUS' and (self.number not in (0, 1, 2, 3)):
            raise ValueError('Combat status must be 0 (default), 1 (idle), 2 (alert) or 3 (active)')
        if self.kind == 'TEAM' and self.value not in runtime.TEAMS:
            raise ValueError('Choose a supported AI team')
        if self.kind in {'TELEPORT_START', 'TELEPORT_DESTINATION'} and self.target != 'User Squad':
            raise ValueError('Use Teleport to Point for another squad')
        if self.kind in {'ENTER_UNIT', 'BOARD_VEHICLE'} and not self.seat:
            raise ValueError('Choose a specific boarding seat')
        for key in ('direction', 'distance', 'facing_angle'):
            value = getattr(self, key)
            if type(value) not in (float, int) or not math.isfinite(value) or abs(value) > 100000:
                raise ValueError(f'Movement {key} must be finite and within 100000')
        if self.kind == 'MOVE_DIRECTION' and self.distance < 0:
            raise ValueError('Movement distance cannot be negative (zero turns in place)')
        if self.kind == 'GO_BY' and (not self.facing or self.point == self.facing):
            raise ValueError('Drive By needs two different points to define its crossing plane')
        if self.kind == 'GO_TO_POSTURE' and not self.value:
            raise ValueError('Choose a posture')

    @property
    def label(self):
        if self.kind == 'ANIMATION':
            return 'Play ' + (self.animation or '(choose animation)')
        if self.kind == 'WAIT':
            return f'Sleep {self.ticks} ticks'
        if self.kind == 'WEAPON_UP':
            return 'Weapon Up' if self.enabled else 'Weapon Down'
        if self.kind == 'UNSUPPORTED':
            return self.note or 'Unsupported legacy task'
        label = TASK_LABELS[self.kind]
        if self.kind in VEHICLE_ACTOR_TASKS:
            return f'{label}: {self.target} → {self.vehicle}/{self.seat or "any seat"}'
        if self.kind == 'SPAWN_SQUAD': return f'{label}: {self.target}'
        if self.kind in {'SET_OBJECTIVE', 'SET_TASK'}:
            return f'{self.target}: {label} {self.objective}' + (f'/{self.scenario_task}' if self.kind == 'SET_TASK' else '')
        if self.kind in {'SEE_SQUAD', 'SHOOT_SQUAD'}: return f'{self.target}: {label} {self.other}'
        if self.target != 'User Squad': label = self.target + ': ' + label
        if self.kind in POINT_TASKS:
            return f'{label}: {self.point or "(choose point)"}'
        if self.kind == 'MOVE_DIRECTION':
            return f'{label}: {self.direction:g}°, {self.distance:g} units, facing {self.facing_angle:g}°'
        if self.kind in BOOL_TASKS:
            return f'{label}: {"On" if self.enabled else "Off"}'
        if self.kind in TEXT_TASKS:
            return f'{label}: {self.value}'
        if self.kind in {'SHIELD', 'COMBAT_STATUS'}:
            return f'{label}: {self.number:g}'
        return label


@dataclass(frozen=True)
class NamedPoint:
    name: str
    x: float = 0
    y: float = 0
    z: float = 0
    yaw: float = 0
    pitch: float = 0
    roll: float = 0
    ready: bool = True
    use_scenario: bool = False

    def validate(self):
        if not isinstance(self.name, str) or not self.name or len(self.name) > 512:
            raise ValueError('Point needs a name of 1 to 512 characters')
        if type(self.ready) is not bool or type(self.use_scenario) is not bool:
            raise ValueError('Invalid point readiness')
        if self.use_scenario:
            runtime.quote(self.name)
            if '/' not in self.name:
                raise ValueError('A map point needs a point-set/name reference')
        for key in ('x', 'y', 'z', 'yaw', 'pitch', 'roll'):
            value = getattr(self, key)
            if type(value) not in (int, float) or not math.isfinite(value) or abs(value) > 100000:
                raise ValueError(f'Invalid point {key}: {self.name}')


@dataclass(frozen=True)
class Squad:
    name: str
    character: str = ''
    weapon: str = ''
    secondary_weapon: str = ''
    variant: str = ''
    team: str = 'default'
    vehicle: str = ''
    vehicle_variant: str = ''
    count: int = 1
    x: float = 0
    y: float = 0
    z: float = 0
    yaw: float = 0
    pitch: float = 0
    roll: float = 0
    from_camera: bool = False
    auto_spawn: bool = True
    ready: bool = True

    def validate(self):
        NamedPoint(self.name, self.x, self.y, self.z, self.yaw, self.pitch, self.roll, self.ready).validate()
        if self.name == 'User Squad': raise ValueError('User Squad is reserved for the main preview')
        if type(self.count) is not int or not 1 <= self.count <= 8:
            raise ValueError('Squad count must be between 1 and 8')
        if self.vehicle and self.count != 1: raise ValueError('Use one vehicle per named squad')
        if self.team not in runtime.TEAMS: raise ValueError('Unknown squad team')
        if type(self.from_camera) is not bool or type(self.auto_spawn) is not bool:
            raise ValueError('Invalid squad spawn options')
        for value in (self.character, self.weapon, self.secondary_weapon, self.variant, self.vehicle, self.vehicle_variant):
            if not isinstance(value, str) or len(value) > 512: raise ValueError('Invalid squad tag or variant')

    def spec(self):
        return runtime.SquadSpec(self.name, self.character, self.weapon, self.secondary_weapon, self.variant,
            self.team, self.vehicle, self.vehicle_variant, runtime.Point(self.x, self.y, self.yaw, self.pitch, self.from_camera),
            self.count, self.auto_spawn)


def squad_references(task):
    if task.kind in {'WAIT', 'PRINT', 'UNSUPPORTED'}: return ()
    names = [task.target]
    if task.kind in VEHICLE_ACTOR_TASKS: names.append(task.vehicle)
    if task.kind in {'SEE_SQUAD', 'SHOOT_SQUAD'}: names.append(task.other)
    return tuple(names)


@dataclass(frozen=True)
class TaskSet:
    name: str
    category: str
    tasks: tuple[Task, ...]
    loop: bool = False
    reset_position: bool = True
    source: str = ''
    loop_start: int = 0
    points: tuple[NamedPoint, ...] = ()
    scenario: str = ''
    description: str = ''
    character_filter: tuple[str, ...] = ()
    import_notes: tuple[str, ...] = ()
    legacy_map_xml: str = ''
    legacy_squads: tuple[str, ...] = ()
    squads: tuple[Squad, ...] = ()
    objective_scenario: str = ''

    def validate(self):
        if not isinstance(self.name, str) or not self.name.strip() or len(self.name) > 100:
            raise ValueError('Task set needs a name of 1 to 100 characters')
        if not isinstance(self.category, str) or len(self.category) > 100:
            raise ValueError('Category is too long')
        if type(self.loop) is not bool or type(self.reset_position) is not bool:
            raise ValueError('Invalid playback options')
        if not 1 <= len(self.tasks) <= MAX_TASKS:
            raise ValueError(f'Task sets need between 1 and {MAX_TASKS} tasks')
        for task in self.tasks:
            task.validate()
        if type(self.loop_start) is not int or not 0 <= self.loop_start < len(self.tasks):
            raise ValueError('Loop start must be a task in this set')
        if len(self.points) > 512 or len({p.name for p in self.points}) != len(self.points):
            raise ValueError('Point names must be unique; at most 512 points per set')
        for point in self.points:
            point.validate()
        for value in (self.scenario, self.objective_scenario, self.description, *self.character_filter, *self.import_notes):
            if not isinstance(value, str) or len(value) > 4096:
                raise ValueError('Invalid task set metadata')
        if len(self.legacy_squads) > 128:
            raise ValueError('Too many legacy squad definitions')
        for value in (self.legacy_map_xml, *self.legacy_squads):
            if not isinstance(value, str) or len(value.encode('utf-8')) > MAX_FILE_BYTES:
                raise ValueError('Invalid legacy resource data')
        if len(self.squads) > 128 or len({s.name for s in self.squads}) != len(self.squads):
            raise ValueError('Squad names must be unique; at most 128 definitions')
        for squad in self.squads: squad.validate()


def preset_directory(project):
    return Path(project).resolve() / 'user/all/mantini/foundry'


def catalog(project):
    base = Path(project).resolve() / 'user/all/mantini'
    paths = list((base / 'foundry').glob('*.json'))
    paths += list((base / 'sets').glob('*.xml'))
    paths += list((base / 'task_sets').glob('*.xml'))
    return sorted((p for p in paths if p.is_file() and not p.is_symlink()), key=lambda p: (p.stem.casefold(), str(p)))


def read(path):
    path = Path(path)
    with path.open('rb') as stream:
        data = stream.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES:
        raise ValueError('Task set is larger than 1 MiB')
    if path.suffix.lower() == '.xml':
        from .mantini_legacy import read_legacy
        result = read_legacy(path, data)
    else:
        doc = json.loads(data)
        if (not isinstance(doc, dict) or doc.get('format') != 'foundry-mantini'
                or type(doc.get('version')) is not int or doc.get('version') not in (1, 2, 3, 4, 5)):
            raise ValueError('Unsupported Mantini preset format')
        rows = doc.get('tasks')
        if not isinstance(rows, list) or len(rows) > MAX_TASKS:
            raise ValueError('Invalid task list')
        try:
            tasks = tuple(Task(**row) for row in rows)
            result = TaskSet(doc['name'], doc.get('category', ''), tasks,
                             doc.get('loop', False), doc.get('reset_position', True), str(path),
                             doc.get('loop_start', 0), tuple(NamedPoint(**p) for p in doc.get('points', [])),
                             doc.get('scenario', ''), doc.get('description', ''),
                             tuple(doc.get('character_filter', [])), tuple(doc.get('import_notes', [])),
                             doc.get('legacy_map_xml', ''), tuple(doc.get('legacy_squads', [])),
                             tuple(Squad(**s) for s in doc.get('squads', [])), doc.get('objective_scenario', ''))
        except (TypeError, KeyError) as exc:
            raise ValueError('Invalid Mantini preset fields') from exc
    result.validate()
    return result


def save(project, task_set, *, overwrite=None):
    task_set.validate()
    root = preset_directory(project)
    if root.resolve() != root:
        raise ValueError('Preset directory must not redirect outside this project')
    root.mkdir(parents=True, exist_ok=True)
    if root.resolve() != root:
        raise ValueError('Preset directory must not redirect outside this project')
    if overwrite:
        target = Path(overwrite).resolve()
        if target.parent != root or target.suffix != '.json' or not target.is_file():
            raise ValueError('Save As a Foundry preset before replacing this task set')
    else:
        slug = re.sub(r'[^a-zA-Z0-9_-]+', '_', task_set.name).strip('_')[:70] or 'task_set'
        target = root / (slug + '_' + uuid.uuid4().hex[:8] + '.json')
        if target.exists():
            raise ValueError('Preset filename already exists; use Save As again')
    payload = dict(format='foundry-mantini', version=5, name=task_set.name,
                   category=task_set.category, loop=task_set.loop, reset_position=task_set.reset_position,
                   tasks=[asdict(task) for task in task_set.tasks], loop_start=task_set.loop_start,
                   points=[asdict(point) for point in task_set.points], scenario=task_set.scenario,
                   description=task_set.description, character_filter=task_set.character_filter,
                   import_notes=task_set.import_notes, legacy_map_xml=task_set.legacy_map_xml,
                   legacy_squads=task_set.legacy_squads, squads=[asdict(s) for s in task_set.squads],
                   objective_scenario=task_set.objective_scenario)
    text = json.dumps(payload, ensure_ascii=False, indent=2) + '\n'
    if len(text.encode('utf-8')) > MAX_FILE_BYTES:
        raise ValueError('Task set is larger than 1 MiB')
    temporary = root / ('.save_' + uuid.uuid4().hex + '.tmp')
    try:
        temporary.write_text(text, encoding='utf-8')
        # Replacement is limited to this project's dedicated Foundry directory.
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)
    return target


def task_issues(task_set, character_info=None, protocol=None, *, main_vehicle='', character_infos=None, objectives=None):
    """Explain all missing dependencies before any engine allocation."""
    from .mantini_commands import commands
    points = {p.name: p for p in task_set.points}
    issues = []
    used = set()
    squads = {s.name: s for s in task_set.squads}
    needed_squads = set()
    spawned = {'User Squad'} | {s.name for s in task_set.squads if s.auto_spawn}
    character_infos = dict(character_infos or {})
    if character_info: character_infos['User Squad'] = character_info
    def vehicle_for(name):
        return main_vehicle if name == 'User Squad' else squads[name].vehicle if name in squads else ''
    def resolve(name):
        count = squads[name].count if name in squads else 1
        return tuple(f'fm_000000000000_s{i:02}' for i in range(count))
    for index, task in enumerate(task_set.tasks):
        errors = []
        try:
            task.validate()
        except ValueError as exc:
            issues.append(f'Task {index + 1}: {exc}')
            continue
        if task.kind == 'UNSUPPORTED':
            errors.append(task.note or 'Unsupported legacy task')
        if task.kind in {'SET_OBJECTIVE', 'SET_TASK'}:
            if not task_set.objective_scenario:
                errors.append('Choose the scenario containing these objectives')
            elif objectives is not None:
                if task.objective not in objectives:
                    errors.append(f'Scenario objective is absent or ambiguous: {task.objective}')
                elif task.kind == 'SET_TASK' and task.scenario_task not in objectives[task.objective]:
                    errors.append(f'Scenario task is absent or ambiguous: {task.objective}/{task.scenario_task}')
        for name in squad_references(task):
            if name == 'User Squad': continue
            needed_squads.add(name)
            squad = squads.get(name)
            if squad is None:
                errors.append(f'Missing squad setup: {name or "(choose squad)"}')
                continue
            if not squad.ready or not squad.character:
                errors.append(f'Configure squad and enable Use This Setup: {name}')
            if not squad.from_camera and (abs(squad.z) > .001 or abs(squad.roll) > .001):
                errors.append(f'{name} spawn uses Z/roll; Reach runtime spawns support XY, yaw and pitch only')
            if task.kind != 'SPAWN_SQUAD' and name not in spawned:
                errors.append(f'Spawn {name} before using it, or enable Spawn at Start')
        if task.kind == 'SPAWN_SQUAD': spawned.add(task.target)
        if task.kind in VEHICLE_ACTOR_TASKS | VEHICLE_TARGET_TASKS:
            name = task.vehicle if task.kind in VEHICLE_ACTOR_TASKS else task.target
            if not vehicle_for(name): errors.append(f'Choose a vehicle tag for {name or "(choose squad)"}')
        if task.kind == 'SHOOT_SQUAD' and task.other in squads and squads[task.other].count != 1:
            errors.append('Shoot Squad needs one target actor')
        info = character_infos.get(task.target)
        if task.kind == 'ANIMATION' and info:
            if task.animation not in info.animations:
                errors.append(f'Animation is not in this character graph: {task.animation}')
            def graph_key(value):
                return value.replace('\\', '/').removesuffix('.model_animation_graph').casefold()
            if task.graph and graph_key(task.graph) != graph_key(info.graph):
                errors.append(f'Needs animation graph {task.graph}; choose its character or clear the graph override')
        if task.kind in POINT_TASKS:
            for name in ([task.point] + ([task.facing] if task.facing else [])):
                used.add(name)
                point = points.get(name)
                if point is None:
                    errors.append(f'Missing point: {name or "(choose point)"}')
                elif point.use_scenario:
                    pass  # Keep the loaded map's authored height, facing and pathfinding data.
                elif not point.ready:
                    errors.append(f'Set coordinates and enable Use These Coordinates for {name}')
                elif abs(point.z) > .001 or abs(point.roll) > .001:
                    errors.append(f'{name} uses Z/roll; Reach runtime points support XY, yaw and pitch only')
            if task.kind == 'GO_BY' and task.point in points and task.facing in points:
                a, b = points[task.point], points[task.facing]
                if not a.use_scenario and not b.use_scenario and math.hypot(a.x-b.x, a.y-b.y) < .001:
                    errors.append('Drive By points must have different coordinates')
        if task.kind not in {'UNSUPPORTED', 'ANIMATION', 'WAIT', 'TELEPORT_START', 'TELEPORT_DESTINATION'}:
            try:
                expressions = commands(task, 'fm_000000000000_s15', lambda _: 'fm_000000000000_p/p63', resolve)
                if protocol:
                    for expression in expressions: runtime.encode_expression(expression, protocol)
                    if task.kind in MOVEMENT_TASKS:
                        from .mantini_native import encode_start
                        runtime.encode_expression(encode_start(15, 0x7ffffffe, ' '.join(expressions)), protocol)
            except (ValueError, UnicodeError) as exc:
                errors.append(str(exc))
        issues.extend(f'Task {index + 1}: {error}' for error in errors)
    if len(used) > 64:
        issues.append('A preview supports at most 64 referenced task points')
    if len(needed_squads) > 8 or sum(squads[n].count for n in needed_squads if n in squads) > 15:
        issues.append('Use at most 8 extra squads and 16 actors including the preview')
    if task_set.loop and not any(t.kind == 'ANIMATION' or t.kind == 'WAIT' and t.ticks > 0 or t.kind in MOVEMENT_TASKS and t.wait
                                 for t in task_set.tasks[task_set.loop_start:]):
        issues.append('Add Sleep (> 0), Play Animation or a movement wait inside the loop')
    return tuple(issues)


class Job:
    """Advance from a Blender timer. A pump never waits for network I/O."""
    def __init__(self, session, spec, character_info, task_set, *, weapon_up=True):
        task_set.validate()
        if any(t.kind in MOVEMENT_TASKS for t in task_set.tasks):
            runtime.require_movement(session)
        bindings = tuple((t.objective, t.scenario_task if t.kind == 'SET_TASK' else '')
                         for t in task_set.tasks if t.kind in {'SET_OBJECTIVE', 'SET_TASK'})
        objectives = runtime.read_objectives(Path(session.project_path) / 'tags', task_set.objective_scenario) if bindings and task_set.objective_scenario else None
        issues = task_issues(task_set, character_info, session.protocol, main_vehicle=spec.vehicle, objectives=objectives)
        if issues:
            raise ValueError('\n'.join(issues[:6]) + (f'\n… and {len(issues) - 6} more' if len(issues) > 6 else ''))
        needed = {name for t in task_set.tasks for name in squad_references(t) if name != 'User Squad'}
        squads = {s.name: s for s in task_set.squads if s.name in needed}
        infos = {'User Squad': character_info}
        seat_cache = {}
        for task in task_set.tasks:
            if task.kind == 'ANIMATION':
                if task.target not in infos:
                    infos[task.target] = runtime.read_character(Path(session.project_path) / 'tags', squads[task.target].character)
                graph = runtime.tag_path(Path(session.project_path) / 'tags', infos[task.target].graph, 'model_animation_graph')
                runtime.encode_expression(f'(custom_animation (unit (ai_get_object "fm_000000000000_s15")) {runtime._tag(graph)} {runtime.quote(task.animation)} TRUE)', session.protocol)
            if task.kind in VEHICLE_ACTOR_TASKS | VEHICLE_TARGET_TASKS and task.seat:
                name = task.vehicle if task.kind in VEHICLE_ACTOR_TASKS else task.target
                vehicle = spec.vehicle if name == 'User Squad' else squads[name].vehicle
                if vehicle not in seat_cache:
                    seat_cache[vehicle] = runtime.read_vehicle_seats(Path(session.project_path) / 'tags', vehicle)
                matches = (task.seat in seat_cache[vehicle] if task.kind in {'ENTER_UNIT', 'BOARD_VEHICLE'}
                           else any(task.seat in seat for seat in seat_cache[vehicle]))
                if not matches:
                    raise ValueError(f'Vehicle {name} has no seat matching {task.seat}')
        issues = task_issues(task_set, protocol=session.protocol, main_vehicle=spec.vehicle, character_infos=infos)
        if issues: raise ValueError('\n'.join(issues[:6]))
        if spec.character.casefold() != character_info.character.casefold():
            raise ValueError('Character options do not match the preview setup')
        used = {name for task in task_set.tasks if task.kind in POINT_TASKS
                for name in (task.point, task.facing) if name}
        spec = replace(spec, extra_points=tuple((p.name, runtime.Point(p.x, p.y, p.yaw, p.pitch, scenario_reference=p.name if p.use_scenario else ''))
                                                for p in task_set.points if p.name in used), squads=tuple(s.spec() for s in squads.values()))
        self.session, self.spec, self.info, self.task_set = session, spec, character_info, task_set
        self.infos = infos
        self.owner = uuid.uuid4().hex
        self.connections = getattr(session.info(), 'connections', 0)
        self.weapon_up = weapon_up
        self.index = 0
        self.cycle = 1
        self.last_tick = None
        self.started_tick = None
        self.done = False
        self.status = 'Checking scenario objectives…' if bindings else 'Creating preview…'
        self.phase = 'OBJECTIVES' if bindings else 'CREATE'
        self.future = (runtime.check_objectives(session, bindings) if bindings
                       else runtime.start(session, 'CREATE', spec=spec, owner=self.owner))

    def _submit(self, action, phase, **kwargs):
        self.future = runtime.start(self.session, action, owner=self.owner, timeout=5, **kwargs)
        self.phase = phase

    def stop(self):
        self.done = True
        self.future.cancel()
        self.status = 'Stopping…'
        # Queued behind an in-flight CREATE: its ownership token is checked on
        # the worker, so stopping cannot erase a replacement preview.
        return runtime.start(self.session, 'STOP', owner=self.owner, timeout=5)

    def _next(self, tick):
        if self.index >= len(self.task_set.tasks):
            if not self.task_set.loop:
                if any(t.kind in MOVEMENT_TASKS for t in self.task_set.tasks):
                    self.status = 'Finishing movement…'
                    self._submit('MOVEMENTS', 'FINISH_MOVEMENTS')
                else:
                    self.done = True
                    self.status = 'Task set finished'
                return
            self.index = self.task_set.loop_start
            self.cycle += 1
            if self.task_set.reset_position:
                self._submit('RESTART', 'RESET')
                return
        task = self.task_set.tasks[self.index]
        self.status = f'{self.index + 1}/{len(self.task_set.tasks)} · {task.label} · Pass {self.cycle}'
        self.started_tick = tick
        if task.kind == 'ANIMATION':
            info = self.infos[task.target]
            self._submit('PLAY', 'ANIMATION_SENT', graph=info.graph, character=info.character,
                         animation=task.animation, reset_position=False, target=task.target)
        elif task.kind == 'WAIT':
            self._submit('SAMPLE', 'WAIT')
        elif task.kind in {'TELEPORT_START', 'TELEPORT_DESTINATION'}:
            self._submit(task.kind, 'INSTANT')
        else:
            phase = 'MOVEMENT_SENT' if task.kind in MOVEMENT_TASKS and task.wait else 'VEHICLE_SENT' if task.wait and task.kind in VEHICLE_ACTOR_TASKS else 'INSTANT'
            self._submit('TASK', phase, task=task)

    def pump(self):
        if self.done:
            return
        info = self.session.info()
        if info.state != 'connected' or getattr(info, 'connections', 0) != self.connections:
            self.future.cancel()
            self.done = True
            self.status = ('Connection changed; playlist stopped without replay. Reconnect and use Stop to cancel movement'
                           if any(t.kind in MOVEMENT_TASKS for t in self.task_set.tasks)
                           else 'Connection changed; task set stopped without replay')
            return
        if not self.future.done():
            return
        try:
            value = self.future.result()
            if self.phase == 'FAILED_CLEANUP':
                self.done = True
                self.status = self.failure_status
            elif self.phase == 'OBJECTIVES':
                self.status = 'Creating preview…'
                self._submit('CREATE', 'CREATE', spec=self.spec)
            elif self.phase == 'CREATE':
                self._submit('WEAPON_UP', 'STANCE', weapon_up=self.weapon_up)
            elif self.phase in {'STANCE', 'RESET'}:
                self._submit('SAMPLE', 'NEXT')
            elif self.phase == 'ANIMATION_SENT':
                self._submit('SAMPLE', 'ANIMATION', target=self.task_set.tasks[self.index].target)
            elif self.phase == 'VEHICLE_SENT':
                self._submit('SEATED', 'VEHICLE_WAIT', task=self.task_set.tasks[self.index])
            elif self.phase == 'MOVEMENT_SENT':
                self._submit('ARRIVAL', 'MOVEMENT_WAIT', task=self.task_set.tasks[self.index])
            elif self.phase == 'INSTANT':
                self.index += 1
                self._submit('SAMPLE', 'NEXT')
            else:
                tick, remaining = value
                if self.last_tick is not None and tick < self.last_tick:
                    raise runtime.MantiniError('Map reset or reverted; run the task set again')
                self.last_tick = tick
                if self.phase == 'NEXT':
                    self._next(tick)
                elif self.phase == 'FINISH_MOVEMENTS':
                    if remaining:
                        self.done = True
                        self.status = 'Task set finished'
                    else:
                        self._submit('MOVEMENTS', 'FINISH_MOVEMENTS')
                elif self.phase == 'MOVEMENT_WAIT':
                    task = self.task_set.tasks[self.index]
                    if remaining:
                        self.index += 1
                        self._next(tick)
                    elif tick - self.started_tick >= task.timeout_ticks:
                        raise runtime.MantiniError(f'Movement timed out: {task.label}; check points, pathfinding and the selected actor or vehicle')
                    else:
                        self._submit('ARRIVAL', 'MOVEMENT_WAIT', task=task)
                elif self.phase == 'VEHICLE_WAIT':
                    task = self.task_set.tasks[self.index]
                    if remaining:
                        self.index += 1
                        self._next(tick)
                    elif tick - self.started_tick >= task.timeout_ticks:
                        raise runtime.MantiniError(f'Timed out entering {task.vehicle}/{task.seat}; check seats and pathfinding')
                    else:
                        self._submit('SEATED', 'VEHICLE_WAIT', task=task)
                elif ((self.phase == 'WAIT' and tick - self.started_tick >= self.task_set.tasks[self.index].ticks)
                      or (self.phase == 'ANIMATION' and tick > self.started_tick and remaining <= 0)):
                    self.index += 1
                    self._next(tick)
                else:
                    self._submit('SAMPLE', self.phase, target=self.task_set.tasks[self.index].target if self.phase == 'ANIMATION' else 'User Squad')
        except Exception as exc:
            if self.phase == 'FAILED_CLEANUP':
                self.done = True
                self.status = self.failure_status + f'; movement cleanup: {exc}'
            elif any(t.kind in MOVEMENT_TASKS for t in self.task_set.tasks) and self.phase not in {'OBJECTIVES', 'CREATE'}:
                self.failure_status = f'Stopped: {exc}'
                try: self._submit('CANCEL_MOVEMENT', 'FAILED_CLEANUP')
                except Exception:
                    self.done = True
                    self.status = self.failure_status
            else:
                self.done = True
                self.status = f'Stopped: {exc}'
