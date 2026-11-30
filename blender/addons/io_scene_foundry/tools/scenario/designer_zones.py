"""Scene-owned designer-zone drafts and palette membership controls."""
from dataclasses import asdict, replace
from functools import lru_cache
import json
from pathlib import Path
from textwrap import wrap
from uuid import uuid4
import bpy

from ...tags import scenario_designer_zones as tags
from . import workspaces

_saved = {}
_loading = False


@lru_cache(maxsize=16)
def decode(text):return tags.decode(text)
def draft_for(scene):return getattr(scene, 'nwo_designer_zone_draft', None)
def key(scene, d):return scene.session_uid, d.source
def selected(d):return d.rows[d.index] if d and 0 <= d.index < len(d.rows) and not d.rows[d.index].deleted else None


def changed(self=None, context=None):
    if _loading:return
    from ..game_view_sapien_designer_zones import changed as notify
    notify(self, context)


def snapshot(d):
    return tags.Catalog(decode(d.baseline).revision, tuple(tags.Zone(r.uid, r.name, tuple(tuple(m) for m in json.loads(r.members)), r.flags & 0xffffffff, r.deleted) for r in d.rows))


def live_edit(context, d):
    if context.scene.library or context.scene.override_library:raise ValueError('Edit designer zones in a local scene.')
    before = _saved.get(key(context.scene, d)) or decode(d.baseline)
    after = snapshot(d)
    after = replace(after, rows=tuple(replace(r, name='', members=()) if r.deleted else r for r in after.rows))
    if len(after.rows) < len(before.rows):
        after = replace(after, rows=after.rows+tuple(replace(r, deleted=True) for r in before.rows[len(after.rows):]))
    return tags.Edit(before, after)


def edit_for(context, path, root):
    d = draft_for(context.scene)
    if not d or not d.baseline or (d.source, d.tags_root) != (str(path), str(root)):return None
    edit = live_edit(context, d)
    return edit if edit.before.rows != edit.after.rows else None


def write(d, cat):
    global _loading
    _loading = True
    try:
        d.rows.clear()
        for entry in cat.rows:
            row = d.rows.add()
            for k, v in asdict(entry).items():
                setattr(row, k, json.dumps(v) if k == 'members' else v-0x100000000 if k == 'flags' and v >= 0x80000000 else v)
    finally:_loading = False
    changed()


def load(context, path, root, *, reload=False, discard=False):
    d = draft_for(context.scene)
    if d.baseline and (d.source, d.tags_root) == (str(path), str(root)) and not reload:return
    if d.baseline and not discard and edit_for(context, d.source, d.tags_root):raise ValueError('Save designer-zone edits before reloading their workspace.')
    from ...tags.backend import read_only_tags
    from ...tags.scenario import ScenarioDocument
    with read_only_tags(),ScenarioDocument(path,tags_root=root,game='reach',must_exist=True) as doc:
        cat=tags.catalog(doc);d.palettes=json.dumps(tags.palettes(doc))
    d.source, d.tags_root, d.baseline = str(path), str(root), tags.encode(cat)
    _saved[key(context.scene, d)] = cat;write(d, cat);d.index = 0


def accept_saved(scene, result):
    if result is None:return lambda: None
    d = draft_for(scene);old = d.baseline;cached = _saved.get(key(scene, d))
    d.baseline = tags.encode(result.catalog);_saved[key(scene, d)] = result.catalog
    def rollback():
        d.baseline = old
        if cached is None:_saved.pop(key(scene, d), None)
        else:_saved[key(scene, d)] = cached
    return rollback


def names(scene, fallback):
    d = draft_for(scene)
    zd = getattr(scene, 'nwo_zone_set_draft', None)
    return tuple('' if r.deleted else r.name for r in d.rows) if d and d.baseline and zd and d.source == zd.source else fallback


def controller(context):
    from .. import game_view
    c = getattr(game_view._live, 'sapien_sync', None);d = draft_for(context.scene)
    return c if c and c.view.scene == context.scene and d and d.source and Path(d.source).resolve() == (c.root/c.source).resolve() else None


def object_member(ob, d):
    from ..game_view_scene import SCENARIO_OBJECT
    n = ob.nwo
    if n.marker_type != SCENARIO_OBJECT or n.get('runtime_read_only'):return None
    source = tags.path_key(n.scenario_object_source_scenario)
    if source != tags.path_key(Path(d.source).relative_to(d.tags_root)):return None
    kind = next((k for k, v in tags.KINDS.items() if v == n.scenario_object_type), None)
    return (kind, tags.path_key(n.marker_game_instance_tag_name)) if kind else None


class NWO_DesignerZone(bpy.types.PropertyGroup):
    uid: bpy.props.StringProperty()
    name: bpy.props.StringProperty()
    members: bpy.props.StringProperty(default='[]', update=changed)
    flags: bpy.props.IntProperty()
    deleted: bpy.props.BoolProperty()


class NWO_DesignerZoneDraft(bpy.types.PropertyGroup):
    source: bpy.props.StringProperty()
    tags_root: bpy.props.StringProperty()
    baseline: bpy.props.StringProperty()
    rows: bpy.props.CollectionProperty(type=NWO_DesignerZone)
    index: bpy.props.IntProperty()
    search: bpy.props.StringProperty(name='Find Member')
    palettes: bpy.props.StringProperty(default='{}')


def palette_choices(self,context):
    from . import ai_authoring
    d=draft_for(context.scene);available={kind:set(paths) for kind,paths in json.loads(d.palettes).items()}
    ai=context.scene.nwo_ai_authoring
    if ai.data and ai.source==d.source:
        for kind,paths in ai_authoring.data(context)['palettes'].items():available[kind]=set(paths)
    # Native slots retain tags after Undo. Offer authored tags rather than
    # those cache-only entries, which would have no palette index on disk.
    from .object_edits import markers
    for ob in markers(context.scene):
        member=object_member(ob,d)
        if member:available.setdefault(member[0],set()).add(member[1])
    assigned=set(tuple(m) for m in json.loads(selected(d).members)) if selected(d) else set()
    rows=[(json.dumps((kind,path)),kind.replace('_',' ').title()+' · '+path,path)
          for kind,paths in sorted(available.items()) for path in sorted(paths)
          if path and not path.startswith('#index:') and (kind,path) not in assigned]
    return ai_authoring.enum_items(rows or [('NONE','No unassigned palette tags','')])


class NWO_OT_DesignerPaletteMember(bpy.types.Operator):
    bl_idname='nwo.designer_zone_palette_member'
    bl_label='Add Palette Tag to Designer Zone'
    bl_description='Use a scenario or AI palette tag, including unsaved additions'
    bl_options={'UNDO'}
    bl_property='member'
    member:bpy.props.EnumProperty(items=palette_choices)
    @classmethod
    def poll(cls,context):return selected(draft_for(context.scene)) is not None
    def invoke(self,context,event):
        context.window_manager.invoke_search_popup(self);return {'RUNNING_MODAL'}
    def execute(self,context):
        value=self.member;row=selected(draft_for(context.scene))
        if not row or not value or value=='NONE':return {'CANCELLED'}
        if value not in {r[0] for r in palette_choices(self,context)}:
            self.report({'ERROR'},'That palette tag is no longer available. Choose another tag.');return {'CANCELLED'}
        members={tuple(m) for m in json.loads(row.members)}
        members.add(tuple(json.loads(value)));row.members=json.dumps(sorted(members))
        return {'FINISHED'}


class NWO_UL_DesignerZones(bpy.types.UIList):
    def filter_items(self, context, data, property):
        rows = getattr(data, property)
        return [self.bitflag_filter_item if not r.deleted and self.filter_name.casefold() in r.name.casefold() else 0 for r in rows], []
    def draw_item(self, context, layout, data, item, icon, active_data, active_property, index):
        layout.label(text=item.name, icon='GROUP')
        c = controller(context);w = c.state.get('designer_zones') if c else None
        if w and w.active_mask & (1 << index):layout.label(text='Loaded', icon='CHECKMARK')


class NWO_OT_DesignerZoneEdit(bpy.types.Operator):
    bl_idname = 'nwo.designer_zone_edit'
    bl_label = 'Edit Designer Zone'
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
        self.name = old.name if self.action == 'RENAME' and old else unique_name(old.name if old else 'designer_zone', (r.name for r in d.rows))
        return context.window_manager.invoke_props_dialog(self)
    def draw(self, context):self.layout.prop(self, 'name')
    def execute(self, context):
        d = draft_for(context.scene);cat = snapshot(d);rows = list(cat.rows);old = selected(d)
        try:
            if self.action != 'CREATE' and old is None:raise ValueError('Select a designer zone.')
            if self.action == 'DELETE':rows[d.index] = replace(rows[d.index], deleted=True)
            elif self.action == 'RENAME':rows[d.index] = replace(rows[d.index], name=self.name)
            else:rows.append(replace(rows[d.index], uid=uuid4().hex, name=self.name) if self.action == 'DUPLICATE' else tags.Zone(uuid4().hex, self.name))
            edit = tags.Edit(live_edit(context, d).before, replace(cat, rows=tuple(rows)))
            from ...tags.backend import read_only_tags
            from ...tags.scenario import ScenarioDocument
            with read_only_tags(), ScenarioDocument(d.source, tags_root=d.tags_root, game='reach', must_exist=True) as doc:
                # Zone-set edits may already have removed the references.
                from . import zone_sets
                zone_edit = zone_sets.edit_for(context, d.source, d.tags_root)
                if zone_edit:
                    names = tuple('' if row.deleted else row.name for row in edit.after.rows)
                    zone_sets.tags.stage(doc, zone_edit, allow_unbuilt=True, designer_names=names)
                tags.stage(doc, edit)
            write(d, edit.after)
            if self.action in {'CREATE', 'DUPLICATE'}:d.index = len(rows)-1
            elif self.action == 'DELETE':d.index = next((i for i, r in enumerate(rows) if not r.deleted), 0)
        except (OSError, ValueError, RuntimeError) as exc:self.report({'ERROR'}, str(exc));return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_DesignerZoneMembers(bpy.types.Operator):
    bl_idname = 'nwo.designer_zone_members'
    bl_label = 'Designer Zone Membership'
    bl_description = 'Membership applies to palette tags and all placements using those tags'
    bl_options = {'UNDO'}
    action: bpy.props.EnumProperty(items=(('ADD', 'Add Selected Tags', ''), ('REMOVE', 'Remove Selected Tags', ''), ('SELECT', 'Select Members', ''), ('REMOVE_MEMBER', 'Remove Member', '')))
    member: bpy.props.StringProperty()
    def execute(self, context):
        d = draft_for(context.scene);row = selected(d)
        if not row:return {'CANCELLED'}
        members = {tuple(m) for m in json.loads(row.members)}
        if self.action == 'SELECT':
            for ob in context.view_layer.objects:
                ob.select_set(object_member(ob, d) in members)
            context.view_layer.objects.active = next(iter(context.selected_objects), None)
        else:
            chosen = {m for ob in context.selected_objects if (m := object_member(ob, d))}
            if self.action == 'REMOVE_MEMBER':chosen = {tuple(json.loads(self.member))}
            if not chosen:self.report({'INFO'}, 'Select scenario object markers from this scenario.');return {'CANCELLED'}
            row.members = json.dumps(sorted(members | chosen if self.action == 'ADD' else members-chosen))
        return {'FINISHED'}


class NWO_OT_DesignerZoneAction(bpy.types.Operator):
    bl_idname = 'nwo.designer_zone_action'
    bl_label = 'Apply Designer Zone'
    action: bpy.props.EnumProperty(items=(('APPLY', 'Apply Contents', 'Update loaded objects from the authored memberships'), ('REFRESH', 'Refresh Loaded State', 'Read current engine state')))
    def execute(self, context):
        c = controller(context)
        if not c or c.failed:return {'CANCELLED'}
        if c.future is not None:self.report({'INFO'}, 'Wait for the current live edit to finish.');return {'CANCELLED'}
        c.designer_zones.action = self.action;c.designer_zones.dirty = True;c.designer_zones.sent = None
        c.designer_zones.due = 0.
        c.zone_sets.dirty = True;c.zone_sets.sent = None;c.zone_sets.due = 0.
        if (self.action == 'APPLY' and c.zone_sets.action is None and c.zone_sets.blocked
                and c.zone_sets.retry_action and c.zone_sets.retry_action[0] == 'ACTIVATE'):
            c.zone_sets.action = c.zone_sets.retry_action
        return {'FINISHED'}


def draw_list(layout, context):
    d = draft_for(context.scene)
    layout.template_list('NWO_UL_DesignerZones', '', d, 'rows', d, 'index', rows=8)
    row = layout.row(align=True);row.operator_context = 'INVOKE_DEFAULT'
    for action, icon in (('CREATE', 'ADD'), ('DUPLICATE', 'DUPLICATE'), ('RENAME', 'GREASEPENCIL'), ('DELETE', 'REMOVE')):
        row.operator('nwo.designer_zone_edit', text=action.title(), icon=icon).action = action
    if edit_for(context, d.source, d.tags_root):layout.label(text='Designer-zone changes staged', icon='DOT')
    c = controller(context)
    if c:
        row = layout.row(align=True);row.operator('nwo.designer_zone_action', text='Apply Contents', icon='FILE_REFRESH').action = 'APPLY'
        row.operator('nwo.designer_zone_action', text='', icon='VIEWZOOM').action = 'REFRESH'
        for line in wrap(c.designer_zones.error, 55):layout.label(text=line, icon='ERROR')


def draw_inspector(layout, context):
    d = draft_for(context.scene);entry = selected(d)
    if not entry:return
    layout.label(text=entry.name, icon='GROUP')
    layout.label(text='Includes all placements using each palette tag.', icon='INFO')
    row = layout.row(align=True)
    for action, label in (('ADD', 'Add Selected Tags'), ('REMOVE', 'Remove Selected Tags'), ('SELECT', 'Select Members')):
        row.operator('nwo.designer_zone_members', text=label).action = action
    layout.operator('nwo.designer_zone_palette_member',text='Add Palette Tag',icon='ADD')
    layout.prop(d, 'search', text='', icon='VIEWZOOM')
    for kind, path in json.loads(entry.members):
        if d.search.casefold() not in (kind+' '+path).casefold():continue
        box = layout.box();row = box.row(align=True);row.label(text=kind.replace('_', ' ').title()+': '+path.rsplit('/', 1)[-1])
        op = row.operator('nwo.designer_zone_members', text='', icon='X');op.action = 'REMOVE_MEMBER';op.member = json.dumps((kind, path))
        box.label(text=path)
    from . import zone_sets
    zd = zone_sets.draft_for(context.scene)
    if zd and zd.baseline:
        layout.label(text='Used by zone sets')
        for z in zd.sets:
            if (z.required | z.forbidden) & (1 << d.index):layout.label(text=z.name+(' · Required' if z.required & (1 << d.index) else ' · Forbidden'))


classes = (NWO_DesignerZone, NWO_DesignerZoneDraft, NWO_UL_DesignerZones, NWO_OT_DesignerZoneEdit, NWO_OT_DesignerZoneMembers, NWO_OT_DesignerZoneAction,NWO_OT_DesignerPaletteMember)
def register():
    for cls in classes:bpy.utils.register_class(cls)
    bpy.types.Scene.nwo_designer_zone_draft = bpy.props.PointerProperty(type=NWO_DesignerZoneDraft)
def unregister():
    del bpy.types.Scene.nwo_designer_zone_draft
    for cls in reversed(classes):bpy.utils.unregister_class(cls)
    _saved.clear();decode.cache_clear()
