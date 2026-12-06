"""Browse and edit Reach performances in the Mission Editing workspace."""
from contextlib import contextmanager
from dataclasses import dataclass
import json
from math import atan2, hypot
from pathlib import Path
from textwrap import wrap

import bpy
from bpy.app.handlers import persistent

from ...coordinate_system import CoordinateSystem, axis_rotation
from ...game.reach_model import quote
from ...tags import scenario_performances as tags, scenario_performance_scenery as scenery, scenario_save_history
from ...tags import scenario_performance_actions as sync_actions
from ...tags import scenario_performance_points as point_refs
from ...tags import scenario_performance_tasks as task_refs
from ...tags.backend import read_only_tags
from ...tags.scenario import ScenarioDocument
from ..haloscript import _HaloScriptOperation, _busy
from ...tags.scenario_ai import block, value
from . import mission_dialogue, performance_viewport, save_history, workspaces
from .jump_hint_frames import HintFrameRequest


EMPTY = '[]'
ROOT = '["thespian"]'
LABELS = {'thespian': 'Performances', 'Actors': 'Actor Roles', 'tasks': 'Task Assignments',
          'Dialog lines': 'Dialogue', 'Point interaction': 'Point Interactions'}
PALETTES = dict(tags.PALETTES)
_views = {}
_guide_draw = None


@dataclass(frozen=True)
class View:
    key: tuple
    trail: tuple
    fields: tuple
    blocks: tuple
    preview: tags.Preview
    sleep_ranges: tuple
    wait_starts: tuple
    wait_total: tuple[int, int]
    point_set: str
    point: str | None
    points: point_refs.Table
    objectives: task_refs.Table
    line_warning: str
    role_uses: tuple
    guide: performance_viewport.Guide | None


def draft_for(scene):
    return getattr(scene, 'nwo_performance_draft', None)


def edit_for(scene, path, root, *, include_unchanged=False):
    draft = draft_for(scene)
    if draft and (draft.source, draft.root) == (str(path), str(root)) and (include_unchanged or draft.operations != EMPTY):
        ids, _ = point_context(draft)
        objective_ids, objectives = objective_context(draft)
        return tags.Edit(draft.revision, draft.operations, ids, objective_ids, objectives.ids if objectives is not None else None)


def protects(context, path, root, reload=False):
    draft = draft_for(context.scene)
    return bool(draft and draft.operations != EMPTY and (reload or (draft.source, draft.root) != (str(path), str(root))))


def key(draft):
    return draft.source, draft.root, draft.revision, draft.operations, draft.path, draft.index


def preview_for(scene, identity):
    view, draft = _views.get(scene.session_uid), draft_for(scene)
    if draft and (draft.source, draft.root) == identity and view and view.key == key(draft):
        return view.preview


def label(path):
    return LABELS.get(path[-1], path[-1])


def point_context(draft):
    from . import script_points
    from .script_point_editing import decoded_layout
    points = script_points.draft_for(draft.id_data)
    if points and points.layout and (points.source, points.tags_root) == (draft.source, draft.root):
        base = tuple((sid, tuple(ids)) for sid, ids in json.loads(points.base_identities)) if points.base_identities else None
        sets, ids, _ = decoded_layout(points.layout)
        return base, point_refs.Table(tuple((s.name, s.names) for s in sets), ids)
    return None, None


def objective_context(draft):
    from . import objective_draft
    objectives = getattr(draft.id_data, 'nwo_objective_draft', None)
    if objectives and (objectives.source, objectives.tags_root) == (draft.source, draft.root):
        return objective_draft.target_ids(objectives, baseline=True), objective_draft.target_table(objectives)
    return None, None


@contextmanager
def open_editor(draft):
    path, root = Path(draft.source), Path(draft.root)
    with scenario_save_history.transaction(save_history.floor_reads(draft.id_data, path)), read_only_tags(), \
            ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as document:
        cached = _views.get(draft.id_data.session_uid)
        before = cached.preview.before if cached and cached.key[:3] == key(draft)[:3] else tags.definitions(document, live=True)
        ids, points = point_context(draft)
        objective_ids, objectives = objective_context(draft)
        editor, _ = tags.replay(document, tags.Edit(draft.revision, draft.operations, ids, objective_ids))
        editor.point_table = points or editor.point_refs.base
        editor.objective_table = objectives or editor.task_refs.base
        yield editor, before


def wait_timeline(ranges):
    """Sum configured sleeps in line order, independent of runtime branches."""
    minimum = maximum = 0
    starts = []
    for low, high in ranges:
        starts.append((minimum, maximum))
        minimum += max(0, low)
        maximum += max(0, low, high)
    return tuple(starts), (minimum, maximum)


def tick_range(low, high):
    return str(low) if low == high else f'{low}–{high}'


def scenery_choices(scene, draft):
    from . import object_edits, objects
    from .object_collections import source_key
    from ...tags.scenario_objects import object_identifier

    if not draft.source or not draft.root:
        return {}
    path, root = Path(draft.source).resolve(), Path(draft.root).resolve()
    owners = {source_key(path.relative_to(root)), source_key(path)}
    ledger = json.loads(scene.get(object_edits.LEDGER, '{}'))
    # A deleted Blender placement still owns its saved slot until Save.
    owned = set(ledger.get(str(path).casefold(), {}).get('baseline', ()))
    markers = []
    for marker in object_edits.markers(scene, root):
        nwo = marker.nwo
        source = nwo.scenario_object_source_scenario
        if (source_key(source) in owners if source else not nwo.scenario_child_scenario):
            markers.append(marker)
            if nwo.scenario_object_identifier:
                owned.add(nwo.scenario_object_identifier)
    names = objects._scenario_object_names(markers)
    choices = {names[marker.name]: marker.nwo.scenario_object_identifier for marker in markers
               if marker.nwo.scenario_object_type == 'scenery' and marker.name in names}

    with scenario_save_history.transaction(save_history.floor_reads(scene, path)), read_only_tags(), \
            ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as document:
        tag = document.tag.root()
        saved_names = tuple(value(row, 'name') for row in block(tag, 'object names'))
        for row in block(tag, 'scenery'):
            index = value(row, 'name')
            if value(row, 'type') < 0 or not 0 <= index < len(saved_names) or not saved_names[index]:
                continue
            identity = object_identifier(row)
            encoded = identity.encode() if identity is not None else ''
            if encoded not in owned:
                name = saved_names[index]
                choices[name] = '' if name in choices else encoded
    return dict(sorted(choices.items(), key=lambda item: (item[0].casefold(), item[0])))


def search_names(self, _context, _text):
    return tuple(row.name for row in self.options)


search_scenery_object = search_names


def scenery_action_asset(scene, editor, path, index, name):
    from ...tags.scenario_objects import object_identifier
    from . import object_edits

    document = editor.doc
    identity = editor.scenery_refs.get((*path, index)) or scenery.by_name(document).get(name.casefold())
    if not identity:
        return None
    marker = object_edits.find_placement(scene, document.system_path, document.tags_root, identity, allow_unloaded=True)
    if marker is not None:
        members = object_edits.placement_tags(scene, document.system_path, document.tags_root, candidates=(marker,),
                                              block='scenery')
        return members[marker][1] if marker in members else None
    tag = document.tag.root()
    palette = block(tag, 'scenery palette')
    for row in block(tag, 'scenery'):
        placement = object_identifier(row)
        if placement is not None and placement.encode() == identity:
            slot = value(row, 'type')
            if 0 <= slot < len(palette):
                return document.reference(palette[slot], 'name')
            break
    return None


def actor_reference(document, role):
    slot = value(role, 'Actor type', -1)
    palette = block(document.tag.root(), 'character palette')
    return document.reference(palette[slot], 'reference') if 0 <= slot < len(palette) else None


def sync_action_assets(scene, editor, path, index):
    row = editor.row(path, index)
    line = editor.row(path[:3], path[3])
    roles = block(editor.row(path[:1], path[1]), 'Actors')
    actor = value(line, 'Actor', -1)
    assets, problems = {}, []
    if 0 <= actor < len(roles) and (ref := actor_reference(editor.doc, roles[actor])):
        assets[value(roles[actor], 'Actor name') or 'Line Actor', 'Actor'] = ref
    if path[-1] == scenery.ACTION_BLOCK and (name := value(row, scenery.FIELD)):
        try:
            if asset := scenery_action_asset(scene, editor, path, index, name):
                assets[name, 'Scenery'] = asset
        except ValueError as exc:
            problems.append(str(exc))
    return actor, assets, problems


def sync_action_choices(scene, draft, field):
    from blam_tags import TagReadError

    path, index = json.loads(draft.path), draft.index
    if len(path) != 5 or path[-1] not in sync_actions.BLOCKS:
        return {}, ()
    with open_editor(draft) as (editor, _):
        row = editor.row(path, index)
        current = value(row, sync_actions.ACTION) or ''
        _, assets, problems = sync_action_assets(scene, editor, path, index)
        available = []
        for (name, kind), asset in assets.items():
            try:
                available.extend((action, f'{name} ({kind})') for action in sync_actions.graph_actions(asset, draft.root))
            except (OSError, ValueError, RuntimeError, TagReadError) as exc:
                problems.append(f'{name} ({kind}) · {exc}')
    if field == sync_actions.STANCE and current:
        matching = [entry for entry in available if entry[0].name.casefold() == current.casefold()]
        if matching:
            available = matching
    choices = {}
    for action, owner in available:
        if field == sync_actions.ACTION:
            name, detail = action.name, action.stance
        else:
            name, detail = action.stance, action.name
        if name:
            choices.setdefault(name, set()).add(' · '.join(part for part in (owner, detail, action.weapon_class) if part))
    return {name: tuple(sorted(choices[name])) for name in sorted(choices, key=lambda name: (name.casefold(), name))}, tuple(problems)


def line_warning(editor, path, index):
    if len(path) < 3 or path[2] != 'Lines':
        return ''
    lines = editor.block(path[:3])
    line_index = path[3] if len(path) > 3 else index
    if not 0 <= line_index < len(lines):
        return ''
    line = lines[line_index]
    if (value(line, 'Actor') != -1 or value(line, 'Line progress type') != 'Immediate (play)'
            or 'Disable' in value(line, 'flags', ())):
        return ''
    if any(field.type_name == 'block' and field.name != 'Script fragments' and len(field.as_block())
           for field in line.fields()):
        return 'Immediate actions need an actor.'
    return ''


def role_uses(editor, path, index):
    if len(path) != 3 or path[-1] != 'Actors':
        return ()
    labels = {'Lines': 'Line', 'Point interaction': 'Point Interaction', 'Sync Actions': 'Sync Action',
              'Scenery Sync Actions': 'Scenery Sync Action', 'Actors': 'Participant'}
    result = []
    for row_path, field in editor.role_references(path[1]):
        if field.value == index:
            location = ' › '.join(f'{labels.get(name, name)} {number}' for name, number in zip(row_path[2::2], row_path[3::2]))
            result.append((json.dumps(row_path), location, field.name))
    return tuple(result)


def dialogue_locations(editor, names):
    locations = []
    available = set(names)
    for index, performance in enumerate(editor.block([tags.BLOCK])):
        owner = value(performance, 'name') or f'Performance {index + 1}'
        lines = block(performance, 'Lines')
        for i, j, name in mission_dialogue.tags.dialogue_actions(performance):
            line = value(lines[i], 'name') or f'Line {i + 1}'
            path = [tags.BLOCK, index, 'Lines', i, 'Dialog lines', j]
            label = f'{name} · {owner} › {line} › Action {j + 1}'
            missing = name not in available
            locations.append((missing, (json.dumps(path), label + (' (missing)' if missing else ''), '')))
    return tuple(item for _, item in sorted(locations, key=lambda row: (not row[0], row[1][1])))


def remember(draft, editor, before, path, index):
    rows = editor.block(path)
    index = max(0, min(len(rows) - 1, index))
    fields, blocks = editor.fields(path, index) if len(rows) else ((), ())
    scenery_target = None
    if len(rows):
        row = rows[index]
        fields = [point_field(editor, (*path, index), info) if point_refs.selector(info['name'], row.field(info['name']).type_name)
                  else info for info in fields]
        if path[-1] == 'tasks':
            fields = [task_field(editor, (*path, index), info) if info['name'] in task_refs.FIELDS else info for info in fields]
        if path[-1] == scenery.ACTION_BLOCK:
            for info in fields:
                if info['name'] == scenery.FIELD and info['value']:
                    info['scenery_identity'] = (editor.scenery_refs.get((*path, index))
                        or scenery.by_name(editor.doc).get(info['value'].casefold()))
                    scenery_target = performance_viewport.scenery_target(draft.id_data, editor.doc, info['scenery_identity'])
    trail = []
    for depth in range(1, len(path), 2):
        parent, row = path[:depth], path[depth]
        trail.append((editor.label(editor.row(parent, row), row).split(': ', 1)[-1], json.dumps(parent), row))
    labels = [editor.label(row, i).split(': ', 1)[-1] for i, row in enumerate(rows)]
    if labels != [row.name for row in draft.rows]:
        draft.rows.clear()
        for name in labels:
            draft.rows.add().name = name
    draft.path, draft['index'], draft.error = json.dumps(path), index, ''
    identity = key(draft)
    cached = _views.get(draft.id_data.session_uid)
    dependency_change = cached is not None and (cached.points, cached.objectives) != (editor.point_table, editor.objective_table)
    preview = (cached.preview if cached and cached.key[:4] == identity[:4] and not dependency_change
               else tags.Preview(before, tags.definitions(editor.doc, live=True, editor=editor, points=editor.point_table,
                                                          objectives=editor.objective_table)))
    sleep_ranges = tuple(tuple(value(row, name) for name in tags.SLEEP_FIELDS) for row in rows) if path[-1] == 'Lines' else ()
    wait_starts, wait_total = wait_timeline(sleep_ranges)
    point_set, point = point_target(editor, path, index)
    _views[draft.id_data.session_uid] = View(identity, tuple(trail), tuple(fields), tuple(blocks), preview,
                                           sleep_ranges, wait_starts, wait_total, point_set, point,
                                           editor.point_table, editor.objective_table, line_warning(editor, path, index),
                                           role_uses(editor, path, index) if len(rows) else (),
                                           performance_viewport.snapshot(editor, path, index, scenery=scenery_target))
    if cached is None or cached.preview != preview or dependency_change:
        if sampler := live_sampler(draft):
            sampler.dirty = True
            if dependency_change:
                sampler.sent = None


def point_field(editor, path, info):
    field = info['name']
    parent = editor.point_refs.ref(editor, path[:2], point_refs.SET) if field != point_refs.SET else None
    choices = [('-1', 'None')]
    if parent is not None or field == point_refs.SET:
        choices.extend((json.dumps(ref), name) for ref, name in editor.point_table.choices(parent))
    ref = editor.point_refs.ref(editor, path, field)
    selected = json.dumps(ref) if ref else '-1'
    if selected not in dict(choices):
        choices.append((selected, 'Unavailable point or point set'))
    result = dict(info, kind='CHOICE', value=selected, choices=choices, point_reference=True)
    if field == point_refs.SET:
        result['uses'] = tuple(editor.point_refs.uses(editor, path[1]))
    return result


def task_field(editor, path, info):
    ref = editor.task_refs.ref(editor, path)
    if info['name'] == 'objective':
        choices = [('null', 'None')]
        choices.extend((json.dumps(ref if ref and target[0] == ref[0] else target), label)
                       for target, label in editor.objective_table.choices())
    else:
        parent = (ref[0], None) if ref else None
        choices = [(json.dumps(parent), 'None')]
        if parent:
            choices.extend((json.dumps(target), label) for target, label in editor.objective_table.choices(parent))
    selected = json.dumps(ref)
    if selected not in dict(choices):
        choices.append((selected, 'Unavailable objective or task'))
    return dict(info, kind='CHOICE', value=selected, choices=choices, task_reference=True)


def point_target(editor, path, index):
    definitions = editor.block([tags.BLOCK])
    if not len(definitions):
        return '', None
    root = (tags.BLOCK, path[1] if len(path) > 1 else index)
    parent = editor.point_table.name(editor.point_refs.ref(editor, root, point_refs.SET))
    if not parent:
        return '', None
    rows = editor.block(path)
    if len(rows):
        row = rows[index]
        for name in ('point', 'debug spawn point', 'attach to point'):
            if row.field(name) is not None:
                target = editor.point_table.name(editor.point_refs.ref(editor, (*path, index), name))
                if target:
                    return target
    return parent


def live_sampler(draft):
    sync = live_controller(draft)
    return sync.performances if sync else None


def live_controller(draft):
    from .. import game_view
    sync = getattr(game_view._live, 'sapien_sync', None)
    if sync and sync.view.scene == draft.id_data and not sync.failed and not sync.closed:
        sampler = sync.performances
        if sampler.identity == (draft.source, draft.root):
            return sync


def scenery_action_target(view, controller):
    fields = {item['name']: item for item in view.fields}
    scenery_field = fields.get(scenery.FIELD, {})
    target = scenery_field.get('value', '')
    placements = controller.state.get('placements')
    if placements and (identity := scenery_field.get('scenery_identity')):
        instance = placements.model.get(identity)
        if instance and instance.unique_name:
            target = instance.name
    return target, fields.get('sync action name', {}).get('value', '')


def refresh(draft):
    try:
        with open_editor(draft) as (editor, before):
            try:
                remember(draft, editor, before, json.loads(draft.path), draft.index)
            except (IndexError, KeyError):
                remember(draft, editor, before, [tags.BLOCK], 0)
    except (OSError, ValueError, RuntimeError, IndexError, KeyError) as exc:
        _views.pop(draft.id_data.session_uid, None)
        draft.error = str(exc)


def points_changed(scene):
    draft = draft_for(scene)
    if draft and draft.source:
        refresh(draft)


def placements_changed(scene, path, root):
    draft = draft_for(scene)
    view = _views.get(scene.session_uid)
    if (draft and (draft.source, draft.root) == (str(path), str(root)) and view
            and any(info.get('scenery_identity') for info in view.fields)):
        refresh(draft)


def objectives_changed(scene):
    draft = draft_for(scene)
    view = _views.get(scene.session_uid)
    if draft and view:
        _, targets = objective_context(draft)
        if targets is not None and view.objectives != targets:
            refresh(draft)


def select(draft, _context):
    if draft.source:
        refresh(draft)


def load(context, path, root, *, reload=False, discard=False):
    draft = draft_for(context.scene)
    identity = str(path), str(root)
    if (draft.source, draft.root) == identity and not reload:
        if draft.error or draft.id_data.session_uid not in _views:
            refresh(draft)
        return
    if not discard and protects(context, path, root, reload):
        raise ValueError('Save the staged performances before loading another performance draft.')
    save_history.forget_external(context.scene, path)
    with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as doc:
        revision = tags.revision(doc)
        draft.source, draft.root, draft.revision, draft.operations = *identity, revision, EMPTY
        ids, points = point_context(draft)
        objective_ids, objectives = objective_context(draft)
        editor, _ = tags.replay(doc, tags.Edit(revision, EMPTY, ids, objective_ids))
        editor.point_table = points or editor.point_refs.base
        editor.objective_table = objectives or editor.task_refs.base
        remember(draft, editor, tags.definitions(doc, live=True), [tags.BLOCK], 0)


def accept_saved(scene, path, root, result):
    draft = draft_for(scene)
    if result is None or not draft or (draft.source, draft.root) != (str(path), str(root)):
        return lambda: None
    return rebase(draft, result[1], clear=True)


def rebase(draft, revision, *, clear=False):
    old = draft.revision, draft.operations
    draft.revision = revision
    if clear:
        draft.operations = EMPTY
    # Save history updates the disk epoch after the caller returns.
    if not bpy.app.timers.is_registered(restore_views):
        bpy.app.timers.register(restore_views)

    def restore():
        draft.revision, draft.operations = old

    return restore


@persistent
def restore_views(*_):
    _views.clear()
    performance_viewport.markers.cache_clear()
    for scene in bpy.data.scenes:
        draft = draft_for(scene)
        if draft and draft.source:
            refresh(draft)


def apply(draft, action, *args):
    path = json.loads(draft.path)
    operation = [action, path, draft.index, *args]
    with open_editor(draft) as (editor, before):
        revision = editor.revision
        if action == 'VALUE' and path[-1] == 'Dialog lines' and args[0] == 'dialog':
            desired = args[2]
            if desired and desired != value(editor.row(path, draft.index), 'dialog'):
                _, names = mission_dialogue.performance_choices(draft.id_data, draft.source, draft.root)
                mission_dialogue.tags.require_performance_lines((desired,), names)
        index = tags.operate(editor, operation)
        editor.validate()
        if revision != editor.revision:
            draft.operations = json.dumps([*json.loads(draft.operations), operation], separators=(',', ':'))
            remember(draft, editor, before, path, index)


def change_point_set(draft, target, clear_unmatched, expected_table=None):
    if json.loads(draft.path) != [tags.BLOCK]:
        raise ValueError('Select a performance before changing its point set.')
    path, index = [tags.BLOCK], draft.index
    with open_editor(draft) as (editor, before):
        if expected_table is not None and expected_table != editor.point_table:
            raise ValueError('The script points changed. Open the point set picker again.')
        current = editor.point_refs.ref(editor, (*path, index), point_refs.SET)
        if target is not None and tuple(target) == current:
            return
        uses = tuple(editor.point_refs.uses(editor, index))
        matches, missing = point_refs.point_matches(editor.point_table, uses, target)
        if missing and not clear_unmatched:
            detail = '1 assignment has' if len(missing) == 1 else f'{len(missing)} assignments have'
            raise ValueError(f'{detail} no unique point match. Choose Clear Unmatched Assignments to continue.')
        # Store ordinary point edits so replay uses stable identities even after a rename or reorder.
        operations = [['POINT', list(row[:-1]), row[-1], field, None] for row, field, _ in uses]
        operations.append(['POINT', path, index, point_refs.SET, target])
        operations.extend(['POINT', list(row[:-1]), row[-1], field, list(ref)] for row, field, ref in matches)
        revision = editor.revision
        for op in operations:
            tags.operate(editor, op)
        if revision != editor.revision:
            editor.validate()
            draft.operations = json.dumps([*json.loads(draft.operations), *operations], separators=(',', ':'))
            remember(draft, editor, before, path, index)


class NWO_PerformanceListRow(bpy.types.PropertyGroup):
    pass


class NWO_PerformanceDraft(bpy.types.PropertyGroup):
    source: bpy.props.StringProperty()
    root: bpy.props.StringProperty()
    revision: bpy.props.StringProperty()
    operations: bpy.props.StringProperty(default=EMPTY)
    path: bpy.props.StringProperty(default=ROOT)
    rows: bpy.props.CollectionProperty(type=NWO_PerformanceListRow)
    index: bpy.props.IntProperty(update=select)
    error: bpy.props.StringProperty()
    show_guide: bpy.props.BoolProperty(name='Show Placement Guide',
        description='Draw the performance origin, facing, script points and selected scenery target in the viewport')
    wait_mode: bpy.props.EnumProperty(name='Configured Waits', items=(
        ('MINIMUM', 'Minimum', 'Lay out the minimum waits in configured line order'),
        ('MAXIMUM', 'Maximum', 'Lay out the maximum waits in configured line order'),
    ), default='MAXIMUM')


class NWO_UL_PerformanceRows(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index=0):
        view = _views.get(context.scene.session_uid)
        if (not view or not view.wait_total[1] or not 0 <= index < len(view.sleep_ranges)
                or view.key != key(data)):
            layout.label(text=item.name)
            return
        line = layout.split(factor=.38, align=True)
        line.label(text=item.name)
        values = line.split(factor=.43, align=True)
        low, high = view.sleep_ranges[index]
        values.label(text=tick_range(low, high))
        track = values.row(align=True)
        track.active = index != data.index
        mode = int(data.wait_mode == 'MAXIMUM')
        start = view.wait_starts[index][mode]
        duration = max(0, low, high) if mode else max(0, low)
        if not duration:
            track.separator()
            return
        scale = view.wait_total[1]
        if start:
            track = track.split(factor=start / scale, align=True)
            track.label(text='')
        if start + duration < scale:
            track = track.split(factor=duration / (scale - start), align=True)
            track.progress(factor=1., text='')
            track.label(text='')
        else:
            track.progress(factor=1., text='')


class NWO_OT_PerformanceBrowse(bpy.types.Operator):
    bl_idname = 'nwo.performance_browse'
    bl_label = 'Browse Performances'
    bl_options = {'INTERNAL'}
    bl_property = 'usage'

    path: bpy.props.StringProperty()
    index: bpy.props.IntProperty()
    reload: bpy.props.BoolProperty()
    find_role_uses: bpy.props.BoolProperty(options={'SKIP_SAVE'})
    find_dialogue: bpy.props.BoolProperty(options={'SKIP_SAVE'})

    def usage_items(self, context):
        if self.find_dialogue:
            return getattr(self, 'locations', ())
        view = _views.get(context.scene.session_uid) if context else None
        return view.role_uses if view and view.key == key(draft_for(context.scene)) else ()

    usage: bpy.props.EnumProperty(name='Performance Uses', items=usage_items, options={'SKIP_SAVE'})

    def invoke(self, context, event):
        if self.find_dialogue:
            bank = mission_dialogue.draft_for(context.scene)
            if not bank or not bank.source:
                return {'CANCELLED'}
            try:
                load(context, Path(bank.source), Path(bank.root))
                draft = draft_for(context.scene)
                with open_editor(draft) as (editor, _):
                    self.locations = dialogue_locations(editor, json.loads(bank.lines))
            except (OSError, ValueError, RuntimeError) as exc:
                self.report({'WARNING'}, str(exc))
                return {'CANCELLED'}
            if not self.locations:
                self.report({'INFO'}, 'This scenario has no assigned performance dialogue lines.')
                return {'CANCELLED'}
            self.baseline = key(draft)
            self.dialogue_source = context.scene.session_uid, bank.source, bank.root
            context.window_manager.invoke_search_popup(self)
            return {'RUNNING_MODAL'}
        if self.find_role_uses:
            if not self.usage_items(context):
                return {'CANCELLED'}
            self.baseline = key(draft_for(context.scene))
            context.window_manager.invoke_search_popup(self)
            return {'RUNNING_MODAL'}
        if self.reload and draft_for(context.scene).operations != EMPTY:
            return context.window_manager.invoke_confirm(self, event, title='Discard staged performance edits?',
                message='Save Scenario Tag to keep your edits.', confirm_text='Discard and Reload')
        return self.execute(context)

    def execute(self, context):
        from . import mission
        draft = draft_for(context.scene)
        try:
            if self.find_role_uses or self.find_dialogue:
                if getattr(self, 'baseline', None) != key(draft) or not self.usage:
                    raise ValueError('The performance selection changed. Find its uses again.')
                if self.find_dialogue:
                    bank = mission_dialogue.draft_for(context.scene)
                    if not bank or self.dialogue_source != (context.scene.session_uid, bank.source, bank.root):
                        raise ValueError('The scenario changed. Find the dialogue action again.')
                row = json.loads(self.usage)
                self.path, self.index = json.dumps(row[:-1]), row[-1]
            if self.path:
                with open_editor(draft) as (editor, before):
                    remember(draft, editor, before, json.loads(self.path), self.index)
                if self.find_dialogue and not bpy.app.background:
                    bpy.ops.wm.call_panel(name='NWO_PT_MissionPerformances', keep_open=True)
            else:
                parent = mission.draft_for(context.scene)
                if not parent or not parent.source:
                    raise ValueError('Open a scenario in Halo Mission Editing first.')
                load(context, Path(parent.source), Path(parent.tags_root), reload=self.reload, discard=self.reload)
        except (OSError, ValueError, RuntimeError, IndexError, KeyError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_PerformanceEdit(bpy.types.Operator):
    bl_idname = 'nwo.performance_edit'
    bl_label = 'Edit Performance'
    bl_options = {'UNDO', 'INTERNAL'}

    action: bpy.props.EnumProperty(items=tuple((action, action.title(), '') for action in
        ('ADD', 'DUPLICATE', 'DELETE', 'UP', 'DOWN', 'VALUE', 'TAG', 'TIMING', 'REASSIGN_ROLE')))
    field: bpy.props.StringProperty()
    bit: bpy.props.IntProperty(default=-1)
    # The same typed input is available to scripts and the inspector.
    payload: bpy.props.StringProperty(options={'SKIP_SAVE'})
    text: bpy.props.StringProperty()
    scenery_object: bpy.props.StringProperty(name='Scenery Object', search=search_names,
                                             search_options={'SUGGESTION'}, options={'SKIP_SAVE'})
    sync_entry: bpy.props.StringProperty(name='Graph Entry', search=search_names,
                                         search_options={'SUGGESTION'}, options={'SKIP_SAVE'})
    integer: bpy.props.IntProperty()
    number: bpy.props.FloatProperty(precision=5)
    flag: bpy.props.BoolProperty()
    sleep_minimum: bpy.props.IntProperty(name='Minimum Ticks', min=0, max=32767)
    sleep_maximum: bpy.props.IntProperty(name='Maximum Ticks', min=0, max=32767)
    clear_unmatched: bpy.props.BoolProperty(name='Clear Unmatched Assignments', options={'SKIP_SAVE'},
        description='Remove only assignments whose point name has no unique match in the new set')
    vector: bpy.props.FloatVectorProperty(size=4, precision=5)
    options: bpy.props.CollectionProperty(type=NWO_PerformanceListRow)
    option: bpy.props.StringProperty()

    def invoke(self, context, event):
        if self.action == 'DELETE':
            return context.window_manager.invoke_confirm(self, event, title='Delete selected performance record?', confirm_text='Delete')
        if self.action not in {'VALUE', 'TAG', 'TIMING', 'REASSIGN_ROLE'} or self.payload:
            return self.execute(context)
        draft = draft_for(context.scene)
        view = _views.get(draft.id_data.session_uid)
        if self.action == 'REASSIGN_ROLE':
            if not view or view.key != key(draft) or not view.role_uses or len(draft.rows) < 2:
                self.report({'ERROR'}, 'Select a referenced role in a performance with at least two roles.')
                return {'CANCELLED'}
            self.baseline = view.key
            self.options.clear()
            self.option = ''
            for i, role in enumerate(draft.rows):
                if i != draft.index:
                    self.options.add().name = role.name
            return context.window_manager.invoke_props_dialog(self, title='Reassign Role Uses', confirm_text='Reassign')
        if self.action == 'TIMING':
            if view is None or view.key != key(draft) or not 0 <= draft.index < len(view.sleep_ranges):
                self.report({'ERROR'}, 'Select a performance line first.')
                return {'CANCELLED'}
            self.baseline = view.key
            self.sleep_minimum, self.sleep_maximum = view.sleep_ranges[draft.index]
            return context.window_manager.invoke_props_dialog(self, width=320, title='Line Sleep Range', confirm_text='Apply')
        self.info = next((item for item in view.fields if (item['name'], item.get('bit', -1)) == (self.field, self.bit)), None) if view else None
        if self.info is None:
            self.report({'ERROR'}, 'Select the performance field again.')
            return {'CANCELLED'}
        self.baseline = key(draft)
        if 'uses' in self.info:
            self.point_table = view.points
        value = self.info['value']
        kind = self.info['kind']
        if self.action == 'TAG':
            self.text = ''
        elif self.field == 'dialog' and json.loads(draft.path)[-1] == 'Dialog lines':
            try:
                self.bank_choices = mission_dialogue.performance_choices(context.scene, draft.source, draft.root)
            except (OSError, ValueError, RuntimeError) as exc:
                self.report({'WARNING'}, str(exc))
                self.bank_choices = None
            self.dialogue_scene = context.scene.session_uid
            self.options.clear()
            if self.bank_choices:
                for name in self.bank_choices[1]:
                    self.options.add().name = name
            self.option = value
        elif self.field == scenery.FIELD:
            from blam_tags import TagReadError
            try:
                self.scenery_targets = scenery_choices(context.scene, draft)
            except (OSError, ValueError, RuntimeError, TagReadError) as exc:
                self.report({'WARNING'}, f'Could not list the scenario’s scenery. {exc}')
                self.scenery_targets = {}
            self.options.clear()
            for name in self.scenery_targets:
                self.options.add().name = name
            identity = self.info.get('scenery_identity')
            self.scenery_object = next((name for name, target in self.scenery_targets.items() if identity and target == identity), value)
        elif self.field in {sync_actions.ACTION, sync_actions.STANCE} and json.loads(draft.path)[-1] in sync_actions.BLOCKS:
            from blam_tags import TagReadError
            try:
                self.sync_choices, self.sync_problems = sync_action_choices(context.scene, draft, self.field)
            except (OSError, ValueError, RuntimeError, IndexError, KeyError, TagReadError) as exc:
                self.sync_choices, self.sync_problems = {}, (str(exc),)
            self.options.clear()
            for name in self.sync_choices:
                self.options.add().name = name
            self.sync_entry = value
        elif kind in {'TEXT', 'REFERENCE'}:
            self.text = json.dumps(value, ensure_ascii=False)[1:-1] if self.multiline() else value
        elif kind == 'VECTOR':
            self.vector = (*value, *([0.] * (4 - len(value))))
        elif kind == 'CHOICE':
            if self.field == 'Actor type':
                from blam_tags import TagReadError
                from . import performance_participants
                try:
                    choices, notes = performance_participants.annotate(context.scene, draft, self.info['choices'])
                    self.info = {**self.info, 'choices': choices}
                    self.participant_notes = notes
                except (OSError, ValueError, RuntimeError, IndexError, KeyError, TagReadError) as exc:
                    self.participant_notes = (str(exc),)
            for identity, name in self.info['choices']:
                self.options.add().name = name
                if identity == value:
                    self.option = name
        else:
            setattr(self, {'FLAG': 'flag', 'INT': 'integer', 'FLOAT': 'number'}[kind], value)
        title = 'Choose Palette Tag' if self.action == 'TAG' else self.info['label'].capitalize()
        return context.window_manager.invoke_props_dialog(self, width=430, title=title, confirm_text='Apply')

    def multiline(self):
        return self.field in {'fragment', 'branch target'}

    def draw(self, context):
        if self.action == 'REASSIGN_ROLE':
            self.layout.prop_search(self, 'option', self, 'options', text='Replacement Role')
            return
        if self.action == 'TIMING':
            column = self.layout.column(align=True)
            column.prop(self, 'sleep_minimum')
            column.prop(self, 'sleep_maximum')
            self.layout.label(text='Use Immediate (play) with Actor set to None.')
            return
        kind = self.info['kind']
        if hasattr(self, 'dialogue_scene'):
            self.layout.prop_search(self, 'option', self, 'options', text='Dialogue Line')
            if not self.options:
                self.layout.label(text='Choose a mission dialogue bank with lines in Mission Dialogue.', icon='INFO')
        elif self.field == scenery.FIELD:
            self.layout.prop(self, 'scenery_object', text='')
        elif hasattr(self, 'sync_choices'):
            self.layout.prop(self, 'sync_entry', text='')
            details = self.sync_choices.get(self.sync_entry, ())
            for detail in details[:4]:
                self.layout.label(text=detail)
            if self.options and self.sync_entry and not details:
                self.layout.label(text='Custom value', icon='INFO')
            if not self.options and not self.sync_problems:
                self.layout.label(text='Choose an actor or scenery with authored sync actions.', icon='INFO')
            if self.sync_problems:
                for problem in self.sync_problems:
                    for line in wrap(problem, 62):
                        self.layout.label(text=line, icon='INFO')
        elif self.action == 'TAG' or kind in {'TEXT', 'REFERENCE'}:
            self.layout.prop(self, 'text', text='Project Tag Path' if self.action == 'TAG' or kind == 'REFERENCE' else '')
            if self.multiline():
                self.layout.label(text=r'Use \n for a line break and \\ for a backslash.')
        elif kind == 'CHOICE':
            self.layout.prop_search(self, 'option', self, 'options', text='')
            for note in getattr(self, 'participant_notes', ()):
                for line in wrap(note, 62):
                    self.layout.label(text=line, icon='INFO')
            if self.info.get('uses'):
                chosen = next((key for key, label in self.info['choices'] if label == self.option), None)
                if chosen is not None and chosen != self.info['value']:
                    target = None if chosen == '-1' else json.loads(chosen)
                    if target is not None and self.point_table.position(target) is None:
                        self.layout.label(text='Choose an available point set.', icon='INFO')
                        return
                    matches, missing = point_refs.point_matches(self.point_table, self.info['uses'], target)
                    if matches:
                        self.layout.label(text=f'Matched by point name · {len(matches)}')
                    if missing:
                        names = list(dict.fromkeys(missing))
                        self.layout.label(text=f'Unmatched assignments · {len(missing)}', icon='INFO')
                        for name in names[:3]:
                            self.layout.label(text=name)
                        if len(names) > 3:
                            self.layout.label(text=f'and {len(names) - 3} more point names')
                        self.layout.prop(self, 'clear_unmatched')
        elif kind == 'VECTOR':
            for i in range(len(self.info['value'])):
                self.layout.prop(self, 'vector', index=i, text=('X', 'Y', 'Z', 'W')[i])
        else:
            self.layout.prop(self, {'FLAG': 'flag', 'INT': 'integer', 'FLOAT': 'number'}[kind], text=self.info['label'])

    def desired(self):
        if self.payload:
            return json.loads(self.payload)
        if self.action == 'TAG':
            return self.text
        if hasattr(self, 'dialogue_scene'):
            return self.option
        if self.field == scenery.FIELD:
            return self.scenery_object
        if hasattr(self, 'sync_choices'):
            return self.sync_entry
        kind = self.info['kind']
        if kind == 'CHOICE':
            matches = [value for value, label in self.info['choices'] if label == self.option]
            if not matches:
                raise ValueError('Choose an available value.')
            if self.field == point_refs.SET and len(matches) > 1:
                raise ValueError('Two point sets have this name. Give them distinct names in Script Points.')
            return matches[0]
        if kind == 'VECTOR':
            return list(self.vector[:len(self.info['value'])])
        if self.multiline():
            return json.loads('"' + self.text + '"')
        return getattr(self, {'TEXT': 'text', 'REFERENCE': 'text', 'FLAG': 'flag', 'INT': 'integer', 'FLOAT': 'number'}[kind])

    def execute(self, context):
        draft = draft_for(context.scene)
        try:
            if not draft or not draft.source:
                raise ValueError('Open a performance draft first.')
            args = ()
            if self.action in {'VALUE', 'TAG', 'TIMING', 'REASSIGN_ROLE'}:
                if not self.payload and getattr(self, 'baseline', None) != key(draft):
                    raise ValueError('The selected performance changed. Open the field again.')
                if self.action == 'REASSIGN_ROLE':
                    target = (json.loads(self.payload) if self.payload else
                              next((i for i, row in enumerate(draft.rows) if row.name == self.option), None))
                    args = (target,)
                elif self.action == 'TIMING':
                    args = tuple(json.loads(self.payload)) if self.payload else (self.sleep_minimum, self.sleep_maximum)
                else:
                    desired = self.desired()
                    if hasattr(self, 'dialogue_scene') and (context.scene.session_uid != self.dialogue_scene or
                            (desired and self.bank_choices != mission_dialogue.performance_choices(context.scene, draft.source, draft.root))):
                        raise ValueError('The scene or dialogue bank changed. Open the line picker again.')
                    if self.action == 'VALUE' and self.field == scenery.FIELD and not self.payload:
                        target = getattr(self, 'scenery_targets', {}).get(desired)
                        if target:
                            apply(draft, 'SCENERY_TARGET', target, desired)
                            return {'FINISHED'}
                    if self.action == 'VALUE' and (getattr(self, 'info', {}).get('task_reference')
                            or isinstance(desired, list) and self.field in task_refs.FIELDS):
                        ref = json.loads(desired) if isinstance(desired, str) else desired
                        apply(draft, 'TASK_TARGET', ref)
                        return {'FINISHED'}
                    if self.action == 'VALUE' and (getattr(self, 'info', {}).get('point_reference')
                            or isinstance(desired, list) and (self.field == point_refs.SET or self.field.casefold() in point_refs.POINTS)
                            or self.field == point_refs.SET and desired is None):
                        ref = (None if desired == '-1' else json.loads(desired)) if isinstance(desired, str) else desired
                        if self.field == point_refs.SET:
                            change_point_set(draft, ref, self.clear_unmatched, getattr(self, 'point_table', None))
                        else:
                            apply(draft, 'POINT', self.field, ref)
                        return {'FINISHED'}
                    args = (self.field, desired) if self.action == 'TAG' else (self.field, self.bit, desired)
            apply(draft, self.action, *args)
        except (OSError, ValueError, RuntimeError, IndexError, KeyError, TypeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_PerformanceFramePoint(HintFrameRequest, bpy.types.Operator):
    bl_idname = 'nwo.performance_frame_point'
    bl_label = 'Frame Performance Points'
    bl_options = {'INTERNAL'}

    scenery_target: bpy.props.BoolProperty(options={'SKIP_SAVE'})

    @classmethod
    def description(cls, context, properties):
        if properties.scenery_target:
            return 'Frame the named scenery placement in the selected action'
        return 'Frame the assigned point or set, including points saved in the scenario tag'

    @staticmethod
    def check_editor_view(context):
        from .. import game_view, game_view_play
        live = game_view._live
        if live and live.scene == context.scene and (live.camera_source != 'BLENDER' or game_view_play.active(live)):
            raise ValueError('Switch to Editor View to frame a performance placement.')

    def execute(self, context):
        from . import mission_preview, objectives
        try:
            self.check_editor_view(context)
            active = performance_viewport.selected(context)
            if self.scenery_target:
                coordinates = CoordinateSystem.from_scene(context.scene.nwo)
                target = active[1].scenery if active else None
                position = performance_viewport.scenery_position(context.scene, target, coordinates)
                if position is None:
                    raise ValueError('The selected action’s scenery placement is unavailable in this scene.')
                if not objectives.frame_points(context.screen, (position,), coordinates.distance(1., world_units=True)):
                    raise ValueError('A 3D viewport is required.')
                return {'FINISHED'}
            if active is None or not active[1].points:
                raise ValueError('The assigned script points are unavailable in this scene.')
            owner, guide = active
            self._guide = guide
            self._identity = context.scene.session_uid, owner.source, key(draft_for(context.scene))
            imported = performance_viewport.imported_points(context.scene, owner)
            if imported is not None:
                area, _ = mission_preview.main(context)
                objects = performance_viewport.point_markers(imported)
                targets = [objects[item.key] for item, _ in performance_viewport.positions(context, owner, guide, imported=imported)
                           if (not guide.selected_point or item.category == 3)
                           and objects[item.key].visible_get(view_layer=context.view_layer, viewport=area.spaces.active)
                           and not objects[item.key].hide_select]
                if targets:
                    for ob in context.selected_objects:
                        ob.select_set(False)
                    for ob in targets:
                        ob.select_set(True)
                    context.view_layer.objects.active = targets[0]
                return self.finish(context, {})
            requested = {p.frame for p in guide.points if p.frame is not None and (not guide.selected_point or p.category == 3)}
            return self.request_poses(context, owner, requested)
        except (OSError, ValueError, RuntimeError, ReferenceError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

    def finish(self, context, poses):
        from mathutils import Vector
        from . import objectives
        self.check_editor_view(context)
        active = performance_viewport.selected(context)
        if (active is None or active[1] != self._guide
                or (context.scene.session_uid, active[0].source, key(draft_for(context.scene))) != self._identity):
            raise ValueError('The selected performance changed. Try again.')
        owner, guide = active
        imported = performance_viewport.imported_points(context.scene, owner)
        points = [Vector(xyz) for item, xyz in performance_viewport.positions(context, owner, guide, poses=poses, imported=imported)
                  if not guide.selected_point or item.category == 3]
        if not points:
            raise ValueError('The assigned points or their model nodes are unavailable.')
        minimum = CoordinateSystem.from_scene(context.scene.nwo).distance(1., world_units=True)
        if not objectives.frame_points(context.screen, points, minimum):
            raise ValueError('A 3D viewport is required.')
        return {'FINISHED'}


class NWO_OT_PerformancePlacement(bpy.types.Operator):
    bl_idname = 'nwo.performance_placement'
    bl_label = 'Place Performance'
    bl_options = {'UNDO', 'INTERNAL'}

    action: bpy.props.EnumProperty(items=(
        ('ADD', 'Add at Cursor', 'Create a performance at the 3D cursor'),
        ('MOVE', 'Move to Cursor', 'Set the performance origin to the 3D cursor'),
        ('FACE', 'Face Cursor', 'Point the performance from its origin toward the 3D cursor'),
        ('LOCATE', 'Cursor to Origin', 'Move the 3D cursor to the performance origin'),
    ), options={'SKIP_SAVE'})

    @classmethod
    def description(cls, context, properties):
        return properties.bl_rna.properties['action'].enum_items[properties.action].description

    def execute(self, context):
        scene = context.scene
        draft = draft_for(scene)
        view = _views.get(scene.session_uid)
        try:
            if not draft or not view or view.key != key(draft) or json.loads(draft.path) != [tags.BLOCK]:
                raise ValueError('Open the performance list first.')
            if self.action != 'ADD' and not draft.rows:
                raise ValueError('Select a performance first.')
            coordinates = CoordinateSystem.from_scene(scene.nwo)
            fields = {field['name']: field['value'] for field in view.fields}
            if self.action == 'LOCATE':
                scene.cursor.location = coordinates.position(fields['position'], world_units=True)
                return {'FINISHED'}
            cursor = axis_rotation(coordinates.to_halo_rotation).to_3x3() @ scene.cursor.location * coordinates.to_world_scale
            if self.action == 'ADD':
                apply(draft, 'ADD', list(cursor))
            elif self.action == 'MOVE':
                apply(draft, 'VALUE', 'position', -1, list(cursor))
            else:
                x, y, z = (a - b for a, b in zip(cursor, fields['position'], strict=True))
                horizontal = hypot(x, y)
                if hypot(horizontal, z) <= 1e-6:
                    raise ValueError('Move the 3D cursor away from the performance origin to set a direction.')
                yaw = atan2(y, x) if horizontal > 1e-6 else fields['template facing'][0]
                apply(draft, 'VALUE', 'template facing', -1, [yaw, atan2(z, horizontal)])
        except (OSError, ValueError, RuntimeError, IndexError, KeyError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_PT_MissionPerformances(bpy.types.Panel):
    bl_label = 'Performances'
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = workspaces.INSPECTOR_TAB
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        return workspaces.mode(context.workspace) == 'MISSION'

    def draw(self, context):
        layout, draft = self.layout, draft_for(context.scene)
        if not draft.source:
            layout.operator('nwo.performance_browse', text='Open Performances', icon='FILE_FOLDER')
            return
        label_row = layout.row(align=True)
        label_row.label(text=Path(draft.source).name)
        label_row.operator('nwo.performance_browse', text='', icon='FILE_REFRESH').reload = True
        if draft.error:
            layout.label(text=draft.error, icon='ERROR')
            return
        view = _views.get(context.scene.session_uid)
        if view is None or view.key != key(draft):
            return
        sampler = live_sampler(draft)
        if sampler and sampler.error:
            for message in sampler.error.splitlines():
                layout.label(text=message, icon='INFO')
            layout.operator('nwo.performance_live', text='Retry Live Sync', icon='FILE_REFRESH').action = 'RETRY'
        path = json.loads(draft.path)
        if view.trail:
            trail = layout.row(align=True)
            for name, target, index in view.trail:
                op = trail.operator('nwo.performance_browse', text=name, icon='BACK')
                op.path, op.index = target, index
        if view.sleep_ranges:
            layout.label(text=f'Configured Waits · {tick_range(*view.wait_total)} ticks', icon='TIME')
            if view.wait_total[1]:
                layout.row(align=True).prop(draft, 'wait_mode', expand=True)
        if view.line_warning:
            layout.label(text=view.line_warning, icon='INFO')
        list_row = layout.row()
        list_row.template_list('NWO_UL_PerformanceRows', '', draft, 'rows', draft, 'index', rows=5)
        actions = list_row.column(align=True)
        for action, icon in (('ADD', 'ADD'), ('DUPLICATE', 'DUPLICATE'), ('DELETE', 'REMOVE'),
                             ('UP', 'TRIA_UP'), ('DOWN', 'TRIA_DOWN')):
            row = actions.row(align=True)
            row.enabled = action == 'ADD' or bool(draft.rows)
            operation = 'nwo.performance_placement' if path == [tags.BLOCK] and action == 'ADD' else 'nwo.performance_edit'
            row.operator(operation, text='', icon=icon).action = action
        if path == [tags.BLOCK] and draft.rows:
            placement = layout.row(align=True)
            for action, title in (('MOVE', 'Move to Cursor'), ('FACE', 'Face Cursor'), ('LOCATE', 'Cursor to Origin')):
                placement.operator('nwo.performance_placement', text=title).action = action
        if sampler:
            controls = layout.row(align=True)
            controls.operator('nwo.performance_live', text='Preview', icon='PLAY').action = 'PREVIEW'
            controls.operator('nwo.performance_live', text='Inspect', icon='INFO').action = 'INSPECT'
            controls.operator('nwo.performance_live', text='Stop', icon='CANCEL').action = 'STOP'
            if sampler.playback_status:
                for line in sampler.playback_status.splitlines():
                    layout.label(text=line)
        if view.blocks:
            grid = layout.grid_flow(columns=2, even_columns=True, align=True)
            for name, count in view.blocks:
                op = grid.operator('nwo.performance_browse', text=f'{label([name])} ({count})', icon='DISCLOSURE_TRI_RIGHT')
                op.path = json.dumps([*path, draft.index, name])
        if view.point_set:
            layout.operator('nwo.performance_frame_point', text='Frame Point' if view.point is not None else 'Frame Point Set', icon='VIEWZOOM')
        if view.guide is not None:
            if view.guide.scenery is not None:
                layout.operator('nwo.performance_frame_point', text='Frame Scenery', icon='OUTLINER_OB_EMPTY').scenery_target = True
            layout.prop(draft, 'show_guide')
        if path[-1] == 'tasks':
            field = next((info for info in view.fields if info['name'] == 'objective'), None)
            if field and (target := json.loads(field['value'])) is not None:
                op = layout.operator('nwo.scenario_editing', text='Open Assigned Task' if target[1] else 'Open Assigned Objective',
                                     icon='FORWARD')
                op.mode, op.scenario, op.objective_target = 'OBJECTIVES', draft.source, field['value']
        if len(path) == 3 and path[-1] == 'Actors' and draft.rows:
            uses = layout.row(align=True)
            uses.enabled = bool(view.role_uses)
            uses.operator('nwo.performance_browse', text=f'Find Uses ({len(view.role_uses)})', icon='VIEWZOOM').find_role_uses = True
            replace = uses.row(align=True)
            replace.enabled = len(draft.rows) > 1
            replace.operator('nwo.performance_edit', text='Reassign Uses', icon='FILE_REFRESH').action = 'REASSIGN_ROLE'
        if view.fields:
            form = layout.box()
            form.label(text=label(path))
            target = scenery_action_target(view, sampler.controller) if sampler and path[-1] == scenery.ACTION_BLOCK else None
            if view.sleep_ranges:
                low, high = view.sleep_ranges[draft.index]
                form.operator('nwo.performance_edit', text=f'Sleep Range · {tick_range(low, high)} ticks', icon='TIME').action = 'TIMING'
                if view.wait_total[1]:
                    offset = tick_range(*view.wait_starts[draft.index])
                    form.label(text=f'Configured Start Offset · {offset} ticks')
            for info in view.fields:
                if view.sleep_ranges and info['name'] in tags.SLEEP_FIELDS:
                    continue
                row = form.row(align=True)
                kind, value, field = info['kind'], info['value'], info['name']
                row.label(text='Dialogue Line' if path[-1] == 'Dialog lines' and field == 'dialog' else info['label'].capitalize())
                if field == scenery.FIELD and target:
                    value = target[0]
                if kind == 'CHOICE':
                    value = dict(info['choices']).get(value, value)
                elif kind == 'VECTOR':
                    value = ', '.join(f'{component:.3f}' for component in value)
                elif kind == 'FLOAT':
                    value = f'{value:.4g}'
                text = str(value).replace('\n', ' ') or 'Set…'
                op = row.operator('nwo.performance_edit', text='' if kind == 'FLAG' else text,
                    icon=('CHECKBOX_HLT' if value else 'CHECKBOX_DEHLT') if kind == 'FLAG' else 'GREASEPENCIL')
                op.action, op.field, op.bit = 'VALUE', field, info.get('bit', -1)
                if kind == 'FLAG':op.payload = json.dumps(not value)
                if len(path) == 3 and path[-1] == 'Actors' and field in PALETTES:
                    op = row.operator('nwo.performance_edit', text='', icon='ADD')
                    op.action, op.field = 'TAG', field
            if target:
                check = form.row()
                check.enabled = all(target)
                check.operator('nwo.performance_live', text='Check Scenery Playback', icon='VIEWZOOM').action = 'SCENERY'


class NWO_OT_PerformanceLive(_HaloScriptOperation, bpy.types.Operator):
    bl_idname = 'nwo.performance_live'
    bl_label = 'Performance Preview'
    bl_options = {'INTERNAL'}
    action: bpy.props.EnumProperty(items=tuple((key_, key_.title(), '') for key_ in ('PREVIEW', 'INSPECT', 'SCENERY', 'STOP', 'RETRY')))

    @classmethod
    def description(cls, context, properties):
        if properties.action == 'SCENERY':
            return 'Ask Sapien whether this named object is playing the selected sync action right now'
        return cls.bl_label

    @classmethod
    def poll(cls, context):
        draft = draft_for(context.scene)
        return draft is not None and live_controller(draft) is not None

    def execute(self, context):
        draft = draft_for(context.scene)
        sync = live_controller(draft)
        if self.action == 'RETRY':
            sync.performances.restore()
            return {'FINISHED'}
        writer = sync.state.get('performances')
        if writer is None or sync.future is not None or _busy(sync.session.pid):
            self.report({'ERROR'}, 'Wait for the current Sapien authoring command.')
            return {'CANCELLED'}
        path = json.loads(draft.path)
        index = path[1] if len(path) > 1 else draft.index
        view = _views.get(context.scene.session_uid)
        after = view.preview.after if view is not None and view.key == key(draft) else ()
        selected = after[index] if 0 <= index < len(after) else None
        if selected is None and self.action != 'STOP':
            self.report({'ERROR'}, 'Select a performance definition.')
            return {'CANCELLED'}
        action = self.action
        self.sampler = sync.performances
        if action == 'SCENERY':
            try:
                if not view or path[-1] != scenery.ACTION_BLOCK:
                    raise ValueError('Select a scenery sync action in the performance inspector.')
                self.target, self.clip = scenery_action_target(view, sync)
                if not self.target or not self.clip:
                    raise ValueError('Choose a named scenery object and sync action first.')
                slot = writer.slots.get(selected.name.casefold())
                if slot is None or not tags.same_live_definition(writer.current[slot], selected):
                    raise ValueError('Wait for the selected performance to finish syncing.')
                expression = f'(object_running_sync_action {quote(self.target)} {quote(self.clip)})'
                self.selection, self.controller = key(draft), sync
                self.connection = sync.session.info().connections
                return self._start(context, sync.session, sync.session.submit(expression, timeout=5))
            except (ValueError, OSError, RuntimeError) as exc:
                self.report({'ERROR'}, str(exc))
                return {'CANCELLED'}
        def run(client, deadline):
            return writer.playback(action, selected, client, deadline)
        return self._start(context, sync.session, sync.session._submit_operation(run, timeout=15))

    def _completed(self, context, result):
        if self.action == 'SCENERY':
            draft = draft_for(context.scene)
            view = _views.get(context.scene.session_uid)
            if (not draft or key(draft) != self.selection or live_controller(draft) is not self.controller
                    or self.controller.session.info().connections != self.connection or not view
                    or scenery_action_target(view, self.controller) != (self.target, self.clip)):
                return 'The scenery playback selection changed.'
            if type(result.value) is not bool:
                raise ValueError('Sapien did not return a scenery playback state.')
            result = (f'{self.target} is playing {self.clip}.' if result.value
                      else f'No active {self.clip} reported for {self.target}.')
        self.sampler.playback_status = result
        if self.action == 'STOP':
            self.sampler.restore()
        return result


class NWO_PT_PerformanceScripts(bpy.types.Panel):
    bl_label = 'Performance Scripts'
    bl_parent_id = 'NWO_PT_MissionPerformances'
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = workspaces.INSPECTOR_TAB
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        draft = draft_for(context.scene)
        return NWO_PT_MissionPerformances.poll(context) and bool(draft and draft.source)

    def draw(self, context):
        from .. import haloscript_scripts
        draft = draft_for(context.scene)
        try:
            path, root = haloscript_scripts.source(context)
        except (OSError, ValueError):
            path, root = None, None
        if (str(path), str(root)) == (draft.source, draft.root):
            haloscript_scripts.draw(self.layout, context)
        else:
            self.layout.label(text='Choose this scenario in Halo Bridge to compile its scripts.', icon='INFO')


classes = (NWO_PerformanceListRow, NWO_PerformanceDraft, NWO_UL_PerformanceRows,
           NWO_OT_PerformanceBrowse, NWO_OT_PerformanceEdit, NWO_OT_PerformanceLive, NWO_OT_PerformanceFramePoint,
           NWO_OT_PerformancePlacement, NWO_PT_MissionPerformances,
           NWO_PT_PerformanceScripts)
handlers = (bpy.app.handlers.undo_post, bpy.app.handlers.redo_post, bpy.app.handlers.load_post)


def register():
    global _guide_draw
    from . import performance_task_uses
    for cls in (*classes, *performance_task_uses.classes):
        bpy.utils.register_class(cls)
    bpy.types.Scene.nwo_performance_draft = bpy.props.PointerProperty(type=NWO_PerformanceDraft)
    if not bpy.app.background:
        _guide_draw = bpy.types.SpaceView3D.draw_handler_add(performance_viewport.draw, (), 'WINDOW', 'POST_VIEW')
    for callbacks in handlers:
        callbacks.append(restore_views)


def unregister():
    global _guide_draw
    from . import performance_task_uses
    for callbacks in handlers:
        callbacks.remove(restore_views)
    if bpy.app.timers.is_registered(restore_views):
        bpy.app.timers.unregister(restore_views)
    _views.clear()
    if _guide_draw is not None:
        bpy.types.SpaceView3D.draw_handler_remove(_guide_draw, 'WINDOW')
        _guide_draw = None
    performance_viewport.overlay.clear()
    performance_viewport.markers.cache_clear()
    del bpy.types.Scene.nwo_performance_draft
    for cls in reversed((*classes, *performance_task_uses.classes)):
        bpy.utils.unregister_class(cls)
