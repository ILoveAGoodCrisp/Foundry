"""Typed Reach actor operations. Preset scripts never become executable code."""
from .reach_model import quote

# These Reach functions address squad definitions or their actor lists.
# Boarding can migrate actors; restore owned groups before sending them.
SQUAD_TASKS = frozenset({'TEAM', 'WEAPON_UP', 'INVULNERABLE', 'BRAINDEAD',
    'ENTER_VEHICLE', 'ENTER_IMMEDIATE', 'LOAD_VEHICLE', 'EXIT_VEHICLE',
    'SEE_SQUAD', 'ACTIVITY', 'ACTIVITY_STOP', 'SET_OBJECTIVE', 'SET_TASK'})


def commands(task, squad, point, resolve=None, resolve_vehicle=None, actor_object=None, resolve_objects=None):
    """Return short expressions, with all names resolved to the owned preview."""
    obj = actor_object if actor_object is not None else f'(ai_get_object {quote(squad)})'
    unit = f'(unit {obj})'
    actor = f'(object_get_ai {obj})'
    q = quote(squad)
    enabled = 'TRUE' if task.enabled else 'FALSE'
    kind = task.kind
    if kind in {'SET_OBJECTIVE', 'SET_TASK'}:
        if not task.objective: raise ValueError('Choose a scenario objective')
        if kind == 'SET_TASK':
            if not task.scenario_task: raise ValueError('Choose a scenario task')
            return (f'(ai_set_task {q} {quote(task.objective)} {quote(task.scenario_task)})',)
        return (f'(ai_set_objective {q} {quote(task.objective)})',)
    def names(alias):
        if resolve is not None: return resolve(alias)
        if alias == 'User Squad': return (squad,)
        raise ValueError(f'This task needs another squad: {alias}')
    def vehicle(alias):
        if resolve_vehicle is not None: return resolve_vehicle(alias)
        group = names(alias)
        if len(group) != 1: raise ValueError('Choose a single vehicle squad')
        return f'(ai_vehicle_get_from_spawn_point {quote(group[0] + "/origin")})'
    def objects(alias):
        if resolve_objects is not None: return resolve_objects(alias)
        return tuple(f'(ai_get_object {quote(name)})' for name in names(alias))
    if kind == 'SPAWN_SQUAD':
        return ()  # Owned creation/respawn is handled by the runtime.
    if kind in {'GO_TO', 'GO_BY', 'MOVE_DIRECTION', 'FLY_TO', 'GO_TO_POSTURE'}:
        if kind == 'MOVE_DIRECTION':
            move = f'(cs_move_in_direction {actor} TRUE {task.direction:.9g} {task.distance:.9g} {task.facing_angle:.9g})'
        elif kind == 'GO_BY':
            move = f'(cs_go_by {actor} TRUE {quote(point(task.point))} {quote(point(task.facing))})'
        elif kind == 'GO_TO_POSTURE':
            # Reach TagTest's combined go-to/posture order can stall even at
            # valid ground points. Keep both operations in the same yielding
            # thread: finish travel before requesting the posture entry.
            move = (f'(cs_go_to {actor} TRUE {quote(point(task.point))}) '
                    f'(cs_posture_set {actor} {quote(task.value)} FALSE)')
        else:
            function = 'cs_fly_to' if kind == 'FLY_TO' else 'cs_go_to'
            tolerance = f' {task.tolerance:.9g}' if kind == 'FLY_TO' else ''
            move = f'({function} {actor} TRUE {quote(point(task.point))}{tolerance})'
        return (f'(unit_stop_custom_animation {unit})',
                f'(cs_enable_pathfinding_failsafe {actor} TRUE)', move)
    if kind in {'ENTER_VEHICLE', 'ENTER_IMMEDIATE', 'LOAD_VEHICLE', 'ENTER_UNIT'}:
        veh, seat = vehicle(task.vehicle), quote(task.seat)
        if kind == 'LOAD_VEHICLE': return (f'(vehicle_load_magic {veh} {seat} (ai_actors {q}))',)
        if kind == 'ENTER_UNIT': return (f'(unit_enter_vehicle {unit} {veh} {seat})',)
        function = 'ai_vehicle_enter' if kind == 'ENTER_VEHICLE' else 'ai_vehicle_enter_immediate'
        return (f'({function} {q} (unit {veh}) {seat})',)
    if kind == 'BOARD_VEHICLE':
        return (f'(unit_board_vehicle {unit} {quote(task.seat)})',)
    if kind in {'UNLOAD_VEHICLE', 'RESERVE_VEHICLE', 'RESERVE_SEAT', 'VEHICLE_HOVER', 'VEHICLE_OPEN', 'VEHICLE_CLOSE', 'TELEPORT_VEHICLE'}:
        veh = vehicle(task.target)
        if kind == 'UNLOAD_VEHICLE': return (f'(vehicle_unload {veh} {quote(task.seat)})',)
        if kind == 'RESERVE_VEHICLE': return (f'(ai_vehicle_reserve {veh} {enabled})',)
        if kind == 'RESERVE_SEAT': return (f'(ai_vehicle_reserve_seat {veh} {quote(task.seat)} {enabled})',)
        if kind == 'VEHICLE_HOVER': return (f'(vehicle_hover {veh} {enabled})',)
        if kind == 'TELEPORT_VEHICLE': return (f'(object_teleport_to_ai_point {veh} {quote(point(task.point))})',)
        function = 'unit_open' if kind == 'VEHICLE_OPEN' else 'unit_close'
        return (f'({function} (unit {veh}))',)
    if kind == 'SEE_SQUAD':
        return tuple(f'(ai_magically_see {q} {quote(name)})' for name in names(task.other))
    if kind == 'SHOOT_SQUAD':
        targets = objects(task.other)
        if len(targets) != 1: raise ValueError('Shoot Squad needs one target actor')
        return (f'(cs_shoot {actor} TRUE {targets[0]})',)
    if kind in {'AIM', 'FACE', 'LOOK', 'SHOOT_POINT'}:
        function = {'AIM': 'cs_aim', 'FACE': 'cs_face', 'LOOK': 'cs_look', 'SHOOT_POINT': 'cs_shoot_point'}[kind]
        return (f'({function} {actor} TRUE {quote(point(task.point))})',)
    if kind == 'TELEPORT':
        stop = f'(unit_stop_custom_animation {unit})'
        if task.facing:
            return stop, f'(cs_teleport {actor} {quote(point(task.point))} {quote(point(task.facing))})'
        return stop, f'(object_teleport_to_ai_point {obj} {quote(point(task.point))})'
    if kind in {'STOP_AIM', 'STOP_FACE', 'STOP_LOOK'}:
        function = {'STOP_AIM': 'cs_aim_player', 'STOP_FACE': 'cs_face_player', 'STOP_LOOK': 'cs_look_player'}[kind]
        return (f'({function} {actor} FALSE)',)
    if kind == 'STOP_SHOOT':
        return f'(cs_shoot {actor} FALSE)', f'(cs_aim_player {actor} FALSE)'
    if kind == 'FACE_PLAYER':
        return (f'(cs_face_player {actor} TRUE)',)
    if kind in {'CROUCH', 'WALK', 'STOW', 'LOWER_WEAPON', 'VEHICLE_BOOST'}:
        function = {'CROUCH': 'cs_crouch', 'WALK': 'cs_walk', 'STOW': 'cs_stow', 'LOWER_WEAPON': 'cs_lower_weapon',
                    'VEHICLE_BOOST': 'cs_vehicle_boost'}[kind]
        return (f'({function} {actor} {enabled})',)
    if kind in {'WEAPON_UP', 'INVULNERABLE', 'BRAINDEAD'}:
        function = {'WEAPON_UP': 'ai_set_weapon_up', 'INVULNERABLE': 'ai_cannot_die', 'BRAINDEAD': 'ai_braindead'}[kind]
        return (f'({function} {q} {enabled})',)
    if kind == 'AIM_STILL':
        return (f'(unit_aim_without_turning {unit} {enabled})',)
    if kind == 'RELOAD':
        return (f'(unit_force_reload {unit})',)
    if kind == 'ACTIVITY':
        if not task.value: raise ValueError('Choose an activity')
        return (f'(ai_activity_set {q} {quote(task.value)})',)
    if kind == 'ACTIVITY_STOP':
        return (f'(ai_activity_abort {q})',)
    if kind == 'POSTURE':
        if not task.value: raise ValueError('Choose a posture')
        return (f'(cs_posture_set {actor} {quote(task.value)} FALSE)',)
    if kind == 'POSTURE_EXIT':
        return (f'(cs_posture_exit {actor})',)
    if kind == 'COMBAT_STATUS':
        return (f'(cs_force_combat_status {actor} {int(task.number)})',)
    if kind == 'TEAM':
        return (f'(ai_set_team {q} {task.value})',)
    if kind == 'SHIELD':
        return f'(object_set_shield_stun_infinite {obj})', f'(object_set_shield {obj} {task.number:.9g})'
    if kind == 'PRINT':
        return (f'(print {quote(task.value)})',)
    if kind == 'STOP_ANIMATION':
        return (f'(unit_stop_custom_animation {unit})',)
    if kind == 'EXIT_VEHICLE':
        return (f'(ai_vehicle_exit {q} {quote(task.seat)})',) if task.seat else (f'(ai_vehicle_exit {q})',)
    raise ValueError(f'No Reach operation for {kind}')


def result_kind(task):
    if task.kind in {'LOAD_VEHICLE', 'UNLOAD_VEHICLE'}: return 7
    if task.kind in {'RESERVE_VEHICLE', 'RESERVE_SEAT', 'SET_OBJECTIVE', 'SET_TASK'}: return 5
    return 4
