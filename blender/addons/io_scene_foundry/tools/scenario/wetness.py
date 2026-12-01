from dataclasses import replace
from functools import lru_cache
import json
from pathlib import Path
import bpy
from bpy.app.handlers import persistent
import numpy as np

from ...tags import scenario_wetness, scenario_wetness_build
from ...tags.scenario_save_history import transaction
from ...coordinate_system import CoordinateSystem
from .cluster_overlay import ClusterOverlay
from .objective_overlay import Overlay
from . import wetness_build


_surface = _baseline = _preview_key = _instances = None
_overlay = ClusterOverlay()
_probe_overlay = Overlay()
DRAFT = 'foundry_wetness_edits'


def clear_preview():
    global _surface, _baseline, _preview_key
    _surface = _baseline = _preview_key = None
    _overlay.clear()


def preview_key(state, bsp):
    index = state.wetness_instance if state.wetness_target == 'INSTANCE' else state.cluster
    return state.scene.session_uid, state.source, state.root, bsp.path, state.wetness_target, index


def clear_instances(state=None):
    global _instances
    _instances = None
    _probe_overlay.clear()
    if state is not None:
        state.wetness_instances.clear()


def load_instances(scene, state, bsp):
    global _instances
    with transaction(preview_reads(scene, Path(state.source), Path(state.root))):
        mask, rows = scenario_wetness.instances(state.source, state.root, bsp.path)
    if not _instances or rows != _instances[2] or len(rows) != len(state.wetness_instances):
        state.wetness_instances.clear()
        for instance in rows:
            entry = state.wetness_instances.add()
            entry.index = instance.index
            entry.name = instance.name
        state.wetness_instance = min(state.wetness_instance, max(0, len(rows) - 1))
    _instances = preview_key(state, bsp)[:4], mask, rows


def selected_instance(state, bsp):
    if (state is not None and bsp is not None and state.wetness_target == 'INSTANCE' and _instances
            and _instances[0] == preview_key(state, bsp)[:4] and 0 <= state.wetness_instance < len(_instances[2])):
        return _instances[2][state.wetness_instance]
    return None


def drafts(scene):
    return json.loads(scene.get(DRAFT, '{}'))


@lru_cache(maxsize=4)
def cached_drafts(value):
    return json.loads(value)


def edit_for(scene, path, root):
    data = drafts(scene).get(str(path))
    if not data:
        return ()
    if Path(data['root']) != root:
        raise ValueError('Save wetness edits in their original project.')
    return tuple(scenario_wetness.Edit(bsp, row['bitmap'], row['stamp'], row['layout'],
                                      tuple(tuple(sample) for sample in row.get('samples', ())),
                                      tuple(tuple(probe) for probe in row.get('probes', ())), row.get('probe_stamp', ''))
                 for bsp, row in data['masks'].items())


def live_edits(scene, path, root):
    pending = wetness_build.affected(scene, path)
    sampler = live_sampler(scene, path)
    if sampler is not None:
        if sampler.reload_all:
            return ()
        pending = pending | sampler.reload_bsps
    return tuple(edit for edit in edit_for(scene, path, root) if edit.bsp not in pending)


def preview_reads(scene, path, root):
    from . import save_history
    return scenario_wetness_build.preview_reads(wetness_build.build_for(scene, path, root), save_history.floor_reads(scene, path))


def desired_surface(surface, edit):
    if (surface.bitmap, surface.stamp, surface.layout) != (edit.bitmap, edit.stamp, edit.layout):
        raise ValueError('The wetness data changed on disk. Reopen the original mask or discard the staged changes.')
    exposure = surface.exposed.copy()
    for sample, value in edit.samples:
        index = sample - surface.offset
        if 0 <= index < len(exposure):
            exposure[index] = value
    return replace(surface, exposed=exposure)


def load_preview(scene, state, bsp):
    global _surface, _baseline, _preview_key
    path, root = Path(state.source), Path(state.root)
    with transaction(preview_reads(scene, path, root)):
        selection = {'instance': state.wetness_instance} if state.wetness_target == 'INSTANCE' else {'cluster': state.cluster}
        base = scenario_wetness.read(path, root, bsp.path, **selection)
    edit = next((row for row in edit_for(scene, path, root) if row.bsp == bsp.path), None)
    _surface = desired_surface(base, edit) if edit and edit.samples else base
    _baseline = base
    _preview_key = preview_key(state, bsp)


def set_preview(exposure):
    global _surface
    _surface = replace(_baseline, exposed=exposure)


def stage_stroke(scene, state, bsp, exposure):
    base = _baseline
    changes = drafts(scene)
    masks = changes.setdefault(state.source, {'root': state.root, 'masks': {}})['masks']
    row = masks.setdefault(bsp.path, {})
    before = dict(row.get('samples', ()))
    start, stop = base.offset, base.offset + len(base.exposed)
    after = {sample: value for sample, value in before.items() if not start <= sample < stop}
    after.update((int(index) + start, bool(exposure[index])) for index in np.flatnonzero(exposure != base.exposed))
    if after == before:
        return False
    row.update(bitmap=base.bitmap, stamp=base.stamp, layout=base.layout, samples=sorted(after.items()))
    store(scene, state, bsp, changes, masks, row)
    return True


def store(scene, state, bsp, changes, masks, row):
    if not row.get('samples') and not row.get('probes'):
        masks.pop(bsp.path, None)
        if not masks:
            del changes[state.source]
    scene[DRAFT] = json.dumps(changes, separators=(',', ':'))
    notify_live(scene, state.source)


def probe_value(scene, state, bsp, instance):
    mask = _instances[1]
    scenario = cached_drafts(scene.get(DRAFT, '{}')).get(state.source, {})
    draft = scenario.get('masks', {}).get(bsp.path, {})
    probes = draft.get('probes', ())
    if probes and (draft['layout'], draft.get('probe_stamp')) != (mask.layout, mask.probe_stamp):
        raise ValueError('The wetness probe tag changed on disk. Reload the instances before editing.')
    value = next((value for index, value in probes if index == instance.probe), mask.probes[instance.probe])
    return value if 0 <= value <= 127 else 0


@persistent
def refresh(_=None):
    from . import clusters
    context = bpy.context
    state = clusters.browser(context) if context.scene else None
    bsp = clusters.selected_bsp(state) if state else None
    if bsp is not None and _instances and _instances[0] == preview_key(state, bsp)[:4]:
        try:
            load_instances(context.scene, state, bsp)
        except (OSError, ValueError, RuntimeError):
            clear_instances(state)
    if bsp is not None and _preview_key == preview_key(state, bsp):
        try:
            load_preview(context.scene, state, bsp)
        except (OSError, ValueError, RuntimeError):
            clear_preview()
        clusters.redraw()
    return None


def refresh_after_save():
    if not bpy.app.timers.is_registered(refresh):
        bpy.app.timers.register(refresh, first_interval=0.)


def live_sampler(scene, source):
    from .. import game_view
    controller = getattr(game_view._live, 'sapien_sync', None)
    sampler = getattr(controller, 'wetness', None)
    if sampler is not None and controller.view.scene == scene and str(sampler.path) == str(source):
        return sampler
    return None


def notify_live(scene, source):
    sampler = live_sampler(scene, source)
    if sampler is not None:
        sampler.changed()


def accept_saved(scene, path, updates):
    # The history wrapper sets the new checkpoint after accepting the files.
    prior = scene.get(DRAFT, '{}')
    if updates:
        data = drafts(scene)
        data.pop(str(path), None)
        scene[DRAFT] = json.dumps(data, separators=(',', ':'))
    notify_live(scene, path)
    if updates or _preview_key and _preview_key[1] == str(path):
        refresh_after_save()

    def restore():
        if updates:
            scene[DRAFT] = prior
        notify_live(scene, path)
        refresh_after_save()

    return restore


def draw_exposure(context, state, bsp):
    if bsp is not None and _preview_key == preview_key(state, bsp):
        _overlay.draw_wetness(_surface, CoordinateSystem.from_scene(context.scene.nwo), xray=state.xray)
    instance = selected_instance(state, bsp)
    if instance is not None and instance.probe is not None and instance.bounds:
        try:
            fraction = probe_value(context.scene, state, bsp, instance) / 127
        except ValueError:
            return
        from .navigation import box_lines
        coordinates = CoordinateSystem.from_scene(context.scene.nwo)
        color = (.95 - .79 * fraction, .57 + .09 * fraction, .14 + .86 * fraction, 1.)
        _probe_overlay.draw_geometry((instance, coordinates), lambda: (box_lines(instance.bounds, coordinates),),
                                     (True,), (color,), (2.,), xray=state.xray)


def draw_inspector(layout, state, bsp):
    wetness_build.draw(layout, state, bsp)
    layout.operator('nwo.inspect_wetness_mask', icon='IMAGE_DATA')
    layout.prop(state, 'wetness_target', expand=True)
    instance = selected_instance(state, bsp)
    if state.wetness_target == 'CLUSTER':
        layout.template_list('UI_UL_list', 'foundry_wetness_clusters', state, 'clusters', state, 'cluster', rows=5)
    elif instance is None:
        layout.operator('nwo.load_wetness_instances', icon='FILE_REFRESH')
    else:
        layout.template_list('UI_UL_list', 'foundry_wetness_instances', state, 'wetness_instances', state, 'wetness_instance', rows=6)
        layout.operator('nwo.frame_wetness_instance', icon='VIEWZOOM')
    if instance is not None and instance.probe is not None:
        row = layout.row(align=True)
        row.operator_context = 'INVOKE_DEFAULT'
        try:
            value = probe_value(state.scene, state, bsp, instance)
        except ValueError as exc:
            layout.label(text=str(exc), icon='ERROR')
        else:
            row.operator('nwo.set_wetness_probe', text=f'Set Probe Exposure ({value / 127:.0%})', icon='LIGHTPROBE_SPHERE')
        layout.prop(state, 'xray')
    elif state.wetness_target == 'CLUSTER' or instance is not None:
        draw_brush(layout, state, bsp)
    if state.source in cached_drafts(state.scene.get(DRAFT, '{}')):
        row = layout.row(align=True)
        row.label(text='Wetness edits staged', icon='DOT')
        row.operator('nwo.discard_wetness_edits', text='Discard', icon='LOOP_BACK')
    sampler = live_sampler(state.scene, state.source)
    if sampler is not None and bsp is not None and (sampler.reload_all or bsp.path in sampler.reload_bsps):
        layout.label(text='Reload Live View to apply rebuilt wetness.', icon='INFO')
    if sampler is not None and sampler.error:
        from textwrap import wrap
        for line in wrap(sampler.error, width=48):
            layout.label(text=line, icon='INFO')
        layout.operator('nwo.retry_live_wetness', icon='FILE_REFRESH')


def draw_brush(layout, state, bsp):
    showing = bsp is not None and _preview_key == preview_key(state, bsp)
    row = layout.row(align=True)
    row.operator('nwo.preview_cluster_wetness', text='Hide Exposure' if showing else 'Show Exposure',
                 icon='HIDE_OFF' if showing else 'SHADING_SOLID').hide = showing
    if showing:
        layout.label(text='Blue exposed · Amber sheltered')
        layout.prop(state, 'xray')
        layout.prop(state, 'wetness_radius')
        row = layout.row(align=True)
        row.operator_context = 'INVOKE_DEFAULT'
        row.operator('nwo.wetness_brush', text='Paint Exposed').expose = True
        row.operator('nwo.wetness_brush', text='Paint Sheltered').expose = False

def preview_image(mask, tags_root):
    pixels = mask.pixels()[::-1].astype(np.float32)
    pixels *= 1. / 255.
    key = str(Path(tags_root) / mask.bitmap)
    image = next((item for item in bpy.data.images if item.get('foundry_wetness_atlas') == key), None)
    if image is None:
        image = bpy.data.images.new(f'{Path(mask.bsp).stem} Wetness', mask.width, mask.height,
                                    alpha=True, float_buffer=True, is_data=True)
        image['foundry_wetness_atlas'] = key
    elif tuple(image.size) != (mask.width, mask.height):
        image.scale(mask.width, mask.height)
    image.alpha_mode = 'CHANNEL_PACKED'
    image.pixels.foreach_set(pixels.ravel())
    image.update()
    return image


class NWO_OT_InspectWetnessMask(bpy.types.Operator):
    bl_idname = 'nwo.inspect_wetness_mask'
    bl_label = 'Open Wetness Mask'
    bl_description = 'Inspect the saved vertex wetness texture for this BSP'

    @classmethod
    def poll(cls, context):
        from . import clusters
        state = clusters.browser(context)
        return bool(state and state.view == 'WETNESS' and clusters.selected_bsp(state))

    def execute(self, context):
        from . import clusters
        state = clusters.browser(context)
        bsp = clusters.selected_bsp(state)
        try:
            with transaction(preview_reads(context.scene, Path(state.source), Path(state.root))):
                mask = scenario_wetness.read(state.source, state.root, bsp.path)
            image = preview_image(mask, state.root)
            if not bpy.app.background:
                windows = set(context.window_manager.windows)
                if bpy.ops.screen.area_dupli('INVOKE_DEFAULT') != {'FINISHED'}:
                    raise RuntimeError('Could not open the wetness mask viewer.')
                window = next((item for item in context.window_manager.windows if item not in windows), None)
                if window is None:
                    raise RuntimeError('Could not open the wetness mask viewer.')
                area = window.screen.areas[0]
                area.type = 'IMAGE_EDITOR'
                area.spaces.active.image = image
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_PreviewClusterWetness(bpy.types.Operator):
    bl_idname = 'nwo.preview_cluster_wetness'
    bl_label = 'Preview Surface Wetness'
    bl_description = 'Show exposure values on the selected cluster or instance'

    hide: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        from . import clusters
        state = clusters.browser(context)
        bsp = clusters.selected_bsp(state) if state else None
        if not (bsp and state.view == 'WETNESS'):
            return False
        if state.wetness_target == 'CLUSTER':
            return state.cluster >= 0
        instance = selected_instance(state, bsp)
        return instance is not None and instance.probe is None

    def execute(self, context):
        from . import clusters
        state = clusters.browser(context)
        bsp = clusters.selected_bsp(state)
        if self.hide:
            clear_preview()
        else:
            try:
                load_preview(context.scene, state, bsp)
            except (OSError, ValueError, RuntimeError) as exc:
                self.report({'ERROR'}, str(exc))
                return {'CANCELLED'}
        clusters.redraw()
        return {'FINISHED'}


class NWO_OT_LoadWetnessInstances(bpy.types.Operator):
    bl_idname = 'nwo.load_wetness_instances'
    bl_label = 'Load BSP Instances'

    def execute(self, context):
        from . import clusters
        state = clusters.browser(context)
        bsp = clusters.selected_bsp(state) if state else None
        if bsp is None:
            return {'CANCELLED'}
        try:
            load_instances(context.scene, state, bsp)
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        clusters.redraw()
        return {'FINISHED'}


class NWO_OT_SetWetnessProbe(bpy.types.Operator):
    bl_idname = 'nwo.set_wetness_probe'
    bl_label = 'Set Probe Exposure'
    bl_description = 'Set the selected instance’s uniform exposure to rain'
    bl_options = {'UNDO'}

    exposure: bpy.props.FloatProperty(name='Exposure', min=0., max=1., subtype='FACTOR', options={'SKIP_SAVE'})

    def invoke(self, context, event):
        from . import clusters
        state = clusters.browser(context)
        bsp = clusters.selected_bsp(state) if state else None
        instance = selected_instance(state, bsp)
        if instance is None or instance.probe is None:
            return {'CANCELLED'}
        self.selection = preview_key(state, bsp), _instances[1].probe_stamp
        try:
            self.exposure = probe_value(context.scene, state, bsp, instance) / 127
        except ValueError as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return context.window_manager.invoke_props_dialog(self)

    def execute(self, context):
        from . import clusters
        state = clusters.browser(context)
        bsp = clusters.selected_bsp(state) if state else None
        instance = selected_instance(state, bsp)
        if instance is None or instance.probe is None:
            return {'CANCELLED'}
        mask = _instances[1]
        selection = preview_key(state, bsp), mask.probe_stamp
        try:
            if getattr(self, 'selection', selection) != selection:
                raise ValueError('The selected wetness probe changed. Open its exposure control again.')
            if (Path(state.root) / mask.data).resolve().parent != Path(state.source).parent:
                raise ValueError('Give this scenario its own wetness data tag before editing its probes.')
            probe_value(context.scene, state, bsp, instance)
        except ValueError as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        changes = drafts(context.scene)
        masks = changes.setdefault(state.source, {'root': state.root, 'masks': {}})['masks']
        row = masks.setdefault(bsp.path, dict(bitmap=mask.bitmap, stamp=mask.stamp, layout=mask.layout))
        before = dict(row.get('probes', ()))
        after = before.copy()
        value = round(self.exposure * 127)
        if value == mask.probes[instance.probe]:
            after.pop(instance.probe, None)
        else:
            after[instance.probe] = value
        if before == after:
            return {'CANCELLED'}
        row.update(probe_stamp=mask.probe_stamp, probes=sorted(after.items()))
        store(context.scene, state, bsp, changes, masks, row)
        clusters.redraw()
        return {'FINISHED'}


class NWO_OT_FrameWetnessInstance(bpy.types.Operator):
    bl_idname = 'nwo.frame_wetness_instance'
    bl_label = 'Frame Instance'

    def execute(self, context):
        from . import clusters
        from .objectives import frame_points
        from .. import game_view
        state = clusters.browser(context)
        bsp = clusters.selected_bsp(state) if state else None
        instance = selected_instance(state, bsp)
        if instance is None:
            return {'CANCELLED'}
        coordinates = CoordinateSystem.from_scene(context.scene.nwo)
        live = game_view._live
        if live is not None and live.window == context.window and live.camera_source == 'GAME':
            live.set_camera_source('BLENDER')
        if _preview_key == preview_key(state, bsp):
            bounds = _surface.positions.min(axis=0), _surface.positions.max(axis=0)
        else:
            bounds = instance.bounds or (instance.center,)
        points = [coordinates.position(point, world_units=True) for point in bounds]
        return {'FINISHED'} if frame_points(context.screen, points, coordinates.distance(2, world_units=True)) else {'CANCELLED'}


class NWO_OT_DiscardWetnessEdits(bpy.types.Operator):
    bl_idname = 'nwo.discard_wetness_edits'
    bl_label = 'Discard Wetness Edits'
    bl_options = {'UNDO'}

    def execute(self, context):
        from . import clusters
        state = clusters.browser(context)
        changes = drafts(context.scene)
        if state is None or state.source not in changes:
            return {'CANCELLED'}
        del changes[state.source]
        context.scene[DRAFT] = json.dumps(changes, separators=(',', ':'))
        notify_live(context.scene, state.source)
        refresh()
        return {'FINISHED'}


class NWO_OT_RetryLiveWetness(bpy.types.Operator):
    bl_idname = 'nwo.retry_live_wetness'
    bl_label = 'Retry Wetness Sync'

    def execute(self, context):
        from . import clusters
        state = clusters.browser(context)
        sampler = live_sampler(context.scene, state.source) if state else None
        if sampler is None:
            return {'CANCELLED'}
        sampler.restore()
        return {'FINISHED'}


def register_history():
    bpy.app.handlers.undo_post.append(refresh)
    bpy.app.handlers.redo_post.append(refresh)


def unregister_history():
    for handlers in (bpy.app.handlers.undo_post, bpy.app.handlers.redo_post):
        handlers.remove(refresh)
    if bpy.app.timers.is_registered(refresh):
        bpy.app.timers.unregister(refresh)
