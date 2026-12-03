"""Lightweight surface-oriented decal controls in Halo Set Dressing."""
from dataclasses import replace
from functools import lru_cache
import json
from pathlib import Path
from uuid import uuid4
import bpy
from mathutils import Quaternion, Vector

from ... import import_transform
from ...coordinate_system import CoordinateSystem
from ...tags import scenario_decals as tags
from . import mission, workspaces

COLLECTION = 'foundry_scenario_decals'
ROW = 'foundry_scenario_decal'
_saved = {}
_loading = False


def draft_for(scene): return getattr(scene, 'nwo_decal_draft', None)


@lru_cache(maxsize=8)
def decode(text): return tags.decode(text)


def changed(self=None, context=None, *, scene=None):
    if _loading: return
    from ..game_view_sapien_decals import changed as notify
    notify(self, context, scene=scene)


def objects(draft): return (ob for ob in mission.marker_objects(draft.collection) if ROW in ob)


def sample(ob, row, scene):
    if (ob.type != 'EMPTY' or ob.parent or ob.constraints or ob.animation_data or ob.library or ob.override_library
            or len(ob.users_collection) != 1):
        raise ValueError(f'{ob.name}: use a local, unparented decal marker without constraints or animation.')
    cs = CoordinateSystem.from_scene(scene.nwo); axes = import_transform.rotation_matrix(scene.nwo).to_3x3()
    imported = ob.get('foundry_decal_import_matrix')
    original = ob.get('foundry_decal_import_pose')
    pose = json.dumps((row.position,row.rotation,row.scale),separators=(',',':'))
    if (original == pose and imported is not None and
            all(abs(a-b) < max(1e-6,abs(b)*1e-7) for a,b in zip((v for r in ob.matrix_world for v in r),imported))):
        # Preserve untouched degenerate shipped transforms too. Blender's
        # matrix decomposition cannot represent their original quaternion.
        return replace(row,bsps=sum(1 << i for i,v in enumerate(ob.nwo_decal.bsps) if v))
    basis = axes.transposed() @ ob.matrix_world.to_3x3()
    if abs(basis.col[2].length - 1.) > 1e-4 or abs(basis.determinant()) < 1e-10:
        raise ValueError('Decals support X and Y scale; keep Z scale at one.')
    # Negative X/Y scale mirrors the projection; preserve each sign explicitly.
    scale = tuple(ob.scale[i] for i in (0, 1))
    if any(abs(v) < 1e-6 for v in scale): raise ValueError('Decal X and Y scale must be nonzero.')
    for i, v in enumerate((*scale, 1.)): basis.col[i] /= v
    if (basis.determinant() < 0 or any(abs(c.length-1.) > 1e-4 for c in basis.col)
            or any(abs(basis.col[a].dot(basis.col[b])) > 1e-4 for a, b in ((0,1),(0,2),(1,2)))):
        raise ValueError('Decal markers cannot contain shear.')
    q = basis.to_quaternion().normalized(); rotation = (q.x, q.y, q.z, q.w)
    if abs(abs(sum(a*b for a,b in zip(rotation, row.rotation)))-1.) < 1e-6: rotation = row.rotation
    position = tuple((axes.transposed() @ ob.matrix_world.translation)*cs.to_world_scale)
    from .navigation_edit import same_position
    if same_position(position, row.position): position = row.position
    if all(abs(a-b) < 1e-5 for a,b in zip(scale, row.scale)): scale = row.scale
    return replace(row, position=tuple(tags.f32(v) for v in position), rotation=tuple(tags.f32(v) for v in rotation),
                   scale=tuple(tags.f32(v) for v in scale), bsps=sum(1 << i for i, v in enumerate(ob.nwo_decal.bsps) if v))


def collect(context, draft, *, cache=None, changed=None):
    if not draft or not draft.collection: return None
    if context.scene.library or context.scene.override_library or draft.collection.users != 2:
        raise ValueError('Use a local scene with its own decal collection.')
    cs = CoordinateSystem.from_scene(context.scene.nwo)
    if (cs.scale, cs.forward) != (draft.scale, draft.forward): raise ValueError('Restore the scene units and forward axis used to load decals.')
    context.view_layer.update(); before, layout = decode(draft.baseline), decode(draft.layout)
    collections = (draft.collection,*draft.collection.children_recursive)
    owners = {c.session_uid for c in collections}
    signature = (draft.baseline,draft.layout,
                 tuple((c.session_uid,len(c.objects),len(c.children)) for c in collections))
    rebuild = cache is None or cache.get('signature') != signature
    if rebuild:
        controls = {}
        for ob in objects(draft):
            uid = ob[ROW]
            if uid in controls: raise ValueError('Use Duplicate Decal in Set Dressing, or undo the object duplication.')
            controls[uid] = ob
        if controls.keys() != {r.uid for r in layout.rows}: raise ValueError('Use Delete Decal in Set Dressing, or undo the object deletion.')
        if cache is not None: cache.update(signature=signature,controls=controls,rows={})
    else: controls = cache['controls']
    old = {r.uid: r for r in before.rows}
    rows = []
    cached = cache['rows'] if cache is not None else {}
    for row in layout.rows:
        ob = controls[row.uid]
        if not rebuild and changed is not None and ob.session_uid not in changed and row.uid in cached:
            rows.append(cached[row.uid]); continue
        if ob.get(ROW) != row.uid: raise ValueError('A decal marker identity changed. Undo it or reload Set Dressing.')
        if not any(c.session_uid in owners for c in ob.users_collection):
            raise ValueError('A decal marker left its authoring collection. Undo the collection move or reload Set Dressing.')
        original = old.get(row.uid)
        reference = replace(row,position=original.position,rotation=original.rotation,scale=original.scale) if original else row
        current = sample(ob,reference,context.scene); cached[row.uid] = current; rows.append(current)
    rows = tuple(rows)
    after = replace(layout, rows=rows); result = tags.Edit(before, after); tags.validate(result, before)
    return result


def edit_for(context, path, root):
    draft = draft_for(context.scene)
    if not draft or not draft.collection or (draft.source, draft.tags_root) != (str(path), str(root)): return None
    after = collect(context, draft).after; before = _saved.get(draft.source) or decode(draft.baseline)
    return tags.Edit(before, after) if tags.values(before) != tags.values(after) else None


def live_edit(context, draft, *, cache=None, changed=None):
    before = _saved.get(draft.source) or decode(draft.baseline)
    after = collect(context,draft,cache=cache,changed=changed).after
    return tags.Edit(before, after) if tags.values(before) != tags.values(after) else tags.Edit(before, before)


def accept_saved(scene, saved):
    if saved is None: return lambda: None
    draft = draft_for(scene); previous = draft.revision, draft.baseline; old = _saved.get(draft.source)
    draft.revision, draft.baseline = saved.catalog.revision, tags.encode(saved.catalog); _saved[draft.source] = saved.catalog
    changed(scene=scene)
    def rollback():
        draft.revision, draft.baseline = previous
        if old is None: _saved.pop(draft.source, None)
        else: _saved[draft.source] = old
        changed(scene=scene)
    return rollback


def protects(context, path, root, reload=False):
    draft = draft_for(context.scene)
    if not draft or not draft.collection or not reload and (draft.source, draft.tags_root) == (str(path), str(root)): return False
    try: return edit_for(context, draft.source, draft.tags_root) is not None
    except (ValueError, RuntimeError): return True


def clear_editor(draft):
    collection = draft.collection; draft.collection = None
    if collection:
        for ob in tuple(mission.marker_objects(collection)):
            if ROW in ob and len(ob.users_collection) == 1 and not ob.library: bpy.data.objects.remove(ob, do_unlink=True)
        if not collection.objects and not collection.children and collection.users == 1: bpy.data.collections.remove(collection)
    draft.source = draft.tags_root = draft.revision = draft.baseline = draft.layout = ''


def reset(context, path, root, reload=False):
    d = draft_for(context.scene)
    if d and d.collection and (reload or (d.source, d.tags_root) != (str(path), str(root))): clear_editor(d)


def make_object(context, draft, row):
    global _loading
    ob = bpy.data.objects.new('Decal '+str(len(draft.collection.objects)+1), None); draft.collection.objects.link(ob)
    ob[ROW] = row.uid; ob.nwo.export_this = False
    ob.empty_display_type = 'CIRCLE'; ob.empty_display_size = CoordinateSystem.from_scene(context.scene.nwo).distance(.5, world_units=True)
    ob.rotation_mode = 'QUATERNION'; ob.lock_scale[2] = True
    axes = import_transform.rotation_matrix(context.scene.nwo).to_3x3(); cs = CoordinateSystem.from_scene(context.scene.nwo)
    x,y,z,w = row.rotation; rotation = axes @ Quaternion((w,x,y,z)).to_matrix()
    ob.matrix_world = rotation.to_4x4(); ob.location = (axes @ Vector(row.position))/cs.to_world_scale
    ob.scale = (*row.scale, 1.)
    was, _loading = _loading, True
    try: ob.nwo_decal.bsps = tuple(bool(row.bsps & (1 << i)) for i in range(16))
    finally: _loading = was
    return ob


def palette_list(draft, cat):
    draft.palette.clear()
    for p in cat.palette:
        r = draft.palette.add(); r.uid = p.uid; r.name = p.path or '(empty palette entry)'
    draft.palette_index = min(max(0, draft.palette_index), len(cat.palette)-1)


def load(context, path, root):
    draft = draft_for(context.scene)
    if draft.collection and (draft.source, draft.tags_root) == (str(path), str(root)): return
    cat = tags.read(path, root)
    if draft.collection: clear_editor(draft)
    cs = CoordinateSystem.from_scene(context.scene.nwo)
    draft.source, draft.tags_root, draft.revision = str(path), str(root), cat.revision
    draft.scale, draft.forward = cs.scale, cs.forward
    draft.baseline = draft.layout = tags.encode(cat); _saved.pop(draft.source, None)
    col = bpy.data.collections.new('Decals - '+path.stem); col[COLLECTION] = str(path)
    context.scene.collection.children.link(col); draft.collection = col
    for row in cat.rows: make_object(context, draft, row)
    palette_list(draft, cat); context.view_layer.update()
    controls = {ob[ROW]:ob for ob in objects(draft)}
    for row in cat.rows:
        ob = controls[row.uid]
        ob['foundry_decal_import_matrix'] = tuple(v for r in ob.matrix_world for v in r)
        ob['foundry_decal_import_pose'] = json.dumps((row.position,row.rotation,row.scale),separators=(',',':'))
    workspaces._visibility.clear(); changed(context=context)


def commit(context, after, selected=()):
    draft = draft_for(context.scene); before = _saved.get(draft.source) or decode(draft.baseline)
    tags.validate(tags.Edit(before, after), before, draft.tags_root)
    controls = {ob[ROW]: ob for ob in objects(draft)}
    present={r.uid for r in after.rows}
    for uid, ob in controls.items():
        if uid not in present: bpy.data.objects.remove(ob, do_unlink=True)
    for row in after.rows:
        if row.uid not in controls: controls[row.uid] = make_object(context, draft, row)
    if selected:
        for ob in context.selected_objects: ob.select_set(False)
        for uid in selected: controls[uid].select_set(True); context.view_layer.objects.active = controls[uid]
    draft.layout = tags.encode(after); palette_list(draft, after); workspaces._visibility.clear(); changed(context=context)


class NWO_DecalSettings(bpy.types.PropertyGroup):
    bsps: bpy.props.BoolVectorProperty(name='Manual BSPs', description='An empty selection lets the engine bind automatically', size=16, update=changed)


class NWO_DecalPalette(bpy.types.PropertyGroup):
    uid: bpy.props.StringProperty()


class NWO_DecalDraft(bpy.types.PropertyGroup):
    source: bpy.props.StringProperty()
    tags_root: bpy.props.StringProperty()
    revision: bpy.props.StringProperty()
    baseline: bpy.props.StringProperty()
    layout: bpy.props.StringProperty()
    scale: bpy.props.StringProperty()
    forward: bpy.props.StringProperty()
    collection: bpy.props.PointerProperty(type=bpy.types.Collection)
    palette: bpy.props.CollectionProperty(type=NWO_DecalPalette)
    palette_index: bpy.props.IntProperty()


class NWO_OT_EditScenarioDecal(bpy.types.Operator):
    bl_idname = 'nwo.edit_scenario_decal'
    bl_label = 'Edit Scenario Decal'
    bl_options = {'REGISTER', 'UNDO'}
    action: bpy.props.EnumProperty(items=tuple((s, s.title(), '') for s in ('CREATE', 'DUPLICATE', 'DELETE', 'ASSIGN', 'REMOVE_PALETTE', 'PALETTE_UP', 'PALETTE_DOWN')))

    @classmethod
    def poll(cls, context):
        d = draft_for(context.scene)
        return context.mode == 'OBJECT' and workspaces.mode(context.workspace) == 'DRESSING' and d and d.collection

    def execute(self, context):
        draft = draft_for(context.scene)
        try:
            cat = collect(context, draft).after; rows = list(cat.rows); selected = {ob.get(ROW) for ob in context.selected_objects if ROW in ob}
            palette = cat.palette[draft.palette_index] if 0 <= draft.palette_index < len(cat.palette) else None
            created = []
            destination = None
            if self.action in {'PALETTE_UP', 'PALETTE_DOWN'}:
                if not palette: raise ValueError('Select a decal palette entry.')
                entries = list(cat.palette); index = draft.palette_index
                destination = index+(-1 if self.action == 'PALETTE_UP' else 1)
                if not 0 <= destination < len(entries): return {'CANCELLED'}
                entries[index],entries[destination] = entries[destination],entries[index]
                after = replace(cat, palette=tuple(entries))
            elif self.action == 'REMOVE_PALETTE':
                if not palette: raise ValueError('Select a decal palette entry.')
                after = replace(cat, palette=tuple(p for p in cat.palette if p.uid != palette.uid))
            else:
                if self.action in {'CREATE', 'ASSIGN'} and (palette is None or not palette.path): raise ValueError('Choose a decal palette tag first.')
                if self.action == 'CREATE':
                    cs = CoordinateSystem.from_scene(context.scene.nwo); axes = import_transform.rotation_matrix(context.scene.nwo).to_3x3()
                    uid = uuid4().hex; created.append(uid)
                    rows.append(tags.Decal(uid, palette.uid, tuple(tags.f32(v) for v in (axes.transposed() @ context.scene.cursor.location)*cs.to_world_scale)))
                else:
                    if not selected: raise ValueError('Select one or more decal markers in the viewport or Outliner.')
                    if self.action == 'DELETE': rows = [r for r in rows if r.uid not in selected]
                    elif self.action == 'DUPLICATE':
                        for row in tuple(rows):
                            if row.uid in selected:
                                uid = uuid4().hex; created.append(uid); rows.append(replace(row, uid=uid))
                    elif self.action == 'ASSIGN': rows = [replace(r, palette=palette.uid) if r.uid in selected else r for r in rows]
                after = replace(cat, rows=tuple(rows))
            commit(context, after, created)
            if destination is not None: draft.palette_index = destination
        except (OSError, ValueError, RuntimeError) as exc: self.report({'ERROR'}, str(exc)); return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_ScenarioDecalTag(bpy.types.Operator):
    bl_idname = 'nwo.scenario_decal_tag'
    bl_label = 'Choose Decal Tag'
    bl_options = {'UNDO'}
    replace_selected: bpy.props.BoolProperty(default=False, options={'HIDDEN'})
    uid: bpy.props.StringProperty(options={'HIDDEN'})
    source: bpy.props.StringProperty(options={'HIDDEN'})
    filepath: bpy.props.StringProperty(subtype='FILE_PATH')
    filter_glob: bpy.props.StringProperty(default='*.decal_system', options={'HIDDEN'})

    def invoke(self, context, event):
        d = draft_for(context.scene); self.source = d.source
        if self.replace_selected:
            if not 0 <= d.palette_index < len(d.palette): return {'CANCELLED'}
            self.uid = d.palette[d.palette_index].uid
        self.filepath = str(Path(d.tags_root))+'\\'; context.window_manager.fileselect_add(self); return {'RUNNING_MODAL'}

    def execute(self, context):
        d = draft_for(context.scene)
        try:
            if d.source != self.source: raise ValueError('The scenario changed while the tag browser was open.')
            path = Path(self.filepath).absolute(); root = Path(d.tags_root).absolute()
            name = tags.tag_path(path.relative_to(root).as_posix())
            if not path.is_file(): raise ValueError('The selected decal tag is missing.')
            cat = collect(context, d).after; rows = list(cat.palette)
            if self.replace_selected:
                index = next((i for i,p in enumerate(rows) if p.uid == self.uid), None)
                if index is None: raise ValueError('The palette entry changed while the tag browser was open.')
                rows[index] = replace(rows[index], path=name)
            else: rows.append(tags.Palette(uuid4().hex, name))
            commit(context, replace(cat, palette=tuple(rows)))
            if not self.replace_selected: d.palette_index = len(rows)-1
        except (OSError, ValueError, RuntimeError) as exc: self.report({'ERROR'}, str(exc)); return {'CANCELLED'}
        return {'FINISHED'}


def pending_sampler(context):
    from .ai_authoring import live_controller
    controller = live_controller(context)
    if controller is None or not controller.decals.error:
        return None
    draft = draft_for(context.scene)
    if draft and draft.collection and Path(draft.source) == controller.root / controller.source:
        return controller.decals


class NWO_OT_RetryScenarioDecals(bpy.types.Operator):
    bl_idname = 'nwo.retry_scenario_decals'
    bl_label = 'Retry Decal Changes'
    bl_description = 'Apply the current Blender decal draft in Sapien'
    bl_options = {'INTERNAL'}

    @classmethod
    def poll(cls, context):
        from ...game.sapien_edit_status import Phase
        sampler = pending_sampler(context)
        return bool(sampler and not sampler.controller.authoring_busy
                    and getattr(sampler.error, 'phase', Phase.PENDING) in {Phase.CONFLICT, Phase.PENDING})

    def execute(self, context):
        pending_sampler(context).retry()
        return {'FINISHED'}


class NWO_UL_ScenarioDecals(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        layout.label(text=item.name, icon='SHADING_TEXTURE')


def draw(layout, context):
    d = draft_for(context.scene)
    if not d or not d.collection: layout.label(text='Open a scenario to edit set dressing.'); return
    layout.label(text='Decal Palette', icon='SHADING_TEXTURE')
    layout.template_list('NWO_UL_ScenarioDecals', '', d, 'palette', d, 'palette_index', rows=4)
    row = layout.row(align=True)
    row.operator('nwo.scenario_decal_tag', text='Add Tag', icon='ADD')
    row.operator('nwo.scenario_decal_tag', text='', icon='FILE_FOLDER').replace_selected = True
    row.operator('nwo.edit_scenario_decal', text='', icon='REMOVE').action = 'REMOVE_PALETTE'
    row.operator('nwo.edit_scenario_decal', text='', icon='TRIA_UP').action = 'PALETTE_UP'
    row.operator('nwo.edit_scenario_decal', text='', icon='TRIA_DOWN').action = 'PALETTE_DOWN'
    layout.operator('nwo.edit_scenario_decal', text='Add Decal at Cursor', icon='ADD').action = 'CREATE'
    layout.operator('nwo.edit_scenario_decal', text='Assign Palette to Selected', icon='LINKED').action = 'ASSIGN'
    row = layout.row(align=True)
    row.operator('nwo.edit_scenario_decal', text='Duplicate', icon='DUPLICATE').action = 'DUPLICATE'
    row.operator('nwo.edit_scenario_decal', text='Delete', icon='TRASH').action = 'DELETE'
    if sampler := pending_sampler(context):
        from textwrap import wrap
        for line in wrap(sampler.error, max(27, int(context.region.width / 7))):
            layout.label(text=line)
        if NWO_OT_RetryScenarioDecals.poll(context):
            layout.operator('nwo.retry_scenario_decals', icon='FILE_REFRESH')
    from . import decal_brush
    decal_brush.draw(layout, context)


class NWO_PT_ScenarioDecalInspector(bpy.types.Panel):
    bl_label = 'Decal'; bl_space_type = 'VIEW_3D'; bl_region_type = 'UI'; bl_category = workspaces.INSPECTOR_TAB

    @classmethod
    def poll(cls, context): return workspaces.mode(context.workspace) == 'DRESSING'

    def draw(self, context):
        layout = self.layout; ob = context.object; draft = draft_for(context.scene)
        if not ob or ROW not in ob: layout.label(text='Select a decal marker.'); return
        cat = decode(draft.layout); entry = next((r for r in cat.rows if r.uid == ob[ROW]), None)
        if entry is None: layout.label(text='This marker belongs to a different scenario.'); return
        palette = next((p.path for p in cat.palette if p.uid == entry.palette), '(missing palette)')
        layout.label(text=Path(palette).name, icon='SHADING_TEXTURE')
        layout.prop(ob, 'location'); layout.prop(ob, 'rotation_quaternion')
        row = layout.row(align=True); row.prop(ob, 'scale', index=0, text='X Scale'); row.prop(ob, 'scale', index=1, text='Y Scale')
        box = layout.box(); box.label(text='Manual BSPs')
        for i, name in enumerate(cat.bsps[:16]): box.prop(ob.nwo_decal, 'bsps', index=i, text=f'{i}: {Path(name).stem}')


classes = (NWO_DecalSettings, NWO_DecalPalette, NWO_DecalDraft, NWO_OT_EditScenarioDecal, NWO_OT_ScenarioDecalTag,
           NWO_OT_RetryScenarioDecals, NWO_UL_ScenarioDecals, NWO_PT_ScenarioDecalInspector)


def register():
    for cls in classes: bpy.utils.register_class(cls)
    bpy.types.Scene.nwo_decal_draft = bpy.props.PointerProperty(type=NWO_DecalDraft)
    bpy.types.Object.nwo_decal = bpy.props.PointerProperty(type=NWO_DecalSettings)
    from . import decal_brush
    decal_brush.register()


def unregister():
    from . import decal_brush
    decal_brush.unregister()
    del bpy.types.Object.nwo_decal; del bpy.types.Scene.nwo_decal_draft
    for cls in reversed(classes): bpy.utils.unregister_class(cls)
    _saved.clear(); decode.cache_clear()
