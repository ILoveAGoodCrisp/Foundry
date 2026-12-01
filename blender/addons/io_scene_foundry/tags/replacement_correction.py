"""Reach replacement-correction selection from Tool's compiled participation.

Reach records the active child and its parent's leading object-space transform.
Local is automatic authoring; it retains Reach's native blending semantics.
"""
from dataclasses import dataclass
import json
import math
from pathlib import Path
import tempfile

from .animation_authoring import read_authoring_resource

COMPONENTS = ('rotation', 'translation', 'scale')
IDENTITY = (0., 0., 0., 0., 0., 0., 1., 1.)


def _ordered(records):
    return sorted(records, key=lambda r: (r['node'], sorted(r['flags'])))


def boundary_masks(flags, parents):
    """Return (child, component mask, motion root), including inactive gaps."""
    count = len(parents)
    if len(flags) != count or any(len(mask) != 3 for mask in flags):
        raise ValueError('Replacement channel masks do not match the skeleton')
    inherited, visiting = {}, set()

    def ancestors(node):
        if node in inherited:
            return inherited[node]
        if node in visiting:
            raise ValueError('Replacement skeleton contains a parent cycle')
        visiting.add(node)
        parent = parents[node]
        if not -1 <= parent < count:
            raise ValueError('Replacement skeleton contains an invalid parent')
        result = ((False,) * 3 if parent == -1 else
                  tuple(a or bool(b) for a, b in zip(ancestors(parent), flags[parent])))
        visiting.remove(node)
        inherited[node] = result
        return result

    result = []
    for node, parent in enumerate(parents):
        covered = ancestors(node)
        mask = tuple(bool(active) and not already for active, already in zip(flags[node], covered))
        if parent >= 0 and any(mask):
            result.append((node, mask, not any(covered)))
    return result


def _definitions(tag):
    return tag.root().field('definitions').as_struct()


def _shared(tag, index):
    field = _definitions(tag).field('animations').as_block()[index].field('shared animation data')
    block = None if field is None else field.as_block()
    return block[0] if block is not None and len(block) else None


def _skeleton(tag):
    nodes = _definitions(tag).field('skeleton nodes').as_block()
    return ([str(n.field('name').value) for n in nodes],
            [int(n.field('parent node index').value) for n in nodes])


def _resource(tag, shared, count):
    resource = read_authoring_resource(tag, int(shared.field('resource_group').value),
                                       int(shared.field('resource_group_member').value), count)
    if resource is None:
        raise ValueError('Replacement has no retained authoring resource')
    return resource


def snapshot(tag, index):
    """Detach records by bone name so graph sorting cannot change ownership."""
    names, _ = _skeleton(tag)
    shared = _shared(tag, index)
    if shared is None:
        return []
    result = []
    for record in shared.field('object-space parent nodes').as_block():
        node = int(record.field('node index').value)
        if not 0 <= node < len(names):
            raise ValueError('Replacement correction node is outside the skeleton')
        orientation = record.field('parent orientation').as_struct()
        result.append(dict(node=names[node], flags=list(record.field('flags').value),
            rotation=[int(orientation.field('rotation ' + c).value) for c in 'xyzw'],
            translation=list(orientation.field('default translation').value.to_array()),
            scale=float(orientation.field('default scale').value)))
    return _ordered(result)


def _reference_record(name, mask, motion_root, transform):
    values = tuple(float(v) for v in transform)
    if len(values) != 8 or not all(math.isfinite(v) for v in values) or values[7] <= 0:
        raise ValueError('Replacement reference contains an invalid transform')
    length = math.sqrt(sum(v*v for v in values[3:7]))
    if length < 1e-10:
        raise ValueError('Replacement reference contains an invalid quaternion')
    return dict(node=name, flags=[c for c, active in zip(COMPONENTS, mask) if active] +
                (['motion root'] if motion_root else []),
                rotation=[max(-32767, min(32767, round(v / length * 32767))) for v in values[3:7]],
                translation=list(values[:3]), scale=values[7])


def calculate(tag, index, manual_nodes=None):
    """Use actual compiled channels, not keyed-bone lists or stale import masks.

    With manual_nodes, reproduce the explicit GR2 flags when leaving automatic
    mode. Without it, select the first active channel on each branch.
    """
    shared = _shared(tag, index)
    if shared is None or shared.field('animation type').value != 'replacement':
        raise ValueError('Animation has no local replacement data')
    names, parents = _skeleton(tag)
    resource = _resource(tag, shared, len(names))
    flags = resource.animated.tolist()
    boundaries = boundary_masks(flags, parents)
    if manual_nodes is not None:
        boundaries = []
        for node, name in enumerate(names):
            if name not in manual_nodes or not any(flags[node]):
                continue
            ancestor, covered = parents[node], False
            while ancestor >= 0:
                covered = covered or any(flags[ancestor])
                ancestor = parents[ancestor]
            boundaries.append((node, tuple(flags[node]), not covered))
    result = []
    for node, mask, motion_root in boundaries:
        parent = parents[node]
        reference = IDENTITY if parent == -1 else resource.reference_object.get(parent)
        if reference is None:
            raise ValueError(f'{names[node]}: missing retained leading transform for {names[parent]}')
        result.append(_reference_record(names[node], mask, motion_root, reference))
    return _ordered(result)


def equivalent(actual, expected):
    """Ignore record order and quaternion sign; allow native reference packing."""
    if len(actual) != len(expected):
        return False
    a, b = _ordered(actual), _ordered(expected)
    for x, y in zip(a, b):
        for record in (x, y):
            if (len(record['rotation']) != 4 or len(record['translation']) != 3
                    or not all(math.isfinite(v) for v in
                               [*record['rotation'], *record['translation'], record['scale']])
                    or record['scale'] <= 0):
                return False
        if x['node'] != y['node'] or set(x['flags']) != set(y['flags']):
            return False
        if math.dist(x['translation'], y['translation']) > 1e-6 or abs(x['scale'] - y['scale']) > 1e-5:
            return False
        lengths = [math.sqrt(sum(v*v for v in r['rotation'])) for r in (x, y)]
        if min(lengths) < 1:
            return False
        q, r = [tuple(v / length for v in record['rotation'])
                for record, length in zip((x, y), lengths)]
        if min(math.dist(q, r), math.dist(q, tuple(-v for v in r))) > 2 / 32767:
            return False
    return True


def matches_automatic(tag, index):
    try:
        return equivalent(snapshot(tag, index), calculate(tag, index))
    except (ValueError, IndexError, KeyError, TypeError):
        # Missing reference evidence must not opt an imported clip into rewriting.
        return False


def _write(tag, index, records):
    from blam_tags import RealPoint3d
    names, _ = _skeleton(tag)
    indices = {name: i for i, name in enumerate(names)}
    block = _shared(tag, index).field('object-space parent nodes').as_block()
    block.clear()
    for record in records:
        block = _shared(tag, index).field('object-space parent nodes').as_block()
        slot = block.add()
        element = _shared(tag, index).field('object-space parent nodes').as_block()[slot]
        element.field('node index').set(indices[record['node']])
        for flag in (*COMPONENTS, 'motion root'):
            element.field('flags').set_flag(flag, flag in record['flags'])
        orientation = element.field('parent orientation').as_struct()
        for component, value in zip('xyzw', record['rotation']):
            orientation.field('rotation ' + component).set(value)
        orientation.field('default translation').set(RealPoint3d(*record['translation']))
        orientation.field('default scale').set(record['scale'])


def manual_node_names(tag, skeletons):
    """Read the actual intermediate's flags, including Tags Only exports."""
    nodes = _definitions(tag).field('skeleton nodes').as_block()
    by_name = {str(n.field('name').value).casefold(): str(n.field('name').value) for n in nodes}
    by_id = {}
    for node in nodes:
        pair = tuple(int(node.field(f'frame_ID{i}').value) for i in (1, 2))
        by_id[pair] = str(node.field('name').value) if pair not in by_id else None

    def flatten(values):
        result = {}
        for key, value in values.items():
            if isinstance(value, dict):
                result.update(flatten(value))
            else:
                result[key] = value
        return result

    result = set()
    for skeleton in skeletons:
        for bone in skeleton['bones']:
            props = flatten(bone['props'])
            if props.get('bungie_is_replacement_correction_node') not in (True, 1, '1', 'true'):
                continue
            name = by_name.get(bone['name'].casefold())
            if name is None:
                pair = tuple(props.get(f'bungie_frame_ID{i}') for i in (1, 2))
                name = by_id.get(pair)
            if name is not None:
                result.add(name)
    return result


@dataclass
class Update:
    changed: list[str]
    owned: dict


def reconcile(tag, requested, previous, read_skeletons):
    """Apply Local plans and restore source-authored Object records we own.

    Ownership is checked against the exact saved automatic records, so manual
    edits to the compiled graph survive. Prepare every edit before mutating.
    """
    rows = _definitions(tag).field('animations').as_block()
    animations = {str(row.field('name').value).replace(':', ' ').casefold():
                  (i, str(row.field('name').value)) for i, row in enumerate(rows)}
    owned, pending = dict(previous), []
    for key, (space, source) in requested.items():
        match = animations.get(key)
        if match is None:
            continue
        index, name = match
        shared = _shared(tag, index)
        if shared is None or shared.field('animation type').value != 'replacement':
            continue
        actual = snapshot(tag, index)
        if space == 'local':
            expected = calculate(tag, index)
            target = actual if equivalent(actual, expected) else expected
            owned[key] = target
        else:
            prior = owned.pop(key, None)
            if prior is None or actual != prior:
                continue
            selected = manual_node_names(tag, read_skeletons(source))
            expected = calculate(tag, index, selected)
            target = actual if equivalent(actual, expected) else expected
        if actual != target:
            pending.append((index, name, target))
    for index, _, records in pending:
        _write(tag, index, records)
    return Update([name for _, name, _ in pending], owned)


def sidecar_requests(sidecar, data_root):
    """Associate each graph output with its represented replacement sources."""
    graphs = {}
    for content in sidecar.findall(".//ContentObject[@Type='model_animation_graph']"):
        requested = {}
        for network in content.findall('ContentNetwork'):
            mode = network.get('ModelAnimationOverlayBlending')
            if network.get('Type') != 'Overlay' or mode not in {
                    'ReplacementLocalSpace', 'ReplacementObjectSpace'}:
                continue
            name = network.get('Name', '').replace(':', ' ').casefold()
            intermediate = network.findtext('IntermediateFile', '').strip()
            if not name or not intermediate:
                raise ValueError('Replacement sidecar entry has no name or intermediate file')
            request = ('local' if mode == 'ReplacementLocalSpace' else 'object',
                       Path(data_root, intermediate))
            if name in requested and requested[name] != request:
                raise ValueError(f'{name}: conflicting replacement sidecar entries')
            requested[name] = request
        if not requested:
            continue
        for output in content.findall("OutputTagCollection/OutputTag[@Type='model_animation_graph']"):
            if output.text and output.text.strip():
                path = Path(output.text.strip()).with_suffix('.model_animation_graph')
                combined = graphs.setdefault(path, {})
                for name, request in requested.items():
                    if name in combined and combined[name] != request:
                        raise ValueError(f'{name}: conflicting replacement sidecar entries')
                    combined[name] = request
    return graphs


def load_state(path, graph_path):
    if not path.is_file():
        return {}
    data = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(data, dict):
        raise ValueError('Replacement ownership must be an object')
    if data.get('version') != 1 or data.get('game') != 'reach' or data.get('graph') != graph_path:
        return {}
    records = data.get('records', {})
    if not isinstance(records, dict) or any(not isinstance(v, list) for v in records.values()):
        raise ValueError('Replacement ownership records must be lists')
    return records


def save_state(path, graph_path, records):
    """Commit after the graph saves; stale ownership preserves manual records."""
    data = json.dumps(dict(version=1, game='reach', graph=graph_path, records=records), indent=2)
    if path.is_file() and path.read_text(encoding='utf-8') == data:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as f:
        temporary = Path(f.name)
        f.write(data)
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
