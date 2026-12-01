"""Placed Reach light volumes in Halo Set Dressing."""
from dataclasses import replace
from functools import lru_cache
from pathlib import Path
from textwrap import wrap
from uuid import uuid4

import bpy
from mathutils import Vector

from ... import import_transform
from ...coordinate_system import CoordinateSystem
from ...tags import scenario_lights as tags
from . import mission, navigation_edit, objective_overlay, save_history, workspaces


COLLECTION = 'foundry_scenario_lights'
ROW = 'foundry_scenario_light'
_saved = {}
decode = lru_cache(maxsize=8)(tags.decode)
_aim = objective_overlay.Overlay()
SETTINGS = (*tags.PROPERTIES, 'folder', 'power_group', 'position_group')
FLAGS = {'flags': tags.LIGHT_FLAGS, 'lightmap_flags': tags.LIGHTMAP_FLAGS, 'device_flags': tags.DEVICE_FLAGS}


def changed(self=None, context=None, *, scene=None):
    from .. import game_view
    controller = getattr(game_view._live, 'sapien_sync', None)
    sampler = getattr(controller, 'lights', None)
    scene = scene if scene is not None else getattr(context, 'scene', None)
    if sampler and not sampler.sampling and controller.view.scene == scene:
        sampler.changed()


def options(values):
    return tuple((name, name.replace('_', ' ').capitalize(), '', 1 << i) for i, name in enumerate(values))


class NWO_ScenarioLightSettings(bpy.types.PropertyGroup):
    label: bpy.props.StringProperty(name='Scenario Name', maxlen=127, update=changed)
    shape: bpy.props.EnumProperty(name='Shape', items=options(tags.SHAPES), update=changed)
    flags: bpy.props.EnumProperty(name='Flags', items=options(tags.LIGHT_FLAGS), options={'ENUM_FLAG'}, update=changed)
    lightmap: bpy.props.EnumProperty(name='Lightmap Mode', items=options(tags.LIGHTMAP_MODES), update=changed)
    lightmap_flags: bpy.props.EnumProperty(name='Lightmap Flags', items=options(tags.LIGHTMAP_FLAGS), options={'ENUM_FLAG'}, update=changed)
    device_flags: bpy.props.EnumProperty(name='Device Flags', items=options(tags.DEVICE_FLAGS), options={'ENUM_FLAG'}, update=changed)
    half_life: bpy.props.FloatProperty(name='Lightmap Half Life', min=0, update=changed)
    lightmap_scale: bpy.props.FloatProperty(name='Lightmap Scale', min=0, update=changed)
    width: bpy.props.FloatProperty(name='Width', min=0, update=changed)
    height: bpy.props.FloatProperty(name='Height Scale', min=0, update=changed)
    fov: bpy.props.FloatProperty(name='Field of View', subtype='ANGLE', min=0, max=3.141592653589793, update=changed)
    falloff: bpy.props.FloatProperty(name='Falloff Distance', min=0, update=changed)
    cutoff: bpy.props.FloatProperty(name='Cutoff Distance', min=0, update=changed)
    folder: bpy.props.IntProperty(name='Editor Folder Index', min=-1, max=32767, update=changed)
    power_group: bpy.props.IntProperty(name='Power Group', min=-1, max=32767, update=changed)
    position_group: bpy.props.IntProperty(name='Position Group', min=-1, max=32767, update=changed)
    target_offset: bpy.props.FloatVectorProperty(name='Local Target', subtype='TRANSLATION', update=changed,
                                                description='Target point in the light marker’s local Blender coordinates')


class NWO_ScenarioLightTag(bpy.types.PropertyGroup):
    uid: bpy.props.StringProperty(options={'HIDDEN'})
    path: bpy.props.StringProperty()


class NWO_ScenarioLightDraft(bpy.types.PropertyGroup):
    collection: bpy.props.PointerProperty(type=bpy.types.Collection)
    source: bpy.props.StringProperty()
    tags_root: bpy.props.StringProperty()
    baseline: bpy.props.StringProperty()
    layout: bpy.props.StringProperty()
    scale: bpy.props.StringProperty()
    forward: bpy.props.StringProperty()
    palette: bpy.props.CollectionProperty(type=NWO_ScenarioLightTag)
    index: bpy.props.IntProperty(default=-1)
    advanced: bpy.props.BoolProperty(name='Advanced Properties')


def draft_for(scene):
    return getattr(scene, 'nwo_scenario_light_draft', None)


def selection(draft):
    return draft.palette[draft.index] if 0 <= draft.index < len(draft.palette) else None


def _pose(row):
    return mission.tags.Row(row.uid, 'LIGHT_VOLUME', '', row.position, row.rotation)


def objects(draft):
    result = {}
    for ob in draft.collection.all_objects:
        uid = ob.get(ROW)
        if uid:
            if uid in result:
                raise ValueError('Use Duplicate in Halo Set Dressing to create a light volume.')
            result[uid] = ob
    return result


def set_layout(draft, model):
    draft.layout = tags.encode(model)
    if [(p.uid,p.path) for p in draft.palette] != [(p.uid,p.path) for p in model.palette]:
        draft.palette.clear()
        for p in model.palette:
            entry = draft.palette.add()
            entry.uid, entry.path = p.uid, p.path


def make(context, draft, row, palette):
    cs = CoordinateSystem.from_scene(context.scene.nwo)
    matrix = mission.matrix(_pose(row), context.scene)
    target = cs.position(row.target, world_units=True)
    path = next((p.path for p in palette if p.uid == row.palette), '')
    ob = bpy.data.objects.new(row.label or Path(path).stem or 'Light Volume', None)
    draft.collection.objects.link(ob)
    ob[ROW] = row.uid
    ob.nwo.export_this = False
    ob.hide_render = True
    ob.lock_scale = (True, True, True)
    ob.rotation_mode = 'ZYX'
    ob.empty_display_type = 'ARROWS'
    ob.empty_display_size = cs.distance(.5, world_units=True)
    ob.matrix_world = matrix
    props = ob.nwo_scenario_light
    props.label = row.label
    props.target_offset = matrix.inverted() @ target
    for key in SETTINGS:
        setattr(props, key, getattr(row, key))
    for key in FLAGS:
        setattr(props, key, set(getattr(row, key)))
    return ob


def sample(context, ob, row, original):
    scene = context.scene
    pose = mission.sample(ob, _pose(original), scene)
    cs = CoordinateSystem.from_scene(scene.nwo)
    axes = import_transform.rotation_matrix(scene.nwo).to_3x3()
    props = ob.nwo_scenario_light
    local_target = Vector(props.target_offset)
    unchanged = (pose.position, pose.rotation) == (original.position, original.rotation)
    if unchanged:
        imported = mission.matrix(_pose(original), scene).inverted() @ cs.position(original.target, world_units=True)
        unchanged = navigation_edit.same_position(local_target, imported)
    point = (axes.transposed() @ (ob.matrix_world @ local_target)) * cs.to_world_scale
    target = (original.target if unchanged or navigation_edit.same_position(point, original.target)
              else tuple(tags.f32(v) for v in point))
    settings = {key: getattr(props, key) for key in SETTINGS}
    for key, names in FLAGS.items():
        selected = getattr(props, key)
        settings[key] = tuple(flag for flag in names if flag in selected)
    return replace(row, position=pose.position, rotation=pose.rotation, target=target,
                   name=original.name, label=props.label, **settings)


def collect(context, draft):
    if context.scene.library or context.scene.override_library or draft.collection.users != 2:
        raise ValueError('Use a local scene with its own light volume collection.')
    cs = CoordinateSystem.from_scene(context.scene.nwo)
    if (cs.scale, cs.forward) != (draft.scale, draft.forward):
        raise ValueError('Restore the scene units and forward axis used to import the lights.')
    layout = decode(draft.layout)
    before = _saved.get(save_history.key(context.scene, draft.source)) or decode(draft.baseline)
    original = {r.uid:r for r in before.rows}
    existing = objects(draft)
    if existing.keys() != {r.uid for r in layout.rows}:
        raise ValueError('Use Delete in Halo Set Dressing to remove dedicated light volume markers.')
    context.view_layer.update()
    rows = tuple(sample(context, existing[r.uid], r, original.get(r.uid, r)) for r in layout.rows)
    edit = tags.Edit(before, replace(layout, rows=rows))
    tags.validate(edit, before)
    return edit


def edit_for(context, path, root, *, include_unchanged=False):
    draft = draft_for(context.scene)
    if draft and draft.collection and (draft.source, draft.tags_root) == (str(path), str(root)):
        edit = collect(context, draft)
        if include_unchanged or tags.values(edit.before) != tags.values(edit.after):
            return edit
    return None


def accept_saved(scene, saved):
    if saved is None:
        return lambda: None
    draft = draft_for(scene)
    key = save_history.key(scene, draft.source)
    previous, old = draft.baseline, _saved.get(key)
    restore_groups = []
    markers = objects(draft)
    for row in saved.catalog.rows:
        props = markers[row.uid].nwo_scenario_light
        for field in tags.DEVICE_LINKS:
            previous_index = getattr(props, field)
            index = getattr(row, field)
            if index != previous_index:
                restore_groups.append((props, field, previous_index))
                setattr(props, field, index)
    draft.baseline, _saved[key] = tags.encode(saved.catalog), saved.catalog
    changed(scene=scene)

    def rollback():
        for props, field, previous_index in restore_groups:
            setattr(props, field, previous_index)
        draft.baseline = previous
        if old is None:
            _saved.pop(key, None)
        else:
            _saved[key] = old
        changed(scene=scene)
    return rollback


def protects(context, path, root, reload=False):
    draft = draft_for(context.scene)
    if not draft or not draft.collection or not reload and (draft.source,draft.tags_root) == (str(path),str(root)):
        return False
    try:
        return edit_for(context,draft.source,draft.tags_root) is not None
    except (OSError, ValueError, RuntimeError):
        return True


def reset(context, path, root, reload=False):
    draft = draft_for(context.scene)
    if not draft or not draft.collection or not reload and (draft.source,draft.tags_root) == (str(path),str(root)):
        return
    collection, draft.collection = draft.collection, None
    if collection.users == 1 and not collection.library:
        for ob in tuple(collection.objects):
            if ROW in ob and len(ob.users_collection) == 1 and not ob.library:
                bpy.data.objects.remove(ob, do_unlink=True)
        if not collection.objects and not collection.children:
            bpy.data.collections.remove(collection)
            collection = None
    if collection and collection.name in context.scene.collection.children:
        context.scene.collection.children.unlink(collection)
    draft.palette.clear()
    draft.index = -1
    draft.source = draft.tags_root = draft.baseline = draft.layout = ''


def load(context, path, root):
    from . import devices
    devices.begin(context, path, root)
    draft = draft_for(context.scene)
    if draft.collection and (draft.source,draft.tags_root) == (str(path),str(root)):
        return
    model = tags.read(path, root)
    reset(context, path, root)
    draft.source, draft.tags_root = str(path),str(root)
    draft.baseline = tags.encode(model)
    _saved.pop(save_history.key(context.scene, draft.source), None)
    cs = CoordinateSystem.from_scene(context.scene.nwo)
    draft.scale,draft.forward = cs.scale,cs.forward
    collection = bpy.data.collections.new('Light Volumes')
    collection[COLLECTION] = str(path)
    context.scene.collection.children.link(collection)
    draft.collection = collection
    set_layout(draft, model)
    draft.index = 0 if model.palette else -1
    for row in model.rows:
        make(context, draft, row, model.palette)
    workspaces._visibility.clear()
    changed(scene=context.scene)


def available(context):
    draft = draft_for(context.scene)
    return bool(draft and draft.collection and context.mode == 'OBJECT'
                and workspaces.mode(context.workspace) == 'DRESSING')


class NWO_OT_ScenarioLightTag(bpy.types.Operator):
    bl_idname = 'nwo.scenario_light_tag'
    bl_label = 'Choose Light Tag'
    bl_options = {'UNDO'}
    filepath: bpy.props.StringProperty(subtype='FILE_PATH')
    filter_glob: bpy.props.StringProperty(default='*.light', options={'HIDDEN'})
    source: bpy.props.StringProperty(options={'HIDDEN'})
    uid: bpy.props.StringProperty(options={'HIDDEN'})
    replace_selected: bpy.props.BoolProperty(options={'HIDDEN'})

    @classmethod
    def poll(cls, context):
        return available(context)

    def invoke(self, context, event):
        draft = draft_for(context.scene)
        entry = selection(draft)
        if self.replace_selected and entry is None:
            return {'CANCELLED'}
        self.uid = entry.uid if self.replace_selected else ''
        self.source = draft.source
        self.filepath = str(Path(draft.tags_root)/entry.path) if self.replace_selected and entry.path else draft.tags_root + '\\'
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        draft = draft_for(context.scene)
        try:
            if self.source and self.source != draft.source:
                raise ValueError('The scenario changed while the picker was open.')
            root = Path(draft.tags_root)
            name = tags.tag_path(Path(self.filepath).absolute().relative_to(root).as_posix())
            edit = collect(context, draft)
            palette = list(edit.after.palette)
            index = len(palette)
            if self.replace_selected:
                selected = selection(draft)
                uid = self.uid or (selected.uid if selected else '')
                index = next((i for i,p in enumerate(palette) if p.uid == uid), -1)
                if index < 0:
                    raise ValueError('Select the palette entry again.')
                palette[index] = replace(palette[index], path=name)
            else:
                palette.append(tags.Palette(uuid4().hex, name))
            if any(i != index and p.path.casefold() == name for i,p in enumerate(palette)):
                raise ValueError('The light tag is already in the palette.')
            desired = replace(edit.after, palette=tuple(palette))
            tags.validate(tags.Edit(edit.before, desired), edit.before, root)
            set_layout(draft, desired)
            draft.index = index
            changed(scene=context.scene)
            return {'FINISHED'}
        except (OSError, RuntimeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


class NWO_OT_EditScenarioLight(bpy.types.Operator):
    bl_idname = 'nwo.edit_scenario_light'
    bl_label = 'Edit Light Volumes'
    bl_options = {'UNDO'}
    action: bpy.props.EnumProperty(items=options(('ADD','ASSIGN','DUPLICATE','DELETE','UP','DOWN','REMOVE_TAG','TARGET')))

    @classmethod
    def poll(cls, context):
        return available(context)

    def execute(self, context):
        draft = draft_for(context.scene)
        try:
            edit = collect(context, draft)
            rows, palette = list(edit.after.rows), list(edit.after.palette)
            existing = objects(draft)
            selected = {ob.get(ROW) for ob in context.selected_objects if existing.get(ob.get(ROW)) == ob}
            choice, index = selection(draft), draft.index
            action = self.action
            if action == 'TARGET':
                ob = context.object
                if ob is None or existing.get(ob.get(ROW)) != ob:
                    raise ValueError('Select a light volume to aim.')
                ob.nwo_scenario_light.target_offset = ob.matrix_world.inverted() @ context.scene.cursor.location
                return {'FINISHED'}
            if action in {'UP','DOWN','REMOVE_TAG','ADD','ASSIGN'} and choice is None:
                raise ValueError('Select a light tag in the palette.')
            if action in {'ADD','ASSIGN'} and not choice.path:
                raise ValueError('Choose a tag for the selected palette entry.')
            if action in {'DUPLICATE','DELETE','ASSIGN'} and not selected:
                raise ValueError('Select a light volume in the viewport or Outliner.')
            created = []
            if action in {'UP','DOWN'}:
                destination = index + (-1 if action == 'UP' else 1)
                if not 0 <= destination < len(palette):
                    return {'CANCELLED'}
                palette[index],palette[destination] = palette[destination],palette[index]
                index = destination
            elif action == 'REMOVE_TAG':
                palette.pop(index)
                index = min(index, len(palette)-1)
            elif action == 'ADD':
                cs = CoordinateSystem.from_scene(context.scene.nwo)
                axes = import_transform.rotation_matrix(context.scene.nwo).to_3x3()
                position = (axes.transposed() @ context.scene.cursor.location) * cs.to_world_scale
                target = position + Vector((5.,0.,0.))
                created.append(tags.Light(uuid4().hex, choice.uid, tuple(position), (0.,0.,0.), tuple(target),
                                          flags=('custom geometry',)))
            elif action == 'DUPLICATE':
                created = [replace(row, uid=uuid4().hex, name=-1, label='') for row in rows if row.uid in selected]
            elif action == 'ASSIGN':
                rows = [replace(row,palette=choice.uid) if row.uid in selected else row for row in rows]
            else:
                rows = [row for row in rows if row.uid not in selected]
            desired = replace(edit.after, palette=tuple(palette), rows=tuple(rows + created))
            tags.validate(tags.Edit(edit.before, desired), edit.before, Path(draft.tags_root))
            if action == 'DELETE':
                for uid in selected:
                    bpy.data.objects.remove(existing[uid], do_unlink=True)
            new_objects = [make(context,draft,row,palette) for row in created]
            set_layout(draft, desired)
            draft.index = index
            if new_objects:
                context.view_layer.update()
                for ob in context.selected_objects:
                    ob.select_set(False)
                for ob in new_objects:
                    if ob.name in context.view_layer.objects:
                        ob.select_set(True)
                        context.view_layer.objects.active = ob
            changed(scene=context.scene)
            return {'FINISHED'}
        except (OSError, RuntimeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


class NWO_UL_ScenarioLights(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        layout.label(text=Path(item.path).stem or 'Unassigned', icon='LIGHT_DATA')


def live_sampler(context):
    from .. import game_view
    view = game_view._live
    draft = draft_for(context.scene)
    if view and view.sapien_sync and view.scene == context.scene and draft:
        controller = view.sapien_sync
        if Path(draft.source) == controller.root/controller.source:
            return controller.lights
    return None


class NWO_OT_RetryLightChanges(bpy.types.Operator):
    bl_idname = 'nwo.retry_light_volume_changes'
    bl_label = 'Retry Light Volume Changes'

    def execute(self, context):
        sampler = live_sampler(context)
        if sampler is None:
            return {'CANCELLED'}
        sampler.retry()
        return {'FINISHED'}


def properties(layout, context, draft):
    ob = context.object
    if not ob or ROW not in ob or ob.name not in draft.collection.all_objects:
        return
    props = ob.nwo_scenario_light
    model = decode(draft.layout)
    row = next((r for r in model.rows if r.uid == ob[ROW]), None)
    tag = next((p.path for p in model.palette if row and p.uid == row.palette), '')
    layout.label(text=tag or 'Unassigned', icon='LIGHT_DATA')
    layout.prop(props, 'label')
    layout.prop(props, 'shape', expand=True)
    layout.prop(props, 'flags')
    layout.prop(props, 'target_offset')
    layout.operator('nwo.edit_scenario_light', text='Aim at 3D Cursor', icon='PIVOT_CURSOR').action = 'TARGET'
    layout.prop(props, 'lightmap')
    box = layout.column(align=True)
    box.enabled = 'custom geometry' in props.flags
    if props.shape == 'frustum':
        for key in ('width','height','fov'):
            box.prop(props,key)
    box.prop(props,'falloff')
    box.prop(props,'cutoff')
    layout.prop(draft,'advanced')
    if draft.advanced:
        from . import devices
        groups = devices.matching(context.scene, draft.source)
        for key in ('half_life','lightmap_scale','lightmap_flags','folder','device_flags'):
            layout.prop(props,key)
        for field in tags.DEVICE_LINKS:
            if groups:
                devices.draw_group_picker(layout.row(align=True), groups, getattr(props, field), field.replace('_', ' ').title(), field)
            else:
                layout.prop(props, field)


def draw(layout, context):
    draft = draft_for(context.scene)
    if not draft or not draft.collection:
        layout.label(text='Open a scenario to edit light volumes.')
        return
    layout.template_list('NWO_UL_ScenarioLights','',draft,'palette',draft,'index',rows=3)
    row = layout.row(align=True)
    row.operator('nwo.scenario_light_tag',text='Add Tag',icon='ADD')
    controls = row.row(align=True)
    controls.enabled = selection(draft) is not None
    controls.operator('nwo.scenario_light_tag',text='',icon='FILE_REFRESH').replace_selected = True
    for action, icon in (('REMOVE_TAG','REMOVE'),('UP','TRIA_UP'),('DOWN','TRIA_DOWN')):
        controls.operator('nwo.edit_scenario_light',text='',icon=icon).action = action
    row = layout.row(align=True)
    for action,label,icon in (('ADD','Add at Cursor','ADD'),('ASSIGN','Assign Tag','LINKED')):
        row.operator('nwo.edit_scenario_light',text=label,icon=icon).action = action
    row = layout.row(align=True)
    row.enabled = any(ROW in ob for ob in context.selected_objects)
    row.operator('nwo.edit_scenario_light',text='Duplicate',icon='DUPLICATE').action = 'DUPLICATE'
    row.operator('nwo.edit_scenario_light',text='Delete',icon='TRASH').action = 'DELETE'
    properties(layout,context,draft)
    if (sampler := live_sampler(context)) and sampler.error:
        for line in wrap(sampler.error,max(27,int(context.region.width/7))):
            layout.label(text=line)
        layout.operator('nwo.retry_light_volume_changes',icon='FILE_REFRESH')


class NWO_PT_ScenarioLightVolume(bpy.types.Panel):
    bl_label = 'Scenario Light Volume'
    bl_space_type = 'PROPERTIES'
    bl_region_type = 'WINDOW'
    bl_context = 'object'

    @classmethod
    def poll(cls, context):
        draft = draft_for(context.scene)
        return bool(draft and draft.collection and context.object and ROW in context.object
                    and context.object.name in draft.collection.all_objects)

    def draw(self, context):
        properties(self.layout, context, draft_for(context.scene))


def draw_overlay(context):
    from . import decorators
    editor = decorators.draft_for(context.scene)
    draft = draft_for(context.scene)
    ob = context.object
    if (not editor or editor.section != 'LIGHTS' or not draft or not draft.collection
            or not ob or ROW not in ob or ob.name not in draft.collection.all_objects or not ob.visible_get()):
        return
    start = ob.matrix_world.translation
    target = ob.matrix_world @ Vector(ob.nwo_scenario_light.target_offset)
    radius = CoordinateSystem.from_scene(context.scene.nwo).distance(.1, world_units=True)

    def vertices():
        points = [start,target]
        for axis in range(3):
            a,b = target.copy(),target.copy()
            a[axis] -= radius
            b[axis] += radius
            points.extend((a,b))
        return (points,)

    _aim.draw_geometry((tuple(start),tuple(target),radius),vertices,(True,),
                       ((1.,.72,.25,1.),),(1.6,),xray=False)


CLASSES = (NWO_ScenarioLightSettings,NWO_ScenarioLightTag,NWO_ScenarioLightDraft,NWO_OT_ScenarioLightTag,
           NWO_OT_EditScenarioLight,NWO_OT_RetryLightChanges,NWO_UL_ScenarioLights,NWO_PT_ScenarioLightVolume)


def register():
    for cls in CLASSES:
        bpy.utils.register_class(cls)
    bpy.types.Object.nwo_scenario_light = bpy.props.PointerProperty(type=NWO_ScenarioLightSettings)
    bpy.types.Scene.nwo_scenario_light_draft = bpy.props.PointerProperty(type=NWO_ScenarioLightDraft)


def unregister():
    del bpy.types.Object.nwo_scenario_light
    del bpy.types.Scene.nwo_scenario_light_draft
    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)
    _saved.clear()
    decode.cache_clear()
    _aim.clear()
