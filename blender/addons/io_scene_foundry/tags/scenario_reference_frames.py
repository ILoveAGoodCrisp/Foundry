"""Reach reference-frame records and their coordinate conversion."""
from dataclasses import dataclass
from math import atan2, cos, hypot, isfinite, sin
import struct

from ..scenario_object_identity import ObjectIdentifier
from .scenario_ai import block


BLOCK = 'reference frames'
MAX_FRAMES = 150
DRAFT_FRAME = 1 << 16
ANCHOR_TYPES = {7, 10, 12}
# Reach 1fd6d0 converts authored projected coordinates to model-node axes.
PROJECTIONS = ((2, 1, 0), (2, 0, 1), (0, 2, 1), (1, 2, 0), (1, 0, 2), (0, 1, 2))


@dataclass(frozen=True)
class Frame:
    object_id: ObjectIdentifier
    node: int
    axis: int
    sign: bool

    @classmethod
    def decode(cls, raw):
        uid, bsp, kind, source, node, axis, flags = struct.unpack_from('<IhBBhhH', raw)
        return cls(ObjectIdentifier(uid, bsp, kind, source), node, axis, bool(flags & 1))

    def pack(self):
        oid = self.object_id
        return struct.pack('<IhBBhhH2x', oid.uid, oid.origin_bsp, oid.type, oid.source,
                           self.node, self.axis, int(self.sign))

    def validate(self):
        self.object_id.pack()
        self.projection

    def validate_new(self):
        self.validate()
        if self.object_id.type not in ANCHOR_TYPES:
            raise ValueError('Reach reference frames use crates, giants, or supported machines as anchors.')

    def same_node(self, other):
        return self.object_id.key == other.object_id.key and self.node == other.node

    @property
    def projection(self):
        if not 0 <= self.axis < 3 or not 0 <= self.node <= 32767:
            raise ValueError('Invalid Reach reference-frame axis or node.')
        return PROJECTIONS[2 * self.axis + self.sign]


def draft_selector(frame):
    """Identify an unsaved frame by its complete node record, outside tag index range."""
    return DRAFT_FRAME + int.from_bytes(frame.pack(), 'little')


def for_node(owner, node, axes, known):
    if axes == 'AUTO':
        matching = {f for f in known if f.object_id.key == owner.key and f.node == node}
        if len(matching) == 1:
            return matching.pop()
    axis, sign = divmod(5 if axes == 'AUTO' else int(axes), 2)
    return Frame(owner, node, axis, bool(sign))


def draft_frame(index):
    if type(index) is not int or index < DRAFT_FRAME:
        return None
    raw = index - DRAFT_FRAME
    if raw.bit_length() > 128:
        raise ValueError('Invalid draft object-node reference frame.')
    frame = Frame.decode(raw.to_bytes(16, 'little'))
    frame.validate_new()
    if draft_selector(frame) != index:
        raise ValueError('Invalid draft object-node reference frame.')
    return frame


def catalog(document):
    return tuple(Frame.decode(row.raw) for row in block(document.tag.root(), BLOCK))


def identity(table, selector):
    """Stable binding for a stored frame selector, or empty for world/unavailable."""
    if not 0 <= selector < len(table) or table[selector] is None:
        return ''
    try:
        return table[selector].pack().hex()
    except ValueError:
        return ''


def placement_anchors(document, wanted=None):
    from pathlib import PureWindowsPath
    from .scenario_objects import object_identifier, object_types
    root = document.tag.root()
    names = document.block(root, 'object names')
    anchors = {}
    for category, palette, *_ in object_types('reach'):
        if category not in {'crates', 'giants', 'machines'}:
            continue
        entries = document.block(root, palette)
        for index, row in enumerate(document.block(root, category)):
            identity = object_identifier(row)
            if identity is None or identity.source != 1 or wanted is not None and identity.key not in wanted:
                continue
            slot = document.value(row, 'type')
            ref = document.reference(entries[slot], 'name') if 0 <= slot < len(entries) else None
            if ref is None or identity.key in anchors:
                anchors[identity.key] = None
                continue
            path = ref.RelativePathWithExtension
            name = document.value(row, 'name')
            label = document.value(names[name], 'name') if 0 <= name < len(names) else ''
            anchors[identity.key] = identity, row, path, label or f'{PureWindowsPath(path).stem}:{index}'
    return {key: value for key, value in anchors.items() if value is not None}


def validate_placement_nodes(document, frames):
    from .scenario_attachment_markers import Catalog
    anchors = placement_anchors(document, {f.object_id.key for f in frames})
    models = Catalog(document)
    for frame in frames:
        anchor = anchors.get(frame.object_id.key)
        if anchor is None:
            raise ValueError('The anchor object is missing. Choose its reference frame again.')
        try:
            nodes = models.get(anchor[2])['node_names']
        except (OSError, document.api.BlamTagsError) as exc:
            raise ValueError(f'The model for anchor {anchor[3]} could not be read.') from exc
        if not 0 <= frame.node < len(nodes):
            raise ValueError('The anchor’s model node is missing. Choose its reference frame again.')


def validate_tail(before, after):
    common = min(len(before), len(after))
    if after[:common] != before[:common]:
        raise ValueError('Existing frame indices must retain their anchor and node.')
    if len(after) > MAX_FRAMES:
        raise ValueError(f'Reach supports at most {MAX_FRAMES} reference frames.')
    for frame in after[common:]:
        frame.validate_new()


def validate_additions(document, current, added):
    """Reach's walkable-surface lookup expects one frame per object node."""
    from .scenario_floor_points import has_moving_surface
    occupied = {(frame.object_id.key, frame.node) for frame in current}
    for frame in added:
        key = frame.object_id.key, frame.node
        if key in occupied and has_moving_surface(document, frame):
            raise ValueError('This walkable node already has a reference frame. Select its existing frame.')
        occupied.add(key)


def retained_length(document, start, stop):
    from .scenario_resources import _references, _walk
    from .backend import TagDocument, read_only_tags

    required = start

    def scan(root):
        nonlocal required
        for field in _walk(root):
            if ('reference frame' in (field.clean_name or '')
                    and field.type_name in {'short integer', 'long integer', 'short block index', 'long block index'}
                    and type(field.value) is int and required <= field.value < stop):
                required = field.value + 1

    root = document.tag.root()
    for field in root.fields():
        if field.clean_name not in {'scripting data', BLOCK} and field.type_name == 'block':
            for row in field.as_block():
                scan(row)
    # An external split may preserve consumers only present in that resource.
    dependencies = {ref.RelativePathWithExtension for ref, _ in _references(document, existing_only=False)}
    for row in block(root, 'scenario resources'):
        for partition in block(row, 'ai resources'):
            ref = document.reference(partition, 'reference')
            if ref is not None:
                dependencies.add(ref.RelativePathWithExtension)
    with read_only_tags():
        for path in sorted(dependencies):
            with TagDocument(path, tags_root=document.tags_root, game='reach', must_exist=True) as resource:
                for field in resource.tag.root().fields():
                    if field.clean_name not in {'script data', 'scripting data', BLOCK} and field.type_name == 'block':
                        for row in field.as_block():
                            scan(row)
    return required


def write_tail(document, before, after, *, preserve_consumers=False, required_frames=()):
    validate_tail(before, after)
    validate_additions(document, before, after[len(before):])
    if len(after) < len(before):
        required = retained_length(document, len(after), len(before))
        for i, frame in enumerate(before[required:], required):
            if frame in required_frames:
                required = i + 1
        if required > len(after):
            if not preserve_consumers:
                raise ValueError('A scenario block still uses a reference frame being removed.')
            after = before[:required]
    rows = block(document.tag.root(), BLOCK)
    for index in reversed(range(len(after), len(before))):
        rows.delete(index)
    for frame in after[len(before):]:
        row = rows[rows.add()]
        obj = row.field('object id').as_struct()
        uid = frame.object_id.uid
        obj.field('unique id').set(uid if uid < 0x80000000 else uid - 0x100000000)
        obj.field('origin bsp index').set(frame.object_id.origin_bsp)
        obj.field('type').set(frame.object_id.type)
        obj.field('source').set(frame.object_id.source)
        row.field('node index').set(frame.node)
        row.field('projection axis').set(frame.axis)
        row.field('flags').set_flag('projection sign', frame.sign)
    return after


def ensure(document, frame):
    """Reuse an equivalent scenario row before adding one at the tail."""
    frame.validate_new()
    current = catalog(document)
    if frame in current:
        return current.index(frame)
    write_tail(document, current, (*current, frame))
    return len(current)


def live_layout(current, desired):
    """Never reuse a native frame number for a different object or node."""
    native, indices, used = list(current), [], set()
    for index, frame in enumerate(desired):
        slot = index if index < len(current) and current[index] == frame and index not in used else next(
            (i for i, other in enumerate(native) if other == frame and i not in used), len(native))
        if slot == len(native):
            frame.validate_new()
            if slot >= MAX_FRAMES:
                raise ValueError('Live reference frame slots are full. Save the scenario tag and reload Live View.')
            native.append(frame)
        indices.append(slot)
        used.add(slot)
    return tuple(native), tuple(indices)


@dataclass(frozen=True)
class Transform:
    scale: float
    origin: tuple
    axes: tuple

    @classmethod
    def from_node(cls, frame, raw):
        if len(raw) != 13 or not all(isfinite(v) for v in raw) or abs(raw[0]) <= 1e-6:
            raise ValueError('The reference-frame node transform is unavailable.')
        scale = raw[0]
        orientation = tuple(tuple(raw[i:i+3]) for i in (1, 4, 7))
        order = frame.projection
        axes = tuple(orientation[order.index(i)] for i in range(3))
        if any(abs(sum(a*b for a, b in zip(axes[i], axes[j])) - (i == j)) > .003
               for i in range(3) for j in range(3)):
            raise ValueError('The reference-frame node has an invalid rotation.')
        return cls(scale, tuple(raw[10:13]), axes)

    def direction(self, xyz, *, to_world):
        if to_world:
            return tuple(sum(x * axis[j] for x, axis in zip(xyz, self.axes)) for j in range(3))
        return tuple(sum(x*y for x, y in zip(xyz, axis)) for axis in self.axes)

    def point(self, xyz, *, to_world):
        if to_world:
            return tuple(o + self.scale * v for o, v in zip(self.origin, self.direction(xyz, to_world=True)))
        offset = tuple((x-o) / self.scale for x, o in zip(xyz, self.origin))
        return self.direction(offset, to_world=False)


def reframe(position, facing, previous, target):
    """Convert point and facing between the old frame, world, and the new frame."""
    yaw, pitch = facing
    direction = (cos(pitch) * cos(yaw), cos(pitch) * sin(yaw), sin(pitch))
    if previous is not None:
        position = previous.point(position, to_world=True)
        direction = previous.direction(direction, to_world=True)
    if target is not None:
        position = target.point(position, to_world=False)
        direction = target.direction(direction, to_world=False)
    x, y, z = direction
    return position, (atan2(y, x), atan2(z, hypot(x, y)))
