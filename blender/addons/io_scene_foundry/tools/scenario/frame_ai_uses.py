"""Find and open authoring rows for cues and patrol waypoints on an object node."""
from dataclasses import dataclass, replace
import json

from ...tags import scenario_reference_frames as frames
from . import ai_frame_preview, cue_frames, cues, patrols


@dataclass(frozen=True)
class Use:
    kind: str
    rows: tuple
    binding: str
    revision: str
    label: str
    frame: str
    source: str


def draft_matches(draft, path, root):
    return draft and draft.collection and draft.baseline and (draft.source, draft.tags_root) == (str(path), str(root))


def cue_frame(index, catalog):
    pending = frames.draft_frame(index)
    if pending is not None:
        return pending
    if 0 <= index < len(catalog.frames or ()):
        return frames.Frame.decode(bytes.fromhex(catalog.frames[index]))
    return None


def patrol_frame(index, table):
    return table[index] if 0 <= index < len(table) else None


def frame_label(index, frame, saved_count):
    return f'Frame {index}' if index < saved_count else f'Node {frame.node} · Unsaved'


def marker_rows(draft):
    for ob in draft.collection.all_objects:
        if uid := ob.get(cues.ROW):
            yield uid, ob


def draft_cues(draft, catalog):
    for uid, ob in marker_rows(draft):
        index = cue_frames.marker_index(ob)
        yield uid, ob.nwo_cue.cue_name, index, cue_frame(index, catalog)


def saved_cues(catalog):
    for row in catalog.rows:
        yield row.uid, row.name, row.frame, cue_frame(row.frame, catalog)


def patrol_rows(rows, table, *, draft_rows=False):
    for route in rows:
        for j, transition in enumerate(route.transitions):
            for k, point in enumerate(transition.waypoints):
                if draft_rows and point.object is None:
                    continue
                binding = patrol_frame(point.frame, table)
                yield (route.uid, transition.uid, point.uid), f'{route.name} · Waypoint {j + 1}.{k + 1}', point.frame, binding


def saved_catalogues(scene, path, root, cue_base, patrol_base, *, read_cues, read_patrols):
    cue_catalog = patrol_catalog = None
    with ai_frame_preview.frame_document(scene, path, root) as document:
        if read_cues:
            cue_catalog = cues.tags.catalog(document, template_names=())
            if cue_base and (cue_base.revision, cue_base.frames) == (cue_catalog.revision, cue_catalog.frames):
                cue_catalog = cue_base
        if read_patrols:
            patrol_catalog = patrols.tags.catalog(document)
            if patrol_base and (patrol_base.revision, patrol_base.frames) == (patrol_catalog.revision, patrol_catalog.frames):
                patrol_catalog = patrol_base
    return cue_catalog, patrol_catalog


def inspect(scene, path, root, anchor, *, saved_only=False):
    cue_draft, patrol_draft = cues.draft_for(scene), patrols.draft_for(scene)
    cue_base = cues.decode(cue_draft.baseline) if draft_matches(cue_draft, path, root) else None
    patrol_base = patrols.decode(patrol_draft.baseline) if draft_matches(patrol_draft, path, root) else None
    read_cues, read_patrols = saved_only or cue_base is None, saved_only or patrol_base is None
    if cue_base is not None and cue_base.frames is None:
        with ai_frame_preview.frame_document(scene, path, root) as document:
            cue_base = replace(cue_base, frames=tuple(frame.pack().hex() for frame in frames.catalog(document)))
    if read_cues or read_patrols:
        saved_cue, saved_patrol = saved_catalogues(scene, path, root, cue_base, patrol_base,
                                                  read_cues=read_cues, read_patrols=read_patrols)
    cue_catalog = saved_cue if read_cues else cue_base
    cue_choices = saved_cues(cue_catalog) if read_cues else draft_cues(cue_draft, cue_catalog)
    cue_source = 'Saved Scenario Tag' if read_cues else 'Blender Draft'
    for uid, name, index, frame in cue_choices:
        if frame is not None and frame.object_id.key == anchor.key:
            yield Use('CUE', (uid,), frame.pack().hex(), cue_catalog.revision, name or 'Unnamed Cue',
                      frame_label(index, frame, len(cue_catalog.frames)), cue_source)

    patrol_catalog = saved_patrol if read_patrols else patrol_base
    records = patrol_catalog.rows if read_patrols else patrol_draft.rows
    table = patrol_catalog.frames if read_patrols else patrols.working_frames(patrol_draft)
    patrol_source = 'Saved Scenario Tag' if read_patrols else 'Blender Draft'
    for keys, name, index, frame in patrol_rows(records, table, draft_rows=not read_patrols):
        if frame is not None and frame.object_id.key == anchor.key:
            yield Use('PATROL', keys, frame.pack().hex(), patrol_catalog.revision, name,
                      frame_label(index, frame, len(patrol_catalog.frames)), patrol_source)


def unchanged(frame, use):
    return frame is not None and frame.pack().hex() == use.binding


def open_cue(draft, use):
    catalog = cues.decode(draft.baseline)
    matches = [ob for uid, ob in marker_rows(draft) if (uid,) == use.rows]
    if catalog.revision != use.revision or len(matches) != 1:
        return None
    ob = matches[0]
    if not unchanged(cue_frame(cue_frames.marker_index(ob), catalog), use):
        return None
    owned = set(draft.collection.children_recursive) | {draft.collection}
    collections = [collection for collection in ob.users_collection if collection in owned]
    if len(collections) == 1 and not ob.hide_viewport and not ob.hide_select and not ob.hide_get():
        return ob, collections[0]
    return None


def open_patrol(draft, use):
    if patrols.decode(draft.baseline).revision != use.revision:
        return None
    table = patrols.working_frames(draft)
    matches = [(i, j, k, point) for i, route in enumerate(draft.rows)
               for j, transition in enumerate(route.transitions)
               for k, point in enumerate(transition.waypoints)
               if (route.uid, transition.uid, point.uid) == use.rows]
    if len(matches) == 1:
        i, j, k, point = matches[0]
        if (point.object is not None and point.object.name in draft.collection.all_objects
                and point.object.get(patrols.ROW) == point.uid
                and unchanged(patrol_frame(point.frame, table), use)):
            draft.index = i
            route = draft.rows[i]
            route.transition_index = j
            route.transitions[j].waypoint_index = k
            draft.show_routes = True
            return None, draft.collection
    return None


def open_use(context, path, root, data, kind):
    if context.mode != 'OBJECT':
        raise ValueError('Exit Edit Mode before opening a cue or patrol waypoint.')
    raw = json.loads(data)
    use = Use(**{**raw, 'rows': tuple(raw['rows'])})
    if use.kind != kind:
        raise ValueError('Choose the correct workspace for this reference frame use.')
    draft = (cues if kind == 'CUE' else patrols).draft_for(context.scene)
    if draft_matches(draft, path, root):
        result = (open_cue if kind == 'CUE' else open_patrol)(draft, use)
        if result is not None:
            return result
    raise ValueError('The cue or waypoint was hidden, removed or reattached. Open Reference Frame Uses again.')
