"""Open the authoring rows that use a Reach navigation reference frame."""
from dataclasses import dataclass
import json

from ...tags import scenario_jump_hints as jumps, scenario_reference_frames as frames
from ...tags import scenario_well_hints as outlines
from ...tags.scenario_objective_edits import encode
from . import ai_frame_preview, jump_hint_frames, jump_hints, navigation_edit, well_hints


@dataclass(frozen=True)
class HintUse:
    kind: str
    hint: str
    point: int | str
    binding: str
    label: str
    frame: str


def matching_frame(binding, anchor):
    if binding:
        frame = frames.Frame.decode(bytes.fromhex(binding))
        if frame.object_id.key == anchor.key:
            return frame
    return None


def line_uses(hints, anchor):
    for key, name, hint in hints:
        for position, binding in enumerate(hint.bindings):
            if frame := matching_frame(binding, anchor):
                endpoint = 'Corner' if hint.kind == 'JUMP' else 'Endpoint'
                yield HintUse(hint.kind, key, position, binding, f'{name} · {endpoint} {position + 1}',
                              frame_label(hint.references[position], frame))


def outline_uses(rows, anchor):
    counts = dict.fromkeys(outlines.KINDS, 0)
    for shape in rows:
        kind = shape['kind']
        counts[kind] += 1
        for position, point in enumerate(shape['points']):
            binding = point['binding']
            if frame := matching_frame(binding, anchor):
                label = f'{well_hints.LABELS[kind]} {counts[kind]} · Point {position + 1}'
                yield HintUse(kind, shape['id'], point['id'], binding, label, frame_label(point['frame'], frame))


def frame_label(slot, frame):
    return f'Frame {slot}' if slot < frames.DRAFT_FRAME else f'Node {frame.node} · Unsaved'


def matches(draft, path, root):
    return draft and draft.collection and (draft.source, draft.tags_root) == (str(path), str(root))


def saved_hints(scene, path, root, draft=None):
    with ai_frame_preview.frame_document(scene, path, root) as document:
        catalog = jumps.catalog(document)
        if catalog.restriction:
            raise ValueError(catalog.restriction)
        template = (navigation_edit.display_data(draft.well_baseline)
                    if draft and draft.well_baseline and draft.revision == catalog.revision else ())
        return catalog, outlines.catalog(document, template), frames.catalog(document)


def inspect(scene, path, root, anchor, *, saved_only=False):
    draft = jump_hints.draft_for(scene)
    if not matches(draft, path, root):
        draft = None
    if draft and not saved_only:
        hints = [(ob[jump_hints.ROW], ob.name, jump_hint_frames.sample(ob)) for ob in draft.collection.objects
                 if jump_hints.ROW in ob and jump_hint_frames.LOCAL in ob]
        rows = navigation_edit.display_data(draft.wells) if draft.wells else ()
        if not (draft.includes_attached_hints and draft.includes_giant_rails and draft.includes_cookie_cutters):
            catalog, saved_rows, _ = saved_hints(scene, path, root)
            if catalog.revision == draft.revision:
                if not (draft.includes_attached_hints and draft.includes_giant_rails):
                    before = navigation_edit.display_data(draft.baseline)
                    hints.extend((key, jumps.label(key, hint), hint) for key, hint in catalog.hints.items() if key not in before and (
                        hint.references and not draft.includes_attached_hints
                        or hint.kind == 'RAIL' and not draft.includes_giant_rails))
                if not draft.includes_cookie_cutters:
                    rows = (*rows, *(row for row in saved_rows if row['kind'] == outlines.COOKIE or not draft.wells))
        revision, source = draft.revision, 'Blender Draft'
    else:
        catalog, rows, _ = saved_hints(scene, path, root, draft)
        hints = ((key, jumps.label(key, hint), hint) for key, hint in catalog.hints.items())
        revision, source = catalog.revision, 'Saved Scenario Tag'
    uses = (*line_uses(hints, anchor), *outline_uses(rows, anchor))
    return revision, source, uses


def open_use(context, path, root, data):
    if context.mode != 'OBJECT':
        raise ValueError('Exit Edit Mode before opening a navigation hint.')
    revision, target = json.loads(data)
    use = HintUse(**target)
    draft = jump_hints.draft_for(context.scene)
    outline = use.kind in outlines.KINDS
    if not matches(draft, path, root):
        if jump_hints.protects(context, path, root):
            raise ValueError('Save the open navigation draft before switching scenarios.')
        jump_hints.load(context, path, root, select=False, expected_revision=revision)
    if draft.revision != revision:
        raise ValueError('Navigation hints changed. Open Reference Frame Uses again.')
    if outline:
        if not draft.well_baseline:
            catalog, rows, table = saved_hints(context.scene, path, root)
            if catalog.revision != revision:
                raise ValueError('Navigation hints changed. Open Reference Frame Uses again.')
            well_hints.load_rows(draft, rows, table)
        elif use.kind == outlines.COOKIE and not draft.includes_cookie_cutters:
            well_hints.load_missing_cutters(draft)
        rows = navigation_edit.display_data(draft.wells)
        for index, shape in enumerate(rows):
            if (shape['kind'], shape['id']) == (use.kind, use.hint):
                for point_index, point in enumerate(shape['points']):
                    if (point['id'], point['binding']) == (use.point, use.binding):
                        draft.well_index, draft.well_point, draft.well_visible = index, point_index, True
                        return None, draft.collection
    else:
        if not (draft.includes_attached_hints and draft.includes_giant_rails):
            jump_hints.restore_unimported_hints(context, draft)
        candidates = [ob for ob in draft.collection.objects if ob.get(jump_hints.ROW) == use.hint]
        if len(candidates) == 1 and jump_hint_frames.LOCAL in (ob := candidates[0]):
            hint = jump_hint_frames.sample(ob)
            if (hint.kind == use.kind and isinstance(use.point, int) and 0 <= use.point < len(hint.bindings)
                    and hint.bindings[use.point] == use.binding):
                draft.linked_endpoint = encode((use.hint, use.point, use.binding))
                draft.show_direction = True
                return ob, draft.collection
    raise ValueError('The navigation hint was removed or reattached. Open Reference Frame Uses again.')
