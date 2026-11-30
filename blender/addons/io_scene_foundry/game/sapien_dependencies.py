"""Ordering decisions for jointly authored streaming namespaces."""

from enum import Enum, auto


class ZoneOrder(Enum):
    DESIGNERS_FIRST = auto()
    ZONES_FIRST = auto()
    JOINT = auto()


def zone_order(designers, zones, current=None):
    if designers is None or zones is None:
        return ZoneOrder.DESIGNERS_FIRST
    old, new = (current or designers.before).rows, designers.after.rows
    retired = any(not row.deleted and (i >= len(new) or new[i].deleted) for i, row in enumerate(old))
    if not retired:
        return ZoneOrder.DESIGNERS_FIRST
    added = sum(1 << i for i, row in enumerate(new) if not row.deleted and (i >= len(old) or old[i].deleted))
    if any((row.required | row.forbidden) & added for row in zones.after.sets):
        return ZoneOrder.JOINT
    return ZoneOrder.ZONES_FIRST
