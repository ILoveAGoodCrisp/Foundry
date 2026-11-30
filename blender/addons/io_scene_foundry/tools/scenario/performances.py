"""Browse and edit Reach performances in the Mission Editing workspace."""
from contextlib import contextmanager
from dataclasses import dataclass
import json
from pathlib import Path

import bpy
from bpy.app.handlers import persistent

from ...tags import scenario_performances as tags, scenario_performance_scenery as scenery, scenario_save_history
from ...tags import scenario_performance_points as point_refs
from ...tags import scenario_performance_tasks as task_refs
from ...tags.backend import read_only_tags
from ...tags.scenario import ScenarioDocument
from ..haloscript import _HaloScriptOperation, _busy
from ...tags.scenario_ai import block, value
from . import save_history, workspaces


EMPTY = '[]'
ROOT = '["thespian"]'
LABELS = {'thespian': 'Performances', 'Actors': 'Actor Roles', 'tasks': 'Task Assignments',
          'Dialog lines': 'Dialogue', 'Point interaction': 'Point Interactions'}
PALETTES = dict(tags.PALETTES)
_views = {}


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
    for marker in object_edits.markers(scene):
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


def search_scenery_object(self, _context, _text):
    return tuple(row.name for row in self.options)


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


def remember(draft, editor, before, path, index):
    rows = editor.block(path)
    index = max(0, min(len(rows) - 1, index))
    fields, blocks = editor.fields(path, index) if len(rows) else ((), ())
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
                                           editor.point_table, editor.objective_table, line_warning(editor, path, index))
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
    return dict(info, kind='CHOICE', value=selected, choices=choices, point_reference=True)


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
    for scene in bpy.data.scenes:
        draft = draft_for(scene)
        if draft and draft.source:
            refresh(draft)


def apply(draft, action, *args):
    path = json.loads(draft.path)
    operation = [action, path, draft.index, *args]
    with open_editor(draft) as (editor, before):
        revision = editor.revision
        index = tags.operate(editor, operation)
        editor.validate()
        if revision != editor.revision:
            draft.operations = json.dumps([*json.loads(draft.operations), operation], separators=(',', ':'))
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

    path: bpy.props.StringProperty()
    index: bpy.props.IntProperty()
    reload: bpy.props.BoolProperty()

    def invoke(self, context, event):
        if self.reload and draft_for(context.scene).operations != EMPTY:
            return context.window_manager.invoke_confirm(self, event, title='Discard staged performance edits?',
                message='Save Scenario Tag to keep your edits.', confirm_text='Discard and Reload')
        return self.execute(context)

    def execute(self, context):
        from . import mission
        draft = draft_for(context.scene)
        try:
            if self.path:
                with open_editor(draft) as (editor, before):
                    remember(draft, editor, before, json.loads(self.path), self.index)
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
        ('ADD', 'DUPLICATE', 'DELETE', 'UP', 'DOWN', 'VALUE', 'TAG', 'TIMING')))
    field: bpy.props.StringProperty()
    bit: bpy.props.IntProperty(default=-1)
    # The same typed input is available to scripts and the inspector.
    payload: bpy.props.StringProperty(options={'SKIP_SAVE'})
    text: bpy.props.StringProperty()
    scenery_object: bpy.props.StringProperty(name='Scenery Object', search=search_scenery_object,
                                             search_options={'SUGGESTION'}, options={'SKIP_SAVE'})
    integer: bpy.props.IntProperty()
    number: bpy.props.FloatProperty(precision=5)
    flag: bpy.props.BoolProperty()
    sleep_minimum: bpy.props.IntProperty(name='Minimum Ticks', min=0, max=32767)
    sleep_maximum: bpy.props.IntProperty(name='Maximum Ticks', min=0, max=32767)
    vector: bpy.props.FloatVectorProperty(size=4, precision=5)
    options: bpy.props.CollectionProperty(type=NWO_PerformanceListRow)
    option: bpy.props.StringProperty()

    def invoke(self, context, event):
        if self.action == 'DELETE':
            return context.window_manager.invoke_confirm(self, event, title='Delete selected performance record?', confirm_text='Delete')
        if self.action not in {'VALUE', 'TAG', 'TIMING'} or self.payload:
            return self.execute(context)
        draft = draft_for(context.scene)
        view = _views.get(draft.id_data.session_uid)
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
        value = self.info['value']
        kind = self.info['kind']
        if self.action == 'TAG':
            self.text = ''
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
        elif kind in {'TEXT', 'REFERENCE'}:
            self.text = json.dumps(value, ensure_ascii=False)[1:-1] if self.multiline() else value
        elif kind == 'VECTOR':
            self.vector = (*value, *([0.] * (4 - len(value))))
        elif kind == 'CHOICE':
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
        if self.action == 'TIMING':
            column = self.layout.column(align=True)
            column.prop(self, 'sleep_minimum')
            column.prop(self, 'sleep_maximum')
            self.layout.label(text='Use Immediate (play) with Actor set to None.')
            return
        kind = self.info['kind']
        if self.field == scenery.FIELD:
            self.layout.prop(self, 'scenery_object', text='')
        elif self.action == 'TAG' or kind in {'TEXT', 'REFERENCE'}:
            self.layout.prop(self, 'text', text='Project Tag Path' if self.action == 'TAG' or kind == 'REFERENCE' else '')
            if self.multiline():
                self.layout.label(text=r'Use \n for a line break and \\ for a backslash.')
        elif kind == 'CHOICE':
            self.layout.prop_search(self, 'option', self, 'options', text='')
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
        if self.field == scenery.FIELD:
            return self.scenery_object
        kind = self.info['kind']
        if kind == 'CHOICE':
            match = next((value for value, label in self.info['choices'] if label == self.option), None)
            if match is None:
                raise ValueError('Choose an available value.')
            return match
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
            if self.action in {'VALUE', 'TAG', 'TIMING'}:
                if not self.payload and getattr(self, 'baseline', None) != key(draft):
                    raise ValueError('The selected performance changed. Open the field again.')
                if self.action == 'TIMING':
                    args = tuple(json.loads(self.payload)) if self.payload else (self.sleep_minimum, self.sleep_maximum)
                else:
                    desired = self.desired()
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
                            or isinstance(desired, list) and (self.field == point_refs.SET or self.field.casefold() in point_refs.POINTS)):
                        ref = (None if desired == '-1' else json.loads(desired)) if isinstance(desired, str) else desired
                        apply(draft, 'POINT', self.field, ref)
                        return {'FINISHED'}
                    args = (self.field, desired) if self.action == 'TAG' else (self.field, self.bit, desired)
            apply(draft, self.action, *args)
        except (OSError, ValueError, RuntimeError, IndexError, KeyError, TypeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_PerformanceFramePoint(bpy.types.Operator):
    bl_idname = 'nwo.performance_frame_point'
    bl_label = 'Frame Performance Points'
    bl_description = 'Select and frame the assigned script point or point set'
    bl_options = {'INTERNAL'}

    def execute(self, context):
        from .. import game_view, game_view_play
        from . import mission_preview, script_points
        try:
            live = game_view._live
            if live and live.scene == context.scene and (live.camera_source != 'BLENDER' or game_view_play.active(live)):
                raise ValueError('Switch to Editor View to frame performance points.')
            draft = draft_for(context.scene)
            view = _views.get(context.scene.session_uid)
            points = script_points.draft_for(context.scene)
            if (not view or view.key != key(draft) or not view.point_set or not points.collection
                    or (points.source, points.tags_root) != (draft.source, draft.root)):
                raise ValueError('The assigned script points are unavailable in this scene.')
            sets = script_points.definitions(points)
            candidates = [i for i, item in enumerate(sets) if item.name == view.point_set]
            if len(candidates) != 1:
                raise ValueError('The assigned point set is missing or its name is ambiguous.')
            index = candidates[0]
            ids = {f'{index}:{i}' for i, name in enumerate(sets[index].names) if view.point is None or name == view.point}
            if view.point is not None and len(ids) != 1:
                raise ValueError('The assigned script point is missing or its name is ambiguous.')
            area, region = mission_preview.main(context)
            targets = [ob for ob in points.collection.all_objects if ob.get(script_points.ROW) in ids
                       and ob.visible_get(view_layer=context.view_layer, viewport=area.spaces.active) and not ob.hide_select]
            if not targets:
                raise ValueError('Show the assigned script points in the viewport first.')
            for ob in context.selected_objects:
                ob.select_set(False)
            for ob in targets:
                ob.select_set(True)
            context.view_layer.objects.active = targets[0]
            with context.temp_override(area=area, region=region):
                bpy.ops.view3d.view_selected(use_all_regions=False)
        except (ValueError, RuntimeError) as exc:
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
            row.operator('nwo.performance_edit', text='', icon=icon).action = action
        if sampler:
            controls = layout.row(align=True)
            controls.operator('nwo.performance_live', text='Preview', icon='PLAY').action = 'PREVIEW'
            controls.operator('nwo.performance_live', text='Inspect', icon='INFO').action = 'INSPECT'
            controls.operator('nwo.performance_live', text='', icon='STOP').action = 'STOP'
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
        if view.fields:
            form = layout.box()
            form.label(text=label(path))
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
                row.label(text=info['label'].capitalize())
                if field == scenery.FIELD and sampler and (identity := info.get('scenery_identity')):
                    placements = sampler.controller.state.get('placements')
                    point = placements.model.get(identity) if placements else None
                    if point and point.unique_name:
                        value = point.name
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


class NWO_OT_PerformanceLive(_HaloScriptOperation, bpy.types.Operator):
    bl_idname = 'nwo.performance_live'
    bl_label = 'Performance Preview'
    bl_options = {'INTERNAL'}
    action: bpy.props.EnumProperty(items=tuple((key_, key_.title(), '') for key_ in ('PREVIEW', 'INSPECT', 'STOP', 'RETRY')))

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
        def run(client, deadline):
            return writer.playback(action, selected, client, deadline)
        return self._start(context, sync.session, sync.session._submit_operation(run, timeout=15))

    def _completed(self, context, result):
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
           NWO_OT_PerformanceBrowse, NWO_OT_PerformanceEdit, NWO_OT_PerformanceLive, NWO_OT_PerformanceFramePoint, NWO_PT_MissionPerformances,
           NWO_PT_PerformanceScripts)
handlers = (bpy.app.handlers.undo_post, bpy.app.handlers.redo_post, bpy.app.handlers.load_post)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Scene.nwo_performance_draft = bpy.props.PointerProperty(type=NWO_PerformanceDraft)
    for callbacks in handlers:
        callbacks.append(restore_views)


def unregister():
    for callbacks in handlers:
        callbacks.remove(restore_views)
    if bpy.app.timers.is_registered(restore_views):
        bpy.app.timers.unregister(restore_views)
    _views.clear()
    del bpy.types.Scene.nwo_performance_draft
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
