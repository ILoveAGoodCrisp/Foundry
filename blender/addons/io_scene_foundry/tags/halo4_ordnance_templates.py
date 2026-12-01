"""Initialize Halo 4 ordnance settings and rebind scenario scenery references."""
from collections import Counter

from .halo4_zone_set_templates import _keys, _match_slots
from .scenario_objects import object_identifier
from .scenario_resources import _copy_field


_FIELDS = ('ordnance flags', 'drop pod (scenery)', 'Ordnance drop count', 'Ordnance max active count')


def _scenery_keys(document, bsp_slots=None):
    keys = []
    for row in document.block(document.tag.root(), 'scenery'):
        identity = object_identifier(row)
        if identity is None:
            keys.append(None)
            continue
        uid, kind, source, bsp = identity.key
        if bsp_slots is not None and source == 0 and bsp >= 0:
            bsp = bsp_slots.get(bsp)
        keys.append((uid, kind, source, bsp) if bsp is not None else None)
    return keys


def _scenery_indices(original, exported):
    original_counts, exported_counts = Counter(original), Counter(exported)
    destination = {key: index for index, key in enumerate(exported)
                   if key is not None and exported_counts[key] == 1}
    return {index: destination[key] for index, key in enumerate(original)
            if original_counts[key] == 1 and key in destination}


def _drop_point_lists(document):
    field = document.tag.root().field('Drop sets')
    if field is None:
        return []
    return [points for row in field.as_block() if len(points := document.block(row, 'Drop point list'))]


def capture_ordnance_scenery(document):
    """Remember the scenery order used by any existing drop-point lists."""
    return _scenery_keys(document) if _drop_point_lists(document) else None


def _rebind_drop_points(document, original, exported):
    scenery_indices = _scenery_indices(original, exported)
    for points in _drop_point_lists(document):
        # Delete back to front so missing scenery cannot shift a later point.
        for index in reversed(range(len(points))):
            field = points[index].field('Drop point')
            target_index = scenery_indices.get(field.value)
            if target_index is None:
                points.delete(index)
            else:
                field.set(target_index)


def rebind_ordnance_scenery(document, original):
    exported = _scenery_keys(document)
    if original != exported:
        _rebind_drop_points(document, original, exported)


def initialize_ordnance(document, template):
    """Seed a fresh tag after its scenery placements have been exported."""
    root, template_root = document.tag.root(), template.tag.root()
    for name in _FIELDS:
        original, target = template_root.field(name), root.field(name)
        if original is not None and target is not None:
            _copy_field(original, target)
            document.tag_has_changes = True

    source = template._optional_block(template_root, 'Drop sets')
    target = document._optional_block(root, 'Drop sets')
    if source is None or target is None or not len(source):
        return 0

    count = len(source)
    document._copy_template_block(target, source)
    if _drop_point_lists(document):
        bsp_slots = _match_slots(_keys(template, 'structure bsps', 'structure bsp'),
                                 _keys(document, 'structure bsps', 'structure bsp'), geometry=True)
        _rebind_drop_points(document, _scenery_keys(template, bsp_slots), _scenery_keys(document))
    document.tag_has_changes = True
    return count
