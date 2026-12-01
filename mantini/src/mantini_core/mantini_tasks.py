"""Mantini task data, project presets and a polled, cancellable Reach runner.

Typed tasks and explicit custom scripts share cancellable owned command threads.
Waits use game ticks so pause and game speed behave like the original Mantini.
"""
from dataclasses import asdict, dataclass, replace
import json
import math
from pathlib import Path
import re
import uuid

from mantini_core import remote_mantini as runtime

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
    'GO_TO_VEHICLE': 'Go To Vehicle (Command Script)',
    'UNLOAD_VEHICLE': 'Unload Vehicle', 'RESERVE_VEHICLE': 'Reserve Vehicle',
    'RESERVE_SEAT': 'Reserve Vehicle Seat', 'VEHICLE_HOVER': 'Vehicle Hover',
    'VEHICLE_OPEN': 'Open Vehicle', 'VEHICLE_CLOSE': 'Close Vehicle', 'VEHICLE_BOOST': 'Vehicle Boost',
    'TELEPORT_VEHICLE': 'Teleport Vehicle', 'SEE_SQUAD': 'See Squad', 'SHOOT_SQUAD': 'Shoot Squad',
    'SET_OBJECTIVE': 'Set Scenario Objective', 'SET_TASK': 'Set Scenario Task',
    'GO_TO': 'Move to Point', 'GO_BY': 'Drive By', 'MOVE_DIRECTION': 'Move in Direction',
    'FLY_TO': 'Fly to Point', 'GO_TO_POSTURE': 'Move to Posture',
    'CHASE': 'Chase Point', 'FLY_CHASE': 'Fly After Point', 'STOP_CHASE': 'Stop Chasing',
    'GO_TO_FACE': 'Move to Point and Face', 'FLY_BY': 'Fly By', 'FLY_TO_FACE': 'Fly to Point and Face',
    'GRENADE': 'Throw Grenade', 'ACTION_POINT': 'Action at Point', 'ACTION_SQUAD': 'Action at Actor',
    'ACTION_PLAYER': 'Action at Player', 'MELEE': 'Melee Direction', 'PLAYER_MELEE': 'Player Melee',
    'SMASH': 'Smash Direction', 'PAUSE_ACTOR': 'Pause Actor', 'USE_EQUIPMENT': 'Use Equipment',
    'JUMP': 'Jump', 'JUMP_VELOCITY': 'Jump with Velocity', 'ANIMATION_LOOP': 'Loop Animation',
    'STANCE': 'Set Stance', 'SHOOT': 'Shoot On / Off', 'PLAYFIGHT': 'Playfight',
    'DEBUG_NAMES': 'Show Object Names',
    'MOVEMENT_MODE': 'Legacy Movement Mode (Reach)', 'BERSERK': 'Berserk',
    'EQUIPMENT_POINT': 'Use Equipment Facing Point', 'EQUIPMENT_PROFILE': 'Apply Starting Profile',
    'SCRIPT': 'Custom HaloScript', 'CLEANUP_EXTRAS': 'Remove Extra Squads and Vehicles',
    'UNSUPPORTED': 'Unsupported Legacy Task',
    'EQUIPMENT_TARGET': 'Deploy Equipment at Point (Reach)',
}
KINDS, LABELS = tuple(TASK_LABELS), tuple(TASK_LABELS.values())
CHASE_TASKS = frozenset({'CHASE', 'FLY_CHASE'})
MOVEMENT_TASKS = frozenset({'GO_TO', 'GO_BY', 'MOVE_DIRECTION', 'FLY_TO', 'GO_TO_POSTURE', 'GO_TO_FACE', 'FLY_BY', 'FLY_TO_FACE'}) | CHASE_TASKS
ACTION_TASKS = frozenset({'GRENADE', 'ACTION_POINT', 'ACTION_SQUAD', 'ACTION_PLAYER', 'MELEE', 'PLAYER_MELEE',
                         'SMASH', 'PAUSE_ACTOR', 'USE_EQUIPMENT', 'EQUIPMENT_POINT', 'EQUIPMENT_TARGET', 'JUMP', 'JUMP_VELOCITY', 'SCRIPT'})
THREADED_TASKS = MOVEMENT_TASKS | ACTION_TASKS | {'GO_TO_VEHICLE', 'BOARD_VEHICLE'}
ANIMATION_TASKS = frozenset({'ANIMATION', 'ANIMATION_LOOP'})
AI_ACTIONS = tuple('ai_action_' + name for name in ('berserk', 'surprise_front', 'surprise_back', 'evade_left', 'evade_right',
    'dive_forward', 'dive_back', 'dive_left', 'dive_right', 'advance', 'cheer', 'fallback', 'hold', 'point', 'posing',
    'shakefist', 'signal_attack', 'signal_move', 'taunt', 'warn', 'wave'))
POINT_TASKS = frozenset({'TELEPORT', 'AIM', 'FACE', 'LOOK', 'SHOOT_POINT', 'TELEPORT_VEHICLE', 'GO_TO', 'GO_BY',
                       'FLY_TO', 'GO_TO_POSTURE', 'GO_TO_FACE', 'FLY_BY', 'FLY_TO_FACE', 'GRENADE', 'ACTION_POINT', 'EQUIPMENT_POINT', 'EQUIPMENT_TARGET'}) | CHASE_TASKS
VEHICLE_ACTOR_TASKS = frozenset({'ENTER_VEHICLE', 'ENTER_IMMEDIATE', 'LOAD_VEHICLE', 'ENTER_UNIT', 'BOARD_VEHICLE', 'GO_TO_VEHICLE'})
VEHICLE_TARGET_TASKS = frozenset({'UNLOAD_VEHICLE', 'RESERVE_VEHICLE', 'RESERVE_SEAT', 'VEHICLE_HOVER',
                                   'VEHICLE_OPEN', 'VEHICLE_CLOSE', 'TELEPORT_VEHICLE'})
SEAT_TASKS = VEHICLE_ACTOR_TASKS | {'UNLOAD_VEHICLE', 'RESERVE_SEAT', 'EXIT_VEHICLE'}
BOOL_TASKS = frozenset({'WEAPON_UP', 'CROUCH', 'WALK', 'STOW', 'LOWER_WEAPON', 'VEHICLE_BOOST',
                        'AIM_STILL', 'INVULNERABLE', 'BRAINDEAD', 'RESERVE_VEHICLE', 'RESERVE_SEAT', 'VEHICLE_HOVER',
                        'SHOOT', 'PLAYFIGHT', 'DEBUG_NAMES', 'BERSERK'})
TEXT_TASKS = frozenset({'ACTIVITY', 'POSTURE', 'TEAM', 'PRINT', 'STANCE'})
MOVEMENT_MODES = ('default', 'patrol', 'combat', 'berserk')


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
    script: str = ''
    start_script: str = ''
    end_script: str = ''
    script_each: bool = False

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
        if self.kind in {'GO_TO_FACE', 'FLY_TO_FACE'} and not self.facing:
            raise ValueError('Choose a facing point')
        if self.kind in {'ACTION_POINT', 'ACTION_SQUAD', 'ACTION_PLAYER'} and self.value not in AI_ACTIONS:
            raise ValueError('Choose a supported AI action')
        if self.kind in {'GRENADE', 'MELEE', 'PLAYER_MELEE', 'SMASH'} and self.number != int(self.number):
            raise ValueError('Action mode must be an integer')
        if self.kind == 'GRENADE' and self.number not in (0, 1, 2):
            raise ValueError('Grenade mode must be 0 (toss), 1 (lob) or 2 (bounce)')
        if self.kind == 'MELEE' and self.number not in (0, 1, 2, 3):
            raise ValueError('Melee direction must be 0 (front), 1 (back), 2 (offhand) or 3 (tackle)')
        if self.kind in {'PLAYER_MELEE', 'SMASH'} and abs(self.number) > 32767:
            raise ValueError('Action value is outside the supported range')
        if self.kind in {'PAUSE_ACTOR', 'USE_EQUIPMENT'} and not 0 <= self.number <= 600:
            raise ValueError('Duration must be between 0 and 600 seconds')
        if self.kind in {'JUMP', 'JUMP_VELOCITY'} and abs(self.number) > 100000:
            raise ValueError('Jump velocity must be within 100000')
        if self.kind == 'STANCE' and not self.value:
            raise ValueError('Enter a stance supported by the unit')
        if self.kind == 'MOVEMENT_MODE' and self.value not in MOVEMENT_MODES:
            raise ValueError('Reach compatibility supports default, patrol, combat and berserk; other legacy movement modes have no equivalent')
        if self.kind == 'EQUIPMENT_POINT' and not 0 < self.number <= 600:
            raise ValueError('Equipment duration must be greater than 0 and at most 600 seconds')
        if self.kind == 'EQUIPMENT_TARGET' and not 0 <= self.number <= 600:
            raise ValueError('Equipment activation must be 0 (five seconds) to 600 seconds')
        if self.kind == 'EQUIPMENT_PROFILE' and not self.value:
            raise ValueError('Enter a starting profile from the loaded scenario')
        if self.kind in {'GO_TO', 'GO_BY'} and self.value:
            try: throttle = float(self.value)
            except ValueError: raise ValueError('Near-goal throttle must be a number or empty') from None
            if not math.isfinite(throttle) or not 0 <= throttle <= 100000:
                raise ValueError('Near-goal throttle must be finite and non-negative')
        if type(self.script_each) is not bool: raise ValueError('Invalid script actor scope')
        from mantini_core import mantini_scripts
        for source in (self.script, self.start_script, self.end_script):
            mantini_scripts.references(source)
        if self.kind == 'SCRIPT' and not mantini_scripts.parse(self.script): raise ValueError('Enter a custom script')

    @property
    def label(self):
        if self.kind in ANIMATION_TASKS:
            return ('Loop ' if self.kind == 'ANIMATION_LOOP' else 'Play ') + (self.animation or '(choose animation)')
        if self.kind == 'WAIT':
            return f'Sleep {self.ticks} ticks'
        if self.kind == 'WEAPON_UP':
            return 'Weapon Up' if self.enabled else 'Weapon Down'
        if self.kind == 'UNSUPPORTED':
            return self.note or 'Unsupported legacy task'
        if self.kind == 'SCRIPT': return self.note or 'Custom HaloScript'
        if self.kind == 'MOVEMENT_MODE': return f'Legacy movement: {self.value} (Reach compatibility)'
        label = TASK_LABELS[self.kind]
        if self.kind in VEHICLE_ACTOR_TASKS:
            return f'{label}: {self.target} → {self.vehicle}/{self.seat or "any seat"}'
        if self.kind == 'SPAWN_SQUAD': return f'{label}: {self.target}'
        if self.kind in {'SET_OBJECTIVE', 'SET_TASK'}:
            return f'{self.target}: {label} {self.objective}' + (f'/{self.scenario_task}' if self.kind == 'SET_TASK' else '')
        if self.kind in {'SEE_SQUAD', 'SHOOT_SQUAD', 'ACTION_SQUAD'}: return f'{self.target}: {label} {self.other}'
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
    from_camera: bool = False
    use_xyz: bool = False
    space: str = 'WORLD'
    object_name: str = ''
    marker: str = ''
    actor_index: int = 1
    follow: bool = False

    def validate(self):
        from mantini_core.mantini_pose import validate
        validate(self.space, self.object_name, self.from_camera, self.use_scenario, marker=self.marker, actor_index=self.actor_index, follow=self.follow)
        if not isinstance(self.name, str) or not self.name or len(self.name) > 512:
            raise ValueError('Point needs a name of 1 to 512 characters')
        if any(type(value) is not bool for value in (self.ready, self.use_scenario, self.from_camera, self.use_xyz)):
            raise ValueError('Invalid point readiness')
        if self.use_scenario and self.from_camera:
            raise ValueError('Choose either a map point or a camera capture')
        if self.use_scenario:
            runtime.quote(self.name)
            if '/' not in self.name:
                raise ValueError('A map point needs a point-set/name reference')
        for key in ('x', 'y', 'z', 'yaw', 'pitch', 'roll'):
            value = getattr(self, key)
            if type(value) not in (int, float) or not math.isfinite(value) or abs(value) > 100000:
                raise ValueError(f'Invalid point {key}: {self.name}')


USER_SQUAD_COPIES = frozenset(f'User Squad {i}' for i in range(2, 8))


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
    use_xyz: bool = False
    space: str = 'WORLD'
    object_name: str = ''
    marker: str = ''
    actor_index: int = 1
    follow: bool = False
    inherit_user: bool = False

    def validate(self):
        from mantini_core.mantini_pose import validate
        validate(self.space, self.object_name, self.from_camera, marker=self.marker, actor_index=self.actor_index, follow=self.follow)
        NamedPoint(self.name, self.x, self.y, self.z, self.yaw, self.pitch, self.roll, self.ready).validate()
        if self.name == 'User Squad': raise ValueError('User Squad is reserved for the main preview')
        if type(self.count) is not int or not 1 <= self.count <= 8:
            raise ValueError('Squad count must be between 1 and 8')
        if self.vehicle and self.count != 1: raise ValueError('Use one vehicle per named squad')
        if self.team not in runtime.TEAMS: raise ValueError('Unknown squad team')
        if any(type(v) is not bool for v in (self.from_camera, self.auto_spawn, self.use_xyz, self.inherit_user)):
            raise ValueError('Invalid squad spawn options')
        if self.inherit_user and self.name not in USER_SQUAD_COPIES:
            raise ValueError('Only User Squad 2 through User Squad 7 can inherit the User Squad setup')
        for value in (self.character, self.weapon, self.secondary_weapon, self.variant, self.vehicle, self.vehicle_variant):
            if not isinstance(value, str) or len(value) > 512: raise ValueError('Invalid squad tag or variant')

    def bind(self, preview):
        """Bonobo's numbered user squads copy the current main setup at run time."""
        if not self.inherit_user: return self
        point = preview.origin
        return replace(self, inherit_user=False,
            **{key: getattr(preview, key) for key in ('character', 'weapon', 'secondary_weapon',
                'variant', 'team', 'vehicle', 'vehicle_variant', 'count')},
            **{key: getattr(point, key) for key in ('x', 'y', 'z', 'yaw', 'pitch', 'roll',
                'from_camera', 'use_xyz', 'space', 'object_name', 'marker', 'actor_index', 'follow')})

    def spec(self):
        if self.inherit_user: raise ValueError('Bind inherited squads to User Squad before spawning')
        return runtime.SquadSpec(self.name, self.character, self.weapon, self.secondary_weapon, self.variant,
            self.team, self.vehicle, self.vehicle_variant, runtime.Point(self.x, self.y, self.yaw, self.pitch, self.from_camera, z=self.z, use_xyz=self.use_xyz, roll=self.roll, space=self.space, object_name=self.object_name, marker=self.marker, actor_index=self.actor_index, follow=self.follow),
            self.count, self.auto_spawn)


def squad_references(task):
    from mantini_core.mantini_scripts import references
    names = [] if task.kind in {'WAIT', 'PRINT', 'UNSUPPORTED', 'CLEANUP_EXTRAS'} else [task.target]
    for source in (task.script if task.kind == 'SCRIPT' else '', task.start_script, task.end_script):
        refs = references(source)
        names.extend(sorted(refs['squads'] | refs['vehicles']))
    if task.kind in VEHICLE_ACTOR_TASKS: names.append(task.vehicle)
    if task.kind in {'SEE_SQUAD', 'SHOOT_SQUAD', 'ACTION_SQUAD'}: names.append(task.other)
    return tuple(names)


def point_references(task):
    from mantini_core.mantini_scripts import references
    names = {name for name in (task.point, task.facing) if name} if task.kind in POINT_TASKS else set()
    for source in (task.script if task.kind == 'SCRIPT' else '', task.start_script, task.end_script):
        names.update(references(source)['points'])
    return tuple(sorted(names))


def referenced_squads(item, extra_points=()):
    from mantini_core.mantini_pose import preview_reference
    names = {name for t in item.tasks for name in squad_references(t) if name and name != 'User Squad'}
    used = {name for t in item.tasks for name in point_references(t)}
    names.update(preview_reference(p) for p in (*extra_points, *(p for p in item.points if p.name in used)))
    names.difference_update(('', 'User Squad'))
    definitions = {s.name:s for s in item.squads}
    while True:
        parents = {preview_reference(definitions[n]) for n in names if n in definitions} - {'', 'User Squad'}
        if parents <= names: return names
        names.update(parents)


def execution_plan(item, *, repeating=False):
    """Mantini2 runs all start hooks, then tasks, then all end hooks per pass."""
    from mantini_core import mantini_scripts as scripts
    starts, body, ends = [], [], []
    def append_script(destination, source, task, label):
        for node in scripts.statements(source):
            text = scripts.serialize(node)
            converted = scripts.typed(node, task.target)
            if converted is not None: converted = replace(converted, timeout_ticks=task.timeout_ticks)
            each = task.script_each or scripts.per_actor(text)
            if converted is not None and converted.kind == 'PRINT':
                converted = replace(converted, target=task.target if each else 'User Squad', script_each=each)
            destination.append(converted if converted is not None else Task('SCRIPT', script=text,
                target=task.target if each else 'User Squad', script_each=each, wait=True,
                timeout_ticks=task.timeout_ticks, note=label))
    for index, task in enumerate(item.tasks):
        append_script(starts, task.start_script, task, f'Start script · Task {index + 1}')
        append_script(ends, task.end_script, task, f'End script · Task {index + 1}')
        if repeating and index < item.loop_start: continue
        if task.kind == 'SCRIPT': append_script(body, task.script, task, task.note or f'Custom script · Task {index + 1}')
        else: body.append(replace(task, start_script='', end_script=''))
    if len(starts) + len(body) + len(ends) > MAX_TASKS:
        raise ValueError(f'Expanded tasks and script expressions exceed {MAX_TASKS}')
    return replace(item, tasks=tuple(starts + body + ends), loop_start=0)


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
    repeat_count: int = 0
    respawn_each_pass: bool = False
    restart_on_death: bool = False
    main_count: int = 1

    def validate(self):
        if type(self.main_count) is not int or not 1 <= self.main_count <= 8:
            raise ValueError('User Squad needs between 1 and 8 actors')
        if not isinstance(self.name, str) or not self.name.strip() or len(self.name) > 100:
            raise ValueError('Task set needs a name of 1 to 100 characters')
        if not isinstance(self.category, str) or len(self.category) > 100:
            raise ValueError('Category is too long')
        if type(self.loop) is not bool or type(self.reset_position) is not bool:
            raise ValueError('Invalid playback options')
        if type(self.repeat_count) is not int or not 0 <= self.repeat_count <= 100000:
            raise ValueError('Pass count must be 0 (unlimited) to 100000')
        if type(self.respawn_each_pass) is not bool or type(self.restart_on_death) is not bool:
            raise ValueError('Invalid respawn options')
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
    from mantini_core.mantini_exchange import catalog as xml_catalog
    base = Path(project).resolve() / 'user/all/mantini'
    paths = list((base / 'foundry').glob('*.json'))
    paths += list((base / 'sets').glob('*.xml'))
    entries, _ = xml_catalog(project, 'TASKS')
    paths += [entry.path for entry in entries]
    return sorted((p for p in paths if p.is_file() and not p.is_symlink()), key=lambda p: (p.stem.casefold(), str(p)))


def read(path):
    path = Path(path)
    with path.open('rb') as stream:
        data = stream.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES:
        raise ValueError('Task set is larger than 1 MiB')
    if path.suffix.lower() == '.xml':
        from mantini_core.mantini_legacy import read_legacy
        result = read_legacy(path, data)
    else:
        doc = json.loads(data)
        if (not isinstance(doc, dict) or doc.get('format') != 'foundry-mantini'
                or type(doc.get('version')) is not int or doc.get('version') not in (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12)):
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
                             tuple(Squad(**s) for s in doc.get('squads', [])), doc.get('objective_scenario', ''),
                             doc.get('repeat_count', 0), doc.get('respawn_each_pass', False), doc.get('restart_on_death', False),
                             doc.get('main_count', 1))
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
    payload = dict(format='foundry-mantini', version=12, name=task_set.name,
                   category=task_set.category, loop=task_set.loop, reset_position=task_set.reset_position,
                   tasks=[asdict(task) for task in task_set.tasks], loop_start=task_set.loop_start,
                   points=[asdict(point) for point in task_set.points], scenario=task_set.scenario,
                   description=task_set.description, character_filter=task_set.character_filter,
                   import_notes=task_set.import_notes, legacy_map_xml=task_set.legacy_map_xml,
                   legacy_squads=task_set.legacy_squads, squads=[asdict(s) for s in task_set.squads],
                   objective_scenario=task_set.objective_scenario, repeat_count=task_set.repeat_count,
                   respawn_each_pass=task_set.respawn_each_pass, restart_on_death=task_set.restart_on_death,
                   main_count=task_set.main_count)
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
    from mantini_core.mantini_commands import commands
    try:
        repeated = execution_plan(task_set, repeating=True)
        task_set = execution_plan(task_set)
    except (ValueError, KeyError) as exc: return (str(exc),)
    points = {p.name: p for p in task_set.points}
    issues = []
    used = set()
    squads = {s.name: s for s in task_set.squads}
    needed_squads = referenced_squads(task_set)
    for name in sorted(needed_squads):
        if name not in squads or not squads[name].ready or not (squads[name].character or squads[name].inherit_user):
            issues.append(f'Configure referenced squad: {name}')
    spawned = {'User Squad'} | {s.name for s in task_set.squads if s.auto_spawn}
    character_infos = dict(character_infos or {})
    if character_info: character_infos['User Squad'] = character_info
    def uses_main(name):
        return name == 'User Squad' or name in squads and squads[name].inherit_user
    def vehicle_for(name):
        return main_vehicle if uses_main(name) else squads[name].vehicle if name in squads else ''
    def resolve(name):
        count = task_set.main_count if uses_main(name) else squads[name].count if name in squads else 1
        return tuple(f'fm_000000000000_s{i:02}' for i in range(count))
    def resolve_vehicle(name):
        if not vehicle_for(name): raise ValueError(f'Choose a vehicle tag for {name}')
        return '(ai_vehicle_get_from_spawn_point "fm_000000000000_s00/origin")'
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
            if not squad.ready or not (squad.character or squad.inherit_user):
                errors.append(f'Configure squad and enable Use This Setup: {name}')
            if task.kind != 'SPAWN_SQUAD' and name not in spawned:
                errors.append(f'Spawn {name} before using it, or enable Spawn at Start')
        if task.kind == 'SPAWN_SQUAD': spawned.add(task.target)
        if task.kind == 'CLEANUP_EXTRAS': spawned = {'User Squad'}
        if task.kind == 'SCRIPT':
            from mantini_core.mantini_scripts import references
            refs = references(task.script)
            for name in refs['squads']:
                if len(resolve(name)) != 1: errors.append(f'Script binding needs one actor: {name}')
            for name in refs['vehicles']:
                if not vehicle_for(name): errors.append(f'Choose a vehicle tag for {name}')
        if task.kind in VEHICLE_ACTOR_TASKS | VEHICLE_TARGET_TASKS:
            name = task.vehicle if task.kind in VEHICLE_ACTOR_TASKS else task.target
            if not vehicle_for(name): errors.append(f'Choose a vehicle tag for {name or "(choose squad)"}')
        if task.kind in {'SHOOT_SQUAD', 'ACTION_SQUAD'} and len(resolve(task.other)) != 1:
            errors.append('Choose a squad with one actor as the target')
        info = character_infos.get('User Squad' if uses_main(task.target) else task.target)
        if task.kind in ANIMATION_TASKS and info:
            if task.animation not in info.animations:
                errors.append(f'Animation is not in this character graph: {task.animation}')
            def graph_key(value):
                return value.replace('\\', '/').removesuffix('.model_animation_graph').casefold()
            if task.graph and graph_key(task.graph) != graph_key(info.graph):
                errors.append(f'Needs animation graph {task.graph}; choose its character or clear the graph override')
        if task.kind in POINT_TASKS or task.kind == 'SCRIPT':
            for name in point_references(task) or ('',):
                if task.kind == 'SCRIPT' and not name: continue
                used.add(name)
                point = points.get(name)
                if point is None:
                    errors.append(f'Missing point: {name or "(choose point)"}')
                elif point.use_scenario or point.from_camera:
                    pass  # Keep the loaded map's authored height, facing and pathfinding data.
                elif not point.ready:
                    errors.append(f'Set coordinates and enable Use These Coordinates for {name}')
                if point is not None and point.space in {'ACTOR','VEHICLE'}:
                    if point.object_name not in spawned: errors.append(f'Spawn the reference squad before using {name}: {point.object_name}')
                    count = len(resolve(point.object_name)) if point.object_name == 'User Squad' or point.object_name in squads else 0
                    if point.space == 'ACTOR' and point.actor_index > count: errors.append(f'Reference actor {point.actor_index} is absent: {point.object_name}')
                    if point.space == 'VEHICLE' and not vehicle_for(point.object_name): errors.append(f'Reference squad has no vehicle: {point.object_name}')
                if point is not None and point.follow and task.kind == 'TELEPORT' and task.facing:
                    errors.append('Continuous following uses the point orientation; clear Facing Point')
                if point is not None and task.kind in CHASE_TASKS:
                    if point.space == 'WORLD': errors.append('Chasing needs an object-relative point')
                    if point.space in {'ACTOR', 'VEHICLE'} and point.object_name == task.target:
                        errors.append('Choose a different squad as the chase reference')
            if task.kind == 'GO_BY' and task.point in points and task.facing in points:
                a, b = points[task.point], points[task.facing]
                if (a.space, a.object_name, a.actor_index, a.marker) == (b.space, b.object_name, b.actor_index, b.marker) and not any((a.use_scenario, b.use_scenario, a.from_camera, b.from_camera)) and math.dist((a.x,a.y,a.z), (b.x,b.y,b.z)) < .001:
                    errors.append('Drive By points must have different coordinates')
        if task.kind not in {'UNSUPPORTED', 'ANIMATION', 'ANIMATION_LOOP', 'WAIT', 'TELEPORT_START', 'TELEPORT_DESTINATION', 'CLEANUP_EXTRAS'}:
            try:
                expressions = commands(task, 'fm_000000000000_s15', lambda _: 'fm_000000000000_p/p63', resolve, resolve_vehicle)
                if protocol:
                    for expression in expressions: runtime.encode_expression(expression, protocol)
                    if task.kind in THREADED_TASKS:
                        from mantini_core.mantini_native import encode_start
                        runtime.encode_expression(encode_start(15, 0x7ffffffe, ' '.join(expressions)), protocol)
            except (ValueError, UnicodeError) as exc:
                errors.append(str(exc))
        issues.extend(f'Task {index + 1}: {error}' for error in errors)
    if len(used) > 64:
        issues.append('A preview supports at most 64 referenced task points')
    if len(needed_squads) > 15 or task_set.main_count + sum(len(resolve(n)) for n in needed_squads if n in squads) > 16:
        issues.append('Use at most 16 actors across User Squad and the extra squads')
    if task_set.loop and not any(t.kind == 'ANIMATION' or t.kind == 'WAIT' and t.ticks > 0 or t.kind in THREADED_TASKS and t.wait
                                 for t in repeated.tasks):
        issues.append('Add Sleep (> 0), Play Animation or a movement wait inside the loop')
    return tuple(issues)


class Job:
    """Advance from a Blender timer. A pump never waits for network I/O."""
    def __init__(self, session, spec, character_info, task_set, *, weapon_up=True, start=True):
        task_set.validate()
        spec = replace(spec, count=task_set.main_count)
        task_set = replace(task_set, squads=tuple(s.bind(spec) for s in task_set.squads))
        full_plan = execution_plan(task_set)
        repeat_plan = execution_plan(task_set, repeating=True)
        full_plan.validate()
        repeat_plan.validate()
        if task_set.loop and not any(t.kind == 'ANIMATION' or t.kind == 'WAIT' and t.ticks > 0 or t.kind in THREADED_TASKS and t.wait for t in repeat_plan.tasks):
            raise ValueError('Add Sleep (> 0), Play Animation or a movement/script wait inside the repeated part of the set')
        task_set = full_plan
        spec = replace(spec, count=task_set.main_count)
        if any(t.kind in THREADED_TASKS for t in task_set.tasks):
            runtime.require_movement(session)
        bindings = tuple((t.objective, t.scenario_task if t.kind == 'SET_TASK' else '')
                         for t in task_set.tasks if t.kind in {'SET_OBJECTIVE', 'SET_TASK'})
        objectives = runtime.read_objectives(Path(session.project_path) / 'tags', task_set.objective_scenario) if bindings and task_set.objective_scenario else None
        issues = task_issues(task_set, character_info, session.protocol, main_vehicle=spec.vehicle, objectives=objectives)
        if issues:
            raise ValueError('\n'.join(issues[:6]) + (f'\n… and {len(issues) - 6} more' if len(issues) > 6 else ''))
        needed = referenced_squads(task_set, (spec.origin, spec.destination))
        squads = {s.name: s for s in task_set.squads if s.name in needed}
        for name in needed:
            if name not in squads or not squads[name].ready or not squads[name].character:
                raise ValueError(f'Configure referenced squad: {name}')
        infos = {'User Squad': character_info}
        seat_cache = {}
        for task in task_set.tasks:
            if task.kind in ANIMATION_TASKS:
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
                if task.kind == 'BOARD_VEHICLE' and task.value and task.value not in seat_cache[vehicle]:
                    raise ValueError(f'Vehicle {name} has no boarding seat {task.value}')
        issues = task_issues(task_set, protocol=session.protocol, main_vehicle=spec.vehicle, character_infos=infos)
        if issues: raise ValueError('\n'.join(issues[:6]))
        if spec.character.casefold() != character_info.character.casefold():
            raise ValueError('Character options do not match the preview setup')
        used = {name for task in task_set.tasks for name in point_references(task)}
        spec = replace(spec, extra_points=tuple((p.name, runtime.Point(p.x, p.y, p.yaw, p.pitch, p.from_camera, scenario_reference=p.name if p.use_scenario else '', z=p.z, use_xyz=p.use_xyz, roll=p.roll, space=p.space, object_name=p.object_name, marker=p.marker, actor_index=p.actor_index, follow=p.follow))
                                                for p in task_set.points if p.name in used), squads=tuple(s.spec() for s in squads.values()))
        self.session, self.spec, self.info, self.task_set = session, spec, character_info, task_set
        self.full_plan, self.repeat_plan = full_plan, repeat_plan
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
        self.bindings = bindings
        self.future = None
        if start:
            self.start()

    def start(self):
        """Start a fully validated job once; deferred construction allocates nothing."""
        if self.future is not None or self.done:
            raise ValueError('This job has already started or stopped')
        self.future = (runtime.check_objectives(self.session, self.bindings) if self.bindings
                       else runtime.start(self.session, 'CREATE', spec=self.spec, owner=self.owner))

    def _submit(self, action, phase, **kwargs):
        self.pending_action = action, phase, kwargs
        self.future = runtime.start(self.session, action, owner=self.owner, timeout=5, **kwargs)
        self.phase = phase

    def stop(self, *, remove=True):
        self.done = True
        self.future.cancel()
        self.status = 'Stopping…'
        # Queued behind an in-flight CREATE: its ownership token is checked on
        # the worker, so stopping cannot erase a replacement preview.
        return runtime.start(self.session, 'STOP' if remove else 'CANCEL_MOVEMENT', owner=self.owner, timeout=5)

    def _next(self, tick, *, script_ready=False):
        if self.index >= len(self.task_set.tasks):
            if not self.task_set.loop or self.task_set.repeat_count and self.cycle >= self.task_set.repeat_count:
                if any(t.kind in THREADED_TASKS for t in self.task_set.tasks):
                    self.status = 'Finishing movement…'
                    self._submit('MOVEMENTS', 'FINISH_MOVEMENTS')
                else:
                    self.done = True
                    self.status = 'Task set finished'
                return
            self.task_set = self.repeat_plan
            self.index = 0
            self.cycle += 1
            if self.task_set.respawn_each_pass:
                self.task_set = self.full_plan
                self.index = 0  # Reapply setup and explicit spawn tasks for the new actors.
                self._submit('CREATE', 'CREATE', spec=self.spec)
                return
            if self.task_set.reset_position:
                self._submit('RESTART', 'RESET')
                return
        task = self.task_set.tasks[self.index]
        if task.kind == 'SCRIPT' and not script_ready:
            self.status = 'Waiting for pending movement before custom script…'
            self._submit('MOVEMENTS', 'SCRIPT_DRAIN')
            return
        self.status = f'{self.index + 1}/{len(self.task_set.tasks)} · {task.label} · Pass {self.cycle}'
        self.started_tick = tick
        if task.kind in ANIMATION_TASKS:
            info = self.infos[task.target]
            self._submit('PLAY_LOOP' if task.kind == 'ANIMATION_LOOP' else 'PLAY', 'INSTANT' if task.kind == 'ANIMATION_LOOP' else 'ANIMATION_SENT', graph=info.graph, character=info.character,
                         animation=task.animation, reset_position=False, target=task.target)
        elif task.kind == 'WAIT':
            self._submit('SAMPLE', 'WAIT')
        elif task.kind in {'TELEPORT_START', 'TELEPORT_DESTINATION'}:
            self._submit(task.kind, 'INSTANT')
        else:
            phase = 'MOVEMENT_SENT' if task.kind in THREADED_TASKS and task.wait else 'VEHICLE_SENT' if task.wait and task.kind in VEHICLE_ACTOR_TASKS else 'INSTANT'
            self._submit('TASK', phase, task=task)

    def pump(self):
        if self.done:
            return
        info = self.session.info()
        if info.state != 'connected' or getattr(info, 'connections', 0) != self.connections:
            self.future.cancel()
            self.done = True
            self.status = ('Connection changed; playlist stopped without replay. Reconnect and use Stop to cancel movement'
                           if any(t.kind in THREADED_TASKS for t in self.task_set.tasks)
                           else 'Connection changed; task set stopped without replay')
            return
        if not self.future.done():
            return
        try:
            value = self.future.result()
            if self.phase == 'RECOVER_CHECK':
                if value:
                    self._failed(self.failure_status)
                else:
                    self.task_set = self.full_plan
                    self.index = 0
                    self.last_tick = self.started_tick = None
                    self.status = 'Actor died; respawning and restarting tasks…'
                    self._submit('CREATE', 'CREATE', spec=self.spec)
            elif self.phase == 'FAILED_CLEANUP':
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
                elif self.phase == 'SCRIPT_DRAIN':
                    if remaining: self._next(tick, script_ready=True)
                    else: self._submit('MOVEMENTS', 'SCRIPT_DRAIN')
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
                        if task.kind in {'GO_TO_VEHICLE', 'BOARD_VEHICLE'}:
                            raise runtime.MantiniError(f'Timed out entering {task.vehicle}/{task.seat}; check occupants, seat restrictions, boarding animations and pathfinding')
                        if task.kind in {'USE_EQUIPMENT', 'EQUIPMENT_POINT', 'EQUIPMENT_TARGET'}:
                            raise runtime.MantiniError(f'Equipment timed out for {task.target}; check recharge, charges and activation animations, or increase Timeout')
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
            if isinstance(exc, runtime.FollowerRecoveryPending) and hasattr(self, 'pending_action'):
                self.status = str(exc)
                action, phase, kwargs = self.pending_action
                self._submit(action, phase, **kwargs)
            elif self.phase == 'FAILED_CLEANUP':
                self.done = True
                self.status = self.failure_status + f'; movement cleanup: {exc}'
            elif self.task_set.restart_on_death and self.phase not in {'CREATE', 'OBJECTIVES', 'RECOVER_CHECK'}:
                self.failure_status = f'Stopped: {exc}'
                try: self._submit('LIVING', 'RECOVER_CHECK')
                except Exception: self._failed(self.failure_status)
            else:
                self._failed(f'Stopped: {exc}')

    def _failed(self, status):
        self.failure_status = status
        if any(t.kind in THREADED_TASKS for t in self.task_set.tasks) and self.phase not in {'OBJECTIVES', 'CREATE'}:
            try:
                self._submit('CANCEL_MOVEMENT', 'FAILED_CLEANUP')
                return
            except Exception: pass
        self.done, self.status = True, status
