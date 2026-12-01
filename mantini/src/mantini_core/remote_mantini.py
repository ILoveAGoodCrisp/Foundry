"""Reach Mantini preview operations, independent of Blender.

Only short requests use the existing session worker; movement runs in private
native command threads in the verified TagTest build. Runtime
definitions are retained until the map is reloaded; cleanup erases our actors and vehicles,
never all AI, scripts or point sets. Follower recovery restores acknowledged
declarative state; arbitrary requests and script history are never replayed.

The loaded map must already make the chosen units, weapons and vehicles active in its zone.
Legacy ground points use Reach's XY command; exact XYZ uses the verified native bridge.
"""
from dataclasses import dataclass, field, replace
from collections import Counter
import math
from pathlib import Path
import struct
import time
import uuid

from foundry_runtime.reach_model import quote
from foundry_runtime.reach_remote_command import encode_expression

# The editor and tag browsers are shared; live actor operations still require
# Reach's Mantini commands and verified native bridge.
EDITOR_GAMES = frozenset({'halo2', 'halo3', 'halo3odst', 'reach', 'halo4', 'halo2a'})
SUPPORTED_GAMES = frozenset({'reach'})
MAX_SETUPS = 8
MAX_RUNTIME_SQUADS = 64
# Reach's Mantini string parser uses these engine team names. H3's flood,
# sentinel and neutral names trigger a fatal assertion in Reach TagTest.
TEAMS = ('default', 'player', 'human', 'covenant', 'brute', 'mule', 'spare', 'covenant_player')


class MantiniError(RuntimeError):
    pass


class FollowerRecoveryPending(MantiniError):
    """No action ran: an owned follower is waiting for its logical parent."""


@dataclass(frozen=True)
class Point:
    x: float = 0.0
    y: float = 0.0
    yaw: float = 0.0
    pitch: float = 0.0
    from_camera: bool = False
    scenario_reference: str = ''
    z: float = 0.0
    use_xyz: bool = False
    roll: float = 0.0
    space: str = 'WORLD'
    object_name: str = ''
    marker: str = ''
    actor_index: int = 1
    follow: bool = False

    def validate(self):
        if not isinstance(self.scenario_reference, str):
            raise ValueError('Invalid map point reference')
        if self.scenario_reference:
            if len(self.scenario_reference) > 512 or '/' not in self.scenario_reference:
                raise ValueError('A map point needs a point-set/name reference')
            quote(self.scenario_reference)
        if not all(math.isfinite(v) and abs(v) <= 100000 for v in (self.x, self.y, self.z, self.yaw, self.pitch, self.roll)):
            raise ValueError('Point coordinates and angles must be finite and within 100000')
        if type(self.use_xyz) is not bool: raise ValueError('Invalid exact point option')
        from mantini_core.mantini_pose import validate
        validate(self.space, self.object_name, self.from_camera, bool(self.scenario_reference), marker=self.marker, actor_index=self.actor_index, follow=self.follow)


@dataclass(frozen=True)
class SquadSpec:
    name: str
    character: str
    weapon: str = ''
    secondary_weapon: str = ''
    variant: str = ''
    team: str = 'default'
    vehicle: str = ''
    vehicle_variant: str = ''
    origin: Point = field(default_factory=Point)
    count: int = 1
    auto_spawn: bool = True


@dataclass(frozen=True)
class PreviewSpec:
    character: str
    weapon: str = ''
    variant: str = ''
    team: str = 'default'
    origin: Point = field(default_factory=lambda: Point(from_camera=True))
    destination: Point = field(default_factory=lambda: Point(x=3))
    extra_points: tuple[tuple[str, Point], ...] = ()
    vehicle: str = ''
    vehicle_variant: str = ''
    secondary_weapon: str = ''
    squads: tuple[SquadSpec, ...] = ()
    origin_offset: tuple[float, float] = (0.0, 0.0)
    count: int = 1


@dataclass(frozen=True)
class CharacterInfo:
    character: str
    graph: str
    animations: tuple[str, ...]
    variants: tuple[str, ...]
    blend_screens: tuple[str, ...] = ()
    stances: tuple[str, ...] = ()


@dataclass
class _Chase:
    task: object
    point_owner: object
    point_name: str
    point: Point
    reference: str
    tick: int
    updated: int = -100
    position: tuple | None = None
    parent: int | None = None
    holding: bool = False


@dataclass
class _Animation:
    graph: str
    name: str
    loop: bool
    duration: int = 0
    remaining: int = 0
    frame: int = 0
    sampled: int = -1
    phase: object = None


@dataclass
class _Rig:
    name: str
    spec: PreviewSpec
    ready: bool = False
    owner: str | None = None
    alias: str = 'User Squad'
    auto_spawn: bool = True
    children: list = field(default_factory=list)
    created: bool = False
    vehicle_handle: int | None = None
    vehicle_pending: bool = False
    actor_handle: int | None = None
    actor_pending: bool = False
    objective_changed: bool = False
    movement_token: int = 0
    movement_slot: int = 0
    movement_task: object = None
    movement_tick: int = 0
    movement_goal: str = ''
    movement_vehicle: str = ''
    movement_verified: bool = False
    equipment_target: object = None  # Activation identity, previous child and destination.
    equipment_pending: object = None  # Owned activation waiting for energy/recovery.
    movement_settings: dict = field(default_factory=dict)
    braindead: bool = False
    movement_restore_braindead: bool = False
    cleaned_up: bool = False
    performance_id: int | None = None
    point_indices: dict = field(default_factory=dict)
    resolved_points: dict = field(default_factory=dict)
    following: dict = field(default_factory=dict)  # Owned child handle -> salted parent handle.
    follow_bindings: dict = field(default_factory=dict)  # actor/vehicle -> durable relative Point.
    follow_recovery: set = field(default_factory=set)
    recovery_count: int = 0
    chase: _Chase | None = None
    live_error: str = ''
    animation: _Animation | None = None
    equipment_profiles: list = field(default_factory=list)
    actor_settings: dict = field(default_factory=dict)
    performance_role: int | None = None
    recovery_notice: str = ''
    inventory: object = None
    inventory_sampled: int = -1
    inventory_sampled_at: float = 0.0

    @property
    def object_expression(self):
        if self.actor_handle is None:
            raise MantiniError(f'Preview actor is absent: {self.alias}; use Create / Respawn')
        value = self.actor_handle
        return str(value - (1 << 32) if value & 0x80000000 else value)

    @property
    def ai_expression(self):
        return f'(object_get_ai {self.object_expression})'

    @property
    def vehicle_expression(self):
        if self.vehicle_handle is None:
            raise MantiniError(f'Owned vehicle is absent: {self.alias}; spawn its squad first')
        # HS object literals are signed 32-bit salted object handles.
        value = self.vehicle_handle
        return str(value - (1 << 32) if value & 0x80000000 else value)

    @property
    def points(self):
        return self.name + '_p'


@dataclass
class _State:
    rig: _Rig | None = None
    allocations: int = 0
    squad_allocations: int = 0
    reusable: list = field(default_factory=list)
    live_connections: int = 0


def live_rig(session):
    """Read-only hint for Blender's bounded live-update queue."""
    rig = getattr(getattr(session, '_mantini_state', None), 'rig', None)
    return rig if rig and rig.ready and not rig.live_error and any(m.chase or m.follow_bindings for m in (rig, *rig.children)) else None


def require_movement(session):
    if not hasattr(getattr(session, 'process', None), 'mantini_slots'):
        raise MantiniError('Movement requires a Reach Tag Test launched with this version of Foundry; relaunch the tool')


def tag_path(tags_root, value, extension, *, optional=False):
    """Validate a project-contained tag and return a quoted-script-safe path."""
    value = str(value).strip().strip('"').replace('\\', '/')
    if not value and optional:
        return ''
    if not value:
        raise ValueError(f'Choose a {extension} tag')
    root = Path(tags_root).resolve()
    full = (root / value).resolve()
    if not full.is_relative_to(root) or full.suffix.lower() != '.' + extension:
        raise ValueError(f'Choose a .{extension} tag inside this project tags folder')
    if not full.is_file():
        raise FileNotFoundError(f'Tag does not exist: {full.name}')
    relative = full.relative_to(root).as_posix()
    quote(relative)
    if len(relative.encode('ascii')) >= 256:
        raise ValueError('Tag paths must be shorter than 256 ASCII bytes')
    return relative


def read_character(tags_root, character, *, game='reach'):
    """Resolve inherited character units and read graph options without saving."""
    from foundry_runtime.tags.ai import AIUnitDocument
    from foundry_runtime.tags.backend import TagDocument, read_only_tags
    from foundry_runtime.tags.object import ObjectDocument
    from foundry_runtime.tags.model import ModelDocument

    character = tag_path(tags_root, character, 'character')
    kwargs = dict(tags_root=tags_root, game=game, must_exist=True)
    with read_only_tags():
        with AIUnitDocument(character, **kwargs) as doc:
            unit = doc.resolve_import().unit
        with ObjectDocument(unit, **kwargs) as doc:
            model = doc.reference_model.Path
        if model is None:
            raise MantiniError('This character unit has no model')
        with ModelDocument(model, **kwargs) as doc:
            graph = doc.reference_animation.Path
            variants = tuple(doc.get_model_variants())
        if graph is None:
            return CharacterInfo(character, '', (), variants)
        graph_path = tag_path(tags_root, graph.RelativePathWithExtension, 'model_animation_graph')
        with TagDocument(graph_path, **kwargs) as doc:
            root = doc.tag.root()
            field_name = 'definitions' if root.field('definitions') is not None else 'resources'
            resources = doc.required_field(root, field_name).as_struct()
            names = tuple(str(doc.value(row, 'name')) for row in doc.block(resources, 'animations'))
            blend_field = 'NEW blend screens' if resources.field('NEW blend screens') is not None else 'blend screens'
            blends = tuple(str(doc.value(row, 'name')) for row in doc.block(resources, blend_field)
                           if row.field('name') is not None) if resources.field(blend_field) is not None else ()
            stances = ()
            if root.field('content') is not None:
                content = doc.required_field(root, 'content').as_struct()
                stances = tuple(str(doc.value(row, 'label')) for row in doc.block(content, 'modes')
                                if row.field('flags') is not None and 'this is a stance' in (doc.value(row, 'flags') or ()))
    return CharacterInfo(character, graph_path, names, variants, blends, stances)


def read_vehicle_seats(tags_root, vehicle, *, game='reach'):
    """Include seats on variant child vehicles, as Bonobo's picker did."""
    from foundry_runtime.tags.backend import TagDocument, read_only_tags
    from foundry_runtime.tags.object import ObjectDocument
    path = tag_path(tags_root, vehicle, 'vehicle')
    pending, visited, seats = [path], set(), []
    kwargs = dict(tags_root=tags_root, game=game, must_exist=True)
    with read_only_tags():
        while pending:
            path = pending.pop()
            if path.casefold() in visited: continue
            if len(visited) >= 64: raise ValueError('Vehicle variant hierarchy exceeds 64 tags')
            visited.add(path.casefold())
            with ObjectDocument(path, **kwargs) as doc:
                seats.extend(name for name in doc.get_seat_names() if name not in seats)
                model = doc.reference_model.Path
            if model is None: continue
            with TagDocument(model, **kwargs) as doc:
                for variant in doc.block(doc.tag.root(), 'variants'):
                    for child in doc.block(variant, 'objects'):
                        reference = doc.reference(child, 'child object')
                        if reference is not None:
                            child_path = reference.RelativePathWithExtension.replace('\\', '/')
                            if child_path.lower().endswith('.vehicle'):
                                pending.append(tag_path(tags_root, child_path, 'vehicle'))
    return tuple(seats)


def read_objectives(tags_root, scenario, *, game='reach'):
    """Read unambiguous objective/task names without saving the scenario."""
    from foundry_runtime.tags.backend import TagDocument, read_only_tags
    scenario = tag_path(tags_root, scenario, 'scenario')
    entries = []
    with read_only_tags():
        with TagDocument(scenario, tags_root=tags_root, game=game, must_exist=True) as doc:
            if doc.tag.root().field('ai objectives') is None:
                raise MantiniError('This game has no scenario AI objectives')
            for row in doc.block(doc.tag.root(), 'ai objectives'):
                name = str(doc.value(row, 'name') or '')
                tasks = tuple(str(doc.value(task, 'name') or '') for task in doc.block(row, 'tasks'))
                entries.append((name, tasks))
    # Shipped campaign scenarios contain duplicate task names. Those cannot
    # be selected reliably by string_id; keep all other bindings available.
    names = Counter(name for name, _ in entries)
    return {name: tuple(task for task, count in Counter(tasks).items() if task and count == 1)
            for name, tasks in entries if name and names[name] == 1}


def read_points(tags_root, scenario, *, game='reach'):
    """Read authored scenario points with full height/facing; never save tags."""
    from foundry_runtime.tags.backend import TagDocument, read_only_tags
    from mantini_core.mantini_tasks import NamedPoint
    scenario = tag_path(tags_root, scenario, 'scenario')
    entries = []
    with read_only_tags():
        with TagDocument(scenario, tags_root=tags_root, game=game, must_exist=True) as doc:
            for script in doc.block(doc.tag.root(), 'scripting data'):
                for group in doc.block(script, 'point sets'):
                    group_name = str(doc.value(group, 'name') or '')
                    for row in doc.block(group, 'points'):
                        name = str(doc.value(row, 'name') or '')
                        if not name or not group_name: continue
                        xyz, angles = doc.value(row, 'position'), doc.value(row, 'facing direction')
                        entries.append(NamedPoint(group_name + '/' + name, xyz.x, xyz.y, xyz.z,
                                                  angles.yaw, angles.pitch, use_scenario=True))
    counts = Counter(point.name for point in entries)
    return tuple(point for point in entries if counts[point.name] == 1)


def check_objectives(session, bindings, timeout=5):
    """Resolve objective/task AI references in the loaded map before spawning."""
    if session.protocol.game not in SUPPORTED_GAMES or session.info().state != 'connected':
        raise MantiniError('Scenario objectives require a connected Reach tool')
    expressions = []
    for objective, task in sorted(set(bindings)):
        reference = objective + ('/' + task if task else '')
        # ai_task_status returns -1 for a valid whole objective. Count accepts
        # both objective and objective/task references, including empty ones.
        expression = f'(ai_task_count {quote(reference)})'
        encode_expression(expression, session.protocol)
        expressions.append((reference, expression))
    def operation(client, deadline):
        for reference, expression in expressions:
            remaining = deadline - time.monotonic()
            if remaining <= 0: raise TimeoutError('Scenario objective validation timed out')
            try:
                result = client.request(expression, remaining)
            except TimeoutError as exc:
                raise MantiniError(f'Could not resolve {reference} in the loaded map; load the objective scenario and check the tool console') from exc
            if result.type_id != 7 or result.value < 0:
                raise MantiniError(f'Loaded map cannot resolve scenario objective/task: {reference}')
        return True
    return session._submit_operation(operation, timeout)


def _tag(value):
    # Mantini's string-based lookup needs canonical backslashes. Forward
    # slashes can return success while leaving the vehicle unset in Reach.
    # Validate the text first; only generate backslashes from path separators.
    return quote(str(Path(value).with_suffix('')).replace('\\', '/')).replace('/', '\\') if value else '""'


def _point_command(rig, name, point):
    args = f'{quote(rig.points)} {quote(name)} '
    if point.from_camera:
        return f'(mantini_add_runtime_point_to_set_from_camera {args}{point.yaw:.9g} {point.pitch:.9g})'
    if point.use_xyz or point.z != 0 or point.space != 'WORLD':
        from mantini_core.mantini_spatial_native import PointCommand
        position = ((0, 0, 0) if point.space != 'WORLD' else
                    (point.x + rig.spec.origin_offset[0], point.y + rig.spec.origin_offset[1], point.z))
        return PointCommand(rig.points, name, position, point.yaw, point.pitch)
    return (f'(mantini_add_runtime_point_to_set {args}'
            f'{point.x + rig.spec.origin_offset[0]:.9g} {point.y + rig.spec.origin_offset[1]:.9g} {point.yaw:.9g} {point.pitch:.9g})')


def _reference_member(rig, point):
    members = [m for m in (rig, *rig.children) if m.alias == point.object_name]
    if point.space == 'VEHICLE': members = [m for m in members if m.spec.vehicle]
    index = point.actor_index-1 if point.space == 'ACTOR' else 0
    if not 0 <= index < len(members):
        raise MantiniError(f'Reference {point.space.lower()} is absent: {point.object_name} / {index+1}')
    return members[index]


def _spawn_order(rig, members=None):
    pending = list((rig, *rig.children) if members is None else members)
    result = []
    while pending:
        for member in tuple(pending):
            point = member.spec.origin
            parent = _reference_member(rig, point) if point.space in {'ACTOR', 'VEHICLE'} else None
            if parent is member: raise MantiniError('A squad cannot spawn relative to itself')
            if parent is not None and not parent.auto_spawn:
                raise MantiniError(f'Enable Spawn at Start for the reference squad: {parent.alias}')
            if parent is not None and any(parent is m for m in pending): continue
            result.append(member); pending.remove(member)
            break
        else: raise MantiniError('Preview spawn references form a cycle; choose an independent parent')
    return result


def _setup_commands(rig, cell):
    name, spec = quote(rig.name), rig.spec
    spawn = quote(rig.name + '/origin')
    return (
        f'(mantini_create_runtime_point_set {quote(rig.points)})',
        *((_point_command(rig, 'origin', spec.origin),) if not spec.origin.scenario_reference else ()),
        _point_command(rig, 'destination', spec.destination),
        *(_point_command(rig, f'p{index}', point) for index, (_, point) in enumerate(spec.extra_points) if not point.scenario_reference),
        f'(mantini_add_starting_location_to_squad {name} "origin" {cell} {quote(spec.origin.scenario_reference or rig.points + "/origin")})',
        f'(mantini_set_squad_team {name} {spec.team})',
        # Reach returns FALSE when both optional weapons are empty. A new
        # starting location already has no explicit weapon overrides.
        *((f'(mantini_set_spawn_point_weapons {spawn} {_tag(spec.weapon)} {_tag(spec.secondary_weapon)})',)
          if spec.weapon or spec.secondary_weapon else ()),
        *((f'(mantini_set_spawn_point_vehicle {spawn} {_tag(spec.vehicle)})',) if spec.vehicle else ()),
        f'(mantini_set_spawn_point_variants {spawn} {quote(spec.variant)} {quote(spec.vehicle_variant)})',
        f'(mantini_set_squad_cell_spawn_count {name} {cell} 1)',
    )


def start(session, action, *, spec=None, graph='', animation='', character='', timeout=15.0,
          reset_position=True, weapon_up=True, owner=None, task=None, target='User Squad', performance='', scenario_cast=(), expected_rig=None):
    """Queue one bounded operation on exactly this process/project session.

    CREATE also respawns an unchanged setup. PLAY starts at the spawn point.
    MOVE/RETURN are non-blocking AI commands. STOP removes our actors and vehicles.
    Definitions missing after a reset require explicit CREATE, never replay.
    """
    if session.protocol.game not in SUPPORTED_GAMES:
        raise MantiniError('Mantini preview currently supports Reach')
    if session.info().state != 'connected':
        raise MantiniError('Wait for the selected tool to connect')
    if action not in {'CREATE', 'RESTART', 'PLAY', 'PLAY_LOOP', 'MOVE', 'RETURN', 'STOP', 'STATUS',
                      'SAMPLE', 'WEAPON_UP', 'TELEPORT_START', 'TELEPORT_DESTINATION', 'FOLLOW', 'TASK', 'SEATED', 'ARRIVAL', 'RELEASE_FOLLOW',
                      'MOVEMENTS', 'CANCEL_MOVEMENT', 'LIVING', 'PERFORMANCE_PLAY', 'PERFORMANCE_STOP', 'LIVE', 'CHASE', 'STOP_TRACKING'}:
        raise ValueError('Unknown Mantini action')
    tags = Path(session.project_path) / 'tags'
    if action == 'CREATE':
        if not isinstance(spec, PreviewSpec):
            raise ValueError('Choose a preview setup')
        character = tag_path(tags, spec.character, 'character')
        weapon = tag_path(tags, spec.weapon, 'weapon', optional=True)
        if spec.team not in TEAMS:
            raise ValueError('Choose a supported AI team')
        quote(spec.variant)
        spec.origin.validate()
        spec.destination.validate()
        from mantini_core.mantini_spatial import xy
        xy(spec.origin_offset)
        if len(spec.extra_points) > 64 or len({name for name, _ in spec.extra_points}) != len(spec.extra_points):
            raise ValueError('A preview supports up to 64 unique task points')
        for name, point in spec.extra_points:
            if not isinstance(name, str) or not name:
                raise ValueError('Task point needs a name')
            point.validate()
        spec = replace(spec, character=character, weapon=weapon,
            vehicle=tag_path(tags, spec.vehicle, 'vehicle', optional=True),
            secondary_weapon=tag_path(tags, spec.secondary_weapon, 'weapon', optional=True))
        quote(spec.vehicle_variant)
        if type(spec.count) is not int or not 1 <= spec.count <= 8:
            raise ValueError('User Squad needs between 1 and 8 actors')
        if len(spec.squads) > 15 or spec.count + sum(s.count for s in spec.squads) > 16:
            raise ValueError('Use at most 16 actors across User Squad and the extra squads')
        if len({s.name for s in spec.squads}) != len(spec.squads) or any(s.name == 'User Squad' for s in spec.squads):
            raise ValueError('Squad names must be unique and separate from User Squad')
        squads = []
        for squad in spec.squads:
            if (not squad.name or type(squad.count) is not int or not 1 <= squad.count <= 8
                    or squad.team not in TEAMS or type(squad.auto_spawn) is not bool):
                raise ValueError('Invalid squad setup')
            if squad.vehicle and squad.count != 1:
                raise ValueError('Use one vehicle per named squad')
            squad.origin.validate()
            quote(squad.variant); quote(squad.vehicle_variant)
            squads.append(replace(squad, character=tag_path(tags, squad.character, 'character'),
                weapon=tag_path(tags, squad.weapon, 'weapon', optional=True),
                secondary_weapon=tag_path(tags, squad.secondary_weapon, 'weapon', optional=True),
                vehicle=tag_path(tags, squad.vehicle, 'vehicle', optional=True)))
        spec = replace(spec, squads=tuple(squads))
        candidate = _Rig('fm_' + uuid.uuid4().hex[:12], spec, owner=owner)
        # Keep individual salted handles and movement slots for every member.
        # Only the first member owns the main vehicle; companions start on foot.
        for _ in range(spec.count - 1):
            child_spec = replace(spec, count=1, squads=(), extra_points=(), vehicle='', vehicle_variant='')
            candidate.children.append(_Rig(candidate.name + f'_s{len(candidate.children):02}', child_spec, owner=owner))
        for squad in spec.squads:
            for _ in range(squad.count):
                child_spec = PreviewSpec(squad.character, squad.weapon, squad.variant, squad.team,
                    squad.origin, vehicle=squad.vehicle, vehicle_variant=squad.vehicle_variant,
                    secondary_weapon=squad.secondary_weapon, origin_offset=spec.origin_offset)
                candidate.children.append(_Rig(candidate.name + f'_s{len(candidate.children):02}', child_spec,
                    owner=owner, alias=squad.name, auto_spawn=squad.auto_spawn))
        # Validate every template before any mutation, including worst-case cell width.
        from mantini_core import mantini_spatial_native as spatial_native
        _spawn_order(candidate)
        for member in (candidate, *candidate.children):
            for point in (member.spec.origin, member.spec.destination, *(p for _, p in member.spec.extra_points)):
                if point.space in {'ACTOR', 'VEHICLE'}: _reference_member(candidate, point)
                if point.marker or point.follow or point.space in {'ACTOR', 'VEHICLE'}: spatial_native.require_frames(session)
            if any(p.roll or p.space != 'WORLD' for p in (member.spec.origin, member.spec.destination, *(p for _, p in member.spec.extra_points))):
                spatial_native.require_pose(session)
            for expression in (
                    f'(mantini_create_runtime_squad {quote(member.name)})',
                    f'(mantini_add_cell_to_runtime_squad {quote(member.name)} {_tag(member.spec.character)})',
                    *_setup_commands(member, 32767)):
                if isinstance(expression, spatial_native.PointCommand):
                    expression.validate()
                    spatial_native.require(session)
                else: encode_expression(expression, session.protocol)
    if action in {'PLAY', 'PLAY_LOOP'}:
        graph = tag_path(tags, graph, 'model_animation_graph')
        character = tag_path(tags, character, 'character')
        if not animation:
            raise ValueError('Choose an animation')
        quote(animation)
        encode_expression(f'(custom_animation (unit (ai_get_object "fm_000000000000")) {_tag(graph)} {quote(animation)} TRUE)', session.protocol)
    if action in {'TASK', 'SEATED', 'ARRIVAL'}:
        from mantini_core.mantini_commands import commands
        from mantini_core.mantini_tasks import THREADED_TASKS
        task.validate()
        if task.kind in THREADED_TASKS: require_movement(session)
        # Validate text, numeric parameters and packet length before queueing.
        for expression in commands(task, 'fm_000000000000_s15', lambda _: 'fm_000000000000_p/p63',
                                   lambda _: ('fm_000000000000_s15',)):
            encode_expression(expression, session.protocol)
    if action in {'MOVE', 'RETURN', 'CHASE'}: require_movement(session)
    if action == 'PERFORMANCE_PLAY':
        if not isinstance(performance, str) or not performance or len(performance) > 512: raise ValueError('Choose a performance')
        encode_expression(f'(performance_new {quote(performance)} FALSE)', session.protocol)
        if len(scenario_cast) > 32: raise ValueError('Too many scenario squads')
        for squad in scenario_cast: encode_expression(f'(ai_living_count {quote(squad)})', session.protocol)
    if not hasattr(session, '_mantini_state'):
        session._mantini_state = _State()
    state = session._mantini_state

    def operation(client, deadline):
        def request(expression, kind=None, *, allow_false=False):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('Mantini timed out; earlier commands may have executed')
            result = client.request(expression, remaining)
            if kind is not None and result.type_id != kind:
                raise MantiniError('Unexpected Mantini reply; check the tool console')
            if kind == 5 and result.value is not True and not allow_false:
                if expression.startswith('(mantini_add_runtime_point_to_set_from_camera '):
                    raise MantiniError('Could not capture the point; aim the game camera at a solid surface and create the setup again')
                raise MantiniError(f'The tool rejected {expression.split()[0][1:]}; check the tool console')
            return result

        def exists(rig):
            result = request(f'(mantini_get_runtime_squad_cell_count {quote(rig.name)})', 8)
            return result.value > 0

        def cancel_movement(member, *, keep_chase=False):
            member.equipment_target = None
            member.equipment_pending = None
            if not keep_chase: member.chase = None
            if not member.movement_token: return
            from mantini_core import mantini_native as native
            try:
                thread, status, _ = native.read_slot(session.process, member.movement_slot, member.movement_token)
            except RuntimeError:
                # A send may fail before the adapter accepts it. Never kill a
                # different token; owned object cleanup remains possible.
                member.movement_token = 0
                member.movement_task = None
                return
            if status == native.RUNNING:
                signed = thread - (1 << 32) if thread & 0x80000000 else thread
                # Resolve the unique runtime squad on the engine thread too.
                # A map change cannot make a reused thread ID kill other work.
                request(f'(if (> (mantini_get_runtime_squad_cell_count {quote(member.name)}) 0) (kill_thread {signed}))', 4)
                if native.read_slot(session.process, member.movement_slot, member.movement_token)[1] == native.RUNNING:
                    # kill_thread marks the salted thread aborted immediately;
                    # its disposal callback waits for another simulation tick.
                    # Retire this slot after the acknowledged kill even while
                    # paused. A late callback cannot match a replacement ID.
                    session.process.write(session.process.mantini_slots + member.movement_slot * 16 + 8,
                                          struct.pack('<I', native.FAILED))
            if member.movement_restore_braindead:
                request(f'(if (> (object_get_health {member.object_expression}) 0) (ai_braindead {member.ai_expression} TRUE))', 4)
                member.movement_restore_braindead = False
            member.movement_token = 0
            member.movement_task = None

        def cancel_all(rig):
            errors = []
            for member in (rig, *rig.children):
                try: cancel_movement(member)
                except Exception as exc: errors.append(exc)
            if errors: raise errors[0]

        def signed(handle): return str(handle-(1 << 32) if handle & 0x80000000 else handle)

        def release_follow(member, only=None, *, keep_binding=False):
            from mantini_core import mantini_spatial_native as native
            for child, parent in tuple(member.following.items()):
                if only is not None and child != only: continue
                if request(f'(object_get_health {signed(child)})', 6).value >= 0:
                    actual = native.object_parent(session, client, deadline, child)
                    if actual == parent:
                        request(f'(if (and (>= (object_get_health {signed(parent)}) 0) (>= (object_get_health {signed(child)}) 0)) (objects_detach {signed(parent)} {signed(child)}))', 4)
                        if native.object_parent(session, client, deadline, child) == parent:
                            raise MantiniError('Could not release the preview attachment; use Release Following again')
                native.release_attachment(session, client, deadline, child)
                member.following.pop(child, None)
            if not keep_binding:
                for role in tuple(member.follow_bindings):
                    if only is None or getattr(member, role + '_handle') == only:
                        member.follow_bindings.pop(role, None)
                        member.follow_recovery.discard(role)
                if only is None: member.follow_recovery.clear()

        def release_for_motion(member):
            release_follow(member)
            root = state.rig
            if root and any(m.following for m in (root, *root.children)):
                vehicle = request(f'(unit_get_vehicle (unit {member.object_expression}))').raw_value
                for other in (root, *root.children): release_follow(other, vehicle)

        def movement_state(member, tick):
            if member.equipment_pending is not None:
                from mantini_core import mantini_actor_state as actor_state
                owner, definition, task, expressions, goal, started = member.equipment_pending
                if tick < started or member.actor_handle != owner:
                    raise MantiniError('Equipment actor or map changed while waiting; run the task again')
                inventory = actor_state.inventory(session, client, deadline, owner)
                if inventory is None or inventory.equipment.definition != definition:
                    raise MantiniError('Equipment changed while waiting; run the task again')
                if tick-started >= task.timeout_ticks:
                    raise MantiniError(f'{member.alias} equipment did not recharge before the task timeout; check charges or increase Timeout')
                eq = inventory.equipment
                if eq.active or eq.recovery_ticks > 0 or eq.energy < .999:
                    return False
                child = inventory.spawned
                target = (owner, definition, child.handle if child and child.kind else None, goal) if task.kind=='EQUIPMENT_TARGET' else None
                member.equipment_pending = None
                begin_movement(state.rig,member,task,expressions,goal,equipment_target=target)
                member.movement_tick = started  # Timeout includes the recharge wait.
                return False
            if member.chase is not None:
                try: update_chase(member, tick)
                except Exception:
                    cancel_movement(member)
                    raise
                # Unblocked chases persist past playlist completion. A waited
                # chase clears itself once it reaches the current target.
                return member.chase is None or not member.chase.task.wait
            if not member.movement_token: return True
            from mantini_core import mantini_native as native
            _, status, _ = native.read_slot(session.process, member.movement_slot, member.movement_token)
            if status == native.FAILED:
                raise MantiniError(f'{member.movement_task.label} failed for {member.alias}; check the tool console')
            if status not in (native.RUNNING, native.DONE):
                raise MantiniError('Movement state is unavailable; run the task set again')
            if tick < member.movement_tick:
                raise MantiniError('Map reset or reverted; run the task set again')
            if status == native.RUNNING and tick - member.movement_tick >= member.movement_task.timeout_ticks:
                raise MantiniError(f'{member.movement_task.label} timed out for {member.alias}; check the task settings and actor')
            if member.equipment_target is not None:
                from mantini_core import mantini_actor_state as actor_state
                owner, definition, previous, destination = member.equipment_target
                if member.actor_handle != owner:
                    raise MantiniError('Equipment actor changed during deployment; run the task again')
                inventory = actor_state.inventory(session, client, deadline, owner)
                if inventory is None or inventory.equipment.definition != definition:
                    raise MantiniError('Equipment changed during deployment; run the task again')
                child = inventory.spawned
                if child and child.kind and child.handle != previous:
                    if child.kind != 2 or child.owner != owner:
                        raise MantiniError('This equipment creates an unsupported object; use Use Equipment instead')
                    # Only this activation's newly-created deployable is moved.
                    # Native teleport resolves map, camera and private XYZ points,
                    # including the relative point snapshot taken at task start.
                    request(f'(object_teleport_to_ai_point {signed(child.handle)} {quote(destination)})', 4)
                    member.equipment_target = None
                elif status == native.DONE:
                    raise MantiniError(f'{member.alias} did not deploy equipment; check charges, activation duration and character animations')
            if status == native.DONE and not member.movement_verified:
                member.movement_restore_braindead = False  # Restored by the private script.
                task = member.movement_task
                if member.movement_vehicle and task.kind in {'GO_TO_VEHICLE','BOARD_VEHICLE'}:
                    if not request(f'(vehicle_test_seat_unit {member.movement_vehicle} {quote(task.seat)} (unit {member.object_expression}))',5,allow_false=True).value:
                        raise MantiniError(f'{member.alias} did not reach {task.vehicle}/{task.seat}; check boarding animations, occupants and seat restrictions')
                if member.movement_goal and task.kind in {'GO_TO', 'GO_TO_POSTURE', 'GO_TO_FACE', 'FLY_TO', 'FLY_TO_FACE'}:
                    distance = request(f'(objects_distance_to_point (ai_actors {member.ai_expression}) {quote(member.movement_goal)})', 6).value
                    if not math.isfinite(distance) or distance < 0:
                        raise MantiniError('Movement point is unavailable; run the task set again')
                    if distance > task.tolerance:
                        raise MantiniError(f'{member.alias} stopped {distance:.2f} units from {task.point}; check pathfinding and arrival distance')
                member.movement_verified = True
            return status == native.DONE

        def begin_movement(rig, member, task, expressions, goal='', *, chasing=False, equipment_target=None, vehicle=''):
            from mantini_core import mantini_native as native
            from mantini_core.mantini_commands import commands
            cancel_movement(member, keep_chase=chasing)
            release_for_motion(member)
            slot = (rig, *rig.children).index(member)
            token = getattr(session, '_mantini_movement_sequence', 0) + 1
            settings = [] if task.kind == 'SCRIPT' else [expr for setting in member.movement_settings.values()
                        for expr in commands(setting, member.name, lambda _: '', actor_object=member.object_expression)]
            # Reach cannot update these movement orders while braindead. Wake
            # only our actor for the command, then restore its requested state.
            restore_brain = member.braindead and task.kind != 'SCRIPT'
            wake = (f'(ai_braindead {member.ai_expression} FALSE)',) if restore_brain else ()
            restore = (f'(ai_braindead {member.ai_expression} TRUE)',) if restore_brain else ()
            expression = native.encode_start(slot, token, ' '.join((*wake, *settings, *expressions, *restore)))
            encode_expression(expression, session.protocol)
            if any('unit_stop_custom_animation' in expr for expr in expressions) or task.kind == 'SCRIPT':
                member.animation = None
            session._mantini_movement_sequence = token
            member.movement_token, member.movement_slot = token, slot
            member.movement_task = task
            member.movement_restore_braindead = restore_brain
            member.movement_goal, member.movement_verified = goal, False
            member.movement_vehicle = vehicle
            member.equipment_target = equipment_target
            member.movement_tick = request('(game_tick_get)', 8).value
            # Ownership is retained before sending, including on a lost reply.
            if request(expression, 8).value != token:
                raise MantiniError('The movement runner rejected this request; stop and run the task set again')
            if not chasing: movement_state(member, member.movement_tick)

        def erase_one(member, wait=True, *, preserve_followers=False):
            # Detach owned followers before deleting their parent so native
            # attachment destruction cannot remove a different preview member.
            root = state.rig
            if root:
                handles = {member.actor_handle, member.vehicle_handle} - {None}
                for other in (root, *root.children):
                    for child, parent in tuple(other.following.items()):
                        if parent in handles:
                            if (preserve_followers and request(f'(object_get_health {signed(parent)})', 6).value < 0
                                    and request(f'(object_get_health {signed(child)})', 6).value < 0):
                                for role in other.follow_bindings:
                                    if getattr(other, role + '_handle') == child: other.follow_recovery.add(role)
                            release_follow(other, child, keep_binding=preserve_followers)
                    if not preserve_followers and other.chase and other.chase.point.space in {'ACTOR', 'VEHICLE'} and _reference_member(root, other.chase.point) is member:
                        cancel_movement(other)
            release_follow(member)
            cancel_movement(member)
            if not member.created or not exists(member): return
            if member.actor_pending:
                count = request(f'(ai_living_count {quote(member.name)})', 7).value
                if count != 1:
                    raise MantiniError(f'Could not recover {member.alias} actor after interrupted placement; reload the map to clear the preview')
                handle = request(f'(ai_get_object {quote(member.name)})').raw_value
                if handle == 0xffffffff: raise MantiniError('Interrupted actor placement needs a map reload')
                member.actor_handle, member.actor_pending = handle, False
            vehicle = None
            if member.spec.vehicle and (member.ready or member.vehicle_handle is not None or member.vehicle_pending):
                if member.vehicle_pending:
                    handle = request(f'(ai_vehicle_get_from_spawn_point {quote(member.name + "/origin")})').raw_value
                    if handle == 0xffffffff:
                        raise MantiniError(f'Could not recover {member.alias} vehicle after interrupted placement; reload the map to clear the preview')
                    member.vehicle_handle, member.vehicle_pending = handle, False
                if member.vehicle_handle is not None:
                    vehicle = member.vehicle_expression
                if vehicle is not None and request(f'(object_get_health {vehicle})', 6).value >= 0:
                    request(f'(object_destroy {vehicle})', 4)
            # Boarding migrates an actor into the vehicle's squad in Reach.
            # Destroy the captured actor, rather than erasing its former squad.
            if member.actor_handle is not None:
                if request(f'(object_get_health {member.object_expression})', 6).value >= 0:
                    request(f'(object_destroy {member.object_expression})', 4)
            if wait: finish_removal(member)

        def finish_removal(member):
            # Erasure can finish on the following game tick. A respawn must
            # not race it and produce two actors under the same owned name.
            vehicle = member.vehicle_expression if member.vehicle_handle is not None else None
            until = min(deadline, time.monotonic() + 3.0)
            while True:
                empty = (request(f'(object_get_health {member.object_expression})', 6).value < 0
                         if member.actor_handle is not None else True)
                if empty and (vehicle is None or request(f'(object_get_health {vehicle})', 6).value < 0): break
                if time.monotonic() >= until:
                    raise MantiniError(f'{member.alias} is still being removed; resume the game and use Stop again')
                time.sleep(min(.05, max(0, until - time.monotonic())))
            member.vehicle_handle = None
            member.actor_handle = None

        def stop_performance(rig):
            if rig.performance_id is None: return
            if getattr(session.process, 'mantini_pose_version', 0) >= 4:
                from mantini_core import mantini_spatial_native as native
                native.stop_performance(session, client, deadline, rig.performance_id)
            else:
                for member in (rig, *rig.children):
                    if member.actor_handle is not None:
                        request(f'(thespian_performance_kill_by_ai {member.ai_expression})', 4)
                    if exists(member): request(f'(thespian_performance_kill_by_ai {quote(member.name)})', 4)
            rig.performance_id = None
            for member in (rig, *rig.children): member.performance_role = None

        def refresh_follow(rig):
            if not getattr(session, '_mantini_follow', False): return
            # A looping job can respawn before the sidebar's next idle refresh.
            # Check the actual camera before deleting its old target.
            from mantini_core.mantini_camera import read as read_camera
            try:
                camera = read_camera(session)
                session._mantini_follow = camera.mode in (0, 1, 3) and camera.target == rig.actor_handle
            except (OSError, ValueError, RuntimeError, AttributeError):
                pass  # Camera readback must never prevent owned actor cleanup.

        def erase(rig, wait=True):
            refresh_follow(rig)
            stop_performance(rig)
            errors = []
            scheduled = []
            # Keep the captured vehicle even after its original driver exits.
            for member in (*rig.children, rig):
                try:
                    erase_one(member, wait=False)
                    scheduled.append(member)
                except Exception as exc: errors.append(exc)
            # Send every removal before waiting. Paused games cannot complete
            # deletion until a simulation tick, but Stop must still cancel
            # playback and queue cleanup for all owned objects immediately.
            if wait:
                for member in scheduled:
                    try: finish_removal(member)
                    except Exception as exc: errors.append(exc)
            if errors:
                raise MantiniError(f'Cleanup incomplete; use Stop again: {errors[0]}')

        def alive(rig):
            result = request(f'(ai_living_count {rig.ai_expression})', 7)
            if result.value != 1:
                raise MantiniError('Preview actor is absent; use Create / Respawn')

        def follow(rig):
            if request('(object_get_health (player_get 0))', 6).value < 0:
                raise MantiniError('A player must be present to follow the preview')
            # Bonobo enters the debug director before selecting the orbit camera.
            # The normal gameplay director otherwise restores the player target
            # on its next update, despite successful camera_set_* replies.
            request('(begin (director_debug_camera TRUE) (director_debug_camera FALSE) '
                    '(director_cycle_debug_camera 0) (camera_set_mode (player_get 0) 1) '
                    f'(camera_set_target (player_get 0) {rig.object_expression}))', 4)

        parent_poses = {}

        def reference_handle(point):
            if point.space in {'ACTOR', 'VEHICLE'}:
                parent = _reference_member(state.rig, point)
                handle = parent.actor_handle if point.space == 'ACTOR' else parent.vehicle_handle
                if handle is None: raise MantiniError(f'Spawn the reference squad first: {parent.alias}')
                return handle
            expression = '(player_get 0)' if point.space == 'PLAYER' else f'(list_get {quote(point.object_name)} 0)'
            return request(expression).raw_value

        def reference_pose(point):
            from mantini_core import mantini_spatial_native as native; from mantini_core import mantini_pose
            handle = reference_handle(point)
            key = handle, point.marker, point.follow
            if key not in parent_poses:
                if point.marker or point.follow:
                    frame, _ = native.object_frame(session, client, deadline, handle, point.marker)
                    parent_poses[key] = mantini_pose.matrix_pose(frame)
                else:
                    try: parent_poses[key] = native.object_pose(session, client, deadline, handle)
                    except ValueError as exc:
                        if 'unseated, unattached' not in str(exc): raise
                        # Attached/seated previews need a world-space animated
                        # root frame, not their stored parent-local transform.
                        frame, _ = native.object_frame(session, client, deadline, handle)
                        parent_poses[key] = mantini_pose.matrix_pose(frame)
            return parent_poses[key]

        def refresh_point(member, name, point):
            """Snapshot a local point for this action; ongoing moves keep that goal."""
            if point.space == 'WORLD': return point
            from mantini_core import mantini_spatial_native as native; from mantini_core import mantini_pose
            parent = reference_pose(point)
            position, facing = mantini_pose.relative((point.x, point.y, point.z), point.yaw, point.pitch, point.roll, parent)
            resolved = replace(point, x=position[0], y=position[1], z=position[2], yaw=facing[0], pitch=facing[1], roll=facing[2], space='WORLD', use_xyz=True, marker='', follow=False)
            command = native.PointCommand(member.points, name, position, facing[0], facing[1])
            native.update_point(session, client, deadline, command, member.point_indices[name])
            member.resolved_points[name] = resolved
            return resolved

        def orient(member, name, point, handle=None, facing=False):
            relative = point.space != 'WORLD'
            point = member.resolved_points.get(name, point) if point.space != 'WORLD' else point
            if abs(point.roll) < 1e-9 and not relative: return
            from mantini_core import mantini_spatial_native as native; from mantini_core import mantini_pose
            handle = member.actor_handle if handle is None else handle
            yaw, pitch = point.yaw, point.pitch
            if facing or point.from_camera or point.scenario_reference:
                # Facing-point tasks and camera captures supply their own axis.
                _, forward, _ = native.object_pose(session, client, deadline, handle)
                yaw, pitch, _ = mantini_pose.angles(forward, (0, 0, 1))
            native.object_pose(session, client, deadline, handle, orientation=mantini_pose.basis(yaw, pitch, point.roll))

        def follow_point(member, point, handle):
            if not point.follow: return
            from mantini_core import mantini_spatial_native as native; from mantini_core import mantini_pose as pose
            parent = reference_handle(point)
            ancestor, visited = parent, set()
            while ancestor != 0xffffffff:
                if ancestor == handle or ancestor in visited or len(visited) >= 32:
                    raise MantiniError('Following would create an object attachment cycle')
                visited.add(ancestor)
                ancestor = native.object_parent(session, client, deadline, ancestor)
            if native.object_parent(session, client, deadline, handle) != 0xffffffff:
                raise MantiniError('Exit the vehicle or release the existing attachment before following')
            frame, node = native.object_frame(session, client, deadline, parent, point.marker)
            # Native attachments target animated nodes. Named markers retain
            # their local marker offset and orientation inside that node.
            position, facing = pose.relative((point.x, point.y, point.z), point.yaw, point.pitch, point.roll, pose.matrix_pose(frame))
            local_position, orientation = pose.local_pose(position, *pose.basis(*facing), node)
            member.following[handle] = parent  # Retain cleanup authority on a lost reply.
            role = 'vehicle' if handle == member.vehicle_handle else 'actor'
            member.follow_bindings[role] = point
            request(f'(if (and (>= (object_get_health {signed(parent)}) 0) (>= (object_get_health {signed(handle)}) 0)) (objects_attach {signed(parent)} {quote(point.marker)} {signed(handle)} ""))', 4)
            owned_slot = 2 * (state.rig, *state.rig.children).index(member) + (role == 'vehicle')
            native.place_attached(session, client, deadline, handle, parent, local_position, orientation, owned_slot=owned_slot)
            sample_inventory(member, request('(game_tick_get)', 8).value, force=True)

        def available_parent(point):
            if point.space in {'ACTOR', 'VEHICLE'}:
                parent = _reference_member(state.rig, point)
                handle = parent.actor_handle if point.space == 'ACTOR' else parent.vehicle_handle
                if handle is None: return None
            else: handle = reference_handle(point)
            if handle == 0xffffffff or request(f'(object_get_health {signed(handle)})', 6).value < 0: return None
            return handle

        def sample_inventory(member, tick, *, force=False):
            from mantini_core import mantini_actor_state as checkpoint
            if not checkpoint.supported(session) or member.actor_handle is None: return
            now = time.monotonic()
            # Console/profile changes can happen while simulation is paused.
            # Refresh those too, without making each live poll read inventory.
            if not force and 0 <= tick - member.inventory_sampled < 6 and now-member.inventory_sampled_at < .2: return
            found = checkpoint.inventory(session, client, deadline, member.actor_handle)
            if found is not None:
                member.inventory, member.inventory_sampled = found, tick
                member.inventory_sampled_at = now

        def sample_animation(member, tick):
            clip = member.animation
            if clip is None or 0 <= tick - clip.sampled < 6: return
            if member.actor_handle is None or request(f'(object_get_health {member.object_expression})', 6).value < 0: return
            remaining = request(f'(unit_get_custom_animation_time (unit {member.object_expression}))', 7).value
            if not request(f'(unit_is_playing_custom_animation (unit {member.object_expression}))', 5, allow_false=True).value:
                member.animation = None
                return
            clip.duration = max(clip.duration, remaining + clip.frame)
            if not clip.loop:
                if remaining <= 0:
                    member.animation = None
                    return
                clip.frame = max(clip.frame, clip.duration - remaining)
            clip.remaining, clip.sampled = remaining, tick
            from mantini_core import mantini_actor_state as checkpoint
            if checkpoint.supported(session):
                phase = checkpoint.animation(session, client, deadline, member.actor_handle)
                if phase is not None: clip.phase = phase

        def restore_actor_state(member):
            from mantini_core.mantini_commands import commands, result_kind
            # Only acknowledged, declarative settings are retained. Never replay
            # scripts, attacks or an entire task history. Active equipment and
            # reloads use bounded live checkpoints after declarative restoration.
            settings = [setting for kind, setting in member.actor_settings.items() if kind != 'BRAINDEAD']
            if 'BRAINDEAD' in member.actor_settings: settings.append(member.actor_settings['BRAINDEAD'])
            for setting in member.equipment_profiles:
                for expression in commands(setting, member.name, lambda _: '', actor_object=member.object_expression):
                    request(expression, result_kind(setting))
            from mantini_core import mantini_actor_state as checkpoint
            saved = None
            if member.inventory is not None and checkpoint.supported(session):
                saved = member.inventory
                if checkpoint.supports_loadout(session) and saved.vitality is not None:
                    saved, notice = checkpoint.recover_loadout(session, client, deadline, member.actor_handle, saved)
                    if notice: member.recovery_notice = (member.recovery_notice + ' ' + notice).strip()
                skipped = checkpoint.restore_inventory(session, client, deadline, member.actor_handle, saved)
                if skipped is None: raise MantiniError('Recovered actor changed before its inventory could be restored')
                if skipped:
                    member.recovery_notice = (member.recovery_notice + ' Actor restored; some inventory items changed, so their ammo or charges could not be restored.').strip()
                if checkpoint.supports_loadout(session) and not checkpoint.restore_vitality(session, client, deadline, member.actor_handle, saved):
                    raise MantiniError('Recovered actor changed before its health and shields could be restored')
            # Recreating inventory can draw a weapon and alter AI equipment
            # behavior. Apply the user's stance/stow settings to the new items.
            for setting in settings:
                for expression in commands(setting, member.name, lambda _: '', actor_object=member.object_expression):
                    request(expression, result_kind(setting))
            clip = member.animation
            if clip is not None:
                unit = f'(unit {member.object_expression})'
                if clip.loop:
                    request(f'(custom_animation_loop {unit} {_tag(clip.graph)} {quote(clip.name)} TRUE)', 5)
                elif clip.phase is not None:
                    request(f'(custom_animation {unit} {_tag(clip.graph)} {quote(clip.name)} TRUE)', 5)
                elif clip.remaining > 0:
                    request(f'(unit_custom_animation_at_frame {unit} {_tag(clip.graph)} {quote(clip.name)} TRUE {min(32767, clip.frame)})', 5)
                if clip.phase is not None:
                    if not checkpoint.seek_animation(session, client, deadline, member.actor_handle, clip.phase):
                        member.recovery_notice = (member.recovery_notice + ' Animation restarted; the engine selected a different clip, so its previous phase could not be restored.').strip()
                clip.sampled = -1
            if saved is not None:
                notice = checkpoint.restore_actions(session, client, deadline, member.actor_handle, saved)
                if notice: member.recovery_notice = (member.recovery_notice + ' ' + notice).strip()

        def restore_performance_state(member):
            if member.performance_role is not None and state.rig.performance_id is not None:
                from mantini_core import mantini_spatial_native as native
                ai = request(f'(object_get_ai {member.object_expression})').raw_value
                restored = native.restore_performance_actor(session, client, deadline,
                    state.rig.performance_id, member.actor_handle, ai, member.performance_role)
                if not restored:
                    member.performance_role = None
                    member.recovery_notice = 'Actor restored; its performance ended or its original role is unavailable. Play the performance again to restart it.'
                else: member.recovery_notice = ''

        def rebind_followers():
            from mantini_core import mantini_spatial_native as native
            for member in (state.rig, *state.rig.children):
                for role, point in tuple(member.follow_bindings.items()):
                    # The stored reference identifies the logical parent: a
                    # preview alias/actor number, scenario name or first player.
                    # Map changes discard this state before any rebinding.
                    child = getattr(member, role + '_handle')
                    if child is None or request(f'(object_get_health {signed(child)})', 6).value < 0:
                        previous = member.following.get(child)
                        if role not in member.follow_recovery:
                            # Recover only a tracked attachment whose old parent
                            # also disappeared. Ordinary actor death stays a death.
                            if previous is None or request(f'(object_get_health {signed(previous)})', 6).value >= 0:
                                member.follow_bindings.pop(role, None)
                                member.following.pop(child, None)
                                continue
                            member.follow_recovery.add(role)
                        parent = available_parent(point)
                        if parent is None or not request('(> game_speed 0)', 5, allow_false=True).value: continue
                        if deadline-time.monotonic() < 4: continue  # Leave enough time for one acknowledged spawn; try next update otherwise.
                        if member.recovery_count >= 8: raise MantiniError('Follower recovery limit reached; use Create / Respawn')
                        saved = dict(member.follow_bindings)
                        # Rebuild only this owned actor/vehicle pair, preserving
                        # other members and the attachment intents of dependents.
                        member.recovery_count += 1
                        erase_one(member, preserve_followers=True)
                        parent_poses.clear()
                        spawn_one(member, cleanup=False, placement=(role, point))
                        member.follow_bindings.update(saved)
                        member.follow_recovery.clear()
                        child = getattr(member, role + '_handle')
                    parent = available_parent(point)
                    if (member.following.get(child) == parent and parent is not None
                            and native.object_parent(session, client, deadline, child) == parent): continue
                    release_follow(member, child, keep_binding=True)
                    if parent is None: continue  # Wait for this logical parent to exist again.
                    if native.object_parent(session, client, deadline, child) != 0xffffffff:
                        member.follow_bindings.pop(role, None)
                        raise MantiniError('Follower was attached elsewhere; automatic rebinding stopped')
                    follow_point(member, point, child)

        def start_chase(member, task, point_owner, point_name, point, reference):
            if point.space == 'WORLD': raise MantiniError('Chasing needs an object-relative point; choose Player, Scenario Object or a preview reference')
            if point.space in {'ACTOR', 'VEHICLE'} and _reference_member(state.rig, point) is member:
                raise MantiniError('An actor cannot chase its own reference frame')
            cancel_movement(member)
            release_for_motion(member)
            tick = request('(game_tick_get)', 8).value
            member.chase = _Chase(task, point_owner, point_name, point, reference, tick)
            try: update_chase(member, tick)
            except Exception:
                cancel_movement(member)
                raise

        def update_chase(member, tick):
            from mantini_core import mantini_native as native
            from mantini_core.mantini_commands import commands
            chase = member.chase
            if tick < chase.tick or tick < chase.updated:
                raise MantiniError('Map reset or reverted; start chasing again')
            if tick - chase.updated < 6: return  # At most five updates per game second; pause freezes chasing.
            chase.updated = tick
            alive(member)
            parent = available_parent(chase.point)
            if parent == member.actor_handle or parent == member.vehicle_handle:
                raise MantiniError('An actor cannot chase itself or its own vehicle')
            if parent is None:
                cancel_movement(member, keep_chase=True)
                chase.position = None
                if tick - chase.tick >= chase.task.timeout_ticks: raise MantiniError('Chase target is absent; spawn its squad and start chasing again')
                return
            # Never keep a pose cached across respawn or a later operation.
            point = refresh_point(chase.point_owner, chase.point_name, chase.point)
            position = point.x, point.y, point.z
            distance = request(f'(objects_distance_to_point (ai_actors {member.ai_expression}) {quote(chase.reference)})', 6).value
            if not math.isfinite(distance) or distance < 0: raise MantiniError('Chase destination is unavailable')
            radius = chase.task.tolerance + (max(.1, chase.task.tolerance*.2) if chase.holding else 0)
            if distance <= radius:
                cancel_movement(member, keep_chase=True)
                chase.holding = True
                chase.tick = tick  # Timeout applies to each pursuit, not time spent holding range.
                if chase.task.wait: member.chase = None
                return
            chase.holding = False
            if tick - chase.tick >= chase.task.timeout_ticks:
                raise MantiniError(f'{member.alias} could not catch its target before the chase timeout')
            changed = chase.position is None or chase.parent != parent or math.dist(position, chase.position) >= max(.05, min(.25, chase.task.tolerance*.5))
            status = native.read_slot(session.process, member.movement_slot, member.movement_token)[1] if member.movement_token else native.DONE
            if status == native.FAILED: raise MantiniError('Chase movement failed; check pathfinding and the selected actor')
            if status not in (native.RUNNING, native.DONE): raise MantiniError('Chase movement state is unavailable; use Create / Respawn')
            if not changed and status == native.RUNNING: return
            # Some movement commands copy the goal when issued. Reissue only
            # after meaningful target motion, or completion outside the radius.
            begin_movement(state.rig, member, chase.task,
                commands(chase.task, member.name, lambda _: chase.reference, actor_object=member.object_expression), chase.reference, chasing=True)
            chase.position, chase.parent = position, parent

        def spawn_one(rig, cleanup=True, *, placement=None):
            role, point = placement if placement else ('vehicle' if rig.spec.vehicle else 'actor', rig.spec.origin)
            point_name = 'recovery' if placement else 'origin'
            if placement and point_name not in rig.point_indices:
                from mantini_core import mantini_spatial_native as native
                rig.point_indices[point_name] = native.create_point(session, client, deadline,
                    native.PointCommand(rig.points, point_name, (0,0,0), 0, 0))
            refresh_point(rig, point_name, point)
            if cleanup: erase_one(rig)
            if request(f'(ai_living_count {quote(rig.name)})', 7).value != 0:
                rig.ready = False
                raise MantiniError('Preview squad membership changed; use Create / Respawn')
            rig.vehicle_pending = bool(rig.spec.vehicle)
            rig.actor_pending = True
            if placement is None:
                rig.movement_settings.clear()
                rig.actor_settings.clear()
                rig.equipment_profiles.clear()
                rig.animation = None
                rig.performance_role = None
                rig.recovery_notice = ''
                rig.inventory, rig.inventory_sampled = None, -1
            rig.cleaned_up = False
            rig.movement_restore_braindead = False
            if placement is None: rig.braindead = False
            request(f'(mantini_set_squad_team {quote(rig.name)} {rig.spec.team})', 5)
            request(f'(ai_place {quote(rig.name)})', 4)
            # Placement may finish on a later simulation tick than the command
            # acknowledgement. Poll only the count; never repeat ai_place.
            until = min(deadline, time.monotonic() + 3.0)
            vehicle = (f'(ai_vehicle_get_from_spawn_point {quote(rig.name + "/origin")})'
                       if rig.spec.vehicle else None)
            while True:
                count = request(f'(ai_living_count {quote(rig.name)})', 7).value
                if count == 1 and rig.actor_handle is None:
                    handle = request(f'(ai_get_object {quote(rig.name)})').raw_value
                    if handle != 0xffffffff:
                        rig.actor_handle, rig.actor_pending = handle, False
                if vehicle is not None and rig.vehicle_handle is None:
                    handle = request(vehicle).raw_value
                    if handle != 0xffffffff:
                        rig.vehicle_handle, rig.vehicle_pending = handle, False
                has_vehicle = vehicle is None or rig.vehicle_handle is not None
                if count == 1 and rig.actor_handle is not None and has_vehicle:
                    break
                if count not in (0, 1) or time.monotonic() >= until:
                    raise MantiniError(f'{rig.alias} did not spawn correctly. Its character, weapons and vehicle must be active in this map zone; also check the start point and tool console')
                time.sleep(min(0.05, max(0, until - time.monotonic())))
            if placement and role == 'actor' and rig.spec.vehicle:
                request(f'(unit_exit_vehicle (unit {rig.object_expression}) 0)', 4)
            if placement:
                # Recast before attaching: Reach rejects candidates already
                # parented to another object. Placement then keeps the same role.
                rig.recovery_notice = ''
                restore_performance_state(rig)
            handle = getattr(rig, role + '_handle')
            if point.space != 'WORLD':
                obj = rig.vehicle_expression if role == 'vehicle' else rig.object_expression
                request(f'(object_teleport_to_ai_point {obj} {quote(rig.points + "/" + point_name)})', 4)
            orient(rig, point_name, point, handle)
            # Restore after teleporting but before attaching: Reach refuses to
            # activate equipment with an activation animation on parented units.
            # The native attachment/relative-pose path preserves that state.
            if placement: restore_actor_state(rig)
            # Attaching normally captures a fresh inventory checkpoint. Preserve
            # the old actor's values until they have been restored to this one.
            inventory = rig.inventory
            follow_point(rig, point, handle)
            if placement: rig.inventory = inventory
            if rig is state.rig and getattr(session, '_mantini_follow', False):
                follow(rig)

        def spawn(rig):
            rig.live_error = ''
            erase(rig)
            for member in _spawn_order(rig):
                member.recovery_count = 0
                if member.auto_spawn: spawn_one(member, cleanup=False)

        def respawn_group(members):
            # Remove companions before their shared vehicle/driver, and finish
            # all removals before reusing any of the group's squad names.
            if any(member is state.rig for member in members): refresh_follow(state.rig)
            for member in reversed(members): erase_one(member, wait=False, preserve_followers=True)
            for member in members: finish_removal(member)
            parent_poses.clear()
            for member in _spawn_order(state.rig, members): spawn_one(member, cleanup=False)
            parent_poses.clear()
            rebind_followers()

        rig = state.rig
        if expected_rig is not None and rig is not expected_rig: return 'Preview changed; live update discarded'
        if rig is not None and not exists(rig):
            # A fully-created unique squad disappearing indicates a map change.
            # Partial failures keep their allocation budget until process restart.
            if rig.ready:
                state.allocations = 0
                state.squad_allocations = 0
            # The map no longer contains our unique squads. Forget private
            # slot records without sending kills against potentially reused IDs.
            if hasattr(getattr(session, 'process', None), 'mantini_slots'):
                for member in (rig, *rig.children):
                    if member.movement_token:
                        session.process.write(session.process.mantini_slots + member.movement_slot * 16,
                            struct.pack('<IIII', 0xffffffff, member.movement_token, 0, 0))
            state.reusable.clear()
            state.rig = rig = None
        if action == 'CREATE':
            state.live_connections = getattr(session.info(), 'connections', 0)
            if rig is not None: rig.live_error = ''
            if rig is not None and all((m.ready or m.cleaned_up) and not m.objective_changed for m in (rig, *rig.children)) and rig.spec == spec:
                rig.owner = owner
                spawn(rig)
                return 'Preview respawned at its start point'
            for cached in state.reusable:
                if (cached.spec == spec and all(m.ready and not m.objective_changed for m in (cached, *cached.children))
                        and exists(cached)):
                    if rig is not None:
                        erase(rig)
                        if not any(item is rig for item in state.reusable): state.reusable.append(rig)
                    state.rig = rig = cached
                    rig.owner = owner
                    spawn(rig)
                    return 'Saved preview setup reused'
            if state.allocations >= MAX_SETUPS:
                raise MantiniError('Preview setup limit reached; reload the map before creating another setup')
            if state.squad_allocations + len(candidate.children) + 1 > MAX_RUNTIME_SQUADS:
                raise MantiniError('Runtime squad limit reached; reload the map before creating another setup')
            if rig is not None:
                erase(rig)
                if (all(m.ready and not m.objective_changed for m in (rig, *rig.children))
                        and not any(item is rig for item in state.reusable)):
                    state.reusable.append(rig)
            state.rig = rig = candidate  # Keep ownership even if a reply is lost.
            state.allocations += 1
            for member in _spawn_order(rig):
                state.squad_allocations += 1
                member.created = True  # Retain cleanup authority on a lost reply.
                request(f'(mantini_create_runtime_squad {quote(member.name)})', 5)
                cell = request(f'(mantini_add_cell_to_runtime_squad {quote(member.name)} {_tag(member.spec.character)})', 8).value
                if type(cell) is not int or not 0 <= cell <= 32767:
                    raise MantiniError('The tool could not create the character cell')
                for expression in _setup_commands(member, cell):
                    from mantini_core import mantini_spatial_native as spatial_native
                    if isinstance(expression, spatial_native.PointCommand):
                        member.point_indices[expression.name] = spatial_native.create_point(session, client, deadline, expression)
                        source = (dict((f'p{i}', p) for i, (_, p) in enumerate(member.spec.extra_points)).get(expression.name)
                                  if expression.name.startswith('p') else getattr(member.spec, expression.name))
                        if source is not None and (expression.name == 'origin' or source.space not in {'ACTOR', 'VEHICLE'}):
                            refresh_point(member, expression.name, source)
                    else: request(expression, 5)
                member.ready = True
                if member.auto_spawn: spawn_one(member, cleanup=False)
            return f'Reach preview created: {len(rig.children) + 1} actor(s)'
        if rig is None:
            if action == 'STOP':
                return 'No Mantini preview remains in this map'
            raise MantiniError('Preview setup is absent; use Create / Respawn after loading the map')
        if owner is not None and rig.owner != owner:
            raise MantiniError('Preview ownership changed; run the task set again')
        if action == 'STOP':
            erase(rig, wait=False)
            return 'Preview stopped; actors and vehicles will be removed on the next game tick'
        if action == 'CANCEL_MOVEMENT':
            cancel_all(rig)
            for member in (rig, *rig.children): release_follow(member)
            return 'Movement stopped'
        if action == 'STOP_TRACKING':
            cancel_all(rig)
            for member in (rig, *rig.children):
                member.follow_bindings.clear(); member.follow_recovery.clear()
            return 'Chasing and automatic rebinding stopped'
        if action == 'RELEASE_FOLLOW':
            for member in (rig, *rig.children): release_follow(member)
            return 'Continuous following released; preview objects keep their current world positions'
        if action == 'LIVING':
            members = [member for member in (rig, *rig.children) if member.auto_spawn or member.actor_handle is not None]
            return all(member.actor_handle is not None and
                       request(f'(object_get_health {member.object_expression})', 6).value > 0 for member in members)
        if action == 'PERFORMANCE_STOP':
            stop_performance(rig)
            return 'Preview performance stopped'
        if not rig.ready:
            raise MantiniError('Setup did not finish; use Create / Respawn')
        if rig.live_error: raise MantiniError(rig.live_error)
        if getattr(session.info(), 'connections', 0) != state.live_connections:
            rig.live_error = 'Connection changed; chasing and rebinding stopped without replay. Use Create / Respawn to resume'
            cancel_all(rig)
            for member in (rig, *rig.children):
                member.follow_bindings.clear(); member.follow_recovery.clear()
            raise MantiniError(rig.live_error)
        if action != 'LIVE':
            rebind_followers()
            if any(m.follow_recovery for m in (rig, *rig.children)) and not (action == 'TASK' and task.kind == 'SPAWN_SQUAD'):
                raise FollowerRecoveryPending('Waiting for the follower parent to return; resume the game if paused')
        if action == 'LIVE':
            try:
                rebind_followers()
                tick = request('(game_tick_get)', 8).value
                for member in (rig, *rig.children):
                    if member.chase: movement_state(member, tick)
                    if member.follow_bindings:
                        sample_animation(member, tick)
                        sample_inventory(member, tick)
            except Exception as exc:
                rig.live_error = f'Live tracking stopped: {exc}; use Create / Respawn to resume'
                cancel_all(rig)
                for member in (rig, *rig.children):
                    member.follow_bindings.clear(); member.follow_recovery.clear()
                raise
            count = sum(m.chase is not None for m in (rig, *rig.children))
            notices = '; '.join(dict.fromkeys(m.recovery_notice for m in (rig, *rig.children) if m.recovery_notice))
            return notices or (f'{count} actor(s) chasing' if count else '')
        def targets(alias, allow_unspawned=False):
            selected = tuple(c for c in (rig, *rig.children) if c.alias == alias)
            if not selected or not allow_unspawned and not all(c.ready for c in selected):
                raise MantiniError(f'Squad setup is absent: {alias}')
            return selected

        def vehicle_target(alias):
            selected = tuple(member for member in targets(alias) if member.spec.vehicle)
            if len(selected) != 1:
                raise MantiniError(f'Choose a vehicle squad: {alias}')
            vehicle = selected[0].vehicle_expression
            if request(f'(object_get_health {vehicle})', 6).value < 0:
                raise MantiniError(f'Owned vehicle is absent: {alias}; spawn its squad first')
            return vehicle
        def restore_squads(selected):
            # Some AI APIs silently ignore actor references. Restore every
            # surviving owned actor's squad after vehicle migration, then
            # verify that a squad command cannot touch an unrelated actor.
            for member in (rig, *rig.children):
                if member.actor_handle is None: continue
                if request(f'(ai_living_count {member.ai_expression})', 7).value != 1: continue
                if (request(f'(ai_living_count {quote(member.name)})', 7).value > 0
                        and request(f'(ai_get_object {quote(member.name)})').raw_value == member.actor_handle): continue
                request(f'(ai_migrate {member.ai_expression} {quote(member.name)})', 4)
            until = min(deadline, time.monotonic() + 1)
            for member in selected:
                while True:
                    if (request(f'(ai_living_count {quote(member.name)})', 7).value == 1
                            and request(f'(ai_get_object {quote(member.name)})').raw_value == member.actor_handle): break
                    if time.monotonic() >= until:
                        rig.ready = False  # Create allocates fresh names on retry.
                        raise MantiniError('Preview squad membership changed; use Create / Respawn')
                    time.sleep(.02)
        if action == 'PERFORMANCE_PLAY':
            members = (rig, *rig.children)
            for member in members: release_follow(member)
            for member in members: alive(member)
            for name in scenario_cast:
                if request(f'(ai_living_count {quote(name)})', 7).value < 1:
                    raise MantiniError(f'Spawn the scenario squad before casting: {name}')
            cancel_all(rig)
            stop_performance(rig)
            restore_squads(members)
            result = request(f'(performance_new {quote(performance)} FALSE)', 8)
            if result.raw_value == 0xffffffff:
                raise MantiniError('Could not create the performance; load the saved scenario and stop any existing instance first')
            rig.performance_id = result.value
            for member in members:
                member.animation = None
                member.recovery_notice = ''
            for name in (tuple(member.name for member in members) + tuple(dict.fromkeys(scenario_cast))):
                request(f'(cast_squad_in_performance {result.value} {quote(name)})', 4)
            request(f'(performance_begin {result.value})', 4)
            from mantini_core import mantini_spatial_native as native
            if getattr(session.process, 'mantini_pose_version', 0) >= 4:
                roles = native.performance_actors(session, client, deadline, rig.performance_id)
                for member in members:
                    member.performance_role = roles.get(member.actor_handle)
            return f'Performance started: {performance} (instance {result.value})'
        if action == 'RESTART':
            # Reset Position in a loop preserves the actor and camera target.
            # Death is handled by the runner; it never silently revives an actor.
            for member in targets('User Squad'): alive(member)
            for member in targets('User Squad'):
                cancel_movement(member)
                release_follow(member)
                request(f'(unit_stop_custom_animation (unit {member.object_expression}))', 4)
                member.animation = None
                refresh_point(member, 'origin', member.spec.origin)
                request(f'(object_teleport_to_ai_point {member.object_expression} {quote(member.spec.origin.scenario_reference or member.points + "/origin")})', 4)
                orient(member, 'origin', member.spec.origin)
                follow_point(member, member.spec.origin, member.actor_handle)
            return 'User Squad reset to its start point'
        if action in {'PLAY', 'PLAY_LOOP'}:
            selected = targets(target)
            for member in selected:
                cancel_movement(member)
                if member.spec.character.casefold() != character.casefold():
                    raise MantiniError('Character changed; use Create / Respawn before playing')
            if reset_position: respawn_group(selected)
            else:
                for member in selected: alive(member)
            for member in selected:
                member.animation = None  # A lost reply must not restore the old clip.
                request(f'({"custom_animation_loop" if action == "PLAY_LOOP" else "custom_animation"} (unit {member.object_expression}) {_tag(graph)} {quote(animation)} TRUE)', 5)
                remaining = request(f'(unit_get_custom_animation_time (unit {member.object_expression}))', 7).value
                member.animation = _Animation(graph, animation, action == 'PLAY_LOOP', max(0, remaining), max(0, remaining))
                if member.follow_bindings: sample_animation(member, request('(game_tick_get)', 8).value)
            return 'Animation started'
        if action != 'STATUS' and not (action == 'TASK' and task.kind == 'SPAWN_SQUAD'): alive(rig)
        if action in {'TASK', 'SEATED', 'ARRIVAL'}:
            from mantini_core.mantini_tasks import VEHICLE_TARGET_TASKS, VEHICLE_ACTOR_TASKS, THREADED_TASKS
            from mantini_core.mantini_commands import SQUAD_TASKS
            selected = targets(task.target, allow_unspawned=task.kind == 'SPAWN_SQUAD')
            if task.kind in {'SCRIPT', 'PRINT'} and not task.script_each:
                selected = selected[:1]
            if task.kind == 'CLEANUP_EXTRAS':
                for member in rig.children:
                    if member.alias != 'User Squad':
                        erase_one(member)
                        member.ready = False
                        member.cleaned_up = True
                return task.label
            if task.kind == 'SPAWN_SQUAD':
                respawn_group(selected)
                return task.label
            if task.kind == 'STOP_CHASE':
                for member in selected:
                    if member.chase: cancel_movement(member)
                return task.label
            if task.kind in VEHICLE_TARGET_TASKS:
                vehicle_target(task.target)
                selected = tuple(member for member in selected if member.spec.vehicle)
            vehicle = vehicle_target(task.vehicle) if task.kind in VEHICLE_ACTOR_TASKS else None
            if task.kind in {'SEE_SQUAD', 'SHOOT_SQUAD', 'ACTION_SQUAD'}:
                for other in targets(task.other): alive(other)
            if action == 'SEATED':
                seated = True
                for member in selected:
                    alive(member)
                    result = request(f'(vehicle_test_seat_unit {vehicle} {quote(task.seat)} (unit {member.object_expression}))', 5, allow_false=True).value
                    seated = seated and result
                return request('(game_tick_get)', 8).value, seated
            if task.kind not in VEHICLE_TARGET_TASKS:
                for member in selected: alive(member)
            if action == 'TASK' and task.kind in {'ENTER_VEHICLE', 'ENTER_IMMEDIATE', 'GO_TO_VEHICLE'}:
                # Reach ignores an AI entry request for an actor already seated
                # elsewhere. Report this before sending any of the group orders.
                for member in selected:
                    current = request(f'(unit_get_vehicle (unit {member.object_expression}))').raw_value
                    if current != 0xffffffff and not request(
                            f'(vehicle_test_seat_unit {vehicle} {quote(task.seat)} (unit {member.object_expression}))',
                            5, allow_false=True).value:
                        raise MantiniError(f'{member.alias} is already in a different vehicle seat; '
                            f'add Exit Vehicle and a Sleep before entering {task.vehicle}/{task.seat}. '
                            'Enable Wait for Completion to verify the requested entry')
            if task.kind in SQUAD_TASKS:
                restore_squads((*selected, *targets(task.other)) if task.kind == 'SEE_SQUAD' else selected)
            if task.kind == 'SCRIPT':
                from mantini_core.mantini_scripts import references
                for alias in references(task.script)['squads']:
                    restore_squads(targets(alias))
            if task.kind in {'USE_EQUIPMENT', 'EQUIPMENT_POINT', 'EQUIPMENT_TARGET'} and action == 'TASK':
                for member in selected:
                    if not request(f'(unit_has_any_equipment (unit {member.object_expression}))', 5, allow_false=True).value:
                        raise MantiniError(f'{member.alias} has no equipment; choose an equipped character or apply a suitable starting profile')
            if action == 'TASK' and task.kind == 'BOARD_VEHICLE':
                for member in selected:
                    current = request(f'(unit_get_vehicle (unit {member.object_expression}))').raw_value
                    if current == 0xffffffff and task.value:
                        continue  # Command-script approach to the explicit boarding seat.
                    if not request(f'(vehicle_test_seat_unit {vehicle} "" (unit {member.object_expression}))', 5, allow_false=True).value:
                        raise MantiniError('Actor must be in its owned vehicle before boarding another seat')
                    if task.value and not any(request(
                            f'(vehicle_test_seat_unit {vehicle} {quote(seat)} (unit {member.object_expression}))',
                            5, allow_false=True).value for seat in (task.value, task.seat)):
                        raise MantiniError(f'{member.alias} is in another seat; exit before approaching boarding seat {task.value}')
            def point_reference(name):
                for index, (key, point) in enumerate(rig.spec.extra_points):
                    if key == name:
                        return point.scenario_reference or rig.points + f'/p{index}'
                raise MantiniError(f'Task point is absent: {name}; run the task set again')
            if action == 'ARRIVAL':
                tick = request('(game_tick_get)', 8).value
                finished = True
                for member in selected:
                    done = movement_state(member, tick)
                    finished = finished and done
                return tick, finished
            from mantini_core.mantini_tasks import point_references
            if task.kind == 'TELEPORT' and task.facing and any(key == task.point and point.follow for key, point in rig.spec.extra_points):
                raise MantiniError('Continuous following uses the point orientation; clear Facing Point or disable Follow Continuously')
            for name in set(point_references(task)):
                for index, (key, point) in enumerate(rig.spec.extra_points):
                    if key == name: refresh_point(rig, f'p{index}', point)
            equipment_targets = {}
            equipment_pending = {}
            if task.kind in {'USE_EQUIPMENT','EQUIPMENT_POINT','EQUIPMENT_TARGET'}:
                from mantini_core import mantini_actor_state as actor_state
                # Snapshot the whole selection before starting any activation.
                for member in selected:
                    inventory = actor_state.inventory(session,client,deadline,member.actor_handle)
                    if inventory is None or inventory.equipment.definition == actor_state.NONE:
                        raise MantiniError(f'{member.alias} has no readable equipped ability')
                    eq = inventory.equipment
                    pending = bool(eq.active or eq.recovery_ticks > 0 or eq.energy < .999)
                    if pending and not task.enabled:
                        raise MantiniError(f'{member.alias} equipment is active or recharging; enable Wait for Equipment Ready or add a wait')
                    equipment_pending[member.name] = (inventory,pending)
            if task.kind == 'EQUIPMENT_TARGET':
                from mantini_core import mantini_actor_state as actor_state; from mantini_core import mantini_spawn_state as spawned
                if getattr(session.process, 'mantini_pose_version', 0) < 8:
                    raise MantiniError('Targeted equipment needs TagTest relaunched through updated Foundry')
                # Validate the whole selection before activating any of its actors.
                for member in selected:
                    inventory = equipment_pending[member.name][0]
                    if inventory is None or inventory.equipment.type_mask != spawned.SPAWNER:
                        raise MantiniError(f'{member.alias} needs deployable equipment such as Drop Shield; self-effects and holograms use Use Equipment')
                    eq, child = inventory.equipment, inventory.spawned
                    equipment_targets[member.name] = (member.actor_handle, eq.definition,
                        child.handle if child and child.kind else None, point_reference(task.point))
            from mantini_core.mantini_commands import result_kind
            for member in selected:
                if task.kind == 'EQUIPMENT_PROFILE' and not task.enabled and len(member.equipment_profiles) >= 64:
                    raise MantiniError('Equipment recovery history is full; apply a Reset equipment profile or use Create / Respawn')
                if task.kind in {'CHASE', 'FLY_CHASE'}:
                    index, point = next(((i, p) for i, (key, p) in enumerate(rig.spec.extra_points) if key == task.point), (None, None))
                    if point is None: raise MantiniError('Choose a relative point to chase')
                    start_chase(member, task, rig, f'p{index}', point, point_reference(task.point))
                    continue
                if task.kind in VEHICLE_ACTOR_TASKS | {'TELEPORT', 'TELEPORT_VEHICLE', 'SET_OBJECTIVE', 'SET_TASK', 'EXIT_VEHICLE'}:
                    release_for_motion(member)
                if task.kind in VEHICLE_ACTOR_TASKS | {'TELEPORT', 'TELEPORT_VEHICLE', 'SET_OBJECTIVE', 'SET_TASK', 'EXIT_VEHICLE', 'BRAINDEAD'}:
                    cancel_movement(member)
                if task.kind in {'SET_OBJECTIVE', 'SET_TASK'}:
                    # Assignment changes the squad definition, including after
                    # a lost reply. Do not reuse that definition in a new run.
                    member.objective_changed = True
                expressions = commands(task, member.name, point_reference,
                    lambda alias: tuple(m.name for m in targets(alias)), vehicle_target,
                    member.object_expression, lambda alias: tuple(m.object_expression for m in targets(alias)))
                if task.kind in THREADED_TASKS:
                    goal = point_reference(task.point) if task.point else ''
                    if member.name in equipment_pending and equipment_pending[member.name][1]:
                        inventory = equipment_pending[member.name][0]
                        cancel_movement(member)
                        member.movement_task = task
                        member.equipment_pending = (member.actor_handle,inventory.equipment.definition,task,expressions,goal,request('(game_tick_get)',8).value)
                        continue
                    begin_movement(rig, member, task, expressions, goal,
                                   equipment_target=equipment_targets.get(member.name),vehicle=vehicle or '')
                    continue
                if any('unit_stop_custom_animation' in expr for expr in expressions) or task.kind in {'SCRIPT', 'ACTIVITY', 'POSTURE', 'STANCE'}:
                    member.animation = None
                for expression in expressions:
                    result = request(expression, result_kind(task))
                    if task.kind == 'LOAD_VEHICLE' and result.value < 1:
                        raise MantiniError(f'No actor entered {task.vehicle}/{task.seat}; check seats and reservations')
                if task.kind == 'EQUIPMENT_PROFILE':
                    if task.enabled: member.equipment_profiles.clear()
                    member.equipment_profiles.append(task)
                if task.kind in {'CROUCH', 'WALK', 'STOW', 'LOWER_WEAPON', 'VEHICLE_BOOST', 'COMBAT_STATUS', 'MOVEMENT_MODE', 'BERSERK'}:
                    member.movement_settings.pop(task.kind, None)
                    member.movement_settings[task.kind] = task
                if task.kind in {'CROUCH', 'WALK', 'STOW', 'LOWER_WEAPON', 'VEHICLE_BOOST', 'COMBAT_STATUS', 'MOVEMENT_MODE', 'BERSERK',
                                 'TEAM', 'WEAPON_UP', 'INVULNERABLE', 'BRAINDEAD', 'STANCE', 'AIM_STILL', 'PLAYFIGHT', 'POSTURE', 'ACTIVITY'}:
                    member.actor_settings.pop(task.kind, None)
                    member.actor_settings[task.kind] = task
                if task.kind == 'POSTURE_EXIT': member.actor_settings.pop('POSTURE', None)
                if task.kind == 'ACTIVITY_STOP': member.actor_settings.pop('ACTIVITY', None)
                if task.kind == 'BRAINDEAD': member.braindead = task.enabled
                if task.kind in {'TELEPORT', 'TELEPORT_VEHICLE'}:
                    for index, (key, point) in enumerate(rig.spec.extra_points):
                        if key == task.point:
                            orient(rig, f'p{index}', point, member.vehicle_handle if task.kind == 'TELEPORT_VEHICLE' else member.actor_handle, facing=bool(task.facing))
                            follow_point(member, point, member.vehicle_handle if task.kind == 'TELEPORT_VEHICLE' else member.actor_handle)
                if member.follow_bindings and task.kind == 'EQUIPMENT_PROFILE':
                    sample_inventory(member, request('(game_tick_get)', 8).value, force=True)
            return task.label
        if action in {'SAMPLE', 'MOVEMENTS'}:
            tick = request('(game_tick_get)', 8).value
            complete = True
            for member in (rig, *rig.children):
                complete = movement_state(member, tick) and complete
            if action == 'MOVEMENTS': return tick, complete
            remaining = 0
            for member in targets(target):
                alive(member)
                remaining = max(remaining, request(f'(unit_get_custom_animation_time (unit {member.object_expression}))', 7).value)
                sample_animation(member, tick)
            return tick, remaining
        if action == 'WEAPON_UP':
            selected = targets('User Squad')
            for member in selected: alive(member)
            restore_squads(selected)
            for member in selected:
                request(f'(ai_set_weapon_up {quote(member.name)} {"TRUE" if weapon_up else "FALSE"})', 4)
                from mantini_core.mantini_tasks import Task
                member.actor_settings.pop('WEAPON_UP', None)
                member.actor_settings['WEAPON_UP'] = Task('WEAPON_UP', enabled=weapon_up)
            return 'Weapon stance applied'
        if action in {'TELEPORT_START', 'TELEPORT_DESTINATION'}:
            point_name = 'origin' if action == 'TELEPORT_START' else 'destination'
            for member in targets('User Squad'): alive(member)
            for member in targets('User Squad'):
                cancel_movement(member)
                release_follow(member)
                point = getattr(member.spec, point_name)
                refresh_point(member, point_name, point)
                request(f'(unit_stop_custom_animation (unit {member.object_expression}))', 4)
                member.animation = None
                request(f'(object_teleport_to_ai_point {member.object_expression} {quote(point.scenario_reference or member.points + "/" + point_name)})', 4)
                orient(member, point_name, point)
                follow_point(member, point, member.actor_handle)
            return f'User Squad teleported to {point_name}'
        if action == 'FOLLOW':
            follow(rig)
            session._mantini_follow = True
            return 'Camera following the preview character'
        if action in {'MOVE', 'RETURN', 'CHASE'}:
            point_name = 'destination' if action in {'MOVE', 'CHASE'} else 'origin'
            from mantini_core.mantini_tasks import Task
            from mantini_core.mantini_commands import commands as movement_commands
            move_task = Task('CHASE' if action == 'CHASE' else 'GO_TO', point=point_name, wait=action != 'CHASE')
            for member in targets('User Squad'): alive(member)
            for member in targets('User Squad'):
                point = getattr(member.spec, point_name)
                refresh_point(member, point_name, point)
                reference = point.scenario_reference or member.points + '/' + point_name
                if action == 'CHASE':
                    start_chase(member, move_task, member, point_name, point, reference)
                    continue
                begin_movement(rig, member, move_task, movement_commands(move_task, member.name, lambda _: reference,
                                                     actor_object=member.object_expression), reference)
            return 'Chasing destination until stopped' if action == 'CHASE' else f'Moving to {point_name}; use Check Status to inspect progress'
        selected = targets(target)
        living = sum(member.actor_handle is not None and
                     request(f'(object_get_health {member.object_expression})', 6).value > 0 for member in selected)
        if living != len(selected):
            return f'{target}: {living}/{len(selected)} actors alive; use Create / Respawn or Test Squad to restore the group'
        for member in selected: alive(member)
        tick = request('(game_tick_get)', 8).value
        moving = 0
        for member in selected:
            if member.movement_token:
                try: moving += not movement_state(member, tick)
                except Exception:
                    cancel_movement(member)
                    raise
        chasing = sum(member.chase is not None for member in selected)
        movement = (f'; {moving} actor(s) moving' if moving else '') + (f'; {chasing} actor(s) chasing' if chasing else '')
        # Distances show actual progress, including when pathfinding cannot
        # reach a point, instead of treating an idle state as arrival.
        distances = []
        for point_name in ('origin', 'destination'):
            group_distances = []
            for member in selected:
                point = getattr(member.spec, point_name)
                reference = point.scenario_reference or member.points + '/' + point_name
                distance = request(f'(objects_distance_to_point (ai_actors {member.ai_expression}) {quote(reference)})', 6).value
                if not math.isfinite(distance) or distance < 0:
                    raise MantiniError('Preview point is unavailable; use Create / Respawn')
                group_distances.append(distance)
            distances.append(max(group_distances))
        ticks = max(request(f'(unit_get_custom_animation_time (unit {member.object_expression}))', 7).value for member in selected)
        return (f'{target}: {len(selected)} actor(s) alive; furthest from start: {distances[0]:.2f}; '
                f'destination: {distances[1]:.2f}; animation ticks remaining: {ticks}{movement}')

    return session._submit_operation(operation, timeout)


DEBUG_FLAGS = {
    'objects': ('Debug Objects', 'debug_objects'),
    'vectors': ('Unit Vectors', 'debug_objects_position_velocity'),
    'bounds': ('Bounding Spheres', 'debug_objects_bounding_spheres'),
    'physics': ('Physics Model', 'debug_objects_physics_models'),
    'collision': ('Collision Model', 'debug_objects_collision_models'),
    'nodes': ('Render Model Nodes', 'render_model_nodes'),
    'markers': ('Render Model Markers', 'render_model_markers'),
    'animation': ('Debug Animation', 'debug_objects_animation'),
    'names': ('Object Names', 'debug_objects_names'),
    'player_only': ('Player Only', 'debug_objects_player_only'),
    'map_info': ('Map Info', 'map_info_debug'),
}


def control(session, action, *, speed=1.0, flags=None, scenario='', animation_debug=None, preview_only=False):
    """Explicit game-wide preview controls; never submitted from RNA updates."""
    if session.protocol.game not in SUPPORTED_GAMES or session.info().state != 'connected':
        raise MantiniError('Connect a Reach tool first')
    if action == 'SPEED':
        if not math.isfinite(speed) or not 0 <= speed <= 10:
            raise ValueError('Game speed must be between 0 and 10')
        commands = [f'(set game_speed {speed:.9g})']
    elif action == 'FREE_CAMERA':
        commands = ['(director_debug_camera TRUE)']
    elif action == 'PLAYER_CAMERA':
        commands = ['(director_debug_camera FALSE)',
                    '(camera_set_target (player_get 0) (player_get 0))',
                    '(camera_set_mode (player_get 0) 0)']
    elif action == 'DEBUG':
        if type(preview_only) is not bool: raise ValueError('Invalid preview debug filter')
        flags = dict(flags or {})
        if set(flags) != set(DEBUG_FLAGS) | {'motion_blur'} or any(type(v) is not bool for v in flags.values()):
            raise ValueError('Choose the complete debug settings')
        commands = [f'(set {variable} {"TRUE" if flags[key] else "FALSE"})'
                    for key, (_, variable) in DEBUG_FLAGS.items()]
        commands.append(f'(motion_blur {"TRUE" if flags["motion_blur"] else "FALSE"})')
    elif action == 'ANIMATION_DEBUG':
        values = dict(animation_debug or {})
        if (set(values) != {'enabled', 'view', 'blend', 'horizontal', 'vertical'} or type(values['enabled']) is not bool
                or type(values['view']) is not int or not 0 <= values['view'] <= 4 or not isinstance(values['blend'], str)):
            raise ValueError('Invalid animation debug settings')
        for key in ('horizontal', 'vertical'):
            if not isinstance(values[key], (int, float)) or not math.isfinite(values[key]) or not -1 <= values[key] <= 1:
                raise ValueError('Animation blend inputs must be between -1 and 1')
        commands = [f'(set g_animation_debug_rendering_on {"TRUE" if values["enabled"] else "FALSE"})',
                    f'(set g_animation_debug_view_type_selected {values["view"]})',
                    f'(set debug_animation_override_blend_channel_input {quote(values["blend"]) if values["blend"] else "NONE"})',
                    f'(set debug_animation_blend_test_horizontal {values["horizontal"]:.9g})',
                    f'(set debug_animation_blend_test_vertical {values["vertical"]:.9g})']
    elif action == 'RESET_MAP':
        commands = ['(map_reset)']
    elif action == 'LOAD_MAP':
        path = tag_path(Path(session.project_path) / 'tags', scenario, 'scenario')
        commands = [f'(game_start {_tag(path)})']
    else:
        raise ValueError('Unknown Mantini control')
    for command in commands:
        encode_expression(command, session.protocol)

    def operation(client, deadline):
        operation_commands = list(commands)
        if action == 'DEBUG':
            target = 'NONE'
            if preview_only:
                rig = getattr(getattr(session, '_mantini_state', None), 'rig', None)
                if rig is None or rig.actor_handle is None: raise MantiniError('Create a preview before filtering debug output')
                target = rig.object_expression
                result = client.request(f'(object_get_health {target})', max(.01, deadline - time.monotonic()))
                if result.type_id != 6 or result.value <= 0: raise MantiniError('Create a living preview before filtering debug output')
            operation_commands.append(f'(set debug_objects_object {target})')
        if action == 'PLAYER_CAMERA':
            result = client.request('(object_get_health (player_get 0))', max(.01, deadline - time.monotonic()))
            if result.type_id != 6 or result.value < 0:
                raise MantiniError('No player camera is available')
        for command in operation_commands:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('Mantini control timed out; earlier settings may have applied')
            client.request(command, remaining)
        if action in {'FREE_CAMERA', 'PLAYER_CAMERA'}:
            session._mantini_follow = False
        return {'SPEED': f'Game speed: {speed:g}', 'FREE_CAMERA': 'Free camera enabled',
                'PLAYER_CAMERA': 'Player camera restored', 'DEBUG': 'Debug settings applied',
                'ANIMATION_DEBUG': 'Animation debug and blend inputs applied',
                'RESET_MAP': 'Map reset requested; create the preview again',
                'LOAD_MAP': 'Map load requested; wait for loading to finish before creating the preview'}[action]
    return session._submit_operation(operation, 5.0)
