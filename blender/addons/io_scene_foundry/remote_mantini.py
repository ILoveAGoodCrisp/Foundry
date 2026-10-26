"""Reach Mantini preview operations, independent of Blender.

Only short requests use the existing session worker; movement runs in private
native command threads in the verified TagTest build. Runtime
definitions are retained until the map is reloaded; cleanup erases our actors and vehicles,
never all AI, scripts or point sets. No requests are automatically replayed.

The loaded map must already make the chosen units, weapons and vehicles active in its zone.
Manual points use Reach's XY-only command.
"""
from dataclasses import dataclass, field, replace
from collections import Counter
import math
from pathlib import Path
import struct
import time
import uuid

from .reach_model import quote
from .reach_remote_command import encode_expression

SUPPORTED_GAMES = frozenset({'reach'})
MAX_SETUPS = 8
MAX_RUNTIME_SQUADS = 64
# Reach's Mantini string parser uses these engine team names. H3's flood,
# sentinel and neutral names trigger a fatal assertion in Reach TagTest.
TEAMS = ('default', 'player', 'human', 'covenant', 'brute', 'mule', 'spare', 'covenant_player')


class MantiniError(RuntimeError):
    pass


@dataclass(frozen=True)
class Point:
    x: float = 0.0
    y: float = 0.0
    yaw: float = 0.0
    pitch: float = 0.0
    from_camera: bool = False
    scenario_reference: str = ''

    def validate(self):
        if not isinstance(self.scenario_reference, str):
            raise ValueError('Invalid map point reference')
        if self.scenario_reference:
            if len(self.scenario_reference) > 512 or '/' not in self.scenario_reference:
                raise ValueError('A map point needs a point-set/name reference')
            quote(self.scenario_reference)
        if not all(math.isfinite(v) and abs(v) <= 100000 for v in (self.x, self.y, self.yaw, self.pitch)):
            raise ValueError('Point coordinates and angles must be finite and within 100000')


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


@dataclass(frozen=True)
class CharacterInfo:
    character: str
    graph: str
    animations: tuple[str, ...]
    variants: tuple[str, ...]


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
    movement_verified: bool = False
    movement_settings: dict = field(default_factory=dict)
    braindead: bool = False
    movement_restore_braindead: bool = False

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


def read_character(tags_root, character):
    """Resolve inherited character units and read graph options without saving."""
    from .tags.ai import AIUnitDocument
    from .tags.backend import TagDocument, read_only_tags
    from .tags.object import ObjectDocument
    from .tags.model import ModelDocument

    character = tag_path(tags_root, character, 'character')
    kwargs = dict(tags_root=tags_root, game='reach', must_exist=True)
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
    return CharacterInfo(character, graph_path, names, variants)


def read_vehicle_seats(tags_root, vehicle):
    """Include seats on variant child vehicles, as Bonobo's picker did."""
    from .tags.backend import TagDocument, read_only_tags
    from .tags.object import ObjectDocument
    path = tag_path(tags_root, vehicle, 'vehicle')
    pending, visited, seats = [path], set(), []
    kwargs = dict(tags_root=tags_root, game='reach', must_exist=True)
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


def read_objectives(tags_root, scenario):
    """Read unambiguous objective/task names without saving the scenario."""
    from .tags.backend import TagDocument, read_only_tags
    scenario = tag_path(tags_root, scenario, 'scenario')
    entries = []
    with read_only_tags():
        with TagDocument(scenario, tags_root=tags_root, game='reach', must_exist=True) as doc:
            for row in doc.block(doc.tag.root(), 'ai objectives'):
                name = str(doc.value(row, 'name') or '')
                tasks = tuple(str(doc.value(task, 'name') or '') for task in doc.block(row, 'tasks'))
                entries.append((name, tasks))
    # Shipped campaign scenarios contain duplicate task names. Those cannot
    # be selected reliably by string_id; keep all other bindings available.
    names = Counter(name for name, _ in entries)
    return {name: tuple(task for task, count in Counter(tasks).items() if task and count == 1)
            for name, tasks in entries if name and names[name] == 1}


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
    return (f'(mantini_add_runtime_point_to_set {args}'
            f'{point.x:.9g} {point.y:.9g} {point.yaw:.9g} {point.pitch:.9g})')


def _setup_commands(rig, cell):
    name, spec = quote(rig.name), rig.spec
    spawn = quote(rig.name + '/origin')
    return (
        f'(mantini_create_runtime_point_set {quote(rig.points)})',
        _point_command(rig, 'origin', spec.origin),
        _point_command(rig, 'destination', spec.destination),
        *(_point_command(rig, f'p{index}', point) for index, (_, point) in enumerate(spec.extra_points) if not point.scenario_reference),
        f'(mantini_add_starting_location_to_squad {name} "origin" {cell} {quote(rig.points + "/origin")})',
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
          reset_position=True, weapon_up=True, owner=None, task=None, target='User Squad'):
    """Queue one bounded operation on exactly this process/project session.

    CREATE also respawns an unchanged setup. PLAY starts at the spawn point.
    MOVE/RETURN are non-blocking AI commands. STOP removes our actors and vehicles.
    Definitions missing after a reset require explicit CREATE, never replay.
    """
    if session.protocol.game not in SUPPORTED_GAMES:
        raise MantiniError('Mantini preview currently supports Reach')
    if session.info().state != 'connected':
        raise MantiniError('Wait for the selected tool to connect')
    if action not in {'CREATE', 'RESTART', 'PLAY', 'MOVE', 'RETURN', 'STOP', 'STATUS',
                      'SAMPLE', 'WEAPON_UP', 'TELEPORT_START', 'TELEPORT_DESTINATION', 'FOLLOW', 'TASK', 'SEATED', 'ARRIVAL',
                      'MOVEMENTS', 'CANCEL_MOVEMENT'}:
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
        if len(spec.squads) > 8 or sum(s.count for s in spec.squads) > 15:
            raise ValueError('Use at most 8 extra squads and 16 actors including the preview')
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
        for squad in spec.squads:
            for _ in range(squad.count):
                child_spec = PreviewSpec(squad.character, squad.weapon, squad.variant, squad.team,
                    squad.origin, vehicle=squad.vehicle, vehicle_variant=squad.vehicle_variant,
                    secondary_weapon=squad.secondary_weapon)
                candidate.children.append(_Rig(candidate.name + f'_s{len(candidate.children):02}', child_spec,
                    owner=owner, alias=squad.name, auto_spawn=squad.auto_spawn))
        # Validate every template before any mutation, including worst-case cell width.
        for member in (candidate, *candidate.children):
            for expression in (
                    f'(mantini_create_runtime_squad {quote(member.name)})',
                    f'(mantini_add_cell_to_runtime_squad {quote(member.name)} {_tag(member.spec.character)})',
                    *_setup_commands(member, 32767)):
                encode_expression(expression, session.protocol)
    if action == 'PLAY':
        graph = tag_path(tags, graph, 'model_animation_graph')
        character = tag_path(tags, character, 'character')
        if not animation:
            raise ValueError('Choose an animation')
        quote(animation)
        encode_expression(f'(custom_animation (unit (ai_get_object "fm_000000000000")) {_tag(graph)} {quote(animation)} TRUE)', session.protocol)
    if action in {'TASK', 'SEATED', 'ARRIVAL'}:
        from .mantini_commands import commands
        from .mantini_tasks import MOVEMENT_TASKS
        task.validate()
        if task.kind in MOVEMENT_TASKS: require_movement(session)
        # Validate text, numeric parameters and packet length before queueing.
        for expression in commands(task, 'fm_000000000000_s15', lambda _: 'fm_000000000000_p/p63',
                                   lambda _: ('fm_000000000000_s15',)):
            encode_expression(expression, session.protocol)
    if action in {'MOVE', 'RETURN'}: require_movement(session)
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

        def cancel_movement(member):
            if not member.movement_token: return
            from . import mantini_native as native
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

        def movement_state(member, tick):
            if not member.movement_token: return True
            from . import mantini_native as native
            _, status, _ = native.read_slot(session.process, member.movement_slot, member.movement_token)
            if status == native.FAILED:
                raise MantiniError(f'Movement failed for {member.alias}; check the tool console')
            if status not in (native.RUNNING, native.DONE):
                raise MantiniError('Movement state is unavailable; run the task set again')
            if tick < member.movement_tick:
                raise MantiniError('Map reset or reverted; run the task set again')
            if status == native.RUNNING and tick - member.movement_tick >= member.movement_task.timeout_ticks:
                raise MantiniError(f'Movement timed out for {member.alias}; check points, pathfinding and actor or vehicle')
            if status == native.DONE and not member.movement_verified:
                member.movement_restore_braindead = False  # Restored by the private script.
                task = member.movement_task
                if member.movement_goal and task.kind in {'GO_TO', 'GO_TO_POSTURE'}:
                    distance = request(f'(objects_distance_to_point (ai_actors {member.ai_expression}) {quote(member.movement_goal)})', 6).value
                    if not math.isfinite(distance) or distance < 0:
                        raise MantiniError('Movement point is unavailable; run the task set again')
                    if distance > task.tolerance:
                        raise MantiniError(f'{member.alias} stopped {distance:.2f} units from {task.point}; check pathfinding and arrival distance')
                member.movement_verified = True
            return status == native.DONE

        def begin_movement(rig, member, task, expressions, goal=''):
            from . import mantini_native as native
            from .mantini_commands import commands
            cancel_movement(member)
            slot = (rig, *rig.children).index(member)
            token = getattr(session, '_mantini_movement_sequence', 0) + 1
            settings = [expr for setting in member.movement_settings.values()
                        for expr in commands(setting, member.name, lambda _: '', actor_object=member.object_expression)]
            # Reach cannot update these movement orders while braindead. Wake
            # only our actor for the command, then restore its requested state.
            wake = (f'(ai_braindead {member.ai_expression} FALSE)',) if member.braindead else ()
            restore = (f'(ai_braindead {member.ai_expression} TRUE)',) if member.braindead else ()
            expression = native.encode_start(slot, token, ' '.join((*wake, *settings, *expressions, *restore)))
            encode_expression(expression, session.protocol)
            session._mantini_movement_sequence = token
            member.movement_token, member.movement_slot = token, slot
            member.movement_task = task
            member.movement_restore_braindead = member.braindead
            member.movement_goal, member.movement_verified = goal, False
            member.movement_tick = request('(game_tick_get)', 8).value
            # Ownership is retained before sending, including on a lost reply.
            if request(expression, 8).value != token:
                raise MantiniError('The movement runner rejected this request; stop and run the task set again')
            movement_state(member, member.movement_tick)

        def erase_one(member, wait=True):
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

        def erase(rig, wait=True):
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
            request('(director_debug_camera FALSE)', 4)
            request('(camera_set_mode (player_get 0) 1)', 4)
            request(f'(camera_set_target (player_get 0) {rig.object_expression})', 4)

        def spawn_one(rig, cleanup=True):
            if cleanup: erase_one(rig)
            if request(f'(ai_living_count {quote(rig.name)})', 7).value != 0:
                rig.ready = False
                raise MantiniError('Preview squad membership changed; use Create / Respawn')
            rig.vehicle_pending = bool(rig.spec.vehicle)
            rig.actor_pending = True
            rig.movement_settings.clear()
            rig.braindead = rig.movement_restore_braindead = False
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
            if rig.alias == 'User Squad' and getattr(session, '_mantini_follow', False):
                follow(rig)

        def spawn(rig):
            erase(rig)
            for member in (rig, *rig.children):
                if member.auto_spawn: spawn_one(member, cleanup=False)

        rig = state.rig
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
            state.rig = rig = None
        if action == 'CREATE':
            if rig is not None and all(m.ready and not m.objective_changed for m in (rig, *rig.children)) and rig.spec == spec:
                rig.owner = owner
                spawn(rig)
                return 'Preview respawned at its start point'
            if state.allocations >= MAX_SETUPS:
                raise MantiniError('Preview setup limit reached; reload the map before creating another setup')
            if state.squad_allocations + len(candidate.children) + 1 > MAX_RUNTIME_SQUADS:
                raise MantiniError('Runtime squad limit reached; reload the map before creating another setup')
            if rig is not None:
                erase(rig)
            state.rig = rig = candidate  # Keep ownership even if a reply is lost.
            state.allocations += 1
            for member in (rig, *rig.children):
                state.squad_allocations += 1
                member.created = True  # Retain cleanup authority on a lost reply.
                request(f'(mantini_create_runtime_squad {quote(member.name)})', 5)
                cell = request(f'(mantini_add_cell_to_runtime_squad {quote(member.name)} {_tag(member.spec.character)})', 8).value
                if type(cell) is not int or not 0 <= cell <= 32767:
                    raise MantiniError('The tool could not create the character cell')
                for expression in _setup_commands(member, cell):
                    request(expression, 5)
                member.ready = True
            spawn(rig)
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
            return 'Movement stopped'
        if not rig.ready:
            raise MantiniError('Setup did not finish; use Create / Respawn')
        def targets(alias):
            selected = (rig,) if alias == 'User Squad' else tuple(c for c in rig.children if c.alias == alias)
            if not selected or not all(c.ready for c in selected):
                raise MantiniError(f'Squad setup is absent: {alias}')
            return selected

        def vehicle_target(alias):
            selected = targets(alias)
            if len(selected) != 1 or not selected[0].spec.vehicle:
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
        if action == 'RESTART':
            # Reset Position in a loop preserves the actor and camera target.
            # Death is handled by the runner; it never silently revives an actor.
            alive(rig)
            cancel_movement(rig)
            request(f'(unit_stop_custom_animation (unit {rig.object_expression}))', 4)
            request(f'(object_teleport_to_ai_point {rig.object_expression} {quote(rig.points + "/origin")})', 4)
            return 'Preview reset to its start point'
        if action == 'PLAY':
            for member in targets(target):
                cancel_movement(member)
                if member.spec.character.casefold() != character.casefold():
                    raise MantiniError('Character changed; use Create / Respawn before playing')
                if reset_position: spawn_one(member)
                else: alive(member)
                request(f'(custom_animation (unit {member.object_expression}) {_tag(graph)} {quote(animation)} TRUE)', 5)
            return 'Animation started'
        alive(rig)
        actor = rig.ai_expression
        if action in {'TASK', 'SEATED', 'ARRIVAL'}:
            from .mantini_tasks import VEHICLE_TARGET_TASKS, VEHICLE_ACTOR_TASKS, MOVEMENT_TASKS
            from .mantini_commands import SQUAD_TASKS
            selected = targets(task.target)
            if task.kind == 'SPAWN_SQUAD':
                for member in selected: spawn_one(member)
                return task.label
            if task.kind in VEHICLE_TARGET_TASKS: vehicle_target(task.target)
            vehicle = vehicle_target(task.vehicle) if task.kind in VEHICLE_ACTOR_TASKS else None
            if task.kind in {'SEE_SQUAD', 'SHOOT_SQUAD'}:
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
            if task.kind in SQUAD_TASKS:
                restore_squads((*selected, *targets(task.other)) if task.kind == 'SEE_SQUAD' else selected)
            if task.kind == 'BOARD_VEHICLE':
                for member in selected:
                    if not request(f'(vehicle_test_seat_unit {vehicle} "" (unit {member.object_expression}))', 5, allow_false=True).value:
                        raise MantiniError('Actor must be in its owned vehicle before boarding another seat')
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
            from .mantini_commands import result_kind
            for member in selected:
                if task.kind in VEHICLE_ACTOR_TASKS | {'TELEPORT', 'TELEPORT_VEHICLE', 'SET_OBJECTIVE', 'SET_TASK', 'EXIT_VEHICLE', 'BRAINDEAD'}:
                    cancel_movement(member)
                if task.kind in {'SET_OBJECTIVE', 'SET_TASK'}:
                    # Assignment changes the squad definition, including after
                    # a lost reply. Do not reuse that definition in a new run.
                    member.objective_changed = True
                expressions = commands(task, member.name, point_reference,
                    lambda alias: tuple(m.name for m in targets(alias)), vehicle_target,
                    member.object_expression, lambda alias: tuple(m.object_expression for m in targets(alias)))
                if task.kind in MOVEMENT_TASKS:
                    begin_movement(rig, member, task, expressions, point_reference(task.point) if task.point else '')
                    continue
                if task.kind in {'CROUCH', 'WALK', 'STOW', 'LOWER_WEAPON', 'VEHICLE_BOOST'}:
                    member.movement_settings[task.kind] = task
                if task.kind == 'BRAINDEAD': member.braindead = task.enabled
                for expression in expressions:
                    result = request(expression, result_kind(task))
                    if task.kind == 'LOAD_VEHICLE' and result.value < 1:
                        raise MantiniError(f'No actor entered {task.vehicle}/{task.seat}; check seats and reservations')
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
            return tick, remaining
        if action == 'WEAPON_UP':
            restore_squads((rig,))
            request(f'(ai_set_weapon_up {quote(rig.name)} {"TRUE" if weapon_up else "FALSE"})', 4)
            return 'Weapon stance applied'
        if action in {'TELEPORT_START', 'TELEPORT_DESTINATION'}:
            cancel_movement(rig)
            point_name = 'origin' if action == 'TELEPORT_START' else 'destination'
            request(f'(unit_stop_custom_animation (unit {rig.object_expression}))', 4)
            request(f'(object_teleport_to_ai_point {rig.object_expression} {quote(rig.points + "/" + point_name)})', 4)
            return f'Preview teleported to {point_name}'
        if action == 'FOLLOW':
            follow(rig)
            session._mantini_follow = True
            return 'Camera following the preview character'
        if action in {'MOVE', 'RETURN'}:
            point_name = 'destination' if action == 'MOVE' else 'origin'
            from .mantini_tasks import Task
            from .mantini_commands import commands as movement_commands
            move_task = Task('GO_TO', point=point_name, wait=True)
            begin_movement(rig, rig, move_task, movement_commands(move_task, rig.name, lambda _: rig.points + '/' + point_name,
                                                 actor_object=rig.object_expression), rig.points + '/' + point_name)
            return f'Moving to {point_name}; use Check Status to inspect progress'
        movement = ''
        if rig.movement_token:
            try:
                done = movement_state(rig, request('(game_tick_get)', 8).value)
                movement = '; movement complete' if done else '; movement running'
            except Exception:
                cancel_movement(rig)
                raise
        # Distances show actual progress, including when pathfinding cannot
        # reach a point, instead of treating an idle state as arrival.
        distances = []
        for point_name in ('origin', 'destination'):
            distance = request(f'(objects_distance_to_point (ai_actors {rig.ai_expression}) {quote(rig.points + "/" + point_name)})', 6).value
            if not math.isfinite(distance) or distance < 0:
                raise MantiniError('Preview point is unavailable; use Create / Respawn')
            distances.append(distance)
        ticks = request(f'(unit_get_custom_animation_time (unit {rig.object_expression}))', 7)
        return (f'Preview alive; distance to start: {distances[0]:.2f}; '
                f'destination: {distances[1]:.2f}; animation ticks remaining: {ticks.value}{movement}')

    return session._submit_operation(operation, timeout)


DEBUG_FLAGS = {
    'objects': ('Debug Objects', 'debug_objects'),
    'vectors': ('Unit Vectors', 'debug_objects_position_velocity'),
    'bounds': ('Bounding Spheres', 'debug_objects_bounding_spheres'),
    'physics': ('Physics Model', 'debug_objects_physics_models'),
    'collision': ('Collision Model', 'debug_objects_collision_models'),
    'nodes': ('Render Model Nodes', 'render_model_nodes'),
    'markers': ('Render Model Markers', 'render_model_markers'),
}


def control(session, action, *, speed=1.0, flags=None, scenario=''):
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
        flags = dict(flags or {})
        if set(flags) != set(DEBUG_FLAGS) | {'motion_blur'} or any(type(v) is not bool for v in flags.values()):
            raise ValueError('Choose the complete debug settings')
        commands = [f'(set {variable} {"TRUE" if flags[key] else "FALSE"})'
                    for key, (_, variable) in DEBUG_FLAGS.items()]
        commands.append(f'(motion_blur {"TRUE" if flags["motion_blur"] else "FALSE"})')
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
        if action == 'PLAYER_CAMERA':
            result = client.request('(object_get_health (player_get 0))', max(.01, deadline - time.monotonic()))
            if result.type_id != 6 or result.value < 0:
                raise MantiniError('No player camera is available')
        for command in commands:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('Mantini control timed out; earlier settings may have applied')
            client.request(command, remaining)
        if action in {'FREE_CAMERA', 'PLAYER_CAMERA'}:
            session._mantini_follow = False
        return {'SPEED': f'Game speed: {speed:g}', 'FREE_CAMERA': 'Free camera enabled',
                'PLAYER_CAMERA': 'Player camera restored', 'DEBUG': 'Debug settings applied',
                'RESET_MAP': 'Map reset requested; create the preview again',
                'LOAD_MAP': 'Map load requested; wait for loading to finish before creating the preview'}[action]
    return session._submit_operation(operation, 5.0)
