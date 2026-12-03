"""Player-start empties and a compact starting-profile inspector."""
from contextlib import contextmanager
from dataclasses import asdict, replace
from functools import lru_cache
from pathlib import Path
from uuid import uuid4
import bpy

from ...coordinate_system import CoordinateSystem
from ... import import_transform
from ...tags import scenario_players as tags
from ...tags.backend import read_only_tags
from ...tags.scenario import ScenarioDocument
from ...tags.scenario_markers import MARKER_PREFIX, folder_options
from . import mission, workspaces

COLLECTION = 'foundry_player_starts'
ROW = 'foundry_player_start'
SOURCE = 'foundry_player_start_source'
INDEX = 'foundry_player_start_index'
_saved = {}
_loading = False


def draft_for(scene):return getattr(scene, 'nwo_player_draft', None)


@lru_cache(maxsize=8)
def decode(text):return tags.decode(text)


@contextmanager
def loading():
    global _loading
    old, _loading = _loading, True
    try:yield
    finally:_loading = old


def changed(self=None, context=None, *, scene=None):
    if _loading:return
    from ..game_view_sapien_players import changed as notify
    notify(self, context, scene=scene)


def marker(row):
    return mission.tags.Row(row.uid, 'FLAG', 'Player Start', row.position, row.rotation)


def sample(context, ob, row):
    pose = mission.sample(ob, marker(row), context.scene)
    return replace(row, position=pose.position, rotation=pose.rotation,
                   insertion=ob.nwo.player_start_insertion_point,
                   flags=(row.flags & ~3) | int(ob.nwo.player_start_survival) | (int(ob.nwo.player_start_survival_elite) << 1))


def collect(context, draft):
    if not draft or not draft.collection:return None
    if context.scene.library or context.scene.override_library or draft.collection.users != 2:
        raise ValueError('Use a local scene with its own player-start collection.')
    cs = CoordinateSystem.from_scene(context.scene.nwo)
    if (cs.scale, cs.forward) != (draft.scale, draft.forward):raise ValueError('Restore the scene units and forward axis used to load player starts.')
    context.view_layer.update()
    before, layout = decode(draft.baseline), decode(draft.layout)
    objects = {}
    for ob in mission.marker_objects(draft.collection):
        uid = ob.get(ROW)
        if uid is None:continue
        if uid in objects:raise ValueError('Use Duplicate Player Start in the inspector, or undo the object duplication.')
        objects[uid] = ob
    if objects.keys() != {r.uid for r in layout.starts}:raise ValueError('Use Delete Player Start in the inspector, or undo the object deletion.')
    old = {r.uid: r for r in before.starts}
    starts = tuple(sample(context, objects[r.uid], replace(r, position=old[r.uid].position, rotation=old[r.uid].rotation) if r.uid in old else r) for r in layout.starts)
    profiles = tuple(tags.Profile(**{key: getattr(p, key) for key in tags.Profile.__dataclass_fields__}) for p in draft.profiles)
    after = tags.Catalog(before.revision, starts, profiles, layout.folders)
    result = tags.Edit(before, after);tags.validate(result, before)
    return result if (before.starts, before.profiles) != (after.starts, after.profiles) else None


def edit_for(context, path, root):
    draft = draft_for(context.scene)
    if not draft or not draft.collection or (draft.source, draft.tags_root) != (str(path), str(root)):return None
    current = collect(context, draft)
    after = current.after if current else decode(draft.baseline)
    before = _saved.get(draft.source) or decode(draft.baseline)
    return tags.Edit(before, after) if (before.starts, before.profiles) != (after.starts, after.profiles) else None


def live_edit(context, draft):
    base = _saved.get(draft.source) or decode(draft.baseline)
    return edit_for(context, draft.source, draft.tags_root) or tags.Edit(base, base)


def accept_saved(scene, saved):
    if saved is None:return lambda: None
    draft = draft_for(scene);previous = draft.revision, draft.baseline
    old = _saved.get(draft.source)
    draft.revision = saved.catalog.revision;draft.baseline = tags.encode(saved.catalog)
    _saved[draft.source] = saved.catalog
    changed(scene=scene)
    def rollback():
        draft.revision, draft.baseline = previous
        if old is None:_saved.pop(draft.source, None)
        else:_saved[draft.source] = old
        changed(scene=scene)
    return rollback


def protects(context, path, root, reload=False):
    draft = draft_for(context.scene)
    if not draft or not draft.collection or (not reload and (draft.source, draft.tags_root) == (str(path), str(root))):return False
    try:return edit_for(context, draft.source, draft.tags_root) is not None
    except (ValueError, RuntimeError):return True


def clear_editor(draft):
    collection = draft.collection;draft.collection = None
    if collection:
        for ob in tuple(mission.marker_objects(collection)):
            if ROW in ob and len(ob.users_collection) == 1 and not ob.library:bpy.data.objects.remove(ob, do_unlink=True)
        if not collection.objects and not collection.children and collection.users == 1:bpy.data.collections.remove(collection)
    draft.source = draft.tags_root = draft.revision = draft.baseline = draft.layout = ''
    with loading():draft.profiles.clear()


def reset(context, path, root, reload=False):
    draft = draft_for(context.scene)
    if draft and draft.collection and (reload or (draft.source, draft.tags_root) != (str(path), str(root))):clear_editor(draft)


def write_profiles(draft, profiles):
    with loading():
        draft.profiles.clear()
        for entry in profiles:
            row = draft.profiles.add()
            for key, val in asdict(entry).items():setattr(row, key, val)
    draft.profile_index = min(max(0, draft.profile_index), len(profiles)-1)


def make_object(context, collection, row, index, ob=None):
    if ob is None:
        ob = bpy.data.objects.new(f'Player Start {index+1}', None)
    else:
        for owner in tuple(ob.users_collection):owner.objects.unlink(ob)
    collection.objects.link(ob)
    ob[ROW], ob[SOURCE], ob[INDEX] = row.uid, collection[COLLECTION], index
    ob.empty_display_type = 'ARROWS';ob.empty_display_size = CoordinateSystem.from_scene(context.scene.nwo).distance(.3, world_units=True)
    ob.lock_scale = (True, True, True);ob.rotation_mode = 'ZYX'
    forward = CoordinateSystem.from_scene(context.scene.nwo).forward
    ob.lock_rotation = (forward.startswith('x'), forward.startswith('y'), False)
    ob.nwo.marker_type = MARKER_PREFIX+'player_start'
    ob.nwo.export_this = False
    ob.matrix_world = mission.matrix(marker(row), context.scene)
    with loading():
        ob.nwo.player_start_insertion_point = row.insertion
        ob.nwo.player_start_survival = bool(row.flags & 1)
        ob.nwo.player_start_survival_elite = bool(row.flags & 2)
    return ob


def load(context, path, root):
    cat = tags.read(path, root);draft = draft_for(context.scene)
    if draft.collection:clear_editor(draft)
    cs = CoordinateSystem.from_scene(context.scene.nwo)
    draft.source, draft.tags_root = str(path), str(root)
    draft.scale, draft.forward = cs.scale, cs.forward
    draft.revision = cat.revision;draft.baseline = draft.layout = tags.encode(cat)
    _saved.pop(draft.source, None)
    collection = bpy.data.collections.new('Player Starts - '+path.stem)
    collection[COLLECTION] = str(path);context.scene.collection.children.link(collection);draft.collection = collection
    # Provenance takes priority. Older imports can be reused only on an exact,
    # unambiguous pose/settings match; never claim unrelated scene markers.
    candidates = [ob for ob in context.scene.objects if ob.type == 'EMPTY' and not ob.library and not ob.override_library
                  and len(ob.users_collection) == 1 and len(ob.users_scene) == 1
                  and ob.nwo.marker_type == MARKER_PREFIX+'player_start' and ROW not in ob]
    for index, row in enumerate(cat.starts):
        matched = [ob for ob in candidates if ob.get(SOURCE) == str(path) and ob.get(INDEX) == index]
        if not matched:
            for ob in candidates:
                if ob.get(SOURCE):continue
                try:
                    if sample(context, ob, row) == row:matched.append(ob)
                except ValueError:pass
        ob = matched[0] if len(matched) == 1 else None
        # Preserve edits on identified imported objects when acquiring ownership.
        authored = sample(context, ob, row) if ob else row
        if ob:candidates.remove(ob)
        make_object(context, collection, authored, index, ob)
    write_profiles(draft, cat.profiles)
    context.view_layer.update();workspaces._visibility.clear();changed(context=context)


def selected(context):
    draft = draft_for(context.scene);ob = context.object
    if not draft or not draft.collection or not ob or ob.get(SOURCE) != draft.source or ob.get(ROW) is None:return None
    return next((r for r in decode(draft.layout).starts if r.uid == ob.get(ROW)), None)


def commit(context, after, uid=''):
    draft = draft_for(context.scene);before = _saved.get(draft.source) or decode(draft.baseline)
    with read_only_tags(), ScenarioDocument(draft.source, tags_root=draft.tags_root, game='reach', must_exist=True) as doc:
        tags.stage(doc, tags.Edit(before, after))
    objects = {ob[ROW]: ob for ob in mission.marker_objects(draft.collection) if ROW in ob}
    for key, ob in objects.items():
        if key not in {r.uid for r in after.starts}:bpy.data.objects.remove(ob, do_unlink=True)
    for i, row in enumerate(after.starts):
        ob = objects.get(row.uid)
        if ob is None:ob = make_object(context, draft.collection, row, i)
        ob[INDEX] = i
        if row.uid == uid:
            for old in context.selected_objects:old.select_set(False)
            ob.select_set(True);context.view_layer.objects.active = ob
    write_profiles(draft, after.profiles)
    draft.layout = tags.encode(after);workspaces._visibility.clear();changed(context=context)


class NWO_StartingProfile(bpy.types.PropertyGroup):
    uid: bpy.props.StringProperty()
    name: bpy.props.StringProperty(name='Name')
    health: bpy.props.FloatProperty(name='Health Damage', min=0, max=1, update=changed)
    shield: bpy.props.FloatProperty(name='Shield Damage', min=0, max=1, update=changed)
    primary: bpy.props.StringProperty(name='Primary Weapon', update=changed)
    secondary: bpy.props.StringProperty(name='Secondary Weapon', update=changed)
    equipment: bpy.props.StringProperty(name='Starting Equipment', update=changed)
    primary_loaded: bpy.props.IntProperty(name='Loaded', min=0, max=32767, update=changed)
    primary_total: bpy.props.IntProperty(name='Total', min=0, max=32767, update=changed)
    secondary_loaded: bpy.props.IntProperty(name='Loaded', min=0, max=32767, update=changed)
    secondary_total: bpy.props.IntProperty(name='Total', min=0, max=32767, update=changed)
    frag: bpy.props.IntProperty(name='Frag Grenades', min=0, max=127, update=changed)
    plasma: bpy.props.IntProperty(name='Plasma Grenades', min=0, max=127, update=changed)
    folder: bpy.props.IntProperty(default=-1)


class NWO_PlayerDraft(bpy.types.PropertyGroup):
    source: bpy.props.StringProperty()
    tags_root: bpy.props.StringProperty()
    revision: bpy.props.StringProperty()
    baseline: bpy.props.StringProperty()
    layout: bpy.props.StringProperty()
    scale: bpy.props.StringProperty()
    forward: bpy.props.StringProperty()
    collection: bpy.props.PointerProperty(type=bpy.types.Collection)
    profiles: bpy.props.CollectionProperty(type=NWO_StartingProfile)
    profile_index: bpy.props.IntProperty(default=0)


def active_definition(context, draft, kind):
    if kind == 'START':
        return selected(context)
    if 0 <= draft.profile_index < len(draft.profiles):
        return draft.profiles[draft.profile_index]


class NWO_OT_PlayerEditorFolder(bpy.types.Operator):
    bl_idname = 'nwo.player_editor_folder'
    bl_label = 'Choose Editor Folder'
    bl_options = {'UNDO'}
    bl_property = 'folder'

    kind: bpy.props.EnumProperty(items=(('START', 'Player Start', ''), ('PROFILE', 'Starting Profile', '')))

    def items(self, context):
        return folder_options(getattr(self, 'folders', ()))

    folder: bpy.props.EnumProperty(name='Editor Folder', items=items, options={'SKIP_SAVE'})

    def invoke(self, context, event):
        draft = draft_for(context.scene)
        entry = active_definition(context, draft, self.kind)
        if entry is None:
            return {'CANCELLED'}
        try:
            self.folders = tags.read(draft.source, draft.tags_root).folders
        except (OSError, RuntimeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        self.owner = draft.source, entry.uid
        context.window_manager.invoke_search_popup(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        draft = draft_for(context.scene)
        entry = active_definition(context, draft, self.kind)
        try:
            if entry is None or getattr(self, 'owner', None) != (draft.source, entry.uid):
                raise ValueError('Choose the editor folder again for the selected player definition.')
            current = collect(context, draft)
            after = current.after if current else decode(draft.baseline)
            field = 'starts' if self.kind == 'START' else 'profiles'
            rows = tuple(replace(r, folder=int(self.folder)) if r.uid == entry.uid else r for r in getattr(after, field))
            if current and after.folders is not None and after.folders != self.folders:
                previous = {r.uid: r.folder for r in (*current.before.starts, *current.before.profiles)}
                for other in (*after.starts, *after.profiles):
                    if other.uid != entry.uid and other.folder >= 0 and previous.get(other.uid) != other.folder and (
                            tags.folder_chain(after.folders, other.folder) != tags.folder_chain(self.folders, other.folder)):
                        raise ValueError('Another staged player folder changed on disk. Reassign that definition first.')
            commit(context, replace(after, folders=self.folders, **{field: rows}))
        except (OSError, RuntimeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


def draw_folder(layout, draft, entry, kind):
    folders = decode(draft.layout).folders
    label = 'No Editor Folder'
    if entry.folder >= 0:
        label = f'Folder {entry.folder}'
        if folders is not None:
            try:
                label = '/'.join(row[1] for _, row in tags.folder_chain(folders, entry.folder)) or label
            except ValueError:
                pass
    row = layout.row()
    row.operator_context = 'INVOKE_DEFAULT'
    row.operator('nwo.player_editor_folder', text=label, icon='FILE_FOLDER').kind = kind


class NWO_OT_EditPlayerDefinition(bpy.types.Operator):
    bl_idname = 'nwo.edit_player_definition'
    bl_label = 'Edit Player Definition'
    bl_options = {'REGISTER', 'UNDO'}
    kind: bpy.props.EnumProperty(items=(('START', 'Player Start', ''), ('PROFILE', 'Starting Profile', '')))
    action: bpy.props.EnumProperty(items=tuple((s, s.title(), '') for s in ('CREATE', 'DUPLICATE', 'RENAME', 'DELETE', 'UP', 'DOWN')))
    name: bpy.props.StringProperty(name='Name', maxlen=31)

    @classmethod
    def poll(cls, context):
        draft = draft_for(context.scene)
        return context.mode == 'OBJECT' and workspaces.mode(context.workspace) == 'MISSION' and draft and draft.collection

    def invoke(self, context, event):
        from .script_points import unique_name
        draft = draft_for(context.scene)
        if self.action == 'DELETE':return context.window_manager.invoke_confirm(self, event)
        if self.action in {'UP', 'DOWN'}:return self.execute(context)
        if self.kind == 'START':return self.execute(context)
        old = draft.profiles[draft.profile_index] if 0 <= draft.profile_index < len(draft.profiles) else None
        self.name = old.name if self.action == 'RENAME' and old else unique_name('profile', (r.name for r in draft.profiles))
        return context.window_manager.invoke_props_dialog(self)

    def draw(self, context):self.layout.prop(self, 'name')

    def execute(self, context):
        from .script_points import unique_name
        draft = draft_for(context.scene)
        try:
            current = collect(context, draft);after = current.after if current else decode(draft.baseline)
            rows = list(after.starts if self.kind == 'START' else after.profiles)
            old = selected(context) if self.kind == 'START' else (after.profiles[draft.profile_index] if 0 <= draft.profile_index < len(after.profiles) else None)
            if old:old = next(r for r in rows if r.uid == old.uid)
            if self.action != 'CREATE' and old is None:raise ValueError('Select a player start or starting profile.')
            uid = ''
            if self.action in {'UP', 'DOWN'}:
                if self.kind != 'PROFILE':
                    raise ValueError('Choose a starting profile to reorder.')
                index = rows.index(old)
                target = index + (1 if self.action == 'DOWN' else -1)
                if not 0 <= target < len(rows):
                    return {'CANCELLED'}
                rows.insert(target, rows.pop(index))
            elif self.action == 'DELETE':rows.remove(old)
            elif self.action == 'RENAME':
                if self.kind != 'PROFILE':raise ValueError('Player starts have no saved name; use the Outliner label.')
                rows[rows.index(old)] = replace(old, name=self.name)
            else:
                uid = uuid4().hex
                if self.kind == 'PROFILE':
                    name = self.name or unique_name('profile', (r.name for r in rows))
                    entry = replace(old, uid=uid, name=name) if self.action == 'DUPLICATE' else tags.Profile(uid, name)
                elif self.action == 'DUPLICATE':entry = replace(old, uid=uid)
                else:
                    cs = CoordinateSystem.from_scene(context.scene.nwo);axes = import_transform.rotation_matrix(context.scene.nwo).to_3x3()
                    position = tuple(tags.f32(v) for v in (axes.transposed() @ context.scene.cursor.location) * cs.to_world_scale)
                    entry = tags.Start(uid, position, (0., 0., 0.))
                rows.append(entry)
            after = replace(after, **{'starts' if self.kind == 'START' else 'profiles': tuple(rows)})
            commit(context, after, uid if self.kind == 'START' else '')
            if self.kind == 'PROFILE' and uid:draft.profile_index = len(rows)-1
            if self.action in {'UP', 'DOWN'}:draft.profile_index = target
        except (OSError, ValueError, RuntimeError) as exc:self.report({'ERROR'}, str(exc));return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_PlayerProfileTag(bpy.types.Operator):
    bl_idname = 'nwo.player_profile_tag'
    bl_label = 'Choose Starting Profile Tag'
    bl_options = {'UNDO'}
    field: bpy.props.EnumProperty(items=tuple((k, k.title(), '') for k in tags.REFERENCES))
    uid: bpy.props.StringProperty(options={'HIDDEN'})
    filepath: bpy.props.StringProperty(subtype='FILE_PATH')
    filter_glob: bpy.props.StringProperty(default='*.weapon;*.equipment', options={'HIDDEN'})
    def invoke(self, context, event):
        draft = draft_for(context.scene)
        if not 0 <= draft.profile_index < len(draft.profiles):return {'CANCELLED'}
        self.uid = draft.profiles[draft.profile_index].uid
        self.filepath = str(Path(draft.tags_root))+'\\'
        self.filter_glob = '*.'+tags.REFERENCES[self.field][1]
        context.window_manager.fileselect_add(self);return {'RUNNING_MODAL'}
    def execute(self, context):
        draft = draft_for(context.scene)
        try:
            row = next((r for r in draft.profiles if r.uid == self.uid), None)
            if row is None:raise ValueError('The starting profile changed while the tag browser was open.')
            name = tags.path(str(Path(self.filepath).relative_to(Path(draft.tags_root))), tags.REFERENCES[self.field][1])
            if not Path(self.filepath).is_file():raise ValueError('The selected tag is missing.')
            setattr(row, self.field, name)
        except (OSError, ValueError) as exc:self.report({'ERROR'}, str(exc));return {'CANCELLED'}
        return {'FINISHED'}


class NWO_UL_StartingProfiles(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        layout.label(text=item.name, icon='USER')


def live_sampler(context):
    from .ai_authoring import live_controller
    controller = live_controller(context)
    draft = draft_for(context.scene)
    if (controller and draft and draft.source
            and (controller.root / controller.source).resolve() == Path(draft.source).resolve()):
        return controller.players


class NWO_OT_RetryPlayerSync(bpy.types.Operator):
    bl_idname = 'nwo.retry_player_sync'
    bl_label = 'Retry Player Sync'
    bl_description = 'Apply the current Blender player starts and profiles to the running Sapien session'
    bl_options = {'INTERNAL'}

    @classmethod
    def poll(cls, context):
        from ...game.sapien_edit_status import Phase
        sampler = live_sampler(context)
        return bool(sampler and sampler.controller.future is None and sampler.error
                    and getattr(sampler.error, 'phase', Phase.PENDING) in {Phase.PENDING, Phase.CONFLICT})

    def execute(self, context):
        live_sampler(context).retry()
        return {'FINISHED'}


class NWO_OT_UseStartingProfile(bpy.types.Operator):
    bl_idname = 'nwo.use_starting_profile'
    bl_label = 'Use on Next Spawn'
    bl_description = 'Select this live profile for player respawns; does not respawn or change current equipment'

    @classmethod
    def poll(cls, context):
        from .ai_authoring import live_controller
        draft = draft_for(context.scene);controller = live_controller(context)
        return bool(controller and not controller.failed and controller.future is None and draft
                    and (controller.root/controller.source).resolve() == Path(draft.source).resolve()
                    and 0 <= draft.profile_index < len(draft.profiles) and 'players' in controller.state)

    def execute(self, context):
        from .ai_authoring import live_controller
        from ...game.reach_model import quote
        self.controller = live_controller(context)
        draft = draft_for(context.scene);profile = draft.profiles[draft.profile_index]
        loaded = self.controller.state['players'].current.profiles
        if not any(r.uid == profile.uid and r.name == profile.name for r in loaded):
            self.report({'ERROR'}, 'Wait for this profile to sync before selecting it for respawns.')
            return {'CANCELLED'}
        try:self.future = self.controller.session.submit(f'(player_set_profile {quote(profile.name)})')
        except (OSError, ValueError, RuntimeError) as exc:self.report({'ERROR'}, str(exc));return {'CANCELLED'}
        self.timer = context.window_manager.event_timer_add(.1, window=context.window)
        context.window_manager.modal_handler_add(self)
        return {'RUNNING_MODAL'}

    def modal(self, context, event):
        if not self.future.done():return {'PASS_THROUGH'}
        context.window_manager.event_timer_remove(self.timer)
        try:self.future.result()
        except (OSError, ValueError, RuntimeError) as exc:self.report({'ERROR'}, str(exc));return {'CANCELLED'}
        if not self.controller.closed:self.controller.players.restore()
        self.report({'INFO'}, 'Starting profile selected for the next player spawn.')
        return {'FINISHED'}


def actions(layout, kind, selected=True):
    row = layout.row(align=True);row.operator_context = 'INVOKE_DEFAULT'
    for action, icon in (('CREATE', 'ADD'), ('DUPLICATE', 'DUPLICATE'), ('RENAME', 'GREASEPENCIL'), ('DELETE', 'TRASH')):
        if kind == 'START' and action == 'RENAME':continue
        sub = row.row(align=True);sub.enabled = selected or action == 'CREATE'
        op = sub.operator('nwo.edit_player_definition', text='Add Player Start' if kind == 'START' and action == 'CREATE' else '', icon=icon)
        op.kind, op.action = kind, action


def draw_start(layout, context):
    row = selected(context)
    actions(layout, 'START', row is not None)
    if row is None:
        layout.label(text='Select a player start in the Outliner.');return
    ob = context.object
    layout.prop(ob, 'location');layout.prop(ob, 'rotation_euler')
    layout.prop(ob.nwo, 'player_start_insertion_point')
    layout.prop(ob.nwo, 'player_start_survival');layout.prop(ob.nwo, 'player_start_survival_elite')
    draw_folder(layout, draft_for(context.scene), row, 'START')


class NWO_PT_PlayerStarts(bpy.types.Panel):
    bl_label = 'Player Starts';bl_space_type = 'VIEW_3D';bl_region_type = 'UI';bl_category = workspaces.INSPECTOR_TAB
    @classmethod
    def poll(cls, context):return workspaces.mode(context.workspace) == 'MISSION'
    def draw(self, context):
        sampler = live_sampler(context)
        if sampler and sampler.error:
            self.layout.label(text=sampler.error, icon='ERROR')
            if NWO_OT_RetryPlayerSync.poll(context):
                self.layout.operator('nwo.retry_player_sync', icon='FILE_REFRESH')
        draw_start(self.layout, context)


class NWO_PT_StartingProfiles(bpy.types.Panel):
    bl_label = 'Starting Profiles';bl_space_type = 'VIEW_3D';bl_region_type = 'UI';bl_category = workspaces.INSPECTOR_TAB
    def draw(self, context):
        layout = self.layout;draft = draft_for(context.scene)
        if not draft.collection:layout.label(text='Load a mission scenario.');return
        layout.template_list('NWO_UL_StartingProfiles', '', draft, 'profiles', draft, 'profile_index', rows=3)
        active = 0 <= draft.profile_index < len(draft.profiles)
        actions(layout, 'PROFILE', active)
        if not active:return
        row = draft.profiles[draft.profile_index]
        order = layout.row(align=True)
        for action, label, icon, allowed in (('UP', 'Move Up', 'TRIA_UP', draft.profile_index > 0),
                                            ('DOWN', 'Move Down', 'TRIA_DOWN', draft.profile_index + 1 < len(draft.profiles))):
            button = order.row(align=True)
            button.enabled = allowed
            op = button.operator('nwo.edit_player_definition', text=label, icon=icon)
            op.kind, op.action = 'PROFILE', action
        draw_folder(layout, draft, row, 'PROFILE')
        col = layout.column(align=True);col.prop(row, 'health');col.prop(row, 'shield')
        for key in tags.REFERENCES:
            line = layout.row(align=True);line.prop(row, key)
            line.operator('nwo.player_profile_tag', text='', icon='FILE_FOLDER').field = key
            if key != 'equipment':
                line = layout.row(align=True);line.prop(row, key+'_loaded');line.prop(row, key+'_total')
        line = layout.row(align=True);line.prop(row, 'frag');line.prop(row, 'plasma')
        layout.operator('nwo.use_starting_profile', icon='PLAY')
        layout.label(text='Profiles apply when the game selects a loadout.')
    @classmethod
    def poll(cls, context):return workspaces.mode(context.workspace) == 'MISSION'


classes = (NWO_StartingProfile, NWO_PlayerDraft, NWO_OT_EditPlayerDefinition, NWO_OT_PlayerProfileTag, NWO_OT_PlayerEditorFolder,
           NWO_UL_StartingProfiles, NWO_OT_UseStartingProfile, NWO_OT_RetryPlayerSync,
           NWO_PT_PlayerStarts, NWO_PT_StartingProfiles)


def register():
    for cls in classes:bpy.utils.register_class(cls)
    bpy.types.Scene.nwo_player_draft = bpy.props.PointerProperty(type=NWO_PlayerDraft)


def unregister():
    del bpy.types.Scene.nwo_player_draft
    for cls in reversed(classes):bpy.utils.unregister_class(cls)
    _saved.clear();decode.cache_clear();folder_options.cache_clear()
