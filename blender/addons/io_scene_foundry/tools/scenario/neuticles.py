"""Scenario particle emitters in Halo Set Dressing."""
from dataclasses import replace
from functools import lru_cache
from pathlib import Path
from textwrap import wrap
from uuid import uuid4

import bpy

from ... import import_transform
from ...coordinate_system import CoordinateSystem
from ...file_browser import tag_file_filter
from ...tags import scenario_neuticles as tags
from ..game_view_sapien_neuticles import changed
from . import mission, save_history, workspaces


COLLECTION = 'foundry_scenario_neuticles'
ROW = 'foundry_scenario_neuticle'
_saved = {}
decode = lru_cache(maxsize=8)(tags.decode)


class NWO_NeuticlePalette(bpy.types.PropertyGroup):
    uid: bpy.props.StringProperty(options={'HIDDEN'})
    path: bpy.props.StringProperty()


class NWO_NeuticleDraft(bpy.types.PropertyGroup):
    collection: bpy.props.PointerProperty(type=bpy.types.Collection)
    source: bpy.props.StringProperty()
    tags_root: bpy.props.StringProperty()
    baseline: bpy.props.StringProperty()
    layout: bpy.props.StringProperty()
    scale: bpy.props.StringProperty()
    forward: bpy.props.StringProperty()
    palette: bpy.props.CollectionProperty(type=NWO_NeuticlePalette)
    palette_index: bpy.props.IntProperty(default=-1)


def draft_for(scene):
    return getattr(scene, 'nwo_neuticle_draft', None)


def _palette(draft):
    return draft.palette[draft.palette_index] if 0 <= draft.palette_index < len(draft.palette) else None


def _marker(row):
    return mission.tags.Row(row.uid, 'NEUTICLE', '', row.position, row.rotation)


def _objects(draft):
    result = {}
    for ob in draft.collection.all_objects:
        uid = ob.get(ROW)
        if not uid:
            continue
        if uid in result:
            raise ValueError('Use Duplicate in Particle Emitters to create a distinct marker.')
        result[uid] = ob
    return result


def _make(context, collection, row, palette):
    path = next((p.path for p in palette if p.uid == row.palette), '')
    ob = bpy.data.objects.new(Path(path).stem or 'Particle Emitter', None)
    collection.objects.link(ob)
    ob[ROW] = row.uid
    ob.nwo.export_this = False
    ob.hide_render = True
    ob.empty_display_type = 'ARROWS'
    ob.empty_display_size = CoordinateSystem.from_scene(context.scene.nwo).distance(.6, world_units=True)
    ob.lock_scale = (True, True, True)
    ob.rotation_mode = 'ZYX'
    ob.matrix_world = mission.matrix(_marker(row), context.scene)
    return ob


def _set_layout(draft, model):
    draft.layout = tags.encode(model)
    if tuple((p.uid, p.path) for p in draft.palette) != tuple((p.uid, p.path) for p in model.palette):
        draft.palette.clear()
        for entry in model.palette:
            item = draft.palette.add()
            item.uid, item.path = entry.uid, entry.path


def collect(context, draft):
    if context.scene.library or context.scene.override_library or draft.collection.users != 2:
        raise ValueError('Use a local scene with its own particle emitter collection.')
    cs = CoordinateSystem.from_scene(context.scene.nwo)
    if (cs.scale, cs.forward) != (draft.scale, draft.forward):
        raise ValueError('Restore the scene units and forward axis used to load particle emitters.')
    context.view_layer.update()
    layout = decode(draft.layout)
    objects = _objects(draft)
    if objects.keys() != {r.uid for r in layout.rows}:
        raise ValueError('Use Delete in Particle Emitters to remove a placement.')
    before = _saved.get(save_history.key(context.scene, draft.source)) or decode(draft.baseline)
    previous = {r.uid: r for r in before.rows}
    rows = []
    for row in layout.rows:
        old = previous.get(row.uid, row)
        pose = mission.sample(objects[row.uid], _marker(old), context.scene)
        rows.append(replace(row, position=pose.position, rotation=pose.rotation))
    after = replace(layout, rows=tuple(rows))
    result = tags.Edit(before, after)
    tags.validate(result, before)
    return result


def edit_for(context, path, root):
    draft = draft_for(context.scene)
    if draft and draft.collection and (draft.source, draft.tags_root) == (str(path), str(root)):
        edit = collect(context, draft)
        if tags.values(edit.before) != tags.values(edit.after):
            return edit
    return None


def accept_saved(scene, saved):
    if saved is None:
        return lambda: None
    draft = draft_for(scene)
    key = save_history.key(scene, draft.source)
    previous, old = draft.baseline, _saved.get(key)
    _saved[key], draft.baseline = saved.catalog, tags.encode(saved.catalog)
    changed(scene=scene)

    def rollback():
        draft.baseline = previous
        if old is None:
            _saved.pop(key, None)
        else:
            _saved[key] = old
        changed(scene=scene)
    return rollback


def protects(context, path, root, reload=False):
    draft = draft_for(context.scene)
    if not draft or not draft.collection or not reload and (draft.source, draft.tags_root) == (str(path), str(root)):
        return False
    try:
        return edit_for(context, draft.source, draft.tags_root) is not None
    except (ValueError, RuntimeError):
        return True


def reset(context, path, root, reload=False):
    draft = draft_for(context.scene)
    if not draft or not draft.collection or not reload and (draft.source, draft.tags_root) == (str(path), str(root)):
        return
    collection, draft.collection = draft.collection, None
    if collection.users == 1 and not collection.library:
        for ob in tuple(collection.objects):
            if ROW in ob and len(ob.users_collection) == 1 and not ob.library:
                bpy.data.objects.remove(ob, do_unlink=True)
        if not collection.objects and not collection.children:
            bpy.data.collections.remove(collection)
            collection = None
    if collection and context.scene.collection.children.get(collection.name) == collection:
        context.scene.collection.children.unlink(collection)
    draft.palette.clear()
    draft.palette_index = -1
    draft.source = draft.tags_root = draft.baseline = draft.layout = ''


def load(context, path, root):
    draft = draft_for(context.scene)
    if draft.collection and (draft.source, draft.tags_root) == (str(path), str(root)):
        return
    model = tags.read(path, root)
    reset(context, path, root)
    draft.source, draft.tags_root = str(path), str(root)
    draft.baseline = tags.encode(model)
    _saved.pop(save_history.key(context.scene, draft.source), None)
    cs = CoordinateSystem.from_scene(context.scene.nwo)
    draft.scale, draft.forward = cs.scale, cs.forward
    collection = bpy.data.collections.new('Particle Emitters')
    collection[COLLECTION] = str(path)
    context.scene.collection.children.link(collection)
    draft.collection = collection
    _set_layout(draft, model)
    draft.palette_index = 0 if model.palette else -1
    for row in model.rows:
        _make(context, collection, row, model.palette)
    workspaces._visibility.clear()
    changed(scene=context.scene)


def _edit_ready(context):
    draft = draft_for(context.scene)
    return bool(draft and draft.collection and context.mode == 'OBJECT'
                and workspaces.mode(context.workspace) == 'DRESSING')


class NWO_OT_ScenarioNeuticleTag(bpy.types.Operator):
    bl_idname = 'nwo.scenario_neuticle_tag'
    bl_label = 'Choose Particle Emitter Tag'
    bl_options = {'UNDO'}
    replace_selected: bpy.props.BoolProperty(options={'HIDDEN'})
    source: bpy.props.StringProperty(options={'HIDDEN'})
    uid: bpy.props.StringProperty(options={'HIDDEN'})
    filepath: bpy.props.StringProperty(subtype='FILE_PATH')
    filter_glob: bpy.props.StringProperty(default=tag_file_filter(tags.EXTENSION), options={'HIDDEN'})

    @classmethod
    def poll(cls, context):
        return _edit_ready(context)

    def invoke(self, context, event):
        draft = draft_for(context.scene)
        selected = _palette(draft)
        if self.replace_selected and selected is None:
            return {'CANCELLED'}
        self.uid = selected.uid if self.replace_selected else ''
        self.source = draft.source
        self.filepath = str(Path(draft.tags_root)/selected.path) if self.replace_selected and selected.path else draft.tags_root + '\\'
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        draft = draft_for(context.scene)
        try:
            if self.source and self.source != draft.source:
                raise ValueError('The scenario changed while the picker was open.')
            root = Path(draft.tags_root)
            path = tags.tag_path(Path(self.filepath).absolute().relative_to(root).as_posix())
            edit = collect(context, draft)
            entries = list(edit.after.palette)
            index = len(entries)
            if self.replace_selected:
                uid = self.uid or (_palette(draft).uid if _palette(draft) else '')
                index = next((i for i, p in enumerate(entries) if p.uid == uid), -1)
                if index < 0:
                    raise ValueError('The selected palette entry changed. Choose it again.')
                entries[index] = replace(entries[index], path=path)
            else:
                entries.append(tags.Palette(uuid4().hex, path))
            if any(i != index and p.path.casefold() == path for i, p in enumerate(entries)):
                raise ValueError('This emitter tag is already in the palette.')
            after = replace(edit.after, palette=tuple(entries))
            tags.validate(tags.Edit(edit.before, after), edit.before, root)
            _set_layout(draft, after)
            draft.palette_index = index
            changed(scene=context.scene)
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_EditScenarioNeuticle(bpy.types.Operator):
    bl_idname = 'nwo.edit_scenario_neuticle'
    bl_label = 'Edit Particle Emitters'
    bl_options = {'UNDO'}
    action: bpy.props.EnumProperty(items=tuple((name, label, '') for name, label in (
        ('ADD', 'Add at Cursor'), ('ASSIGN', 'Assign Tag'), ('DUPLICATE', 'Duplicate'), ('DELETE', 'Delete'),
        ('UP', 'Move Tag Up'), ('DOWN', 'Move Tag Down'), ('REMOVE_TAG', 'Remove Tag'))))

    @classmethod
    def poll(cls, context):
        return _edit_ready(context)

    def execute(self, context):
        draft = draft_for(context.scene)
        try:
            edit = collect(context, draft)
            rows, palette = list(edit.after.rows), list(edit.after.palette)
            objects = _objects(draft)
            selected = {ob.get(ROW) for ob in context.selected_objects if objects.get(ob.get(ROW)) == ob}
            index = draft.palette_index
            entry = _palette(draft)
            action = self.action
            if action in {'UP', 'DOWN', 'REMOVE_TAG', 'ADD', 'ASSIGN'} and entry is None:
                raise ValueError('Select a particle emitter tag in the palette.')
            if action in {'ADD', 'ASSIGN'} and not entry.path:
                raise ValueError('Choose a tag for the selected palette entry.')
            if action in {'DUPLICATE', 'DELETE', 'ASSIGN'} and not selected:
                raise ValueError('Select one or more emitter markers in the viewport or Outliner.')
            created = []
            if action in {'UP', 'DOWN'}:
                destination = index + (-1 if action == 'UP' else 1)
                if not 0 <= destination < len(palette):
                    return {'CANCELLED'}
                palette[index], palette[destination] = palette[destination], palette[index]
                index = destination
            elif action == 'REMOVE_TAG':
                palette.pop(index)
                index = min(index, len(palette) - 1)
            elif action == 'ADD':
                cs = CoordinateSystem.from_scene(context.scene.nwo)
                axes = import_transform.rotation_matrix(context.scene.nwo).to_3x3()
                pos = (axes.transposed() @ context.scene.cursor.location) * cs.to_world_scale
                created.append(tags.Emitter(uuid4().hex, entry.uid, tuple(pos), (0., 0., 0.)))
            elif action == 'ASSIGN':
                rows = [replace(r, palette=entry.uid) if r.uid in selected else r for r in rows]
            elif action == 'DUPLICATE':
                created = [replace(r, uid=uuid4().hex) for r in rows if r.uid in selected]
            else:
                rows = [r for r in rows if r.uid not in selected]
            after = replace(edit.after, palette=tuple(palette), rows=tuple(rows + created))
            tags.validate(tags.Edit(edit.before, after), edit.before, Path(draft.tags_root))
            if action == 'DELETE':
                for uid in selected:
                    bpy.data.objects.remove(objects[uid], do_unlink=True)
            if created:
                for ob in context.selected_objects:
                    ob.select_set(False)
                for row in created:
                    ob = _make(context, draft.collection, row, palette)
                    ob.select_set(True)
                    context.view_layer.objects.active = ob
            _set_layout(draft, after)
            draft.palette_index = index
            changed(scene=context.scene)
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


def _sampler(context):
    from .. import game_view
    view = game_view._live
    draft = draft_for(context.scene)
    if view and view.sapien_sync and view.scene == context.scene and draft:
        controller = view.sapien_sync
        if Path(draft.source) == controller.root/controller.source:
            return controller.neuticles
    return None


class NWO_OT_RetryNeuticleChanges(bpy.types.Operator):
    bl_idname = 'nwo.retry_neuticle_changes'
    bl_label = 'Retry Particle Emitter Changes'

    def execute(self, context):
        sampler = _sampler(context)
        if sampler is None:
            return {'CANCELLED'}
        sampler.retry()
        return {'FINISHED'}


class NWO_UL_ScenarioNeuticles(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        layout.label(text=Path(item.path).stem or 'Unassigned', icon='PARTICLES')


def draw(layout, context):
    draft = draft_for(context.scene)
    if not draft or not draft.collection:
        layout.label(text='Open a scenario to edit particle emitters.')
        return
    layout.template_list('NWO_UL_ScenarioNeuticles', '', draft, 'palette', draft, 'palette_index', rows=3)
    row = layout.row(align=True)
    row.operator('nwo.scenario_neuticle_tag', text='Add Tag', icon='ADD')
    actions = row.row(align=True)
    actions.enabled = _palette(draft) is not None
    actions.operator('nwo.scenario_neuticle_tag', text='', icon='FILE_REFRESH').replace_selected = True
    for action, icon in (('REMOVE_TAG', 'REMOVE'), ('UP', 'TRIA_UP'), ('DOWN', 'TRIA_DOWN')):
        actions.operator('nwo.edit_scenario_neuticle', text='', icon=icon).action = action
    if entry := _palette(draft):
        layout.label(text=entry.path, icon='FILE')
    layout.operator('nwo.edit_scenario_neuticle', text='Add at Cursor', icon='ADD').action = 'ADD'
    layout.operator('nwo.edit_scenario_neuticle', text='Assign Tag to Selected', icon='LINKED').action = 'ASSIGN'
    row = layout.row(align=True)
    row.enabled = any(ROW in ob for ob in context.selected_objects)
    row.operator('nwo.edit_scenario_neuticle', text='Duplicate', icon='DUPLICATE').action = 'DUPLICATE'
    row.operator('nwo.edit_scenario_neuticle', text='Delete', icon='TRASH').action = 'DELETE'
    if (sampler := _sampler(context)) and sampler.error:
        for line in wrap(sampler.error, max(27, int(context.region.width/7))):
            layout.label(text=line)
        layout.operator('nwo.retry_neuticle_changes', icon='FILE_REFRESH')


def draw_properties(layout, context):
    ob = context.object
    model = decode(draft_for(context.scene).layout)
    marker = next((r for r in model.rows if r.uid == ob[ROW]), None)
    entry = next((p for p in model.palette if marker and p.uid == marker.palette), None)
    layout.label(text=entry.path if entry and entry.path else 'Unassigned', icon='PARTICLES')
    layout.prop(ob, 'location')
    layout.prop(ob, 'rotation_euler')


class NWO_PT_NeuticleProperties(bpy.types.Panel):
    bl_label = 'Particle Emitter'
    bl_space_type = 'PROPERTIES'
    bl_region_type = 'WINDOW'
    bl_context = 'object'

    @classmethod
    def poll(cls, context):
        draft = draft_for(context.scene)
        return bool(draft and draft.collection and context.object and ROW in context.object
                    and context.object.name in draft.collection.all_objects)

    def draw(self, context):
        draw_properties(self.layout, context)


CLASSES = (NWO_NeuticlePalette, NWO_NeuticleDraft, NWO_OT_ScenarioNeuticleTag, NWO_OT_EditScenarioNeuticle,
           NWO_OT_RetryNeuticleChanges, NWO_UL_ScenarioNeuticles, NWO_PT_NeuticleProperties)


def register():
    for cls in CLASSES:
        bpy.utils.register_class(cls)
    bpy.types.Scene.nwo_neuticle_draft = bpy.props.PointerProperty(type=NWO_NeuticleDraft)


def unregister():
    del bpy.types.Scene.nwo_neuticle_draft
    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)
    _saved.clear()
    decode.cache_clear()
