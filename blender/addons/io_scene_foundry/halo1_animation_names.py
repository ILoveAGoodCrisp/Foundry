"""Halo 1 Tool's positional model_animations slot names."""

from difflib import get_close_matches
import re


# Order follows the tag's positional tables. Tool gives several reserved
# entries the same name, so the editor only needs to offer each name once.
SLOT_STATES = {
    'unit': (
        'airborne-dead', 'landing-dead', 'acc-front-back', 'acc-left-right',
        'acc-up-down', 'push', 'twist', 'enter', 'exit', 'look', 'talk',
        'emotions', 'unused', *(f'user{i}' for i in range(10)),
        'flying-front', 'flying-back', 'flying-left', 'flying-right',
        'opening', 'closing', 'hovering',
    ),
    'action': (
        'idle', 'gesture', 'turn-left', 'turn-right', 'dive-front', 'dive-back',
        'dive-left', 'dive-right', 'move-front', 'move-back', 'move-left',
        'move-right', 'slide-front', 'slide-back', 'slide-left', 'slide-right',
        'airborne', 'land-soft', 'land-hard', 'unused', 'throw-grenade',
        'disarm', 'drop', 'ready', 'put-away', 'aim-still', 'aim-move',
        'surprise-front', 'surprise-back', 'berserk', 'evade-left',
        'evade-right', 'signal-move', 'signal-attack', 'warn', 'stunned-front',
        'stunned-back', 'stunned-left', 'stunned-right', 'melee', 'celebrate',
        'panic', 'melee-airborne', 'flaming', 'resurrect-front', 'resurrect-back',
        'melee-continuous', 'feeding', 'leap-start', 'leap-airborne',
        'leap-melee', 'zapping',
    ),
    'weapon_type': (
        'reload-1', 'reload-2', 'chamber-1', 'chamber-2', 'fire-1', 'fire-2',
        'charged-1', 'charged-2', 'melee', 'overheat',
    ),
    'first_person': (
        'idle', 'posing', 'fire-1', 'moving', 'overlays', 'light-off', 'light-on',
        'reload-empty', 'reload-full', 'overheated', 'ready', 'put-away',
        'overcharged', 'melee', 'fire-2', 'overcharged-jitter', 'throw-grenade',
        'ammunition', 'misfire-1', 'misfire-2', 'throw-overheated', 'overheating',
        'overheating-again', 'enter', 'exit-empty', 'exit-full', 'o-h-exit',
        'o-h-s-enter',
    ),
    'weapon': (
        'idle', 'ready', 'put-away', 'reload-1', 'reload-2', 'chamber-1',
        'chamber-2', 'charged-1', 'charged-2', 'fire-1', 'fire-2',
    ),
    'vehicle': (
        'steering', 'roll', 'throttle', 'velocity', 'braking', 'ground-speed',
        'occupied', 'unoccupied',
    ),
    'device': ('position', 'power'),
}

UNIT_LABELS = {
    'unit': ('unit or seat',),
    'action': ('unit or seat', 'weapon class'),
    'weapon_type': ('unit or seat', 'weapon class', 'weapon type'),
}
SLOT_PREFIXES = {
    'first_person': 'first-person',
    'weapon': 'weapon',
    'vehicle': 'vehicle',
    'device': 'device',
    'suspension': 'suspension',
}
UNIT_MODES = ('asleep', 'alert', 'stand', 'crouch', 'flee', 'flaming')
DAMAGE_STATES = ('s-ping', 'h-ping', 's-kill', 'h-kill')
DAMAGE_DIRECTIONS = ('front', 'left', 'right', 'back')
DAMAGE_REGIONS = (
    'gut', 'chest', 'head', 'l-arm', 'l-hand', 'l-leg', 'l-foot',
    'r-arm', 'r-hand', 'r-leg', 'r-foot',
)
SLOT_LABELS = {
    'unit': 'unit/seat',
    'action': 'weapon-class',
    'weapon_type': 'weapon-type',
    'first_person': 'first-person',
}
_FIXED_SCOPES = {prefix: kind for kind, prefix in SLOT_PREFIXES.items() if kind in SLOT_STATES}
_PERMUTATION = re.compile(r'%[0-9]+$')


def split_permutation(name: str) -> tuple[str, str]:
    """Return the clip name and the literal permutation digits, if present."""
    match = _PERMUTATION.search(name)
    return (name[:match.start()], match[0][1:]) if match else (name, '')


def _slot_kind(words: list[str]) -> str | None:
    """Identify the slot Tool will try to populate."""
    if not words:
        return None
    if (kind := _FIXED_SCOPES.get(words[0])) is not None:
        return kind if len(words) >= 2 and words[1] in SLOT_STATES[kind] else None
    for kind, labels in UNIT_LABELS.items():
        index = len(labels)
        if len(words) > index and words[index] in SLOT_STATES[kind]:
            return kind
    return None


def structured_name(name: str) -> tuple[str, list[str], str]:
    """Return the editor kind and tokens for names its fields can represent."""
    base, permutation = split_permutation(name.strip().replace(':', ' '))
    words = base.split()
    if (not words or ' '.join(words) != base or '%' in base
            or len(permutation) > 10
            or (len(permutation) == 10 and permutation > '2147483647')
            or (len(permutation) > 1 and permutation.startswith('0'))):
        return 'custom', words, permutation
    if words[0] == 'suspension':
        return 'suspension', words, permutation
    if (len(words) == 3 and words[0] in DAMAGE_STATES
            and words[1] in DAMAGE_DIRECTIONS and words[2] in DAMAGE_REGIONS):
        return 'damage', words, permutation
    kind = _slot_kind(words)
    if kind is not None and len(words) == len(UNIT_LABELS.get(kind, ('prefix',))) + 1:
        return kind, words, permutation
    return 'custom', words, permutation


def slot_name_warning(name: str, *, expected_kind: str = '') -> str | None:
    """Describe likely naming errors while allowing clips referenced by name."""
    source_name = name.strip().replace(':', ' ')
    if len(source_name) >= 32:
        return 'Halo 1 animation names must be shorter than 32 characters.'
    base, permutation = split_permutation(source_name)
    words = base.split()
    if not words:
        return 'Enter an animation name.'

    prefix = words[0].lower().replace('_', '-')
    if (re.fullmatch(r'var[0-9]+', words[-1], re.IGNORECASE)
            and (_slot_kind(words[:-1]) or prefix in DAMAGE_STATES)):
        return f'Use %{words[-1][3:]} for a Halo 1 permutation.'
    if '%' in base and (_slot_kind(base.partition('%')[0].split()) or prefix in DAMAGE_STATES):
        return 'Use a numeric permutation suffix such as %0 or %1.'

    if prefix in DAMAGE_STATES:
        if (words[0] != prefix or len(words) < 3 or words[1] not in DAMAGE_DIRECTIONS
                or words[2] not in DAMAGE_REGIONS):
            return 'Use a Halo 1 damage name such as h-ping front l-arm.'
        return None

    intended_kind = expected_kind if expected_kind in UNIT_LABELS else next((
        kind for kind, labels in UNIT_LABELS.items()
        if len(words) == len(labels) + 1 and words[-1] in SLOT_STATES[kind]
    ), None)
    actual_kind = _slot_kind(words)
    if expected_kind in UNIT_LABELS and words[-1] not in SLOT_STATES[expected_kind]:
        return _state_warning(words[-1], expected_kind)
    if actual_kind is not None:
        if actual_kind != intended_kind and actual_kind in UNIT_LABELS and intended_kind:
            index = len(UNIT_LABELS[actual_kind])
            label = UNIT_LABELS[intended_kind][index]
            state = words[index]
            return f'Tool reads {state!r} as a {SLOT_LABELS[actual_kind]} state. Use a different {label}.'
        return None
    if prefix in _FIXED_SCOPES:
        if words[0] != prefix:
            return f'Use {prefix} as the Halo 1 animation prefix.'
        return _state_warning(words[1] if len(words) > 1 else '', _FIXED_SCOPES[prefix])

    normalized = [word.lower().replace('_', '-') for word in words]
    if kind := _slot_kind(normalized):
        index = len(UNIT_LABELS.get(kind, ('prefix',)))
        return _state_warning(words[index], kind)

    suffix = '%' + permutation if permutation else ''
    if len(words) == 1 and prefix in SLOT_STATES['weapon_type'] and prefix not in SLOT_STATES['action']:
        scoped = '<unit or seat> <weapon class> <weapon type> ' + prefix + suffix
        if prefix in SLOT_STATES['weapon']:
            return f'Use weapon {prefix}{suffix} or {scoped} to fill a Halo 1 slot.'
        return f'Use {scoped} to fill a Halo 1 weapon-type slot.'

    # An exact state in the wrong position is a stronger signal than a
    # near match. Leave arbitrary script names and cinematic clips alone.
    if len(words) > 1:
        last = words[-1]
        state = last.lower().replace('_', '-')
        for kind, labels in reversed(UNIT_LABELS.items()):
            if state not in SLOT_STATES[kind]:
                continue
            if len(words) == len(labels) + 1:
                return _state_warning(last, kind)
            fields = ' '.join(f'<{label}>' for label in labels)
            return f'{state} uses {fields} {state}{suffix}.'
        kind = next((kind for kind, labels in UNIT_LABELS.items()
                     if len(words) == len(labels) + 1), None)
        if kind and ('-' in state or words[0].lower() in UNIT_MODES) and _similar_state(state, kind):
            return _state_warning(last, kind)
    return None


def _similar_state(state: str, kind: str) -> str:
    matches = get_close_matches(state.lower().replace('_', '-'), SLOT_STATES[kind], n=1, cutoff=0.8)
    return matches[0] if matches else ''


def _state_warning(state: str, kind: str) -> str:
    label = SLOT_LABELS.get(kind, kind)
    if not state:
        return f'Enter a Halo 1 {label} state.'
    suggestion = _similar_state(state, kind)
    message = f'Tool has no Halo 1 {label} slot named {state!r}.'
    return f'{message} Use {suggestion!r}?' if suggestion else message

