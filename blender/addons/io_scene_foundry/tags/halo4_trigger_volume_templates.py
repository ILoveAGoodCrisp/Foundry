"""Initialize Halo 4 trigger volumes and their scenario-local references."""
from .halo4_zone_set_templates import _keys, _match_slots
from .scenario_markers import editor_folder_index, editor_folder_name
from .scenario_objects import name_metadata
from .scenario_resources import _copy_struct


_VOLUMES = 'trigger volumes'
_KILL = 'scenario kill triggers'
_SAFE = 'scenario safe zone triggers'
_SWITCH = 'zone set switch trigger volumes'
_ORDNANCE = 'scenario ordnance bounds trigger volume'
_BEHAVIOR_BLOCKS = (
    _KILL, _SAFE, _SWITCH, 'scenario requisition triggers',
    'scenario location name triggers', 'scenario unsafe spawn trigger volumes',
)
_SCENARIO_FIELDS = {
    'object name', 'editor folder', 'kill trigger volume',
    'runtime node index', 'packedKeyOffaceref', 'navMeshUIDOffaceref',
}


def _named_slots(document, template, table):
    return _match_slots(_keys(template, table, 'name'), _keys(document, table, 'name'), geometry=False)


def _initialize_behavior(document, template, volumes):
    zones = _named_slots(document, template, 'zone sets')
    kill_indices = {}
    safe_kinds = set()
    for name in _BEHAVIOR_BLOCKS:
        source = template._optional_block(template.tag.root(), name)
        target = document._optional_block(document.tag.root(), name)
        if source is None or target is None:
            continue
        for original in source:
            volume = volumes.get(template.value(original, 'trigger volume'))
            if volume is None:
                continue
            if name == _SWITCH:
                begin = zones.get(template.value(original, 'begin zone set'), -1)
                commit = zones.get(template.value(original, 'commit zone set'), -1)
                if begin == commit == -1:
                    continue
            index = target.add()
            row = target[index]
            _copy_struct(original, row)
            row.field('trigger volume').set(volume)
            if name == _SWITCH:
                row.field('begin zone set').set(begin)
                row.field('commit zone set').set(commit)
            elif name == _KILL:
                kill_indices[volume] = index
            elif name == _SAFE:
                safe_kinds.add(row.field('flags').get_flag("don't kill immediately"))

    root = document.tag.root()
    for volume, index in kill_indices.items():
        document.block(root, _VOLUMES)[volume].field('kill trigger volume').set(index)
    flags = root.field('runtime trigger volume flags')
    if flags is not None:
        flags.set_flag('has hard safe volume', False in safe_kinds)
        flags.set_flag('has soft safe volume', True in safe_kinds)
    ordnance = template.tag.root().field(_ORDNANCE)
    if ordnance is not None and (target := root.field(_ORDNANCE)) is not None:
        target.set(volumes.get(ordnance.value, -1))


def initialize_trigger_volumes(document, template):
    """Preserve trigger geometry after zone sets and named objects are written."""
    source = template._optional_block(template.tag.root(), _VOLUMES)
    target = document._optional_block(document.tag.root(), _VOLUMES)
    if source is None or target is None or not len(source) or len(target):
        return 0

    object_matches = _named_slots(document, template, 'object names')
    names = document.block(document.tag.root(), 'object names')
    live_objects = {old: new for old, new in object_matches.items()
                    if name_metadata(names[new], document.game)[1].value >= 0}
    volumes = {}
    for old, original in enumerate(source):
        old_object = template.value(original, 'object name')
        # An attached trigger has object-local coordinates. Omit it when its
        # named object was omitted instead of treating it as a world volume.
        if old_object >= 0 and old_object not in live_objects:
            continue
        folder = editor_folder_name(template, template.value(original, 'editor folder'))
        new_folder = editor_folder_index(document, folder)
        target = document.block(document.tag.root(), _VOLUMES)
        new = target.add()
        row = target[new]
        # Sector planes and bounds are local to the unchanged shape.
        _copy_struct(original, row, exclude=_SCENARIO_FIELDS)
        row.field('object name').set(live_objects.get(old_object, -1))
        row.field('editor folder').set(new_folder)
        for name in ('kill trigger volume', 'runtime node index', 'packedKeyOffaceref', 'navMeshUIDOffaceref'):
            row.field(name).set(-1)
        volumes[old] = new

    if volumes:
        _initialize_behavior(document, template, volumes)
        document.tag_has_changes = True
    return len(volumes)
