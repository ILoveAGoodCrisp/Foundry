"""Reach trigger naming rules (scenario postprocess at Sapien 0x447280).

Only the name is authored. The engine derives kill, safe, requisition and
zone-switch selectors, including the optional :* vehicle teleport marker.
"""
from dataclasses import dataclass
import re

from .scenario_ai import block, value

KINDS = ('SCRIPT', 'KILL', 'KILL_SOFT', 'SAFE', 'SAFE_SOFT', 'PREPARE', 'COMMIT', 'OTHER', 'REQUISITION')
REQUISITION_BLOCK = 'scenario requisition triggers'
REQUISITION_PREFIX = 'requisition'
TEAM_SUFFIXES = {'BOTH': '', 'COVENANT': '_covy', 'UNSC': '_unsc'}
PURCHASES = ('weapons', 'equipment', 'vehicles')
PURCHASE_TOKEN = re.compile(r'_?no(?:weapons|equipment|vehicles)')
POSITIONS = {
    # Recognized separately by the source scanner: compiled string IDs cannot
    # follow a trigger's stable row index when its name changes.
    'zone_set_trigger_volume_enable': {2: ()},
    'kill_volume_enable': {1: (0,)}, 'kill_volume_disable': {1: (0,)},
    'volume_teleport_players_not_inside': {2: (0,)},
    'volume_test_object': {2: (0,)}, 'volume_test_objects': {2: (0,)},
    'volume_test_objects_all': {2: (0,)}, 'volume_test_players': {1: (0,)},
    'volume_test_players_all': {1: (0,)}, 'volume_return_objects': {1: (0,)},
    'volume_return_objects_by_type': {2: (0,)},
    'volume_return_objects_by_campaign_type': {2: (0,)},
    'vehicle_auto_turret': {5: (1,)}, 'add_recycling_volume': {3: (0,)},
    'add_recycling_volume_by_type': {4: (0,)},
}


@dataclass(frozen=True)
class Requisition:
    team: str = 'BOTH'
    weapons: bool = True
    equipment: bool = True
    vehicles: bool = True

    def flags(self):
        return (('defender can buy', self.team != 'UNSC'), ('attacker can buy', self.team != 'COVENANT'),
                *((f'can buy {kind}', getattr(self, kind)) for kind in PURCHASES))


@dataclass(frozen=True)
class Behaviour:
    kind: str
    zone: str = ''
    teleport: bool = False
    suffix: str = ''
    requisition: Requisition | None = None


def requisition_team(suffix):
    return next((team for team, token in TEAM_SUFFIXES.items() if token and suffix.casefold().startswith(token)),
                'BOTH')


def requisition_label(name):
    suffix = name[len(REQUISITION_PREFIX):]
    team = requisition_team(suffix)
    label = suffix[len(TEAM_SUFFIXES[team]):].removeprefix('_')
    if team == 'BOTH' and requisition_team(label) != 'BOTH':
        label = label[1:]
    return PURCHASE_TOKEN.sub('', label)


def compose_requisition(label, settings):
    # Tokens are interpreted anywhere in the name. Keep ordinary names from
    # accidentally disabling a purchase category or matching a faction prefix.
    for kind in PURCHASES:
        label = label.replace(f'no{kind}', f'no_{kind}')
    label = label or 'volume'
    team = TEAM_SUFFIXES[settings.team]
    if not team and requisition_team('_' + label) != 'BOTH':
        label = '_' + label
    restrictions = ''.join(f'_no{kind}' for kind in PURCHASES if not getattr(settings, kind))
    return f'{REQUISITION_PREFIX}{team}_{label}{restrictions}'


def parse(name):
    folded = name.casefold()
    for prefix, kind in (('zone_set:', 'COMMIT'), ('begin_zone_set:', 'PREPARE')):
        if folded.startswith(prefix):
            zone, _, suffix = name[len(prefix):].partition(':')
            return Behaviour(kind, zone, '*' in suffix, suffix)
    for prefix, kind in (('kill', 'KILL'), ('safe_zone', 'SAFE')):
        if folded.startswith(prefix):
            return Behaviour(kind + ('_SOFT' if '_soft' in name else ''))
    if folded.startswith(REQUISITION_PREFIX):
        # The faction prefix comparison ignores case. Reach's purchase token
        # search uses case-sensitive substring matching on the stored name.
        team = requisition_team(name[len(REQUISITION_PREFIX):])
        purchase_flags = {kind: f'no{kind}' not in name for kind in PURCHASES}
        return Behaviour('REQUISITION', requisition=Requisition(team, **purchase_flags))
    if folded.startswith('location_'):return Behaviour('OTHER')
    return Behaviour('SCRIPT')


def compose(name, kind, zone='', teleport=False):
    """Keep the original identifier as a suffix, without changing its meaning."""
    old = parse(name)
    if kind == 'OTHER':raise ValueError('Location trigger volumes retain their native names.')
    if kind in ('PREPARE', 'COMMIT'):
        suffix = (old.suffix.replace('*', '') if old.kind in ('PREPARE', 'COMMIT') else
                  requisition_label(name) if old.requisition else name)
        suffix = suffix.strip(':')
        suffix = ('*' if teleport else '') + suffix
        return ('begin_zone_set:' if kind == 'PREPARE' else 'zone_set:') + zone + (':' + suffix if suffix else '')
    if old.kind in ('PREPARE', 'COMMIT'):label = old.suffix.replace('*', '') or 'volume'
    elif old.kind.startswith('KILL'):label = name[4:]
    elif old.kind.startswith('SAFE'):label = name[9:]
    elif old.requisition:label = requisition_label(name)
    else:label = name
    label = label.replace('_soft', '').strip('_') or 'volume'
    label = re.sub('[^A-Za-z0-9_]', '_', label)
    if kind == 'SCRIPT':
        return ('trigger_' if parse(label).kind != 'SCRIPT' or label[0].isdigit() else '') + label
    if kind == 'REQUISITION':
        return compose_requisition(label, Requisition())
    return {'KILL':'kill_', 'KILL_SOFT':'kill_soft_', 'SAFE':'safe_zone_', 'SAFE_SOFT':'safe_zone_soft_'}[kind] + label


def zones(document):return tuple(value(row, 'name') for row in block(document.tag.root(), 'zone sets'))


def duplicate_name(name, used, zone_names):
    original = parse(name)
    if original.kind == 'OTHER':
        raise ValueError('The name of a location trigger identifies its location. Choose a script, boundary, requisition or zone-set volume to duplicate.')
    transition = original.kind in ('PREPARE', 'COMMIT')
    clean = re.sub(r'[^A-Za-z0-9_:*]' if transition else r'[^A-Za-z0-9_]', '_', name)
    if not clean or not re.match(r'[A-Za-z_]', clean):
        clean = 'trigger_' + clean
    if transition and ':' not in clean.split(':', 1)[1]:
        clean += ':'
    used = {n.casefold() for n in used}
    def meaning(label):
        b = parse(label)
        return b.kind, b.zone, b.teleport, b.requisition
    required = meaning(name)
    for number in range(1, len(used) + 2):
        suffix = 'copy' if number == 1 else f'copy_{number}'
        ending = suffix if clean.endswith(':') else '_' + suffix
        candidate = clean[:127-len(ending)] + ending
        if meaning(candidate) != required:
            if transition:
                candidate = name.partition(':')[0] + ':' + original.zone + ':' + ('*' if original.teleport else '') + suffix
            elif original.requisition:
                candidate = compose_requisition(suffix, original.requisition)
            else:
                candidate = compose(suffix, original.kind)
        validate(candidate, zone_names)
        if candidate.casefold() not in used:
            return candidate
    raise ValueError('Could not choose a unique trigger volume name.')


def validate(name, zone_names):
    if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_:*]{0,126}', name):
        raise ValueError('Use a trigger name of up to 127 letters, digits, underscores, colons or asterisks.')
    behaviour = parse(name)
    if behaviour.kind in ('PREPARE', 'COMMIT'):
        if behaviour.zone.casefold() not in {n.casefold() for n in zone_names}:
            raise ValueError(f'{name}: choose an existing zone set.')
    elif ':' in name or '*' in name:
        raise ValueError('Colons and asterisks are reserved for zone-set transitions.')
    return behaviour


def stage_names(document, before, after, *, read_dependencies=None):
    """Protect typed source references, especially shipped duplicate names."""
    from . import scenario_script_point_sources as sources
    destinations = {}
    for i, name in enumerate(before):destinations.setdefault(name.casefold(), set()).add(after.get(i))
    renames = {}
    for name, targets in destinations.items():
        if targets == {next((n for n in before if n.casefold() == name), name)}:continue
        # A partially renamed duplicate cannot be rewritten unambiguously.
        # None makes the source scanner reject only actual references to it.
        renames[name] = next(iter(targets)) if len(targets) == 1 else None
    sources.stage_renames(document, renames, reference_type='trigger_volume', positions=POSITIONS,
                          read_dependencies=read_dependencies)


def rebuild(document):
    """Keep on-disk derived selectors consistent; native sync also postprocesses."""
    root = document.tag.root()
    kills = block(root, 'scenario kill triggers');kills.clear()
    safe = block(root, 'scenario safe zone triggers');safe.clear()
    requisitions = block(root, REQUISITION_BLOCK)
    requisitions.clear()
    switches = block(root, 'zone set switch trigger volumes');switches.clear()
    zone_names = {n.casefold(): i for i, n in enumerate(zones(document))}
    safe_kinds = set()
    for i, row in enumerate(block(root, 'trigger volumes')):
        row.field('kill trigger volume').set(-1)
        behaviour = parse(value(row, 'name'))
        if behaviour.kind.startswith(('KILL', 'SAFE')):
            target = kills if behaviour.kind.startswith('KILL') else safe
            index = target.add();item = target[index]
            item.field('trigger volume').set(i)
            item.field('flags').set_flag("don't kill immediately", behaviour.kind.endswith('_SOFT'))
            if target is kills:row.field('kill trigger volume').set(index)
            else:safe_kinds.add(behaviour.kind)
        elif behaviour.requisition:
            item = requisitions[requisitions.add()]
            item.field('trigger volume').set(i)
            flags = item.field('flags')
            for name, enabled in behaviour.requisition.flags():
                flags.set_flag(name, enabled)
        elif behaviour.kind in ('PREPARE', 'COMMIT') and behaviour.zone.casefold() in zone_names:
            item = switches[switches.add()]
            item.field('flags').set_flag('teleport vehicles', behaviour.teleport)
            item.field('trigger volume').set(i)
            item.field('begin zone set').set(zone_names[behaviour.zone.casefold()] if behaviour.kind == 'PREPARE' else -1)
            item.field('commit zone set').set(zone_names[behaviour.zone.casefold()] if behaviour.kind == 'COMMIT' else -1)
    root.field('runtime trigger volume flags').set_flag('has hard safe volume', 'SAFE' in safe_kinds)
    root.field('runtime trigger volume flags').set_flag('has soft safe volume', 'SAFE_SOFT' in safe_kinds)
