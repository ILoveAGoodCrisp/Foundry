"""Scene-owned objective drafts, persisted by Blender and included in its undo."""
from contextlib import contextmanager
import json
from pathlib import Path
from uuid import uuid4

import bpy

from ...tags import scenario_objective_edits as tags
from ...tags import scenario_objective_behaviour as behaviour
from ...tags import scenario_performance_tasks as performance_tasks


_loading = 0


@contextmanager
def loading():
    global _loading
    _loading += 1
    try:
        yield
    finally:
        _loading -= 1


def changed(self, context):
    if _loading:
        return
    scene = self.id_data
    draft = scene.nwo_objective_draft
    draft.pending = tags.encode(snapshot(scene)) != draft.baseline
    from ..game_view_sapien import changed as live_changed
    live_changed(scene)
    from . import objectives
    objectives.objective_live.invalidate(scene)
    objectives._objective_cache.clear()
    state = objectives.browser(context)
    if state is not None and state.scene == scene:
        objectives.refresh_objective_choices(context)
        objectives.redraw(state, context)
    from . import cues, performances
    performances.objectives_changed(scene)
    cues.objectives_changed(scene)


def reference_changed(kind, field, key_field):
    def update(self, context):
        if _loading:
            return
        from . import ai_task_references
        setattr(self, key_field, ai_task_references.identity(self.id_data, kind, getattr(self, field)))
        changed(self, context)
    return update


def enum(field, label):
    return bpy.props.EnumProperty(name=label, items=[(v, v.title(), '') for v in tags.options(field)],
                                  options=set(), update=changed)


def behaviour_enum(key, label, *, flags=False):
    return bpy.props.EnumProperty(name=label,
        items=[(v, v.replace('_', ' ').title(), '', 1 << i if flags else i) for i, v in enumerate(behaviour.options(key))],
        options={'ENUM_FLAG'} if flags else set(), update=changed)


class NWO_TaskBehaviour(bpy.types.PropertyGroup):
    follow: behaviour_enum('follow', 'Follow')
    follow_squad: bpy.props.IntProperty(default=-1, min=-1, options=set(), update=reference_changed('squad','follow_squad','follow_squad_key'))
    follow_squad_key: bpy.props.StringProperty(options={'HIDDEN'})
    follow_radius: bpy.props.FloatProperty(name='Follow Radius', min=0, options=set(), update=changed, description='Distance in Halo world units')
    follow_z: bpy.props.FloatProperty(name='Vertical Limit', min=0, options=set(), update=changed, description='Follow height limit in Halo world units')
    front_radius: bpy.props.FloatProperty(name='Player Front Radius', min=0, options=set(), update=changed, description='Distance in Halo world units')
    dialogue: behaviour_enum('dialogue', 'Dialogue')
    kungfu: bpy.props.IntProperty(name='Simultaneous Attackers', min=0, max=32767, options=set(), update=changed,
        description='Maximum actors on this task allowed to fight the player at once (Kungfu count)')
    inhibit: behaviour_enum('inhibit', 'Inhibit Behaviours', flags=True)
    difficulty: behaviour_enum('difficulty', 'Inhibit on Difficulty', flags=True)
    players: behaviour_enum('players', 'Follow Players', flags=True)
    entry: bpy.props.StringProperty(name='Entry Script', update=changed)
    command: bpy.props.StringProperty(name='Command Script', update=changed)
    exhaustion: bpy.props.StringProperty(name='Exhaustion Script', update=changed)
    entry_index: bpy.props.IntProperty(default=-1)
    command_index: bpy.props.IntProperty(default=-1)
    exhaustion_index: bpy.props.IntProperty(default=-1)


class NWO_OpposingObjective(bpy.types.PropertyGroup):
    index: bpy.props.IntProperty(default=-1)
    objective: bpy.props.IntProperty(default=-1)


class NWO_ObjectiveSettings(bpy.types.PropertyGroup):
    zone: bpy.props.IntProperty(default=-1, min=-1, update=changed)
    flags: behaviour_enum('objective_flags', 'Objective Flags', flags=True)
    opposing: bpy.props.CollectionProperty(type=NWO_OpposingObjective)


class NWO_ObjectiveAreaDraft(bpy.types.PropertyGroup):
    index: bpy.props.IntProperty(default=-1)
    zone: bpy.props.IntProperty(default=-1)
    area: bpy.props.IntProperty(default=-1)
    role: bpy.props.EnumProperty(name='Role', items=[(v, v.title(), '') for v in tags.options('area type', area=True)],
                                 options=set(), update=changed)
    goal: bpy.props.BoolProperty(name='Goal', options=set(), update=changed)


class NWO_ObjectiveTaskDraft(bpy.types.PropertyGroup):
    directions: bpy.props.StringProperty(default='null', options=set(), update=changed)
    direction_index: bpy.props.IntProperty(default=0, min=0, options=set())
    conditions_loaded: bpy.props.BoolProperty(default=False)
    conditions: bpy.props.StringProperty(default='[]', options=set(), update=changed)
    behaviour_loaded: bpy.props.BoolProperty(default=False)
    behaviour: bpy.props.PointerProperty(type=NWO_TaskBehaviour)
    deleted: bpy.props.BoolProperty(default=False)
    tag_name: bpy.props.StringProperty(name='Name', options=set(), update=changed,
                                      description='Task name. Update any script source references separately after renaming')
    movement: enum('movement', 'Movement')
    attitude: enum('attitude', 'Attitude')
    unit_filter: enum('filter', 'Unit Filter')
    squad_group: bpy.props.IntProperty(default=-1, min=-1, options=set(), update=reference_changed('group','squad_group','squad_group_key'))
    squad_group_key: bpy.props.StringProperty(options={'HIDDEN'})
    exclusive: bpy.props.BoolProperty(name='Exclusive Filter', options=set(), update=changed,
                                      description='Reserve this task for AI matching the unit filter')
    capacity_min: bpy.props.IntProperty(name='Minimum', min=0, max=32767, options=set(), update=changed)
    capacity_max: bpy.props.IntProperty(name='Maximum', min=0, max=32767, options=set(), update=changed,
                                       description='Maximum capacity. Zero uses the engine default')
    max_bodies: bpy.props.IntProperty(name='Casualty Limit', min=0, max=32767, options=set(), update=changed)
    lifetime_count: bpy.props.IntProperty(name='Lifetime Limit', min=0, max=32767, options=set(), update=changed)
    min_strength: bpy.props.FloatProperty(name='Minimum Strength', min=0, max=1, options=set(), update=changed)
    duration: bpy.props.FloatProperty(name='Maximum Duration', min=0, options=set(), update=changed, unit='TIME')
    exhaustion_delay: bpy.props.FloatProperty(name='Release Delay', min=0, options=set(), update=changed, unit='TIME')
    parent: bpy.props.IntProperty(default=-1)
    first_child: bpy.props.IntProperty(default=-1)
    next_sibling: bpy.props.IntProperty(default=-1)
    priority: bpy.props.IntProperty()
    areas: bpy.props.CollectionProperty(type=NWO_ObjectiveAreaDraft)
    area_index: bpy.props.IntProperty(name='Area Assignment', default=0)


for key, label in tags.FLAGS.items():
    NWO_ObjectiveTaskDraft.__annotations__[key] = bpy.props.BoolProperty(name=label.title(), options=set(), update=changed)


class NWO_ObjectiveDraftRow(bpy.types.PropertyGroup):
    settings_loaded: bpy.props.BoolProperty(default=False)
    settings: bpy.props.PointerProperty(type=NWO_ObjectiveSettings)
    deleted: bpy.props.BoolProperty(default=False)
    first: bpy.props.IntProperty(default=-1)
    tasks: bpy.props.CollectionProperty(type=NWO_ObjectiveTaskDraft)


class NWO_ObjectiveDraft(bpy.types.PropertyGroup):
    source: bpy.props.StringProperty(subtype='FILE_PATH')
    tags_root: bpy.props.StringProperty(subtype='DIR_PATH')
    revision: bpy.props.StringProperty()
    baseline: bpy.props.StringProperty()
    base_target_ids: bpy.props.StringProperty(options={'HIDDEN'})
    target_ids: bpy.props.StringProperty(options={'HIDDEN'})
    pending: bpy.props.BoolProperty(default=False)
    selected_objective: bpy.props.IntProperty(default=-1)
    selected_task: bpy.props.IntProperty(default=-1)
    objectives: bpy.props.CollectionProperty(type=NWO_ObjectiveDraftRow)


def snapshot(scene):
    from . import ai_task_references
    resolve = ai_task_references.projector(scene)
    result = []
    for row in scene.nwo_objective_draft.objectives:
        tasks = []
        for task in row.tasks:
            fields = {key: getattr(task, key) for key in (*tags.FIELDS, *tags.FLAGS, 'capacity_min', 'capacity_max', 'exclusive')}
            fields['squad_group'] = resolve('group',task.squad_group,task.squad_group_key)
            areas = [{key: getattr(link, key) for key in ('index', 'zone', 'area', 'role', 'goal')} for link in task.areas]
            tasks.append(dict(fields=fields, areas=areas, **{key: getattr(task, key) for key in tags.LINKS}))
            if task.behaviour_loaded:
                tasks[-1]['behaviour'] = {key: sorted(getattr(task.behaviour, key)) if key in behaviour.MASKS else getattr(task.behaviour, key)
                                          for key in behaviour.defaults()}
                tasks[-1]['behaviour']['follow_squad'] = resolve('squad',task.behaviour.follow_squad,task.behaviour.follow_squad_key)
            if task.conditions_loaded:
                tasks[-1]['conditions'] = json.loads(task.conditions)
            if task.is_property_set('directions'):
                tasks[-1]['directions'] = json.loads(task.directions)
            if task.deleted:
                tasks[-1]['deleted'] = True
        result.append(dict(name=row.name, first=row.first, tasks=tasks))
        if row.settings_loaded:
            result[-1]['settings'] = dict(zone=row.settings.zone, flags=sorted(row.settings.flags),
                opposing=[dict(index=e.index, objective=e.objective) for e in row.settings.opposing])
        if row.deleted:
            result[-1]['deleted'] = True
    return result


def target_ids(draft, *, baseline=False):
    encoded = draft.base_target_ids if baseline else draft.target_ids
    if encoded:
        return tuple((oid, tuple(ids)) for oid, ids in json.loads(encoded))
    if baseline:
        return performance_tasks.original_ids((row['name'], row['tasks']) for row in json.loads(draft.baseline or '[]'))
    return performance_tasks.original_ids((row.name, row.tasks) for row in draft.objectives)


def target_table(draft):
    return performance_tasks.Table(tuple((None if row.deleted else row.name,
                                           tuple(None if t.deleted else t.tag_name for t in row.tasks))
                                          for row in draft.objectives), target_ids(draft))


def populate(scene, data, *, ai_sources=None, ids=None):
    from . import ai_task_references
    ai_sources = ai_sources if ai_sources is not None else ai_task_references.sources(scene)
    data = behaviour.complete(data)
    # Fail before replacing a previous draft if an unfamiliar tag contains
    # values Blender would clamp or reject during RNA assignment.
    for objective in data:
        for task in objective['tasks']:
            for key, val in task['behaviour'].items():
                prop = NWO_TaskBehaviour.bl_rna.properties[key]
                if ((prop.type == 'ENUM' and (set(val) - set(prop.enum_items.keys()) if prop.is_enum_flag else val not in prop.enum_items.keys()))
                        or (prop.type in {'INT', 'FLOAT'} and not prop.hard_min <= val <= prop.hard_max)):
                    raise ValueError(f'{task["fields"]["tag_name"]}: unsupported {prop.name} value in this tag.')
            for key, val in task['fields'].items():
                prop = NWO_ObjectiveTaskDraft.bl_rna.properties[key]
                if ((prop.type == 'ENUM' and val not in prop.enum_items.keys())
                        or (prop.type in {'INT', 'FLOAT'} and not prop.hard_min <= val <= prop.hard_max)):
                    raise ValueError(f'{task["fields"]["tag_name"]}: unsupported {prop.name} value. This tag needs to be reviewed in Sapien.')
    with loading():
        draft = scene.nwo_objective_draft
        if ids is None:
            previous = target_ids(draft)
            ids = []
            for i, item in enumerate(data):
                oid, tasks = previous[i] if i < len(previous) else (uuid4().hex, ())
                size = len(item['tasks'])
                ids.append((oid, (*tasks[:size], *(uuid4().hex for _ in range(size - len(tasks))))))
        draft.target_ids = json.dumps(ids)
        draft.objectives.clear()
        for item in data:
            row = draft.objectives.add()
            row.name, row.first = item['name'], item['first']
            row.deleted = item.get('deleted', False)
            row.settings_loaded = True
            settings = item['settings']
            row.settings.zone, row.settings.flags = settings['zone'], set(settings['flags'])
            for entry in settings['opposing']:
                link = row.settings.opposing.add()
                link.index, link.objective = entry['index'], entry['objective']
            for item_task in item['tasks']:
                task = row.tasks.add()
                task.deleted = item_task.get('deleted', False)
                task.behaviour_loaded = True
                task.conditions_loaded = True
                task.conditions = tags.encode(item_task['conditions'])
                task.directions = tags.encode(item_task['directions'])
                for key, val in item_task['behaviour'].items():
                    setattr(task.behaviour, key, set(val) if key in behaviour.MASKS else val)
                for key in tags.LINKS:
                    setattr(task, key, item_task[key])
                for key, val in item_task['fields'].items():
                    setattr(task, key, val)
                for owner, field, kind in ((task,'squad_group','group'),(task.behaviour,'follow_squad','squad')):
                    index = getattr(owner,field)
                    values = ai_sources[kind] if ai_sources else []
                    setattr(owner,field+'_key',values[index] if 0 <= index < len(values) else '')
                for link in item_task['areas']:
                    area = task.areas.add()
                    for key, val in link.items():
                        setattr(area, key, val)


def initialize(scene, path, root, catalog):
    from . import ai_task_references
    draft = scene.nwo_objective_draft
    sources = ai_task_references.sources(scene,baseline=True,source=path,root=root)
    if sources is None:
        sources = dict(group=[f'g:{i}' for i in range(len(catalog.squad_groups))],
                       squad=[f's:{i}' for i in range(len(catalog.squads))])
    data = json.loads(catalog.draft)
    def namespace(model):
        return tuple((row['name'], tuple(task['fields']['tag_name'] for task in row['tasks'])) for row in model)
    names = namespace(data)
    same_layout = ((draft.source, draft.tags_root) == (str(path), str(root))
                   and namespace(json.loads(draft.baseline or '[]')) == names)
    ids = target_ids(draft, baseline=True) if same_layout else performance_tasks.original_ids(names)
    populate(scene, data, ai_sources=sources, ids=ids)
    draft.base_target_ids = draft.target_ids
    draft.source, draft.tags_root = str(path), str(root)
    draft.revision, draft.baseline = catalog.revision, catalog.draft
    draft.pending = False


def upgrade(scene, catalog):
    draft = scene.nwo_objective_draft
    baseline = json.loads(draft.baseline)
    if all('settings' in o and all('behaviour' in t and 'conditions' in t and 'directions' in t for t in o['tasks']) for o in baseline):
        return
    if draft.revision != catalog.revision:
        raise ValueError('The tag changed since this older objective draft was saved. Keep a copy of the blend before reloading.')
    before = behaviour.complete(baseline, json.loads(catalog.draft))
    after = behaviour.complete(snapshot(scene), before)
    populate(scene, after)
    draft.baseline = tags.encode(before)
    draft.pending = tags.encode(after) != draft.baseline


def edit_for(scene, path, root):
    draft = getattr(scene, 'nwo_objective_draft', None)
    if draft is None or not draft.source or Path(draft.source) != path:
        return None
    if scene.library is not None or scene.override_library is not None:
        raise ValueError('Make the scenario editing scene local before saving its objectives.')
    if Path(draft.tags_root) != root:
        raise ValueError('The objectives belong to another project. Switch projects before saving.')
    return tags.Edit(draft.revision, draft.baseline, tags.encode(snapshot(scene)))


def accept_saved(scene, saved):
    if saved is None:
        return lambda: None
    draft = scene.nwo_objective_draft
    if not saved.count and saved.revision == draft.revision:
        return lambda: None
    if not saved.count:
        previous = draft.revision
        draft.revision = saved.revision

        def rollback_revision():
            draft.revision = previous

        return rollback_revision
    previous = (snapshot(scene), draft.revision, draft.baseline, draft.pending, draft.selected_objective, draft.selected_task,
                draft.base_target_ids, draft.target_ids)
    objective_index, task_index = draft.selected_objective, draft.selected_task
    selected_direction = None
    if 0 <= objective_index < len(draft.objectives):
        tasks = draft.objectives[objective_index].tasks
        if 0 <= task_index < len(tasks):
            selected_direction = tasks[task_index].direction_index

    def restore_direction(oi, ti, data):
        if selected_direction is None or not 0 <= oi < len(data) or not 0 <= ti < len(data[oi]['tasks']):
            return
        directions = data[oi]['tasks'][ti].get('directions') or ()
        draft.objectives[oi].tasks[ti].direction_index = min(selected_direction, max(0, len(directions) - 1))

    ids = target_ids(draft)
    if saved.objective_indices is not None:
        oi, ti = draft.selected_objective, draft.selected_task
        draft.selected_objective = saved.objective_indices.get(oi, -1)
        draft.selected_task = saved.task_indices.get(oi, {}).get(ti, -1)
        ids = tuple((oid, tuple(pid for ti, pid in enumerate(tasks) if saved.task_indices[i][ti] >= 0))
                     for i, (oid, tasks) in enumerate(ids) if saved.objective_indices[i] >= 0)
    saved_data = json.loads(saved.data)
    populate(scene, saved_data, ids=ids)
    restore_direction(draft.selected_objective, draft.selected_task, saved_data)
    draft.base_target_ids = draft.target_ids
    from . import objectives
    objectives._objective_cache.clear()
    draft.revision, draft.baseline, draft.pending = saved.revision, saved.data, False

    def rollback():
        data, revision, baseline, pending, oi, ti, base_ids, old_ids = previous
        ids = tuple((oid, tuple(tids)) for oid, tids in json.loads(old_ids)) if old_ids else None
        populate(scene, data, ids=ids)
        restore_direction(oi, ti, data)
        draft.base_target_ids, draft.target_ids = base_ids, old_ids
        objectives._objective_cache.clear()
        draft.revision, draft.baseline, draft.pending = revision, baseline, pending
        draft.selected_objective, draft.selected_task = oi, ti

    return rollback


classes = (NWO_TaskBehaviour, NWO_OpposingObjective, NWO_ObjectiveSettings,
           NWO_ObjectiveAreaDraft, NWO_ObjectiveTaskDraft, NWO_ObjectiveDraftRow, NWO_ObjectiveDraft)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Scene.nwo_objective_draft = bpy.props.PointerProperty(type=NWO_ObjectiveDraft)


def unregister():
    del bpy.types.Scene.nwo_objective_draft
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
