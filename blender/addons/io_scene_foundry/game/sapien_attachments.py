"""Attachment validation and parent-first creation / child-first retirement."""
from .sapien_objective_tree import PendingEdit
from ..tags.scenario_attachments import PARENT, order, descendants, validate


def marker_names(document, definition):
    """Read attachment marker names without importing geometry into Blender."""
    from ..tags.scenario_attachment_markers import Catalog
    return tuple(sorted(Catalog(document).get(definition)['markers']))


def validate_markers(owner, model, selected):
    from ..tags.scenario_attachment_markers import Catalog
    cache = getattr(owner, 'attachment_markers', None)
    if cache is None: cache = owner.attachment_markers = Catalog(owner.document)
    named = {p.name: p for p in model.values() if p.unique_name}
    for key in selected & model.keys():
        point = model[key]
        try: cache.validate(point, named.get(point.parent_name))
        except (ValueError, RuntimeError, OSError) as exc: raise PendingEdit(str(exc)) from exc


def preview(owner, identities, deadline):
    """Bounded snapshot using stable authored IDs on Sapien's update thread."""
    import struct
    from . import sapien_sync_native as native
    owner.check()
    points = [owner.model[k] for k in identities if k in owner.model and owner.model[k].parent_name]
    points = points[:native.MAX_ATTACHMENT_PREVIEWS]
    if not points: return {}
    at = owner.process.sapien_sync_callback + native.ATTACHMENT_DATA
    data = bytearray(len(points)*80)
    for i, point in enumerate(points): data[i*80:i*80+8] = owner.live_id(point.identifier.encode())
    owner.process.write(at, bytes(data))
    results = owner.staging.operations([(12, at+i*80, at+i*80+16, 0, 0) for i in range(len(points))], deadline)
    data = owner.process.read(at, len(data))
    owner.check()
    return {point.identifier.encode(): struct.unpack_from('<14fII', data, i*80+16)
            for i, (point, ok) in enumerate(zip(points, results)) if ok}
