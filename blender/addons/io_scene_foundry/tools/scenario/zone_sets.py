"""Zone-set list and membership inspector in Halo BSP & Clusters."""
from dataclasses import asdict, replace
from functools import lru_cache
from pathlib import Path
from textwrap import wrap
from uuid import uuid4
import bpy

from ...tags import scenario_zone_sets as tags
from . import workspaces, zone_build

_saved = {}
_loading = False


@lru_cache(maxsize=16)
def decode(text):return tags.decode(text)


def draft_for(scene):return getattr(scene, 'nwo_zone_set_draft', None)


def changed(self=None, context=None):
    if _loading:return
    from ..game_view_sapien_zone_sets import changed as notify
    notify(self, context)
    from ..game_view_sapien_triggers import changed as trigger_notify
    trigger_notify(self, context)


def transition_name(context, path, name, *, uid=''):
    draft = draft_for(context.scene)
    if not draft or not draft.baseline or Path(draft.source) != Path(path):return name
    b = tags.triggers.parse(name)
    if b.kind not in ('PREPARE', 'COMMIT'):return name
    if uid:
        target = next((row.name for row in draft.sets if row.uid == uid), None)
    else:
        edit = live_edit(context, draft)
        target = tags.renames(edit.before, edit.after).get(b.zone.casefold())
    if target:
        prefix = name[:name.index(':')+1]
        return prefix+target+(':'+b.suffix if ':' in name[len(prefix):] else '')
    return name


def preview_stamp(scene):
    d = draft_for(scene);row = selected(d) if d else None
    return (d.source, row.uid, row.bsps) if d and d.preview and row else ()


def preview_visible(scene, collection):
    d = draft_for(scene);row = selected(d) if d else None
    nwo = getattr(collection, 'nwo', None)
    if not d or not d.preview or not row or not nwo or nwo.type != 'region':return True
    names = decode(d.baseline).bsps
    if names.count(nwo.region) != 1:return True
    return bool(row.bsps & (1 << names.index(nwo.region)))


def key(scene, draft):return scene.session_uid, draft.source


def snapshot(draft):
    base = decode(draft.baseline)
    return replace(base, sets=tuple(tags.Zone(**{k: (getattr(r, k) & 0xffffffff if k in tags.FIELDS else getattr(r, k))
                                               for k in tags.Zone.__dataclass_fields__}) for r in draft.sets))


def authored_catalog(scene, path, root, reads):
    draft = draft_for(scene)
    if draft and draft.baseline and (draft.source, draft.tags_root) == (str(path), str(root)):
        return snapshot(draft)
    from ...tags.scenario_save_history import transaction
    with transaction(reads):
        return tags.read(path, root)


def live_edit(context, draft, *, before=None):
    if context.scene.library or context.scene.override_library:raise ValueError('Edit zone sets in a local scene.')
    before = before or _saved.get(key(context.scene, draft)) or decode(draft.baseline)
    after = snapshot(draft);existing = {r.uid for r in before.sets}
    after = replace(after, sets=tuple(replace(r, template='') if r.uid in existing else r for r in after.sets))
    return tags.Edit(before, after)


def edit_for(context, path, root):
    draft = draft_for(context.scene)
    if not draft or not draft.baseline or (draft.source, draft.tags_root) != (str(path), str(root)):return None
    edit = live_edit(context, draft)
    return edit if edit.before.sets != edit.after.sets else None


def accept_saved(scene, result):
    if result is None:return lambda: None
    draft = draft_for(scene);old = draft.baseline;cache = _saved.get(key(scene, draft))
    draft.baseline = tags.encode(result.catalog);_saved[key(scene, draft)] = result.catalog
    def rollback():
        draft.baseline = old
        if cache is None:_saved.pop(key(scene, draft), None)
        else:_saved[key(scene, draft)] = cache
    return rollback


def write(draft, cat):
    global _loading
    _loading = True
    try:
        draft.sets.clear()
        for entry in cat.sets:
            row = draft.sets.add()
            for k, v in asdict(entry).items():setattr(row, k, v-0x100000000 if k in tags.FIELDS and v >= 0x80000000 else v)
    finally:_loading = False
    changed()


def load(context, path, root, *, reload=False, discard=False):
    draft = draft_for(context.scene)
    same = (draft.source, draft.tags_root) == (str(path), str(root))
    if draft.baseline and same and not reload:return
    if draft.baseline and not discard and edit_for(context, draft.source, draft.tags_root):
        raise ValueError('Save the staged zone-set changes before reloading or opening another scenario.')
    cat = tags.read(path, root)
    draft.source, draft.tags_root, draft.baseline = str(path), str(root), tags.encode(cat)
    _saved[key(context.scene, draft)] = cat
    write(draft, cat);draft.index = 0


def selected(draft):return draft.sets[draft.index] if 0 <= draft.index < len(draft.sets) else None


def editing_in_sapien(context):
    from .. import game_view

    view = game_view._live
    return view is not None and view.scene == context.scene and game_view.sapien_session(view.session)


def previous_items(self, context):
    draft = draft_for(context.scene)
    items = [('NONE', 'None', '')]
    if draft:items.extend((r.uid, r.name, '') for r in draft.sets if r.uid != self.uid)
    # RNA retains enum string pointers between draw calls.
    previous_items.cache = items
    return items


def flag_get(bit):return lambda self: bool(self.flags & bit)
def flag_set(bit):return lambda self, value: setattr(self, 'flags', self.flags | bit if value else self.flags & ~bit)


class NWO_ZoneSet(bpy.types.PropertyGroup):
    uid: bpy.props.StringProperty()
    name: bpy.props.StringProperty(name='Name')
    # Signed storage preserves all 32 membership bits, including designer 31.
    bsps: bpy.props.IntProperty(default=0, update=changed)
    designs: bpy.props.IntProperty(default=0, update=changed)
    required: bpy.props.IntProperty(default=0, update=changed)
    forbidden: bpy.props.IntProperty(default=0, update=changed)
    cinematics: bpy.props.IntProperty(default=0, update=changed)
    flags: bpy.props.IntProperty(default=0, update=changed)
    previous: bpy.props.StringProperty(update=changed)
    template: bpy.props.StringProperty()
    previous_choice: bpy.props.EnumProperty(name='Previous Set', items=previous_items,
        get=lambda s: next((i for i, x in enumerate(previous_items(s, bpy.context)) if x[0] == s.previous), 0),
        set=lambda s, i: setattr(s, 'previous', previous_items(s, bpy.context)[i][0] if i else ''))
    debug_only: bpy.props.BoolProperty(name='Debug Purposes Only', get=flag_get(2), set=flag_set(2))
    next_level: bpy.props.BoolProperty(name='Begin Loading Next Level', get=flag_get(1), set=flag_set(1))


class NWO_ZoneSetDraft(bpy.types.PropertyGroup):
    source: bpy.props.StringProperty()
    tags_root: bpy.props.StringProperty()
    baseline: bpy.props.StringProperty()
    sets: bpy.props.CollectionProperty(type=NWO_ZoneSet)
    index: bpy.props.IntProperty(default=0)
    preview: bpy.props.BoolProperty(name='Preview Imported BSPs', description='Show only imported BSP collections belonging to the selected set, in this workspace')
    designer_filter: bpy.props.StringProperty(name='Find Designer Zone', options={'SKIP_SAVE'})


class NWO_UL_ZoneSets(bpy.types.UIList):
    def filter_items(self, context, data, property):
        rows = getattr(data, property)
        flags = bpy.types.UI_UL_list.filter_items_by_name(self.filter_name, self.bitflag_filter_item, rows, 'name') if self.filter_name else []
        return flags, []

    def draw_item(self, context, layout, data, item, icon, active_data, active_property, index):
        layout.label(text=item.name, icon='GROUP')
        from .. import game_view
        writer = getattr(getattr(game_view._live, 'sapien_sync', None), 'state', {}).get('zone_sets')
        if writer and Path(writer.document.system_path).resolve() == Path(data.source).resolve() and writer.active_uid == item.uid:
            layout.label(text='Active', icon='CHECKMARK')


class NWO_OT_ZoneSetEdit(bpy.types.Operator):
    bl_idname = 'nwo.zone_set_edit'
    bl_label = 'Edit Zone Set'
    bl_options = {'UNDO'}
    action: bpy.props.EnumProperty(items=tuple((s, s.title(), '') for s in ('CREATE', 'DUPLICATE', 'RENAME', 'DELETE')))
    name: bpy.props.StringProperty(name='Name', maxlen=127)

    @classmethod
    def poll(cls, context):
        d = draft_for(context.scene)
        return d and d.baseline and workspaces.mode(context.workspace) == 'BSP'

    def invoke(self, context, event):
        from .script_points import unique_name
        d = draft_for(context.scene);old = selected(d)
        if self.action == 'DELETE':return context.window_manager.invoke_confirm(self, event)
        self.name = old.name if self.action == 'RENAME' and old else unique_name((old.name if old else 'zone_set'), (r.name for r in d.sets))
        return context.window_manager.invoke_props_dialog(self)

    def draw(self, context):self.layout.prop(self, 'name')

    def execute(self, context):
        d = draft_for(context.scene);cat = snapshot(d);rows = list(cat.sets)
        old = rows[d.index] if 0 <= d.index < len(rows) else None
        try:
            if self.action != 'CREATE' and old is None:raise ValueError('Select a zone set.')
            if self.action == 'DELETE':rows.remove(old)
            elif self.action == 'RENAME':rows[d.index] = replace(old, name=self.name)
            else:
                uid = uuid4().hex
                if self.action == 'DUPLICATE':
                    base_ids = {r.uid for r in live_edit(context, d).before.sets}
                    entry = replace(old, uid=uid, name=self.name, template=old.uid if old.uid in base_ids else old.template)
                else:entry = tags.Zone(uid, self.name, bsps=old.bsps if old else (1 if cat.bsps else 0))
                rows.append(entry)
            after = replace(cat, sets=tuple(rows));edit = tags.Edit(live_edit(context, d).before, after)
            from . import designer_zones
            tags.validate(edit, edit.before, designer_names=designer_zones.names(context.scene, cat.designers))
            # Read-only preflight protects references before removing UI rows.
            from ...tags.backend import read_only_tags
            from ...tags.scenario import ScenarioDocument
            pending = None
            if self.action == 'DELETE':
                from . import trigger_volumes
                trigger_edit = trigger_volumes.live_edit(context, d.source)
                if trigger_edit is not None:
                    pending = trigger_edit.pending_changes()
            with read_only_tags(), ScenarioDocument(d.source, tags_root=d.tags_root, game='reach', must_exist=True) as doc:
                tags.stage(doc, edit, allow_unbuilt=True, designer_names=designer_zones.names(context.scene, cat.designers),
                           pending_triggers=pending)
            if self.action == 'RENAME':
                from .trigger_volumes import volume_objects
                for ob in volume_objects(context.scene, d.source):
                    props = ob.nwo_trigger_box
                    behaviour = tags.triggers.parse(props.tag_name)
                    if not props.zone_set_uid and behaviour.zone.casefold() == old.name.casefold():
                        props.zone_set_uid = old.uid
            write(d, after)
            d.index = min(d.index, len(rows)-1) if self.action in {'DELETE', 'RENAME'} else len(rows)-1
        except (OSError, ValueError, RuntimeError) as exc:self.report({'ERROR'}, str(exc));return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_ZoneMembership(bpy.types.Operator):
    bl_idname = 'nwo.zone_set_membership'
    bl_label = 'Change Zone Set Membership'
    bl_options = {'UNDO'}
    field: bpy.props.EnumProperty(items=tuple((s, s.title(), '') for s in tags.FIELDS))
    index: bpy.props.IntProperty(min=0, max=31)
    zone_uid: bpy.props.StringProperty(options={'SKIP_SAVE', 'HIDDEN'})
    source: bpy.props.StringProperty(options={'SKIP_SAVE', 'HIDDEN'})
    revision: bpy.props.StringProperty(options={'SKIP_SAVE', 'HIDDEN'})

    def execute(self, context):
        if self.field == 'cinematics' and editing_in_sapien(context):
            self.report({'WARNING'}, 'Close Sapien Live View before editing cinematic zone membership.')
            return {'CANCELLED'}
        draft = draft_for(context.scene)
        if not draft or not draft.baseline:
            return {'CANCELLED'}
        catalog = decode(draft.baseline)
        if self.zone_uid:
            if (draft.source, catalog.revision) != (self.source, self.revision):
                self.report({'WARNING'}, 'The zone-set catalog changed. Select the membership again.')
                return {'CANCELLED'}
            row = next((row for row in draft.sets if row.uid == self.zone_uid), None)
        else:
            row = selected(draft)
        if not row:return {'CANCELLED'}
        if self.field in {'bsps', 'designs', 'cinematics'} and self.index >= len(getattr(catalog, self.field)):
            self.report({'WARNING'}, 'This zone-set resource is no longer available.')
            return {'CANCELLED'}
        mask = (getattr(row, self.field) & 0xffffffff) ^ (1 << self.index)
        setattr(row, self.field, mask-0x100000000 if mask >= 0x80000000 else mask)
        if self.field in {'required', 'forbidden'} and mask & (1 << self.index):
            other = 'forbidden' if self.field == 'required' else 'required'
            bits = (getattr(row, other) & 0xffffffff) & ~(1 << self.index)
            setattr(row, other, bits-0x100000000 if bits >= 0x80000000 else bits)
        return {'FINISHED'}


class NWO_OT_ZoneSetAction(bpy.types.Operator):
    bl_idname = 'nwo.zone_set_action'
    bl_label = 'Zone Set Preview'
    action: bpy.props.EnumProperty(items=(
        ('PREPARE', 'Prepare', 'Preload the selected set without switching'),
        ('ACTIVATE', 'Activate', 'Switch to the selected set and build its visibility data'),
        ('REFRESH', 'Refresh Loaded State', 'Read the active engine zone set'),
        ('AUDIBILITY', 'Preview Audibility', 'Generate audibility for the currently loaded zone set in this Sapien session'),
    ))

    def execute(self, context):
        from .. import game_view
        controller = getattr(game_view._live, 'sapien_sync', None)
        d = draft_for(context.scene);row = selected(d)
        if (not controller or not row or controller.view.scene != context.scene
                or Path(d.source).resolve() != (controller.root/controller.source).resolve()):return {'CANCELLED'}
        if controller.failed or controller.future is not None:
            self.report({'INFO'}, 'Wait for the current live edit to finish.');return {'CANCELLED'}
        controller.zone_sets.action = (self.action, row.uid);controller.zone_sets.dirty = True;controller.zone_sets.sent = None
        controller.zone_sets.due = 0.
        designers = controller.designer_zones
        if self.action == 'ACTIVATE' and designers.error and designers.retry_action == 'APPLY':
            designers.action = 'APPLY';designers.dirty = True;designers.sent = None;designers.due = 0.
        return {'FINISHED'}


def draw_list(layout, context):
    d = draft_for(context.scene)
    layout.template_list('NWO_UL_ZoneSets', '', d, 'sets', d, 'index', rows=8)
    row = layout.row(align=True);row.operator_context = 'INVOKE_DEFAULT'
    for action, icon in (('CREATE', 'ADD'), ('DUPLICATE', 'DUPLICATE'), ('RENAME', 'GREASEPENCIL'), ('DELETE', 'REMOVE')):
        row.operator('nwo.zone_set_edit', text=action.title(), icon=icon).action = action
    if edit_for(context, d.source, d.tags_root):layout.label(text='Zone-set changes staged', icon='DOT')
    layout.prop(d, 'preview')
    zone_build.draw(layout, context, d)
    from .. import game_view
    c = getattr(game_view._live, 'sapien_sync', None)
    if c and c.view.scene == context.scene and Path(d.source).resolve() == (c.root/c.source).resolve():
        row = layout.row(align=True)
        for action in ('PREPARE', 'ACTIVATE'):row.operator('nwo.zone_set_action', text=action.title()).action = action
        row.operator('nwo.zone_set_action', text='', icon='FILE_REFRESH').action = 'REFRESH'
        writer = c.state.get('zone_sets')
        if writer:
            active = next((r.name for r in d.sets if r.uid == writer.active_uid), 'None')
            layout.label(text='Loaded: '+active, icon='CHECKMARK')
            layout.label(text='BSPs: '+', '.join(n for i, n in enumerate(decode(d.baseline).bsps) if writer.active_mask & (1 << i)))
            if not writer.audibility_preview:
                layout.operator('nwo.zone_set_action', text='Preview Audibility', icon='SOUND').action = 'AUDIBILITY'
            if decode(d.baseline).designers:
                layout.label(text=f'Designer zones active: {writer.active_designers.bit_count()}')
                if not writer.designer_restrictions:layout.label(text='Activate to apply designer-zone restrictions.', icon='INFO')
        for line in wrap(c.zone_sets.error, 55):layout.label(text=line, icon='ERROR')


def draw_inspector(layout, context):
    d = draft_for(context.scene);row = selected(d)
    if not row:return
    cat = decode(d.baseline)
    from . import designer_zones
    cat = replace(cat, designers=designer_zones.names(context.scene, cat.designers))
    layout.label(text=row.name, icon='GROUP')
    for field, label, names in (('bsps', 'Structure BSPs', cat.bsps), ('designs', 'Structure Designs', cat.designs),
                               ('cinematics', 'Cinematics', cat.cinematics)):
        if not names or (field == 'cinematics' and editing_in_sapien(context)):continue
        box = layout.box();box.label(text=label)
        for i, name in enumerate(names[:32]):
            on = bool(int(getattr(row, field)) & (1 << i))
            line = box.row(align=True)
            op = line.operator('nwo.zone_set_membership', text=name, icon='CHECKBOX_HLT' if on else 'CHECKBOX_DEHLT', depress=on)
            op.field, op.index = field, i
            if field == 'designs':
                line.operator('nwo.open_zone_set_design', text='', icon='FORWARD').index = i
    if cat.designers:
        box = layout.box();box.label(text='Designer Zones');box.prop(d, 'designer_filter', text='', icon='VIEWZOOM')
        header = box.row();header.label(text='Zone');header.label(text='Required / Forbidden')
        for i, name in enumerate(cat.designers[:32]):
            if not name:continue
            if d.designer_filter.casefold() not in name.casefold():continue
            line = box.row(align=True);line.label(text=name)
            for field in ('required', 'forbidden'):
                on = bool(getattr(row, field) & (1 << i))
                op = line.operator('nwo.zone_set_membership', text=field.title(), icon='CHECKBOX_HLT' if on else 'CHECKBOX_DEHLT', depress=on)
                op.field, op.index = field, i
    layout.prop(row, 'previous_choice');layout.prop(row, 'debug_only');layout.prop(row, 'next_level')


classes = (NWO_ZoneSet, NWO_ZoneSetDraft, NWO_UL_ZoneSets, NWO_OT_ZoneSetEdit, NWO_OT_ZoneMembership,
           NWO_OT_ZoneSetAction, zone_build.NWO_OT_BuildZoneVisibility)


def register():
    for cls in classes:bpy.utils.register_class(cls)
    bpy.types.Scene.nwo_zone_set_draft = bpy.props.PointerProperty(type=NWO_ZoneSetDraft)


def unregister():
    del bpy.types.Scene.nwo_zone_set_draft
    for cls in reversed(classes):bpy.utils.unregister_class(cls)
    _saved.clear();decode.cache_clear()
