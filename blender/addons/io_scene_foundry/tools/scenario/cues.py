"""AI cue markers, task assignments and undoable Blender-owned drafts."""
from dataclasses import replace
from functools import lru_cache
from pathlib import Path
from uuid import uuid4
import json

import bpy
from bpy.app.handlers import persistent
from mathutils import Euler, Vector

from ...coordinate_system import CoordinateSystem
from ... import import_transform
from ...game.sapien_edit_status import Phase
from ...tags import scenario_cues as tags
from ...tags.scenario_markers import folder_chain, folder_options
from ...tags.scenario_object_edits import rotation_equal
from . import workspaces, navigation_edit

ROW='foundry_ai_cue'
COLLECTION='foundry_ai_cues'
FOLDER='foundry_ai_cue_folder'
EXCLUDE_CHILDREN = "don't distribute to children"
_saved={}
_loading=False

def draft_for(scene):return getattr(scene,'nwo_cue_draft',None)
@lru_cache(maxsize=8)
def decode(text):return tags.decode(text)
def key(scene,d):return scene.session_uid,d.source
def changed(self=None,context=None):
    if not _loading:
        from ..game_view_sapien_cues import changed as notify
        notify(self,context)

def renamed(self,context):
    ob=self.id_data
    if isinstance(ob,bpy.types.Object) and ROW in ob and self.cue_name:ob.name=self.cue_name
    changed(self,context)

def objective_editor(scene):
    objectives = getattr(scene, 'nwo_objective_draft', None)
    cues = draft_for(scene)
    if objectives and objectives.baseline and cues and (objectives.source, objectives.tags_root) == (cues.source, cues.tags_root):
        return objectives


def available(context, base, *, object_weapons=True):
    draft = objective_editor(context.scene)
    if draft:
        # The cue picker only needs current task names, even on a large map.
        base = replace(base, tasks=tuple((o.name, t.tag_name) for o in draft.objectives if not o.deleted
                                         for t in o.tasks if not t.deleted))
    ai = getattr(context.scene, 'nwo_ai_authoring', None)
    cues = draft_for(context.scene)
    if ai and ai.data and cues and (ai.source, ai.root) == (cues.source, cues.tags_root):
        from . import ai_authoring
        palettes = ai_authoring.data(context)['palettes']
        def choices_for(kind, saved):
            names = tags.palette_names(palettes[kind], kind, saved)
            return saved + tuple(dict.fromkeys(name for name in names if name and name not in saved))
        base = replace(base, characters=choices_for('character', base.characters), weapons=choices_for('weapon', base.weapons))
    if object_weapons and cues and cues.baseline:
        base = with_placement_weapons(context.scene, cues, base)
    return base


def with_placement_weapons(scene, draft, catalog):
    from .object_edits import placed_loadout_tags
    paths = placed_loadout_tags(scene, draft.source, draft.tags_root, 'weapon')
    extra = sorted(set(tags.palette_names(paths, 'weapon', catalog.weapons)).difference(catalog.weapons))
    return replace(catalog, weapons=(*catalog.weapons, *extra)) if extra else catalog


@lru_cache(maxsize=8)
def target_slots(encoded):
    slots = {}
    for oi, (oid, tasks) in enumerate(json.loads(encoded)):
        for ti, tid in enumerate(tasks):
            key = json.dumps((oid, tid))
            slots[key] = None if key in slots else (oi, ti)
    return slots


def target_name(draft, key):
    if draft and draft.target_ids:
        slot = target_slots(draft.target_ids).get(key)
        if slot is not None:
            oi, ti = slot
            if oi < len(draft.objectives):
                obj = draft.objectives[oi]
                if not obj.deleted and ti < len(obj.tasks) and not obj.tasks[ti].deleted:
                    return obj.name, obj.tasks[ti].tag_name


def chosen_target(draft, pair):
    if draft is None:
        return ''
    from .objective_draft import target_table
    table = target_table(draft)
    matches = [table.identity(oi, ti) for oi, (obj, tasks) in enumerate(table.names) if obj == pair[0]
               for ti, task in enumerate(tasks) if task == pair[1]]
    if len(matches) != 1 or matches[0] is None:
        raise ValueError('Choose a uniquely named objective and task.')
    if not draft.target_ids:
        return ''
    key = json.dumps(matches[0])
    if target_name(draft, key) != pair:
        raise ValueError('The task identity is ambiguous. Reload the objective editor.')
    return key


@lru_cache(maxsize=4)
def saved_target_keys(baseline, identities):
    keys = {}
    for objective, (oid, tids) in zip(json.loads(baseline), json.loads(identities)):
        for task, tid in zip(objective['tasks'], tids):
            pair = objective['name'], task['fields']['tag_name']
            keys[pair] = '' if pair in keys else json.dumps((oid, tid))
    return keys


def displayed_task(draft, link):
    pair = link.objective, link.task
    key = link.target
    if not key and draft and draft.pending and draft.base_target_ids:
        key = saved_target_keys(draft.baseline, draft.base_target_ids).get(pair)
    return target_name(draft, key) if key else pair


def objectives_changed(scene):
    from .. import game_view
    controller = getattr(game_view._live, 'sapien_sync', None)
    if controller and controller.view.scene == scene and objective_editor(scene):
        sampler = controller.cues
        if sampler.error or getattr(sampler.sent, 'resolved_tasks', ()):
            changed(context=None)


def palette_changed(context, source, root):
    from .. import game_view
    controller = getattr(game_view._live, 'sapien_sync', None)
    if controller is None or controller.view.scene != context.scene:
        return
    draft = draft_for(context.scene)
    if not draft or not draft.baseline or (Path(draft.source), Path(draft.tags_root)) != (Path(source), Path(root)):
        return
    sampler = controller.cues
    if sampler.error or sampler.sent and (sampler.sent.before.characters != sampler.sent.after.characters
                                          or sampler.sent.before.weapons != sampler.sent.after.weapons):
        changed(context=context)

def selected(context,d=None):
    d=d or draft_for(context.scene);ob=context.object
    return ob if d and d.collection and ob and ob.name in d.collection.all_objects and ROW in ob else None

def with_folder_table(context, draft, catalog):
    if catalog.folder_parents is not None:
        return catalog
    # Older .blend files recorded only the folder names. Read the hierarchy
    # from the same historical tag version as the Blender draft.
    from .ai_frame_preview import frame_document
    with frame_document(context.scene, Path(draft.source), Path(draft.tags_root)) as document:
        table = tags.editor_folder_table(document)
    if tuple(name for _, name in table) != catalog.folders:
        raise ValueError('The scenario editor folders changed. Reload AI Placements.')
    return replace(catalog, folder_parents=tuple(parent for parent, _ in table))

def load_frame_table(draft, required_slot=-1):
    catalog = decode(draft.baseline)
    if catalog.frames is None or required_slot >= len(catalog.frames):
        from .ai_frame_preview import frame_document
        with frame_document(draft.id_data, Path(draft.source), Path(draft.tags_root)) as doc:
            current = tags.catalog(doc, template_names=catalog.templates)
        if current.revision != catalog.revision:
            raise ValueError('The saved AI cues changed. Reload AI Placements to resolve the reference frames.')
        if catalog.frames and current.frames[:len(catalog.frames)] != catalog.frames:
            raise ValueError('The saved object-node reference frames changed. Reload AI Placements.')
        catalog = replace(catalog, frames=current.frames)
        draft.baseline = tags.encode(catalog)
        owner = key(draft.id_data, draft)
        saved = _saved.get(owner)
        if saved and saved.revision == catalog.revision and (not saved.frames or current.frames[:len(saved.frames)] == saved.frames):
            _saved[owner] = replace(saved, frames=current.frames)
    return catalog

def snapshot(context,d,*,resolved=None):
    from . import cue_frames
    base=decode(d.baseline);cs=CoordinateSystem.from_scene(context.scene.nwo)
    if (cs.scale,cs.forward)!=(d.scale,d.forward):raise ValueError('Restore the scene units and forward axis used to load AI cues.')
    if context.scene.library or context.scene.override_library or not d.collection or d.collection.users!=2:raise ValueError('Use a local scene with its own AI cue collection.')
    axes=import_transform.rotation_matrix(context.scene.nwo).to_3x3();rows=[]
    old={c.uid:c for c in base.rows}
    saved_slots = {identity: i for i, identity in reversed(tuple(enumerate(base.frames or ())))}
    objectives = objective_editor(context.scene)
    for ob in d.collection.all_objects:
        if ROW not in ob:continue
        if ob.type!='EMPTY' or ob.library or ob.override_library or ob.constraints or ob.animation_data or len(ob.users_collection)!=1:raise ValueError('Use local cue empties without animation or constraints.')
        matrix = cue_frames.sample_matrix(d, ob)
        basis=matrix.to_3x3()
        if basis.determinant()<=0 or any(abs(c.length-1)>1e-4 for c in basis.col) or any(abs(basis.col[i].dot(basis.col[j]))>1e-4 for i,j in ((0,1),(0,2),(1,2))):raise ValueError('AI cues require unit scale without shear.')
        p=ob.nwo_cue;prior=old.get(ob[ROW]);rotation=axes.transposed()@basis@axes
        angles=rotation.to_euler('ZYX');facing=(angles.z,-angles.y);roll=angles.x
        position=tuple((axes.transposed()@matrix.translation)*cs.to_world_scale)
        if prior:
            if navigation_edit.same_position(position,prior.position):position=prior.position
            if rotation_equal((*facing, roll), (*prior.facing, prior.roll)):
                facing, roll = prior.facing, prior.roll
        links = []
        for link in p.tasks:
            pair = (link.objective, link.task)
            if link.target:
                pair = target_name(objectives, link.target)
                if pair is None:
                    raise ValueError(f'Restore or remove the missing task assignment on cue {p.cue_name}.')
                if resolved is not None:
                    resolved.add((ob[ROW], pair))
            links.append(pair)
        rows.append(tags.Cue(ob[ROW],p.kind,p.cue_name,position,facing,roll,cue_frames.tag_index(ob,saved_slots),p.bsp,p.folder,p.flag,tuple(links),p.settings))
    order={r.uid:i for i,r in enumerate(base.rows)}
    catalog = available(context, base, object_weapons=False)
    # Only visit placement markers on a snapshot when a cue actually uses a
    # weapon outside the saved and AI palettes. Idle frames skip this work.
    if any(kind == 'weapon' and name not in catalog.weapons and not name.startswith('#index:')
           for row in rows for kind, name in tags.filter_refs(row)):
        catalog = with_placement_weapons(context.scene, d, catalog)
    catalog = tags.working_palettes(base, catalog, rows)
    return replace(catalog,rows=tuple(sorted(rows,key=lambda r:(tuple(tags.BLOCKS).index(r.kind),order.get(r.uid,65536),r.uid))))

def live_edit(context,d):
    resolved = set()
    context.view_layer.update();before=_saved.get(key(context.scene,d),decode(d.baseline));after=snapshot(context,d,resolved=resolved)
    if after.folder_parents is None:
        old = {c.uid: c.folder for c in before.rows}
        if any(c.folder >= 0 and old.get(c.uid) != c.folder for c in after.rows):
            after = with_folder_table(context, d, after)
    if before.folder_parents is None and after.folder_parents is not None and before.folders == after.folders:
        before = replace(before, folder_parents=after.folder_parents)
    edit=tags.Edit(before,after,frozenset(resolved));tags.validate(edit,before,available=after);return edit

def edit_for(context,path,root):
    d=draft_for(context.scene)
    if not d or not d.baseline or (d.source,d.tags_root)!=(str(path),str(root)):return None
    e=live_edit(context,d);return e if tags.values(e.before)!=tags.values(e.after) else None

def accept_saved(scene,result):
    if result is None:return lambda:None
    d=draft_for(scene);previous=d.baseline;cached=_saved.get(key(scene,d));old_links={};old_settings={}
    for ob in d.collection.all_objects:
        c=next((c for c in result.catalog.rows if c.uid==ob.get(ROW)),None)
        if c:
            old_links[ob.name]=tuple((a.objective,a.task,a.target) for a in ob.nwo_cue.tasks)
            old_settings[ob.name]=ob.nwo_cue.settings
            assign(ob.nwo_cue,c.tasks)
            ob.nwo_cue.settings=c.settings
    d.baseline=tags.encode(result.catalog);_saved[key(scene,d)]=result.catalog
    def rollback():
        d.baseline=previous
        for name,links in old_links.items():
            if (ob:=bpy.data.objects.get(name)):assign(ob.nwo_cue,links);ob.nwo_cue.settings=old_settings[name]
        if cached is None:_saved.pop(key(scene,d),None)
        else:_saved[key(scene,d)]=cached
    return rollback

def assign(p,links):
    p.tasks.clear()
    for objective, task, *key in links:
        a = p.tasks.add()
        a.objective, a.task = objective, task
        a.target = key[0] if key else ''

def folder_collection(root, table, slot):
    parent = root
    for index, (_, name) in folder_chain(table, slot):
        child = next((c for c in parent.children if c.get(FOLDER) == index), None)
        if child is not None and (child.library or child.override_library or child.users != 1):
            raise ValueError('Use a local AI cue folder belonging only to this hierarchy.')
        if child is None:
            child = bpy.data.collections.new(name or f'Folder {index}')
            child[FOLDER] = index
            parent.children.link(child)
        parent = child
    return parent


def editable_marker(draft, marker):
    return (draft.collection and draft.collection.users == 2 and draft.id_data.is_editable
            and not draft.id_data.override_library and marker.is_editable and not marker.override_library
            and len(marker.users_scene) == 1 and len(marker.users_collection) == 1)


def prune_folders(root):
    def prune(parent):
        for child in tuple(parent.children):
            if FOLDER in child and child.is_editable and not child.override_library and child.users == 1:
                prune(child)
                if not child.objects and not child.children:
                    bpy.data.collections.remove(child)
    prune(root)


def marker_matrix(scene, position, rotation):
    axes = import_transform.rotation_matrix(scene.nwo).to_3x3()
    yaw, pitch, roll = rotation
    rot = Euler((roll, -pitch, yaw), 'ZYX').to_matrix()
    matrix = (axes @ rot @ axes.transposed()).to_4x4()
    matrix.translation = axes @ Vector(position) / CoordinateSystem.from_scene(scene.nwo).to_world_scale
    return matrix


def make(context,d,c):
    from . import cue_frames
    catalog = decode(d.baseline)
    table = with_folder_table(context, d, catalog).folder_table if c.folder >= 0 else ()
    try:
        collection = folder_collection(d.collection, table, c.folder)
    except ValueError:
        # Keep a marker with an invalid saved folder available for repair.
        collection = d.collection
    ob=bpy.data.objects.new(c.name,None);collection.objects.link(ob);ob[ROW]=c.uid
    ob.hide_render=True;ob.nwo.export_this=False;ob.lock_scale=(True,True,True);ob.rotation_mode='ZYX'
    ob.empty_display_type='ARROWS';ob.empty_display_size=CoordinateSystem.from_scene(context.scene.nwo).distance(.35,world_units=True)
    matrix = marker_matrix(context.scene, c.position, (*c.facing, c.roll))
    cue_frames.set_parent(ob, cue_frames.parent_for(d, c.frame), matrix)
    p=ob.nwo_cue
    cue_frames.set_index(ob, c.frame)
    for k in ('kind','bsp','folder','flag','settings'):setattr(p,k,getattr(c,k))
    p.cue_name=c.name;assign(p,c.tasks)
    return ob

def clear(d):
    from .cue_frames import HELPER
    parent=d.collection;d.collection=None
    if parent:
        if parent.users == 1 and parent.is_editable and not parent.override_library:
            def retire(node):
                for ob in tuple(node.objects):
                    if (ROW in ob or HELPER in ob) and len(ob.users_collection) == 1 and ob.is_editable and not ob.override_library:
                        bpy.data.objects.remove(ob, do_unlink=True)
                for child in node.children:
                    if FOLDER in child and child.users == 1 and child.is_editable and not child.override_library:
                        retire(child)
            retire(parent)
            prune_folders(parent)
            if not parent.objects and not parent.children:
                bpy.data.collections.remove(parent)
        elif parent.name in d.id_data.collection.children:
            d.id_data.collection.children.unlink(parent)
    d.baseline=d.source=d.tags_root=''

def protects(context,path,root,reload=False):
    d=draft_for(context.scene)
    if not d or not d.baseline or not reload and (d.source,d.tags_root)==(str(path),str(root)):return False
    try:return bool(edit_for(context,d.source,d.tags_root))
    except (ValueError,RuntimeError):return True

def reset(context,path,root,reload=False):
    d=draft_for(context.scene)
    if d and d.baseline and (reload or (d.source,d.tags_root)!=(str(path),str(root))):clear(d)

def load(context,path,root):
    global _loading
    d=draft_for(context.scene)
    if d.baseline and (d.source,d.tags_root)==(str(path),str(root)):
        from . import cue_frames
        cue_frames.upgrade(d)
        return
    cat=tags.read(path,root);_loading=True
    try:
        clear(d);d.source,d.tags_root=str(path),str(root);cs=CoordinateSystem.from_scene(context.scene.nwo);d.scale,d.forward=cs.scale,cs.forward
        d.baseline=tags.encode(cat);_saved.pop(key(context.scene,d),None)
        d.collection=bpy.data.collections.new('AI Cues');d.collection[COLLECTION]=True;context.scene.collection.children.link(d.collection)
        indices = tuple(sorted({c.frame for c in cat.rows if c.frame >= 0}))
        if indices:
            from . import cue_frames
            entries = cue_frames.bindings(d, indices)
            for index in indices:
                cue_frames.parent_for(d, index, entries)
        for c in cat.rows:make(context,d,c)
    finally:_loading=False
    workspaces._visibility.clear();changed(context=context)

class NWO_CueTask(bpy.types.PropertyGroup):
    objective:bpy.props.StringProperty(update=changed)
    task:bpy.props.StringProperty(update=changed)
    target:bpy.props.StringProperty(options={'HIDDEN'})

class NWO_Cue(bpy.types.PropertyGroup):
    cue_name:bpy.props.StringProperty(name='Name',update=renamed)
    kind:bpy.props.StringProperty()
    frame:bpy.props.IntProperty(default=-1)
    node_frame:bpy.props.StringProperty(options={'HIDDEN'})
    bsp:bpy.props.IntProperty(name='BSP',default=-1,min=-1,update=changed)
    folder:bpy.props.IntProperty(default=-1,update=changed)
    flag:bpy.props.BoolProperty(update=changed)
    tasks:bpy.props.CollectionProperty(type=NWO_CueTask)
    settings:bpy.props.StringProperty(default='{}',update=changed)

class NWO_CueDraft(bpy.types.PropertyGroup):
    source:bpy.props.StringProperty()
    tags_root:bpy.props.StringProperty()
    baseline:bpy.props.StringProperty()
    scale:bpy.props.StringProperty()
    forward:bpy.props.StringProperty()
    collection:bpy.props.PointerProperty(type=bpy.types.Collection)


class NWO_OT_CueFolder(bpy.types.Operator):
    bl_idname = 'nwo.cue_editor_folder'
    bl_label = 'Choose AI Cue Editor Folder'
    bl_description = 'Move the selected AI cues to a scenario editor folder'
    bl_options = {'UNDO'}
    bl_property = 'folder'

    def items(self, context):
        if hasattr(self, 'catalog'):
            return folder_options(self.catalog.folder_table)
        draft = draft_for(context.scene) if context else None
        return folder_options(decode(draft.baseline).folder_table if draft and draft.baseline else ())

    folder: bpy.props.EnumProperty(name='Editor Folder', items=items, options={'SKIP_SAVE'})

    def selection(self, context, draft):
        active = selected(context, draft)
        if active is None:
            raise ValueError('Select an AI cue in this scenario.')
        group = {active, *(ob for ob in context.selected_objects if ROW in ob and ob.name in draft.collection.all_objects)}
        markers = sorted(group, key=lambda ob: ob.session_uid)
        signature = (draft.source, draft.tags_root, draft.baseline, active.session_uid,
                     tuple((ob.session_uid, ob[ROW], ob.nwo_cue.folder) for ob in markers))
        return markers, signature

    def invoke(self, context, event):
        draft = draft_for(context.scene)
        ob = selected(context, draft)
        if ob is None:
            return {'CANCELLED'}
        try:
            self.catalog = with_folder_table(context, draft, decode(draft.baseline))
            _, self.owner = self.selection(context, draft)
        except (ValueError, OSError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        context.window_manager.invoke_search_popup(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        draft = draft_for(context.scene)
        ob = selected(context, draft)
        if ob is None:
            return {'CANCELLED'}
        try:
            markers, owner = self.selection(context, draft)
            if getattr(self, 'owner', owner) != owner:
                raise ValueError('The selected cues changed. Open their folder picker again.')
            catalog = getattr(self, 'catalog', decode(draft.baseline))
            slot = int(self.folder)
            folder_chain(catalog.folder_table, slot)
            moved = [marker for marker in markers if slot != marker.nwo_cue.folder]
            if not moved:
                return {'CANCELLED'}
            if not all(editable_marker(draft, marker) for marker in moved):
                raise ValueError('Choose an editable cue in this scene’s own AI cue collection.')
            target = folder_collection(draft.collection, catalog.folder_table, slot)
            for marker in moved:
                previous = marker.users_collection[0]
                if target != previous:
                    target.objects.link(marker)
                    previous.objects.unlink(marker)
                marker.nwo_cue.folder = slot
            if decode(draft.baseline).folder_parents is None:
                draft.baseline = tags.encode(catalog)
            prune_folders(draft.collection)
        except (ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}

class NWO_OT_CueEdit(bpy.types.Operator):
    bl_idname='nwo.cue_edit';bl_label='Edit AI Cue';bl_options={'UNDO','REGISTER'}
    action:bpy.props.StringProperty(default='ADD')
    kind:bpy.props.EnumProperty(items=(('QUICK','Template Cue','Use an AI globals template'),('FULL','Full Cue','Set the cue payload directly')))
    index:bpy.props.IntProperty()
    def execute(self,context):
        d=draft_for(context.scene);ob=selected(context,d)
        try:
            if not d or not d.collection:raise ValueError('Load Halo AI Placements first.')
            if ob and not editable_marker(d, ob):
                raise ValueError('Choose a local cue in this scene’s own AI cue collection.')
            if self.action=='DELETE':
                if not ob:raise ValueError('Select an AI cue.')
                bpy.data.objects.remove(ob,do_unlink=True);prune_folders(d.collection);changed(context=context);return {'FINISHED'}
            if self.action=='UNASSIGN':
                if not ob:raise ValueError('Select an AI cue.')
                ob.nwo_cue.tasks.remove(self.index);changed(context=context);return {'FINISHED'}
            e=live_edit(context,d)
            if self.action in {'ADD','DUPLICATE'}:
                if len(e.after.rows)>=256:raise ValueError('Reach supports at most 256 cues.')
                previous=next((c for c in e.after.rows if c.uid==ob.get(ROW)),None) if ob else None
                if self.action=='DUPLICATE' and previous is None:raise ValueError('Select a cue to duplicate.')
                base=(previous.name+'_copy') if self.action=='DUPLICATE' else 'cue';names={c.name.casefold() for c in e.after.rows};name=base;i=1
                while name.casefold() in names:name=f'{base}_{i}';i+=1
                c=replace(previous,uid=uuid4().hex,name=name) if self.action=='DUPLICATE' else tags.Cue(uuid4().hex,self.kind,name,settings=tags.default_settings(self.kind))
                if self.action=='ADD' and self.kind=='QUICK':
                    if not e.after.templates:raise ValueError('This project has no cue templates in its AI globals.')
                    settings=json.loads(c.settings)
                    if settings['template'] not in e.after.templates:settings['template']=e.after.templates[0]
                    c=replace(c,settings=tags.packed(settings))
                previous_links = (tuple((a.objective, a.task, a.target) for a in ob.nwo_cue.tasks)
                                  if self.action == 'DUPLICATE' else ())
                ob=make(context,d,c)
                if previous_links:
                    assign(ob.nwo_cue, previous_links)
                if self.action=='ADD':ob.location=context.scene.cursor.location
                for o in context.selected_objects:o.select_set(False)
                ob.select_set(True);context.view_layer.objects.active=ob
            elif not ob:raise ValueError('Select an AI cue.')
            elif self.action=='TASK':
                pair=e.after.tasks[self.index]
                objectives = objective_editor(context.scene)
                links = [displayed_task(objectives, link) for link in ob.nwo_cue.tasks]
                if pair in links:
                    ob.nwo_cue.tasks.remove(links.index(pair))
                else:
                    if len(links)>=16:raise ValueError('A cue supports at most 16 task assignments.')
                    key = chosen_target(objectives, pair)
                    link = ob.nwo_cue.tasks.add()
                    link.objective, link.task = pair
                    link.target = key
            changed(context=context);return {'FINISHED'}
        except (ValueError,IndexError) as exc:self.report({'ERROR'},str(exc));return {'CANCELLED'}

@lru_cache(maxsize=16)
def choices(names):return [(str(i),name,'') for i,name in enumerate(names)]
def assignment_items(self,context):
    if hasattr(self, 'opened_items'):
        return self.opened_items
    d=draft_for(context.scene)
    if not d or not d.baseline:return []
    cat=available(context,decode(d.baseline),object_weapons=self.target=='WEAPON')
    names=tuple(' / '.join(p) for p in cat.tasks) if self.target=='TASK' else ('Any',*(cat.characters if self.target=='CHARACTER' else cat.weapons))
    return choices(names)


def filter_settings(cue, field, name, *, toggle=False):
    data = json.loads(cue.settings)
    if cue.kind == 'QUICK':
        data[field] = name
    else:
        rows = data['distribution'][field + 's']
        if not name:
            rows.clear()
        elif any(row[field] == name for row in rows):
            if toggle:
                rows[:] = [row for row in rows if row[field] != name]
        elif len(rows) < 8:
            rows.append({field: name, **({'flags': []} if field == 'character' else {})})
        else:
            raise ValueError('A cue supports at most eight filters of each type.')
    return tags.packed(data)


def palette_target(context, owner, marker):
    draft = draft_for(context.scene)
    ai = context.scene.nwo_ai_authoring
    ob = selected(context, draft)
    if (not ob or not editable_marker(draft, ob) or ob[ROW] != owner or str(ob.session_uid) != marker
            or (draft.source, draft.tags_root) != (ai.source, ai.root)):
        raise ValueError('Select the original cue in its AI Placements scenario.')
    return ob.nwo_cue


class NWO_OT_CueAssignment(bpy.types.Operator):
    bl_idname='nwo.cue_assignment';bl_label='Assign Cue';bl_options={'UNDO'};bl_property='choice'
    target:bpy.props.StringProperty(default='TASK')
    choice:bpy.props.EnumProperty(items=assignment_items)
    def selection(self, context, d, ob):
        objectives = objective_editor(context.scene) if self.target == 'TASK' else None
        return d.source, d.tags_root, ob.session_uid, ob[ROW], objectives.target_ids if objectives else ''

    def invoke(self,context,event):
        d = draft_for(context.scene)
        ob = selected(context,d)
        if ob is None or not editable_marker(d, ob):
            return {'CANCELLED'}
        self.opened_items = assignment_items(self, context)
        self.owner = self.selection(context, d, ob)
        context.window_manager.invoke_search_popup(self)
        return {'RUNNING_MODAL'}
    def execute(self,context):
        ob=selected(context);d=draft_for(context.scene)
        if not ob or not editable_marker(d, ob):return {'CANCELLED'}
        if hasattr(self, 'opened_items'):
            original = self.opened_items
            del self.opened_items
            if (self.owner != self.selection(context, d, ob) or
                    original != assignment_items(self, context)):
                self.report({'ERROR'}, 'The cue or its available assignments changed. Open the picker again.')
                return {'CANCELLED'}
        if self.target=='TASK':return bpy.ops.nwo.cue_edit(action='TASK',index=int(self.choice))
        cat=available(context,decode(d.baseline),object_weapons=self.target=='WEAPON');names=cat.characters if self.target=='CHARACTER' else cat.weapons
        field=self.target.lower();index=int(self.choice)-1
        if not -1 <= index < len(names):
            self.report({'ERROR'}, 'The selected palette entry changed. Open the picker again.')
            return {'CANCELLED'}
        name=names[index] if index>=0 else ''
        try:
            ob.nwo_cue.settings = filter_settings(ob.nwo_cue, field, name, toggle=True)
        except ValueError as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}

class NWO_OT_CueFilterEdit(bpy.types.Operator):
    bl_idname = 'nwo.cue_filter_edit'
    bl_label = 'Edit Cue Distribution Filter'
    bl_options = {'UNDO'}

    action: bpy.props.EnumProperty(items=(
        ('REMOVE', 'Remove Filter', 'Remove this distribution filter from the cue'),
        ('CHILDREN', 'Include Children', 'Also distribute this cue to characters derived from this character tag'),
    ))
    field: bpy.props.EnumProperty(items=(('character', 'Character', ''), ('weapon', 'Weapon', '')))
    cue_uid: bpy.props.StringProperty(options={'SKIP_SAVE'})
    entry: bpy.props.StringProperty(options={'SKIP_SAVE'})
    index: bpy.props.IntProperty(min=0)

    @classmethod
    def description(cls, context, properties):
        if properties.action == 'CHILDREN':
            return 'Include or exclude characters derived from this character tag'
        return 'Remove this distribution filter from the cue'

    def execute(self, context):
        draft = draft_for(context.scene)
        ob = selected(context, draft)
        if ob is None or ob.get(ROW) != self.cue_uid or not editable_marker(draft, ob):
            return {'CANCELLED'}
        cue = ob.nwo_cue
        data = json.loads(cue.settings)
        if cue.kind == 'QUICK':
            if self.action != 'REMOVE' or data[self.field] != self.entry:
                return {'CANCELLED'}
            data[self.field] = ''
        else:
            entries = data['distribution'][self.field + 's']
            if self.index >= len(entries) or entries[self.index][self.field] != self.entry:
                return {'CANCELLED'}
            if self.action == 'REMOVE':
                del entries[self.index]
            elif self.field == 'character':
                flags = entries[self.index]['flags']
                if EXCLUDE_CHILDREN in flags:
                    flags.remove(EXCLUDE_CHILDREN)
                else:
                    flags.append(EXCLUDE_CHILDREN)
            else:
                return {'CANCELLED'}
        cue.settings = tags.packed(data)
        return {'FINISHED'}


def template_items(self,context):
    d=draft_for(context.scene);return [(s,s,'') for s in decode(d.baseline).templates] if d and d.baseline else []

class NWO_OT_CueSettings(bpy.types.Operator):
    bl_idname='nwo.cue_settings';bl_label='Cue Behaviour';bl_options={'UNDO','REGISTER'}
    section: bpy.props.EnumProperty(items=(('ALL', 'Cue Settings', ''), ('BEHAVIOUR', 'Behaviour', ''),
                                           ('DISTRIBUTION', 'Distribution Limits', '')), default='ALL', options={'SKIP_SAVE','HIDDEN'})
    template:bpy.props.EnumProperty(name='Template',items=template_items)
    payload:bpy.props.EnumProperty(name='Behaviour',items=[(s,s.title(),'') for s in tags.PAYLOADS])
    text:bpy.props.StringProperty(name='Stimulus / Script / Sync Group')
    radius:bpy.props.FloatProperty(name='Firing Point Radius',default=2,min=.01)
    cooldown:bpy.props.FloatProperty(name='Cooldown',min=0)
    preference:bpy.props.EnumProperty(name='Preference',items=[(s,s.title(),'') for s in ('low','high','total')])
    limit_radius:bpy.props.BoolProperty(name='Limit Distribution Radius')
    distribution_radius:bpy.props.FloatProperty(name='Distribution Radius',default=10,min=0)
    travel:bpy.props.IntProperty(name='Travel Time (Ticks)',min=0,max=32767)
    limit_chance:bpy.props.BoolProperty(name='Limit Probability')
    chance:bpy.props.FloatProperty(name='Chance per Second',min=0,max=1,default=1)
    def invoke(self,context,event):
        ob=selected(context)
        if not ob or not editable_marker(draft_for(context.scene), ob):return {'CANCELLED'}
        self.original = (context.scene.session_uid, ob.session_uid, ob[ROW], ob.nwo_cue.settings)
        data=json.loads(ob.nwo_cue.settings)
        if ob.nwo_cue.kind=='QUICK':
            if data['template'] in decode(draft_for(context.scene).baseline).templates:self.template=data['template']
        else:
            self.payload=next((k for k,v in data['payload'].items() if v),'stimulus');r=next(iter(data['payload'][self.payload]),{})
            self.text=r.get('stimulus type',r.get('script function name',r.get('sync action group name','')));self.radius=r.get('radius',2);self.cooldown=r.get('cooldown',0);self.preference=r.get('preference','low')
            dist=data['distribution'];self.limit_radius=bool(dist['radius']);self.limit_chance=bool(dist['probability'])
            if self.limit_radius:self.distribution_radius=dist['radius'][0]['radius'];self.travel=dist['radius'][0]['travel time (ticks)']
            if self.limit_chance:self.chance=dist['probability'][0]['chance per second']
        return context.window_manager.invoke_props_dialog(self,width=430, title='Distribution Limits' if self.section == 'DISTRIBUTION' else 'Cue Behaviour')
    def draw(self,context):
        l=self.layout;ob=selected(context)
        if not ob:return
        if ob.nwo_cue.kind=='QUICK':l.prop(self,'template');return
        if self.section != 'DISTRIBUTION':
            l.prop(self,'payload')
            if self.payload=='firing points':l.prop(self,'radius')
            elif self.payload=='combat cue':l.prop(self,'preference')
            else:l.prop(self,'text')
            if self.payload=='combat sync action':l.prop(self,'cooldown')
        if self.section == 'BEHAVIOUR':
            return
        l.prop(self,'limit_radius')
        if self.limit_radius:l.prop(self,'distribution_radius');l.prop(self,'travel')
        l.prop(self,'limit_chance')
        if self.limit_chance:l.prop(self,'chance')
    def execute(self,context):
        ob=selected(context)
        if not ob or not editable_marker(draft_for(context.scene), ob):return {'CANCELLED'}
        current = (context.scene.session_uid, ob.session_uid, ob[ROW], ob.nwo_cue.settings)
        if getattr(self, 'original', current) != current:
            self.report({'WARNING'}, 'The selected cue or its settings changed. Open the editor again.')
            return {'CANCELLED'}
        try:
            data=json.loads(ob.nwo_cue.settings)
            if ob.nwo_cue.kind=='QUICK':
                if self.section == 'DISTRIBUTION':
                    return {'CANCELLED'}
                data['template']=self.template
            elif self.section != 'DISTRIBUTION':
                old=data['payload'].get(self.payload);data['payload']=json.loads(tags.default_settings('FULL',self.payload))['payload']
                if old:data['payload'][self.payload]=old
                r=data['payload'][self.payload][0]
                if self.payload=='firing points':r['radius']=self.radius
                elif self.payload=='combat cue':r['preference']=self.preference
                else:
                    if not self.text.strip():raise ValueError('Enter the stimulus, script function or sync group name.')
                    r[{'stimulus':'stimulus type','script':'script function name','combat sync action':'sync action group name'}[self.payload]]=self.text.strip()
                if self.payload=='combat sync action':r['cooldown']=self.cooldown
            if ob.nwo_cue.kind == 'FULL' and self.section != 'BEHAVIOUR':
                dist = data['distribution']
                for key, enabled, changes in (
                    ('radius', self.limit_radius, {'radius': self.distribution_radius, 'travel time (ticks)': self.travel}),
                    ('probability', self.limit_chance, {'chance per second': self.chance}),
                ):
                    if enabled:
                        if not dist[key]:
                            dist[key].append({})
                        dist[key][0].update(changes)
                    else:
                        dist[key] = []
            ob.nwo_cue.settings=tags.packed(data);changed(context=context);return {'FINISHED'}
        except ValueError as exc:self.report({'ERROR'},str(exc));return {'CANCELLED'}

def draw_tasks(layout, cue, context):
    layout.operator('nwo.cue_assignment', text='Assign Objective Task…', icon='VIEWZOOM').target = 'TASK'
    objectives = objective_editor(context.scene)
    for i, assignment in enumerate(cue.tasks):
        row = layout.row(align=True)
        label = displayed_task(objectives, assignment)
        row.label(text=' / '.join(label) if label else f'{assignment.task} (missing)')
        op = row.operator('nwo.cue_edit', text='', icon='X')
        op.action, op.index = 'UNASSIGN', i


def inspector(layout,context):
    from .cue_frames import NODE_NAME
    ob=selected(context)
    if not ob:layout.label(text='Select an AI cue in the Outliner.');return
    p=ob.nwo_cue
    name = layout.row()
    name.prop(p, 'cue_name')
    layout.label(text='Template Cue' if p.kind=='QUICK' else 'Full Cue')
    catalog = decode(draft_for(context.scene).baseline)
    label = next((name for slot, name, _ in folder_options(catalog.folder_table) if slot == str(p.folder)), f'Folder {p.folder}')
    layout.operator('nwo.cue_editor_folder', text=label, icon='FILE_FOLDER')
    row = layout.row(align=True)
    label = ob.parent.name if p.frame >= 0 and ob.parent else 'Set Reference Frame'
    if p.frame >= 0 and ob.parent and ob.parent.get(NODE_NAME):
        label = f'{label} / {ob.parent[NODE_NAME]}'
    row.operator('nwo.cue_reference_frame', text=label, icon='CON_CHILDOF')
    row.operator('nwo.cue_reference_frame', text='Object Node…', icon='BONE_DATA').create = True
    if p.frame >= 0 and (not ob.parent or abs(ob.parent.matrix_world.to_3x3().determinant()) < 1e-12):
        layout.label(text='Anchor unavailable. The cue retains its local pose.', icon='INFO')
    layout.prop(p,'flag',text="Do Not Distribute to Children" if p.kind=='QUICK' else 'Not Initially Placed')
    data=json.loads(p.settings);layout.label(text=data['template'] if p.kind=='QUICK' else ', '.join(k.title() for k,v in data['payload'].items() if v))
    row = layout.row(align=True)
    row.operator('nwo.cue_settings',text='Edit Behaviour…').section = 'BEHAVIOUR'
    if p.kind == 'FULL':
        row.operator('nwo.cue_settings',text='Distribution Limits…').section = 'DISTRIBUTION'
    ai = getattr(context.scene, 'nwo_ai_authoring', None)
    draft = draft_for(context.scene)
    for field in ('character', 'weapon'):
        row=layout.row(align=True)
        row.operator('nwo.cue_assignment',text=field.title()+' Filter…').target=field.upper()
        if ai and ai.data and (ai.source, ai.root) == (draft.source, draft.tags_root):
            op = row.operator('nwo.ai_palette_add', text='', icon='FILE_FOLDER')
            op.kind, op.target_key, op.target_field, op.marker_id = field, ob[ROW], 'cue_filter', str(ob.session_uid)
    for field in ('character', 'weapon'):
        if p.kind == 'QUICK':
            entries = [{field: data[field]}] if data[field] else []
        else:
            entries = data['distribution'][field + 's']
        for i, entry in enumerate(entries):
            name = entry[field]
            row = layout.row(align=True)
            row.label(text=f'{field.title()}: {name.rsplit("/", 1)[-1] or "Any"}')
            if p.kind == 'FULL' and field == 'character':
                include = EXCLUDE_CHILDREN not in entry['flags']
                op = row.operator('nwo.cue_filter_edit', text='Include Children', depress=include)
                op.action, op.field = 'CHILDREN', field
                op.cue_uid, op.index, op.entry = ob[ROW], i, name
            op = row.operator('nwo.cue_filter_edit', text='', icon='X')
            op.action, op.field = 'REMOVE', field
            op.cue_uid, op.index, op.entry = ob[ROW], i, name
    draw_tasks(layout, p, context)
    row=layout.row(align=True)
    for action in ('DUPLICATE','DELETE'):row.operator('nwo.cue_edit',text=action.title()).action=action
    from . import cue_preview
    cue_preview.draw(layout,context)

class NWO_OT_RetryCueSync(bpy.types.Operator):
    bl_idname = 'nwo.retry_cue_sync'
    bl_label = 'Retry Cue Sync'
    bl_description = 'Apply the current Blender cue draft to Sapien again'
    bl_options = {'INTERNAL'}

    @classmethod
    def poll(cls, context):
        from .ai_authoring import live_controller
        controller = live_controller(context)
        if controller is None or controller.authoring_busy:
            return False
        result = controller.readiness.features.get('cues')
        return bool(result and result.phase in {Phase.PENDING, Phase.CONFLICT})

    def execute(self, context):
        from .ai_authoring import live_controller
        live_controller(context).cues.restore()
        return {'FINISHED'}


def draw_actions(layout,context):
    d=draft_for(context.scene)
    if not d or not d.baseline:return
    box=layout.box();box.label(text='AI Cues');row=box.row(align=True)
    for kind,label in (('QUICK','Template Cue'),('FULL','Full Cue')):row.operator('nwo.cue_edit',text=label,icon='ADD').kind=kind
    if NWO_OT_RetryCueSync.poll(context):
        box.operator('nwo.retry_cue_sync', icon='FILE_REFRESH')

class NWO_PT_Cues(bpy.types.Panel):
    bl_label='AI Cue';bl_idname='NWO_PT_ai_cues';bl_space_type='VIEW_3D';bl_region_type='UI';bl_category=workspaces.INSPECTOR_TAB
    @classmethod
    def poll(cls,context):return workspaces.mode(context.workspace)=='PLACEMENTS' and selected(context) is not None
    def draw(self,context):
        d=draft_for(context.scene);l=self.layout
        if not d or not d.baseline:l.label(text='Load an AI Placements scenario.');return
        inspector(l,context)

class NWO_PT_CueProperties(bpy.types.Panel):
    bl_label='AI Cue';bl_idname='NWO_PT_cue_properties';bl_space_type='PROPERTIES';bl_region_type='WINDOW';bl_context='object'
    @classmethod
    def poll(cls,context):return selected(context) is not None
    def draw(self,context):inspector(self.layout,context)

def clear_cache():
    _saved.clear()
    decode.cache_clear()
    choices.cache_clear()
    saved_target_keys.cache_clear()
    target_slots.cache_clear()


@persistent
def after_load(_):
    clear_cache()
    from . import cue_frames
    for scene in bpy.data.scenes:
        draft = draft_for(scene)
        try:
            cue_frames.upgrade(draft)
            cue_frames.restore(draft)
        except (ImportError, OSError, RuntimeError, ValueError):
            continue
classes=(NWO_CueTask,NWO_Cue,NWO_CueDraft,NWO_OT_CueFolder,NWO_OT_CueEdit,NWO_OT_CueAssignment,NWO_OT_CueFilterEdit,NWO_OT_CueSettings,
         NWO_OT_RetryCueSync,NWO_PT_Cues,NWO_PT_CueProperties)
def register():
    from .cue_frames import NWO_OT_CueFrame
    for c in classes:bpy.utils.register_class(c)
    bpy.utils.register_class(NWO_OT_CueFrame)
    bpy.types.Scene.nwo_cue_draft=bpy.props.PointerProperty(type=NWO_CueDraft)
    bpy.types.Object.nwo_cue=bpy.props.PointerProperty(type=NWO_Cue)
    bpy.app.handlers.load_post.append(after_load)
    from . import cue_preview
    cue_preview.register()
def unregister():
    from .cue_frames import NWO_OT_CueFrame
    bpy.utils.unregister_class(NWO_OT_CueFrame)
    from . import cue_preview
    cue_preview.unregister()
    bpy.app.handlers.load_post.remove(after_load);clear_cache()
    del bpy.types.Scene.nwo_cue_draft;del bpy.types.Object.nwo_cue
    for c in reversed(classes):bpy.utils.unregister_class(c)
