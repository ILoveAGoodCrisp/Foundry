"""Find the editable AI area geometry that uses a Reach object node."""
from dataclasses import dataclass
from hashlib import sha256
import json

from ...tags import scenario_navigation as tags, scenario_reference_frames as frames
from ...tags.scenario_objective_edits import encode
from . import ai_frame_preview, navigation_edit, navigation_outline


@dataclass(frozen=True)
class Use:
    revision: str
    area: str
    creation: str
    marker: str
    vertex: str
    binding: str
    label: str
    frame: str
    source: str

    def address(self):
        return self.revision, self.area, self.creation, self.marker, self.vertex, self.binding


def saved_areas(zones, wanted):
    if not wanted:
        return
    for zi, zone in enumerate(zones):
        areas = tags.block(zone, 'areas')
        indices = {tags.value(point, 'area') for point in tags.block(zone, 'firing positions')
                   if tags.value(point, 'reference frame') in wanted}
        indices.update(ai for ai, area in enumerate(areas)
                       if tags.value(area, 'manual reference frame') in wanted or any(
                           tags.value(point, 'reference frame') in wanted for point in tags.block(area, 'points')))
        yield from (f'{zi}:{ai}' for ai in indices if 0 <= ai < len(areas))


def geometry(snapshot):
    vertices = snapshot.get('outline_vertices', ())
    for index, point in enumerate(vertices):
        # Ordinals can change when the polygon is edited. Require the same
        # local vertex as well as the same frame before following a link.
        vertex = encode((point['position'], point['normal'], point['bsp']))
        yield f'{navigation_outline.PREFIX}{index}', vertex, point['reference'], f'Outline Vertex {index + 1}'
    outline = snapshot.get('outline_reference', -1)
    if snapshot['outline'] and not vertices:
        yield navigation_edit.OUTLINE, '', outline, 'Outline'
    if (manual := snapshot.get('manual_reference', -1)) != outline:
        yield '', '', manual, 'Area Settings'
    new_count = 0
    for key, point in snapshot['points'].items():
        if tags.NEW_POINT(key):
            new_count += 1
            label = f'New Firing Point {new_count}'
        else:
            label = f'Firing Point {key}'
        yield key, '', point['reference'], label


def read(context, path, root, anchor, *, saved_only=False, area=None):
    draft = navigation_edit.draft_for(context.scene)
    working = not saved_only and draft and (draft.source, draft.tags_root) == (str(path), str(root))
    with ai_frame_preview.frame_document(context.scene, path, root) as document:
        if restriction := tags.authoring_restriction(document):
            raise ValueError(restriction)
        table = frames.catalog(document)
        wanted = {index for index, frame in enumerate(table) if frame.object_id.key == anchor.key}
        if not wanted and not (working and (draft.active or draft.changes != '{}')):
            return
        revision = tags.revision(document)
        if working and draft.revision != revision:
            raise ValueError('AI navigation changed on disk. Refresh the workspace before opening its frame uses.')
        changes = navigation_edit.collect_changes(context, draft) if working else {}
        records = {str(index): frame.pack().hex() for index, frame in enumerate(table)}
        zones = tags.block(document.tag.root(), 'zones')
        keys = {area} if area is not None else set(saved_areas(zones, wanted)) | {key for key in changes if ':' in key}
        for key in sorted(keys, key=lambda key: tuple(map(int, key.split(':')))):
            zi, ai = map(int, key.split(':'))
            zone_change, change = changes.get(str(zi), {}), changes.get(key, {})
            if zone_change.get('delete') or change.get('delete'):
                continue
            created = change.get('create')
            zone = zones[zi] if 0 <= zi < len(zones) else None
            if created is not None:
                baseline = created
            elif zone is not None and 0 <= ai < len(tags.block(zone, 'areas')):
                baseline = tags.area_snapshot(zone, ai)
            else:
                continue
            selectors = {str(selector) for _, _, selector, _ in geometry(baseline)}
            baseline = {**baseline, 'frames': {index: records[index] for index in sorted(selectors & records.keys())}}
            snapshot = tags.point_snapshot_after(baseline, change, {index: index for index in change.get('added', {})})
            creation = sha256(encode(created).encode('utf8')).hexdigest() if created is not None else ''
            zone_name = zone_change.get('name') or zone_change.get('create', {}).get('name')
            if not zone_name and zone is not None:
                zone_name = tags.value(zone, 'name')
            area_name = change.get('name', baseline['name'])
            for marker, vertex, selector, label in geometry(snapshot):
                binding = snapshot['frames'].get(str(selector))
                if binding and (frame := frames.Frame.decode(bytes.fromhex(binding))).object_id.key == anchor.key:
                    frame_label = f'Frame {selector}' if selector < frames.MAX_FRAMES else f'Node {frame.node} · Unsaved'
                    zone_label = zone_name or f'Zone {zi + 1}'
                    title = f'{zone_label} / {area_name} · {label}'
                    yield Use(revision, key, creation, marker, vertex, binding, title, frame_label,
                              'Blender Draft' if working else 'Saved Scenario Tag'), baseline


def open_use(context, path, root, data):
    from . import objectives

    if context.mode != 'OBJECT':
        raise ValueError('Exit Edit Mode before opening an AI area or firing point.')
    use = Use(**json.loads(data))
    anchor = frames.Frame.decode(bytes.fromhex(use.binding)).object_id
    matches = [base for current, base in read(context, path, root, anchor, area=use.area)
               if current.address() == use.address()]
    if len(matches) != 1:
        raise ValueError('The area geometry changed or was reattached. Open Reference Frame Uses again.')
    draft = navigation_edit.draft_for(context.scene)
    if (draft.source, draft.tags_root, draft.revision) != (str(path), str(root), use.revision):
        raise ValueError('Open the scenario in Halo AI Navigation before editing this reference.')
    if draft.active != use.area:
        navigation_edit.open_area(context, use.area, matches[0])
    state = objectives.browser(context)
    state.navigation_scope = 'ZONE'
    objectives.refresh_navigation_choices(context, selected=use.area)
    selected = next((ob for ob in draft.collection.objects if ob.get(navigation_edit.ROW) == use.marker), None)
    if selected and selected.get(navigation_outline.PREVIEW):
        selected = next((ob for ob in navigation_outline.handles(draft.collection) if not ob.hide_get()), None)
    return selected, draft.collection
