"""Model preview metadata and commands, independent of Blender's UI.

All tag reads are read-only. Object handles come from the verified tool's native
drop history; they are never inferred from a camera target or a scenario name.
"""
from dataclasses import dataclass
import math
from pathlib import Path
import time

from .reach_remote_command import encode_expression, PROTOCOLS


OBJECT_TYPES = ('scenery', 'crate', 'biped', 'vehicle', 'weapon', 'equipment',
                'creature', 'giant', 'device_machine', 'device_control',
                'device_terminal', 'device_dispenser', 'effect_scenery')
SUPPORTED_GAMES = frozenset({'halo2', 'halo3', 'halo3odst', 'reach', 'halo4', 'halo2a'})
DEVICE_TYPES = frozenset({'device_machine', 'device_control', 'device_terminal', 'device_dispenser'})
BOUND_OBJECT_GAMES = frozenset({'halo2', 'halo3', 'halo3odst'})
SECTION_DAMAGE_GAMES = BOUND_OBJECT_GAMES
REGION_STATE_GAMES = SUPPORTED_GAMES
MODEL_PROPERTY_GAMES = frozenset({'reach', 'halo4', 'halo2a'})
MODEL_STATES = ('default', 'minor damage', 'medium damage', 'major damage', 'destroyed')
# The command takes a property index, not a bit mask.
MODEL_PROPERTIES = ('blurred', 'hella blurred', 'unshielded', 'battery depleted')


def object_types(game):
    if game == 'halo1':
        from .halo1_object_native import GROUPS
        return tuple(GROUPS.values())
    excluded = {'device_terminal', 'giant', 'effect_scenery'} if game == 'halo2' else set()
    if game not in {'halo4', 'halo2a'}:
        excluded.add('device_dispenser')
    return tuple(kind for kind in OBJECT_TYPES if kind not in excluded)


def drop_modes(game):
    # Reviewed against the supplied kits' hs_doc.txt. H2 has no drop_permutation.
    if game not in SUPPORTED_GAMES:
        raise ValueError('This game does not support live model drops')
    return ('DEFAULT', 'VARIANT') if game == 'halo2' else ('DEFAULT', 'VARIANT', 'PERMUTATIONS')


class ModelCommandError(RuntimeError):
    pass


@dataclass(frozen=True)
class ModelInfo:
    tag: str
    variants: tuple
    regions: dict
    default_variant: str = ''
    game: str = 'reach'
    damage_sections: tuple = ()

    @property
    def damage_names(self):
        return self.damage_sections if self.game in SECTION_DAMAGE_GAMES else tuple(self.regions)


@dataclass(frozen=True)
class DroppedObject:
    tag: str
    entry: tuple
    context: tuple | None = None
    connections: int = 0

    @property
    def expression(self):
        # HS object literals require a signed 32-bit datum. Unsigned decimal
        # values above INT_MAX compile but do not identify the intended object.
        value = self.entry[1]
        return str(value - (1 << 32) if value & 0x80000000 else value)


def quote(value):
    value = str(value)
    if any(ord(c) < 32 or ord(c) > 126 or c in '"\\' for c in value):
        raise ValueError('Script strings must use printable ASCII without quotes or backslashes')
    return '"' + value + '"'


def object_tag(tags_root, path, game='reach'):
    root = Path(tags_root).resolve()
    full = (root / str(path).strip().strip('"')).resolve()
    if not full.is_relative_to(root):
        raise ValueError('Choose an object tag inside the current project tags folder')
    if full.suffix.lower()[1:] not in object_types(game):
        raise ValueError('Choose an object tag, such as scenery, crate, vehicle or biped')
    if not full.is_file():
        raise FileNotFoundError(f'Export this object tag first: {full.name}')
    relative = full.relative_to(root).as_posix()
    quote(relative)
    if len(relative) >= 256:
        raise ValueError('The native drop command requires a tag path shorter than 256 bytes')
    return relative


def read_model_info(tags_root, path, game='reach'):
    from ..tags.backend import read_only_tags
    from ..tags.object import ObjectDocument
    from ..tags.model import ModelDocument
    drop_modes(game)  # Reject unsupported projects before opening a tag.
    relative = object_tag(tags_root, path, game)
    with read_only_tags(), ObjectDocument(relative, tags_root=tags_root, game=game, must_exist=True) as obj:
        default = obj.get_default_variant()
        reference = obj.reference_model.Path
        if not reference or not obj.path_exists(reference):
            return ModelInfo(relative, (), {}, default, game)
        with ModelDocument(reference, tags_root=tags_root, game=game, must_exist=True) as model:
            variants = tuple(dict.fromkeys(v for v in model.get_model_variants() if v))
            regions = {name: tuple(dict.fromkeys(p for p in permutations if p))
                       for name, permutations in model.render_regions().items() if name}
            sections = model.get_damage_sections() if game in SECTION_DAMAGE_GAMES else ()
            return ModelInfo(relative, variants, regions, default, game, sections)


def read_animation_graph(tags_root, path, game='reach'):
    """Follow the dropped object's model reference without modifying any tags."""
    from ..tags.backend import read_only_tags
    from ..tags.object import ObjectDocument
    from ..tags.model import ModelDocument

    relative = object_tag(tags_root, path, game)
    with read_only_tags(), ObjectDocument(relative, tags_root=tags_root, game=game, must_exist=True) as obj:
        reference = obj.reference_model.Path
        if not reference:
            raise ValueError('The dropped object has no model reference')
        if not obj.path_exists(reference):
            raise FileNotFoundError(f'Model tag does not exist: {reference.RelativePathWithExtension}')
        with ModelDocument(reference, tags_root=tags_root, game=game, must_exist=True) as model:
            graph = model.reference_animation.Path
            if not graph:
                raise ValueError('The dropped object model has no animation graph')
            if not model.path_exists(graph):
                raise FileNotFoundError(f'Animation graph does not exist: {graph.RelativePathWithExtension}')
            return Path(graph.RelativePathWithExtension).as_posix()


def permutation_pairs(info, selections):
    pairs = []
    for region, permutation in selections:
        if region not in info.regions or permutation not in info.regions[region]:
            raise ValueError('The selected region or permutation is no longer in the model; refresh tag options')
        if any(c in region + permutation for c in ',='):
            raise ValueError('Native permutation selections cannot contain commas or equals signs')
        quote(region)
        quote(permutation)
        pairs.append((region, permutation))
    if len({r for r, _ in pairs}) != len(pairs):
        raise ValueError('Select only one permutation per region')
    return pairs


def drop_command(info, mode='DEFAULT', variant='', permutations=()):
    if mode not in drop_modes(info.game):
        raise ValueError('This game does not provide the selected drop command')
    tag = quote(info.tag)
    if info.game == 'halo2':
        # H2's tag loader explicitly rejects forward slashes in script paths.
        tag = tag.replace('/', '\\')
    if mode == 'DEFAULT':
        command = f'(drop {tag})'
    elif mode == 'VARIANT':
        if variant not in info.variants:
            raise ValueError('Select a model variant')
        command = f'(drop_variant {tag} {quote(variant)})'
    elif mode == 'PERMUTATIONS':
        pairs = permutation_pairs(info, permutations)
        if not 1 <= len(pairs) <= 16:
            raise ValueError('Choose between one and sixteen region permutations for a drop')
        command = f'(drop_permutation {tag} {quote(",".join(f"{r}={p}" for r, p in pairs))})'
    else:
        raise ValueError('Unknown model drop mode')
    encode_expression(command, PROTOCOLS[info.game])
    return command


def _request(client, deadline, command, *, object_datum=None, object_epoch=None):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError('Model operation timed out; earlier commands may have executed')
    if object_datum is not None:
        return client.request(command, remaining, object_datum=object_datum, object_epoch=object_epoch)
    return client.request(command, remaining)


def _object_arguments(game, target):
    return ('NONE', target.entry[1]) if game in BOUND_OBJECT_GAMES else (target.expression, None)


def _health(client, deadline, target, game='reach'):
    obj, datum = _object_arguments(game, target)
    result = _request(client, deadline, f'(object_get_health {obj})', object_datum=datum,
                      object_epoch=target.context[-1] if target.context is not None else None)
    if result.type_id != 6 or result.value < 0:
        raise ModelCommandError('The dropped object no longer exists; drop it again')


def refresh_target(session):
    """Invalidate map/reconnect bindings with process reads, never script polls."""
    target = getattr(session, 'model_target', None)
    if target is None:
        return
    if target.connections and target.connections != session.info().connections:
        session.model_target = None
        return
    if target.context is not None:
        try:
            current = session.process.model_context()
        except (OSError, ValueError, RuntimeError):
            session.model_target = None
        else:
            if current != target.context:
                session.model_target = None
                return
    try:
        entries, _ = session.process.dropped_objects()
    except (OSError, ValueError, RuntimeError):
        session.model_target = None
    else:
        if target.entry not in entries:
            session.model_target = None


def drop(session, info, *, mode='DEFAULT', variant='', permutations=(), timeout=30, import_marker=False):
    permutations = tuple(permutations)
    if getattr(session, 'protocol', PROTOCOLS['reach']).game != info.game:
        raise ModelCommandError('The selected tool belongs to a different game')
    command = drop_command(info, mode, variant, permutations)
    if import_marker:
        from . import dropped_object_sync
        dropped_object_sync.supported(session)

    def operation(client, deadline):
        session.model_target = None
        context = session.process.model_context() if hasattr(session.process, 'model_context') else None
        connections = session.info().connections if hasattr(session, 'info') else 0
        before, cursor = session.process.dropped_objects()
        _request(client, deadline, command)
        while True:
            if client.socket.fileno() < 0:
                raise ConnectionError('Disconnected while waiting for the dropped object')
            entries, after = session.process.dropped_objects()
            if after != cursor or entries != before:
                if after != (cursor + 1) % 32:
                    raise ModelCommandError('Another drop occurred at the same time; drop again to select a target')
                entry = entries[cursor]
                if 0xffffffff in entry or entry == before[cursor]:
                    raise ModelCommandError('The tool did not create a usable object')
                if context is not None and session.process.model_context() != context:
                    raise ModelCommandError('The scenario changed while dropping the object; drop it again')
                if hasattr(session.process, 'dropped_tag_name'):
                    actual = session.process.dropped_tag_name(entry[0]).replace('\\', '/').casefold()
                    expected = Path(info.tag).with_suffix('').as_posix().casefold()
                    if actual != expected:
                        raise ModelCommandError('A different tag was dropped at the same time; drop again')
                target = DroppedObject(info.tag, entry, context, connections)
                _health(client, deadline, target, info.game)
                session.model_target = target
                message = f'Dropped {Path(info.tag).name}'
                if import_marker:
                    try:
                        pose = dropped_object_sync.read_pose(session, client, deadline, target)
                    except Exception as exc:
                        raise ModelCommandError(f'{message}, but its linked marker could not be read: {exc}') from exc
                    return dropped_object_sync.DropResult(message, target, pose,
                        variant if mode == 'VARIANT' else info.default_variant,
                        permutations if mode == 'PERMUTATIONS' else ())
                return message
            if time.monotonic() >= deadline:
                raise TimeoutError('No dropped object was reported; check the tool console. The command is not replayed')
            time.sleep(0.02)

    return session._submit_operation(operation, timeout)


def target_for(session, info):
    target = getattr(session, 'model_target', None)
    if target is None or target.tag.casefold() != info.tag.casefold():
        raise ModelCommandError('Drop this tag from the panel in the selected tool first')
    return target


def validate_target(session, client, deadline, target, *, check_health=True):
    """Validate the exact tracked instance before editing it or its debug filter."""
    refresh_target(session)
    entries, _ = session.process.dropped_objects()
    if getattr(session, 'model_target', None) is not target or target.entry not in entries:
        session.model_target = None
        raise ModelCommandError('The drop target changed or was removed; drop this tag again')
    if check_health:
        try:
            _health(client, deadline, target, getattr(session, 'protocol', PROTOCOLS['reach']).game)
        except ModelCommandError:
            session.model_target = None
            raise


def change(session, info, action, *, variant='', permutations=(), regions=(), amount=100,
           state_region='', state='default', model_property='blurred', property_enabled=True, timeout=10,
           capture_appearance=False):
    if getattr(session, 'protocol', PROTOCOLS['reach']).game != info.game:
        raise ModelCommandError('The selected tool belongs to a different game')
    if action == 'REGION_STATE' and info.game not in REGION_STATE_GAMES:
        raise ValueError('This game does not support setting region states')
    if action == 'MODEL_PROPERTY' and info.game not in MODEL_PROPERTY_GAMES:
        raise ValueError('Model-state properties require Reach, Halo 4 or Halo 2AMP')
    target = target_for(session, info)
    obj, datum = _object_arguments(info.game, target)
    if action == 'VARIANT':
        if info.game == 'halo2':
            raise ValueError('Halo 2 does not support changing a dropped object variant; drop it again')
        if variant not in info.variants:
            raise ValueError('Select a model variant')
        commands = [f'(object_set_variant {obj} {quote(variant)})']
    elif action == 'PERMUTATIONS':
        pairs = permutation_pairs(info, permutations)
        if not pairs:
            raise ValueError('Select at least one region permutation')
        commands = [f'(object_set_permutation {obj} {quote(r)} {quote(p)})' for r, p in pairs]
    elif action == 'REGION_STATE':
        if state not in MODEL_STATES:
            raise ValueError('Select a valid model state')
        if not isinstance(state_region, str) or state_region and state_region not in info.regions:
            raise ValueError('The selected region is no longer in the model; refresh tag options')
        # Legacy HS calls the undamaged state "standard", although model tags
        # label it "default". Multiword HS enum values must be quoted.
        token = 'standard' if state == 'default' and info.game in BOUND_OBJECT_GAMES else state
        commands = [f'(object_set_region_state {obj} {quote(state_region)} {quote(token)})']
    elif action == 'MODEL_PROPERTY':
        if model_property not in MODEL_PROPERTIES or type(property_enabled) is not bool:
            raise ValueError('Select a valid model-state property and enabled value')
        index = MODEL_PROPERTIES.index(model_property)
        commands = [f'(object_set_model_state_property {obj} {index} {str(property_enabled).lower()})']
    elif action == 'WAKE':
        commands = [f'(object_wake_physics {obj})']
    elif action == 'DAMAGE':
        if not math.isfinite(amount) or amount <= 0:
            raise ValueError('Damage must be a finite positive number')
        if info.game in SECTION_DAMAGE_GAMES and amount > 100:
            raise ValueError('Section damage must be a percentage between zero and 100')
        if not regions:
            raise ValueError('Select at least one damage region')
        if any(region not in info.damage_names for region in regions):
            raise ValueError('A selected damage region or section is no longer in the model; refresh tag options')
        section_damage = info.game in SECTION_DAMAGE_GAMES
        function = 'object_damage_damage_section' if section_damage else 'damage_object'
        # The section command takes normalized damage [0,1], independent of
        # body health. Render regions are not interchangeable with sections.
        damage = amount / 100 if section_damage else amount
        commands = [f'({function} {obj} {quote(region)} {damage:.9g})' for region in dict.fromkeys(regions)]
    else:
        raise ValueError('Unknown model operation')
    # Validate existence on the engine thread in the same expression as each
    # mutation. An object can be deleted between separate socket requests.
    # End with a function expression: this native result evaluator does not
    # return replies reliably when a compound expression ends in a literal.
    exists = f'(>= (object_get_health {obj}) 0)'
    commands = [f'(begin (if {exists} {command}) {exists})' for command in commands]
    for command in commands:
        encode_expression(command, PROTOCOLS[info.game])

    def operation(client, deadline):
        validate_target(session, client, deadline, target)
        for command in commands:
            reply = _request(client, deadline, command, object_datum=datum,
                             object_epoch=target.context[-1] if target.context is not None else None)
            if reply.type_id != 5 or not reply.value:
                session.model_target = None
                raise ModelCommandError('The dropped object was removed during the operation; drop it again')
        message = {'VARIANT': 'Variant applied', 'PERMUTATIONS': 'Permutations applied',
                'REGION_STATE': 'Region state applied', 'MODEL_PROPERTY': 'Model-state property applied',
                'DAMAGE': 'Damage applied', 'WAKE': 'Dropped object physics awake'}[action]
        if capture_appearance and action in {'VARIANT', 'PERMUTATIONS'}:
            from .dropped_object_sync import AppearanceResult
            return AppearanceResult(message, target, variant if action == 'VARIANT' else None,
                                    tuple(pairs) if action == 'PERMUTATIONS' else ())
        return message

    return session._submit_operation(operation, timeout)
