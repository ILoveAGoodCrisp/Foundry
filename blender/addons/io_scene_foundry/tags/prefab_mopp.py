"""Havok MOPP broad-phase trees for directly placed BSP instances.

Local trees use world-space bounding boxes and explicit shape keys. The
structure tree keeps its original frame and all native branch offsets. Caller
must start from a clean baseline, with native placement indices unchanged.
"""
from math import ceil, floor, isfinite
from struct import pack, unpack

# Tool's triangle fit tolerance. The search must be conservative since the
# engine only performs exact shape tests on keys returned by the tree.
_MARGIN = 1 / 16
_MAX_BYTES = 1 << 24


def bounds(points):
    if not len(points):
        raise ValueError("Cannot build an instance bound without points")
    return tuple(map(min, zip(*points))), tuple(map(max, zip(*points)))


def enclosing_box(boxes):
    return bounds([point for box in boxes for point in box])


def _frame(boxes):
    low, high = enclosing_box(boxes.values())
    step = (max(b - a for a, b in zip(low, high)) + 2 * _MARGIN) / 250
    origin = [a - _MARGIN - 2 * step for a in low]
    # Quantize using the same frame the reader will get after serialization.
    return unpack('<4f', pack('<4f', *origin, 65536 / step))


def _split(axis, high, low, left, right):
    # Split operands are left max, right min, and relative jumps from
    # the end of the instruction. Long left subtrees need a trampoline.
    if len(left) <= 255:
        return bytes((0x10 + axis, high, low, len(left))) + left + right
    if len(left) <= 65535:
        return pack('>BBBHH', 0x23 + axis, high, low, 0, len(left)) + left + right
    if len(left) >= _MAX_BYTES:
        raise ValueError("Instance MOPP branch exceeds the 24-bit jump limit")
    return (pack('>BBBHHB', 0x23 + axis, high, low, 4, 0, 0x07) +
            len(left).to_bytes(3, 'big') + left + right)


def _branch(entries):
    if len(entries) == 1:
        low, high, key = entries[0]
        # Three axis filters followed by an absolute terminal.
        filters = bytes(v for i in range(3) for v in (0x26 + i, low[i], high[i]))
        width = max(1, (key.bit_length() + 7) // 8)
        return filters + bytes([0x4f + width]) + key.to_bytes(width, 'big')

    def extent(axis):
        centers = [lo[axis] + hi[axis] for lo, hi, _ in entries]
        return max(centers) - min(centers)

    axis = max(range(3), key=extent)
    entries.sort(key=lambda row: row[0][axis] + row[1][axis])
    mid = len(entries) // 2
    left, right = entries[:mid], entries[mid:]
    return _split(axis, max(row[1][axis] for row in left), min(row[0][axis] for row in right),
                  _branch(left), _branch(right))


def build(boxes, frame=None):
    """Map shape keys and world bounding boxes to an unchunked tree."""
    if not boxes:
        raise ValueError("Empty instance MOPP")
    frame = frame or _frame(boxes)
    if not all(map(isfinite, frame)) or frame[3] <= 0:
        raise ValueError("Invalid BSP collision quantization frame")
    scale = frame[3] / 65536
    entries = []
    for key, (low, high) in boxes.items():
        if not 0 <= key < 0xffffffff:
            raise ValueError(f"Invalid instance MOPP key {key}")
        lower, upper = [], []
        for a, b, origin in zip(low, high, frame):
            if not (isfinite(a) and isfinite(b) and a <= b):
                raise ValueError(f"Invalid bounds for instance key {key:#x}")
            # Only the extra fit margin can extend beyond the existing
            # frame. Changing the scale would invalidate every old split.
            if (a - origin) * scale < -1e-4 or (b - origin) * scale > 255.0001:
                raise ValueError(f"Instance {key & 0xffff} extends outside the BSP collision bounds")
            lower.append(max(0, floor((a - _MARGIN - origin) * scale)))
            upper.append(min(255, ceil((b + _MARGIN - origin) * scale)))
        entries.append((lower, upper, key))
    code = _branch(entries)
    if len(code) > _MAX_BYTES:
        raise ValueError("Instance MOPP exceeds the BSP byte limit")
    return code, frame


def _append(rows, data):
    for byte in data:
        index = rows.add()
        rows[index].field('mopp data').set(byte if byte < 128 else byte - 256)


def _set_size(row, size):
    row.field('int m_size').set(size)
    row.field('int m_capacityAndFlags').set(size - 0x80000000)


def write(row, boxes):
    """Replace a cluster or visibility tree. Structural edits invalidate row."""
    data, frame = build(boxes)
    for axis, value in zip('ijkw', frame):
        row.field('v.' + axis).set(value)
    row.field('size').set(0)
    row.field('count').set(128)
    kind = row.field('m_buildType') or row.field('mopp build type')
    if kind is not None:
        kind.set(0)
    _set_size(row, len(data))
    rows = row.field('mopp data block').as_block()
    rows.clear()
    _append(rows, data)


def _structure_prefix(size):
    # Both branches span the old frame. The right child jumps over the
    # native stream to the appended subtree. Only 11 rows shift the large
    # pre-existing block, independent of the number of new placements.
    if not 0 < size < _MAX_BYTES:
        raise ValueError("Invalid or oversized structure MOPP")
    return pack('>BBBHHB', 0x23, 255, 0, 4, 0, 0x07) + size.to_bytes(3, 'big')


def extend_structure(tag, boxes):
    """Attach the new shape tree without rewriting native structural geometry."""
    if not boxes:
        return
    physics = tag.root().field('structure_physics').as_struct()
    trees = physics.field('mopp code block').as_block()
    if len(trees) != 1:
        raise ValueError("Prefab collision requires a single structure physics MOPP")
    row = trees[0]
    size = row.field('int m_size').value
    kind = row.field('m_buildType') or row.field('mopp build type')
    if kind is not None and kind.value != 0:
        raise ValueError("Cannot extend a chunked structure MOPP")
    frame = tuple(row.field('v.' + axis).value for axis in 'ijkw')
    branch, _ = build(boxes, frame)
    prefix = _structure_prefix(size)
    total = size + len(prefix) + len(branch)
    if total > _MAX_BYTES:
        raise ValueError("Invalid or oversized structure MOPP")
    rows = row.field('mopp data block').as_block()
    if len(rows) != size:
        raise ValueError("Structure MOPP length disagrees with its header")
    _set_size(row, total)
    for byte in reversed(prefix):
        rows.insert(0)
        rows[0].field('mopp data').set(byte if byte < 128 else byte - 256)
    _append(rows, branch)
