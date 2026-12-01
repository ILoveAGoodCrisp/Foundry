"""Sky palette and BSP defaults in Halo BSP & Clusters."""
from functools import lru_cache
from pathlib import Path
from textwrap import wrap
from time import monotonic

import bpy

from ...tags import scenario_skies as tags
from ...tags.backend import read_only_tags
from ...tags.scenario import ScenarioDocument
from . import workspaces


baseline = lru_cache(maxsize=16)(tags.decode)


def draft_for(scene):
    return getattr(scene, 'nwo_scenario_skies', None)


def dirty(scene):
    from .. import game_view
    controller = getattr(game_view._live, 'sapien_sync', None)
    sampler = getattr(controller, 'skies', None)
    if sampler and controller.view.scene == scene:
        sampler.dirty = True
        sampler.due = monotonic() + .12


def changed(self, _context):
    dirty(self.id_data)


def value(draft):
    return tags.Catalog(tuple(tags.Sky(row.scenery, row.texture, row.scale, row.speed,
                                      row.direction, row.object_name, row.active_bsps)
                              for row in draft.skies),
                        tuple(tags.Bsp(row.path, row.default) for row in draft.bsps))


def edit_for(context, path, root, *, include_unchanged=False):
    draft = draft_for(context.scene)
    if not draft or (draft.source, draft.root) != (str(path), str(root)):
        return None
    previous = baseline(draft.baseline)
    desired = tags.validate(tags.Edit(previous, value(draft)))
    return tags.Edit(previous, desired) if include_unchanged or desired != previous else None


def protects(context, path, root, reload):
    draft = draft_for(context.scene)
    return bool(draft and draft.source and (reload or (draft.source, draft.root) != (str(path), str(root)))
                and value(draft) != baseline(draft.baseline))


def load(context, path, root, *, reload=False, discard=False):
    draft = draft_for(context.scene)
    identity = str(path), str(root)
    if draft is None or ((draft.source, draft.root) == identity and not reload):
        return
    if not discard and protects(context, path, root, reload):
        raise ValueError('Save sky edits or confirm discarding them before reloading.')
    source = tags.catalog(path, root)
    draft.source, draft.root = identity
    draft.baseline = tags.encode(source)
    draft.skies.clear()
    draft.bsps.clear()
    for row in source.skies:
        load_sky(draft.skies.add(), row)
    for row in source.bsps:
        item = draft.bsps.add()
        item.path, item.default = row.path, row.default
    draft.sky_index = 0 if draft.skies else -1
    draft.bsp_index = 0 if draft.bsps else -1
    dirty(context.scene)


def load_sky(item, sky):
    item.scenery, item.texture = sky.scenery, sky.texture
    item.scale, item.speed, item.direction = sky.parameters
    item.object_name, item.active_bsps = sky.name, sky.active_bsps


def accept_saved(scene, path, root, result):
    draft = draft_for(scene)
    if result is None or draft is None or (draft.source, draft.root) != (str(path), str(root)):
        return lambda: None
    previous = draft.baseline
    draft.baseline = tags.encode(result)
    dirty(scene)

    def restore():
        draft.baseline = previous
        dirty(scene)
    return restore


class NWO_ScenarioSky(bpy.types.PropertyGroup):
    scenery: bpy.props.StringProperty(update=changed)
    texture: bpy.props.StringProperty(update=changed)
    scale: bpy.props.FloatProperty(name='Cloud Scale', update=changed,
        description='Cloud texture mapping in Halo world units')
    speed: bpy.props.FloatProperty(name='Cloud Speed', update=changed)
    direction: bpy.props.FloatProperty(name='Cloud Direction (°)', soft_min=0, soft_max=360, update=changed)
    object_name: bpy.props.IntProperty(default=-1)
    active_bsps: bpy.props.IntProperty(default=0)


class NWO_BspDefaultSky(bpy.types.PropertyGroup):
    path: bpy.props.StringProperty()
    default: bpy.props.IntProperty(default=-1, update=changed)


class NWO_ScenarioSkies(bpy.types.PropertyGroup):
    source: bpy.props.StringProperty()
    root: bpy.props.StringProperty()
    baseline: bpy.props.StringProperty()
    skies: bpy.props.CollectionProperty(type=NWO_ScenarioSky)
    bsps: bpy.props.CollectionProperty(type=NWO_BspDefaultSky)
    sky_index: bpy.props.IntProperty(default=-1)
    bsp_index: bpy.props.IntProperty(default=-1)


class NWO_OT_ChooseScenarioSkyTag(bpy.types.Operator):
    bl_idname = 'nwo.scenario_sky_tag'
    bl_label = 'Choose Sky Tag'
    bl_options = {'UNDO', 'INTERNAL'}
    filepath: bpy.props.StringProperty(subtype='FILE_PATH', options={'SKIP_SAVE'})
    filter_glob: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    source: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    index: bpy.props.IntProperty(default=-1, options={'HIDDEN', 'SKIP_SAVE'})
    add: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})
    cloud: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})
    clear: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        draft = draft_for(context.scene)
        return bool(draft and draft.source)

    def invoke(self, context, _event):
        draft = draft_for(context.scene)
        self.index, self.source = draft.sky_index, draft.source
        if self.clear:
            return self.execute(context)
        prop = 'texture' if self.cloud else 'scenery'
        current = getattr(draft.skies[self.index], prop) if not self.add and 0 <= self.index < len(draft.skies) else ''
        self.filter_glob = '*.bitmap' if self.cloud else '*.scenery'
        self.filepath = str(Path(draft.root) / current) if current else draft.root + '\\'
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        draft = draft_for(context.scene)
        try:
            if self.source and self.source != draft.source:
                raise ValueError('The scenario changed while choosing the tag.')
            index = self.index if self.index >= 0 else draft.sky_index
            if not self.add and not 0 <= index < len(draft.skies):
                raise ValueError('Select a sky slot.')
            if self.clear:
                if not self.cloud or self.add:
                    raise ValueError('The sky slot needs a scenery tag.')
                draft.skies[index].texture = ''
                return {'FINISHED'}
            root = Path(draft.root)
            relative = Path(self.filepath).absolute().relative_to(root).as_posix()
            with read_only_tags(), ScenarioDocument(draft.source, tags_root=root, game='reach', must_exist=True) as doc:
                path = tags.checked_reference(doc, relative, int(self.cloud))
            if self.add:
                if self.cloud or len(draft.skies) >= tags.LIMIT:
                    raise ValueError('The sky palette is full.')
                load_sky(draft.skies.add(), tags.Sky(path))
                draft.sky_index = len(draft.skies) - 1
            else:
                setattr(draft.skies[index], 'texture' if self.cloud else 'scenery', path)
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_EditScenarioDefaultSky(bpy.types.Operator):
    bl_idname = 'nwo.scenario_default_sky'
    bl_label = 'Set BSP Default Sky'
    bl_description = 'Edit the fallback sky for clusters that inherit the BSP default'
    bl_options = {'UNDO', 'INTERNAL'}
    action: bpy.props.EnumProperty(items=(('ASSIGN', 'Assign', ''), ('CLEAR', 'Clear', ''),
                                         ('DISCARD', 'Remove Sky Slot', '')))

    @classmethod
    def poll(cls, context):
        return NWO_OT_ChooseScenarioSkyTag.poll(context)

    def execute(self, context):
        draft = draft_for(context.scene)
        selected = draft.sky_index
        if self.action == 'DISCARD':
            if not 0 <= selected < len(draft.skies):
                return {'CANCELLED'}
            saved = baseline(draft.baseline)
            if selected < len(saved.skies):
                try:
                    if selected != len(draft.skies) - 1:
                        raise ValueError('Remove sky slots from the end of the saved palette to preserve existing indices.')
                    current = value(draft)
                    after = tags.Catalog(current.skies[:-1], current.bsps)
                    tags.validate(tags.Edit(saved, after))
                    with read_only_tags(), ScenarioDocument(draft.source, tags_root=draft.root,
                                                            game='reach', must_exist=True) as doc:
                        tags.check_removed(doc, tags.Edit(saved, after))
                except (OSError, RuntimeError, ValueError) as exc:
                    self.report({'ERROR'}, str(exc))
                    return {'CANCELLED'}
            draft.skies.remove(selected)
            draft.sky_index = min(selected, len(draft.skies) - 1)
            for bsp in draft.bsps:
                if bsp.default >= selected:
                    bsp.default = -1 if bsp.default == selected else bsp.default - 1
            dirty(context.scene)
        else:
            if not 0 <= draft.bsp_index < len(draft.bsps):
                return {'CANCELLED'}
            if self.action == 'ASSIGN' and not 0 <= selected < len(draft.skies):
                return {'CANCELLED'}
            draft.bsps[draft.bsp_index].default = selected if self.action == 'ASSIGN' else -1
        return {'FINISHED'}


class NWO_OT_RetrySkySync(bpy.types.Operator):
    bl_idname = 'nwo.retry_sky_sync'
    bl_label = 'Retry Sky Sync'
    bl_options = {'INTERNAL'}

    def execute(self, context):
        from .ai_authoring import live_controller
        controller = live_controller(context)
        if controller is None or controller.failed:
            return {'CANCELLED'}
        controller.skies.restore()
        return {'FINISHED'}


class NWO_OT_InspectScenarioSkyUsage(bpy.types.Operator):
    bl_idname = 'nwo.inspect_scenario_sky_usage'
    bl_label = 'Inspect Saved Sky Usage'
    bl_description = 'Find the saved BSP defaults, compiled clusters and generated visibility that use this sky slot'
    bl_options = {'INTERNAL'}

    @classmethod
    def poll(cls, context):
        draft = draft_for(context.scene)
        return bool(draft and draft.source and 0 <= draft.sky_index < len(baseline(draft.baseline).skies))

    def invoke(self, context, _event):
        draft = draft_for(context.scene)
        try:
            self.usage = tags.inspect_usage(draft.source, draft.root, draft.sky_index, expected=baseline(draft.baseline))
        except (OSError, RuntimeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return context.window_manager.invoke_popup(self, width=540)

    def draw(self, _context):
        usage = self.usage
        self.layout.label(text=f'Saved Sky Slot {usage.index} · {Path(usage.sky.scenery).stem or "Unassigned"}', icon='WORLD')
        if usage.object_name:
            self.layout.label(text=f'Object Name · {usage.object_name}')
        bsps = self.layout.box()
        bsps.label(text='BSP Assignments')
        entries = [bsp for bsp in usage.bsps if bsp.default or bsp.active or bsp.explicit_clusters
                   or bsp.inherited_clusters or bsp.error]
        if not entries:
            bsps.label(text='No saved BSP assignments')
        for bsp in entries:
            name = Path(bsp.path).stem if bsp.path else 'Missing BSP'
            row = bsps.row(align=True)
            row.label(text=name, icon='MESH_DATA')
            details = []
            if bsp.default:
                details.append('Default')
            if bsp.active:
                details.append('Active Mask')
            if bsp.explicit_clusters:
                details.append(f'{bsp.explicit_clusters} explicit')
            if bsp.inherited_clusters:
                details.append(f'{bsp.inherited_clusters} inherited')
            if details:
                row.label(text=' · '.join(details))
            if bsp.error:
                for i, line in enumerate(wrap(bsp.error, width=76)):
                    bsps.label(text=line, icon='ERROR' if i == 0 else 'NONE')
        visibility = self.layout.box()
        visibility.label(text='Generated Visibility')
        if not usage.visibility:
            visibility.label(text='No saved visibility entries')
        for use in usage.visibility:
            names = ', '.join(use.zones) or f'Visibility Entry {use.index}'
            for line in wrap(names, width=76):
                visibility.label(text=line)
            visibility.label(text=f'{use.attached} attached · {use.visible} visible · {use.masked} in masks')


def sky_label(draft, index):
    if not 0 <= index < len(draft.skies):
        return 'None'
    name = Path(draft.skies[index].scenery).stem or 'Unassigned'
    return f'{index} · {name}'


class NWO_UL_SkyPalette(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        layout.label(text=sky_label(data, index), icon='WORLD')


class NWO_UL_BspDefaultSkies(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        row = layout.row()
        row.label(text=Path(item.path).stem, icon='MESH_DATA')
        row.label(text=sky_label(data, item.default))


class NWO_PT_ScenarioSkies(bpy.types.Panel):
    bl_label = 'Skies'
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = workspaces.INSPECTOR_TAB
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        draft = draft_for(context.scene)
        return bool(workspaces.mode(context.workspace) == 'BSP' and draft and draft.source)

    def draw(self, context):
        draft = draft_for(context.scene)
        layout = self.layout
        row = layout.row()
        row.template_list('NWO_UL_SkyPalette', '', draft, 'skies', draft, 'sky_index', rows=4)
        actions = row.column(align=True)
        add = actions.row()
        add.enabled = len(draft.skies) < tags.LIMIT
        add.operator('nwo.scenario_sky_tag', text='', icon='ADD').add = True
        undo = actions.row()
        undo.enabled = (0 <= draft.sky_index < len(draft.skies) and
                        (draft.sky_index == len(draft.skies) - 1 or draft.sky_index >= len(baseline(draft.baseline).skies)))
        undo.operator('nwo.scenario_default_sky', text='', icon='REMOVE').action = 'DISCARD'
        if 0 <= draft.sky_index < len(draft.skies):
            sky = draft.skies[draft.sky_index]
            layout.operator('nwo.scenario_sky_tag', text='Replace Sky Tag', icon='FILEBROWSER')
            if draft.sky_index < len(baseline(draft.baseline).skies):
                layout.operator('nwo.inspect_scenario_sky_usage', icon='VIEWZOOM')
            row = layout.row(align=True)
            row.operator('nwo.scenario_sky_tag', text=Path(sky.texture).stem or 'Choose Cloud Texture',
                         icon='FILEBROWSER').cloud = True
            if sky.texture:
                action = row.operator('nwo.scenario_sky_tag', text='', icon='X')
                action.cloud = action.clear = True
            for field in ('scale', 'speed', 'direction'):
                layout.prop(sky, field)
        layout.label(text='BSP Default Skies')
        layout.template_list('NWO_UL_BspDefaultSkies', '', draft, 'bsps', draft, 'bsp_index', rows=4)
        row = layout.row(align=True)
        row.enabled = 0 <= draft.bsp_index < len(draft.bsps)
        assign = row.row()
        assign.enabled = 0 <= draft.sky_index < len(draft.skies)
        assign.operator('nwo.scenario_default_sky', text='Use Selected Sky').action = 'ASSIGN'
        row.operator('nwo.scenario_default_sky', text='Clear Default').action = 'CLEAR'
        from .ai_authoring import live_controller
        controller = live_controller(context)
        monitor = getattr(controller, 'skies', None)
        if monitor and monitor.identity == (draft.source, draft.root) and monitor.error:
            for line in wrap(monitor.error, width=46):
                layout.label(text=line)
            if monitor.error.startswith('Sky settings pending.'):
                layout.operator('nwo.retry_sky_sync', icon='FILE_REFRESH')


class Sampler:
    def __init__(self, controller):
        self.identity = str((controller.root / controller.source).resolve()), str(controller.root.resolve())
        self.original = None
        self.restore()

    def restore(self):
        self.dirty, self.sent, self.error = True, None, ''
        self.due = 0.

    def tick(self, context):
        if not self.dirty or self.due > monotonic():
            return None
        self.dirty = False
        try:
            edit = edit_for(context, *self.identity, include_unchanged=True)
            if edit is None:
                if self.original is None:
                    return None
                edit = tags.Edit(self.original, self.original)
            elif self.original is None:
                self.original = edit.before
        except (ReferenceError, RuntimeError, ValueError) as exc:
            self.sent = None
            self.error = str(exc)
            return None
        if edit != self.sent:
            self.sent = edit
            return edit.after, self.original


CLASSES = (NWO_ScenarioSky, NWO_BspDefaultSky, NWO_ScenarioSkies, NWO_OT_ChooseScenarioSkyTag,
           NWO_OT_EditScenarioDefaultSky, NWO_OT_RetrySkySync, NWO_OT_InspectScenarioSkyUsage,
           NWO_UL_SkyPalette, NWO_UL_BspDefaultSkies,
           NWO_PT_ScenarioSkies)


def register():
    for cls in CLASSES:
        bpy.utils.register_class(cls)
    bpy.types.Scene.nwo_scenario_skies = bpy.props.PointerProperty(type=NWO_ScenarioSkies)


def unregister():
    del bpy.types.Scene.nwo_scenario_skies
    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)
    baseline.cache_clear()
