"""Object debug overlays reviewed against the editing kits' hs_doc.txt files."""
from dataclasses import dataclass
import time

from . import reach_model
from .reach_remote_command import PROTOCOLS, encode_expression

GAMES = reach_model.SUPPORTED_GAMES
LATER = GAMES - {'halo2'}
REACH_PLUS = frozenset({'reach', 'halo4', 'halo2a'})
CORINTH = frozenset({'halo4', 'halo2a'})
TRACKED_GAMES = GAMES


@dataclass(frozen=True)
class DebugOption:
    label: str
    variable: str
    group: str
    games: frozenset


OPTIONS = {key: DebugOption(label, 'debug_objects' + ('_' + suffix if suffix else ''), group, games)
           for key, label, suffix, group, games in (
    ('MASTER', 'Object Debugging', '', 'BASIC', GAMES),
    ('COLLISION', 'Collision Models', 'collision_models', 'BASIC', GAMES),
    ('PHYSICS', 'Physics Models', 'physics_models', 'BASIC', GAMES),
    ('RENDER', 'Render Models', 'render_models', 'GEOMETRY', GAMES),
    ('ORIGIN', 'Origin', 'origin', 'GEOMETRY', GAMES),
    ('ROOT_NODE', 'Root Node', 'root_node', 'GEOMETRY', GAMES),
    ('POSITION_VELOCITY', 'Position / Velocity', 'position_velocity', 'GEOMETRY', GAMES),
    ('BOUNDS', 'Bounding Spheres', 'bounding_spheres', 'GEOMETRY', GAMES),
    ('ATTACHED_BOUNDS', 'Attached Bounding Spheres', 'attached_bounding_spheres', 'GEOMETRY', LATER),
    ('ATTACHED_AABBS', 'Attached Bounding Boxes', 'attached_aabbs', 'GEOMETRY', REACH_PLUS),
    ('RENDER_BOUNDS', 'Render Bounding Spheres', 'dynamic_render_bounding_spheres', 'GEOMETRY', GAMES),
    ('COLLISION_HIERARCHY', 'Collision Hierarchy', 'collision_hierarchy', 'GEOMETRY', REACH_PLUS),
    ('MODEL_TARGETS', 'Model Targets', 'model_targets', 'GEOMETRY', GAMES),
    ('SOUND_SPHERES', 'Sound Spheres', 'sound_spheres', 'GEOMETRY', GAMES),
    ('LIGHT_OVERLAPS', 'Light Overlaps', 'light_overlaps', 'GEOMETRY', REACH_PLUS),
    ('COOKIE_CUTTERS', 'Cookie Cutters', 'cookie_cutters', 'GEOMETRY', REACH_PLUS),
    ('CONTACT_POINTS', 'Contact Points', 'contact_points', 'PHYSICS', GAMES),
    ('CONSTRAINTS', 'Constraints', 'constraints', 'PHYSICS', GAMES),
    ('MASS', 'Mass', 'mass', 'PHYSICS', GAMES),
    ('CENTER_OF_MASS', 'Center of Mass', 'center_of_mass', 'PHYSICS', CORINTH),
    ('SIZE', 'Size', 'size', 'PHYSICS', REACH_PLUS),
    ('SPEED', 'Speed', 'speed', 'PHYSICS', REACH_PLUS),
    ('HAVOK_GROUP', 'Havok Group', 'havok_group', 'PHYSICS', REACH_PLUS),
    ('WATER_PHYSICS', 'Water Physics', 'water_physics', 'PHYSICS', LATER),
    ('EXPENSIVE_PHYSICS', 'Expensive Physics', 'expensive_physics', 'PHYSICS', LATER),
    ('PHYSICS_NODE', 'Physics Control Node', 'physics_control_node', 'PHYSICS', GAMES),
    ('GROUND_PLANE', 'Ground Plane', 'ground_plane', 'PHYSICS', GAMES),
    ('SKELETONS', 'Skeletons', 'skeletons', 'ANIMATION', LATER),
    ('ANIMATION', 'Animation', 'animation', 'ANIMATION', LATER),
    ('ANIMATION_TIMES', 'Animation Times', 'animation_times', 'ANIMATION', GAMES),
    ('ACTIVE_NODES', 'Active Nodes', 'active_nodes', 'ANIMATION', GAMES),
    ('NODE_BOUNDS', 'Node Bounds', 'node_bounds', 'ANIMATION', GAMES),
    ('NAMES', 'Names', 'names', 'IDENTITY', GAMES),
    ('FULL_NAMES', 'Full Names', 'names_full', 'IDENTITY', GAMES),
    ('INDICES', 'Object Indices', 'indices', 'IDENTITY', GAMES),
    ('DECIMAL_INDICES', 'Decimal Indices', 'indices_decimal', 'IDENTITY', REACH_PLUS),
    ('FUNCTIONS', 'Functions', 'functions', 'IDENTITY', GAMES),
    ('ALL_FUNCTIONS', 'All Functions', 'functions_all', 'IDENTITY', LATER),
    ('PROFILE_TIMES', 'Profile Times', 'profile_times', 'IDENTITY', frozenset({'halo2', 'halo3', 'halo3odst'})),
    ('SPAWN_TIMERS', 'Spawn Timers', 'spawn_timers', 'IDENTITY', LATER),
    ('NETWORKING', 'Networking', 'networking', 'IDENTITY', GAMES - {'halo2', 'halo3'}),
    ('UNIT_VECTORS', 'Unit Vectors', 'unit_vectors', 'UNITS', GAMES),
    ('UNIT_SEATS', 'Unit Seats', 'unit_seats', 'UNITS', GAMES),
    ('UNIT_CAMERA', 'Unit Camera', 'unit_camera', 'UNITS', GAMES),
    ('UNIT_ACCELERATION', 'Unit Acceleration', 'unit_acceleration', 'UNITS', GAMES),
    ('UNIT_FIRING', 'Unit Firing', 'unit_firing', 'UNITS', GAMES),
    ('UNIT_EMOTION', 'Unit Emotion', 'unit_emotion', 'UNITS', GAMES),
    ('UNIT_LIPSYNC', 'Unit Lip Sync', 'unit_lipsync', 'UNITS', GAMES),
    ('AUTOAIM', 'Autoaim Pills', 'biped_autoaim_pills', 'UNITS', GAMES),
    ('UNIT_MELEE', 'Unit Melee', 'unit_melee', 'UNITS', LATER),
    ('UNIT_BOOST', 'Unit Boost', 'unit_boost', 'UNITS', REACH_PLUS),
    ('DAMAGE_REGIONS', 'Soft Ping Damage Regions', 'unit_soft_ping_damage_regions', 'UNITS', REACH_PLUS),
    ('PATHFINDING', 'Pathfinding', 'pathfinding', 'UNITS', GAMES - CORINTH),
    ('PATHFINDING_SURFACE', 'Unit Pathfinding Surface', 'unit_pathfinding_surface', 'UNITS', GAMES),
    ('MOVEMENT_MODE', 'Movement Mode', 'movement_mode', 'UNITS', GAMES),
    ('VEHICLE_PHYSICS', 'Vehicle Physics', 'vehicle_physics', 'VEHICLES', GAMES),
    ('SUSPENSION', 'Vehicle Suspension', 'vehicle_suspension', 'VEHICLES', LATER),
    ('VEHICLE_ENGINES', 'Vehicle Engines', 'vehicle_engines', 'VEHICLES', REACH_PLUS),
    ('VEHICLE_EFFECTS', 'Vehicle Effects', 'vehicle_effects', 'VEHICLES', REACH_PLUS),
    ('JETWASH', 'Jetwash', 'jetwash', 'VEHICLES', REACH_PLUS),
)}
ACTION_ITEMS = (('FILTER', 'Apply Target Filter', 'Apply the object debug target without changing overlays'),) + tuple(
    (key, 'Toggle ' + option.label, 'Toggle ' + option.label.lower() + ' using the current tool state')
    for key, option in OPTIONS.items())


def available(game, action):
    return game in GAMES if action == 'FILTER' else action in OPTIONS and game in OPTIONS[action].games


def state_variable(game, action):
    if action == 'FILTER' or not available(game, action):
        return None
    return 'debug_objects_full_names' if game == 'halo2' and action == 'FULL_NAMES' else OPTIONS[action].variable


def command(game, action, *, target=None, enabled=None):
    if not available(game, action):
        raise ValueError('This object debug option is not available for the selected game')
    if enabled is not None and (type(enabled) is not bool or action == 'FILTER'):
        raise ValueError('Choose a boolean overlay state')
    # Use the full object datum (including its salt). In Reach, the object and
    # by_index globals alias the same storage: resetting by_index would erase
    # this target again. Clear competing player/type filters separately.
    obj = reach_model._object_arguments(game, target)[0] if target is not None else 'NONE'
    commands = [f'(set debug_objects_object {obj})']
    if target is None and game != 'halo2':
        commands.append('(set debug_objects_by_index -1)')
    commands += ['(set debug_objects_player_only false)', '(set debug_objects_type_mask -1)']
    if action != 'FILTER':
        variable = state_variable(game, action)
        if action != 'MASTER':
            commands.append('(set debug_objects true)')
        value = f'(not {variable})' if enabled is None else 'true' if enabled else 'false'
        commands.append(f'(set {variable} {value})')
    expression = '(begin ' + ' '.join(commands) + ')'
    if target is not None:
        exists = f'(>= (object_get_health {obj}) 0)'
        expression = f'(begin (if {exists} {expression}) {exists})'
    encode_expression(expression, PROTOCOLS[game])
    return expression


def start(session, action, *, only_dropped=True, timeout=5.0, enabled=None):
    game = session.protocol.game
    target = None
    if only_dropped:
        target = getattr(session, 'model_target', None)
        if target is None:
            raise reach_model.ModelCommandError('Drop an object from the panel in the selected tool first')
    expression = command(game, action, target=target, enabled=enabled)

    def operation(client, deadline):
        if target is not None:
            # The guarded command below checks health on the engine thread in
            # the same request. Keep history validation, avoid a duplicate trip.
            reach_model.validate_target(session, client, deadline, target, check_health=False)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('Object debug operation timed out')
        datum = reach_model._object_arguments(game, target)[1] if target is not None else None
        result = reach_model._request(client, deadline, expression, object_datum=datum,
            object_epoch=target.context[-1] if target is not None and target.context is not None else None)
        if target is not None and (result.type_id != 5 or not result.value):
            session.model_target = None
            raise reach_model.ModelCommandError('The dropped object was removed; drop it again')
        state = 'toggled' if enabled is None else 'enabled' if enabled else 'disabled'
        label = 'Target filter applied' if action == 'FILTER' else OPTIONS[action].label + ': ' + state
        return label + (' (last dropped object)' if target is not None else ' (all objects)')

    return session._submit_operation(operation, timeout)
