"""Model preview metadata and commands, independent of Blender's UI.

All tag reads are read-only. Object handles come from the verified tool's native
drop history; they are never inferred from a camera target or a scenario name.
"""
from dataclasses import dataclass
import math
from pathlib import Path
import time

from foundry_runtime.reach_remote_command import encode_expression, PROTOCOLS


OBJECT_TYPES = ('scenery', 'crate', 'biped', 'vehicle', 'weapon', 'equipment',
                'creature', 'giant', 'device_machine', 'device_control',
                'device_terminal', 'device_dispenser', 'effect_scenery')
SUPPORTED_GAMES = frozenset({'halo2', 'halo3', 'halo3odst', 'reach', 'halo4', 'halo2a'})


def object_types(game):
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


@dataclass(frozen=True)
class DroppedObject:
    tag: str
    entry: tuple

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
    from foundry_runtime.tags.backend import read_only_tags
    from foundry_runtime.tags.object import ObjectDocument
    from foundry_runtime.tags.model import ModelDocument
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
            return ModelInfo(relative, variants, regions, default, game)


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


def _request(client, deadline, command):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError('Model operation timed out; earlier commands may have executed')
    return client.request(command, remaining)


def _health(client, deadline, target):
    result = _request(client, deadline, f'(object_get_health {target.expression})')
    if result.type_id != 6 or result.value < 0:
        raise ModelCommandError('The dropped object no longer exists; drop it again')


def drop(session, info, *, mode='DEFAULT', variant='', permutations=(), timeout=30):
    if getattr(session, 'protocol', PROTOCOLS['reach']).game != info.game:
        raise ModelCommandError('The selected tool belongs to a different game')
    command = drop_command(info, mode, variant, permutations)

    def operation(client, deadline):
        session.model_target = None
        if info.game != 'reach':
            # These games' documented drop functions return void. Completion
            # acknowledges the command, not an object handle or successful spawn.
            _request(client, deadline, command)
            return f'Drop command completed: {Path(info.tag).name}'
        before, cursor = session.process.dropped_objects()
        _request(client, deadline, command)
        while True:
            if client.socket.fileno() < 0:
                raise ConnectionError('Disconnected while waiting for the dropped object')
            entries, after = session.process.dropped_objects()
            if after != cursor:
                if after != (cursor + 1) % 32:
                    raise ModelCommandError('Another drop occurred at the same time; drop again to select a target')
                entry = entries[cursor]
                if 0xffffffff in entry or entry == before[cursor]:
                    raise ModelCommandError('The tool did not create a usable object')
                target = DroppedObject(info.tag, entry)
                _health(client, deadline, target)
                session.model_target = target
                return f'Dropped {Path(info.tag).name}'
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
    entries, _ = session.process.dropped_objects()
    if getattr(session, 'model_target', None) is not target or target.entry not in entries:
        raise ModelCommandError('The drop target changed or was removed; drop this tag again')
    if check_health:
        _health(client, deadline, target)


def change(session, info, action, *, variant='', permutations=(), regions=(), amount=100, timeout=10):
    if info.game != 'reach':
        raise ModelCommandError('Changes to a tracked dropped object currently require Reach')
    target = target_for(session, info)
    obj = target.expression
    if action == 'VARIANT':
        if variant not in info.variants:
            raise ValueError('Select a model variant')
        commands = [f'(object_set_variant {obj} {quote(variant)})']
    elif action == 'PERMUTATIONS':
        pairs = permutation_pairs(info, permutations)
        if not pairs:
            raise ValueError('Select at least one region permutation')
        commands = [f'(object_set_permutation {obj} {quote(r)} {quote(p)})' for r, p in pairs]
    elif action == 'DAMAGE':
        if not math.isfinite(amount) or amount <= 0:
            raise ValueError('Damage must be a finite positive number')
        if not regions:
            raise ValueError('Select at least one damage region')
        if any(region not in info.regions for region in regions):
            raise ValueError('A selected damage region is no longer in the model; refresh tag options')
        commands = [f'(damage_object {obj} {quote(region)} {amount:.9g})' for region in dict.fromkeys(regions)]
    else:
        raise ValueError('Unknown model operation')
    # Validate existence on the engine thread in the same expression as each
    # mutation. An object can be deleted between separate socket requests.
    # End with a function expression: this native result evaluator does not
    # return replies reliably when a compound expression ends in a literal.
    exists = f'(>= (object_get_health {obj}) 0)'
    commands = [f'(begin (if {exists} {command}) {exists})' for command in commands]
    for command in commands:
        encode_expression(command)

    def operation(client, deadline):
        validate_target(session, client, deadline, target)
        for command in commands:
            reply = _request(client, deadline, command)
            if reply.type_id != 5 or not reply.value:
                raise ModelCommandError('The dropped object was removed during the operation; drop it again')
        return {'VARIANT': 'Variant applied', 'PERMUTATIONS': 'Permutations applied',
                'DAMAGE': 'Damage applied'}[action]

    return session._submit_operation(operation, timeout)
