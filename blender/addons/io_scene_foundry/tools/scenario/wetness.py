from dataclasses import replace
from functools import lru_cache
import json
from math import dist
from pathlib import Path
import bpy
from bpy.app.handlers import persistent
import numpy as np

from ...tags import scenario_wetness, scenario_wetness_build
from ...tags.backend import read_only_tags
from ...tags.scenario import ScenarioDocument
from ...tags.scenario_save_history import transaction
from ...coordinate_system import CoordinateSystem
from .cluster_overlay import ClusterOverlay
from .objective_overlay import Overlay
from . import wetness_build


_surface = _baseline = _preview_key = _instances = None
_brush_patch = None
_airprobes = None
_atlas_cache = None
brush_cursor = None
_overlay = ClusterOverlay()
_probe_overlay = Overlay()
DRAFT = 'foundry_wetness_edits'


def clear_preview():
    global _surface, _baseline, _preview_key, brush_cursor, _brush_patch
    _surface = _baseline = _preview_key = brush_cursor = _brush_patch = None
    _overlay.clear()


def preview_key(state, bsp):
    if state.wetness_target == 'AIR':
        index = state.wetness_airprobe
    elif state.wetness_target == 'CLUSTER' and state.wetness_all_clusters:
        index = ('ALL', state.wetness_include_instances)
    else:
        index = state.wetness_instance if state.wetness_target == 'INSTANCE' else state.cluster
    return state.scene.session_uid, state.source, state.root, bsp.path, state.wetness_target, index


def clear_instances(state=None):
    global _instances, _airprobes
    _instances = _airprobes = None
    _probe_overlay.clear()
    if state is not None:
        state.wetness_instances.clear()
        state.wetness_airprobes.clear()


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


def baked_airprobes(state, bsp):
    if (bsp is not None and state.view == 'WETNESS' and state.wetness_target == 'AIR' and _airprobes is not None
            and _airprobes[0] == preview_key(state, bsp)[:4]):
        return _airprobes[1]
    return None


def load_airprobes(scene, state, bsp, *, group=None):
    with transaction(preview_reads(scene, Path(state.source), Path(state.root))):
        rows, mask = scenario_wetness.read_airprobes(state.source, state.root, bsp.path,
                                                  allow_unbound=True, with_mask=True)
    cache_airprobes(scene, state, bsp, rows, mask, group)


def airprobe_draft(scene, state, bsp, mask):
    scenario = cached_drafts(scene.get(DRAFT, '{}')).get(state.source, {})
    if scenario and Path(scenario['root']) != Path(state.root):
        raise ValueError('Open the original project before editing its wetness probes.')
    draft = scenario.get('masks', {}).get(bsp.path, {})
    if (draft and draft['layout'] != mask.layout
            or (draft.get('probes') or has_airprobe_draft(draft)) and draft.get('probe_stamp') != mask.probe_stamp
            or has_airprobe_draft(draft) and draft.get('airprobe_layout') != mask.airprobes.stamp):
        raise ValueError('The baked airprobe or wetness binding changed. Reopen the mask before editing exposure.')
    return draft


def has_airprobe_draft(row):
    return bool(row.get('airprobes')) or row.get('airprobes_enabled') is not None


def cache_airprobes(scene, state, bsp, rows, mask, group=None):
    global _airprobes
    key = preview_key(state, bsp)[:4]
    previous = _airprobes if _airprobes and _airprobes[0] == key else None
    if mask is not None:
        pending = dict(airprobe_draft(scene, state, bsp, mask).get('airprobes', ()))
        rows = tuple(replace(probe, exposed=pending[probe.index]) if probe.index in pending else probe for probe in rows)
    if group is None:
        group = previous[2] if previous else ''
    if group:
        rows = tuple(probe for probe in rows if probe.name == group)
    if previous is None or previous[1:3] != (rows, group) or len(state.wetness_airprobes) != len(rows):
        index = state.wetness_airprobe
        old = previous[1][index] if previous and 0 <= index < len(previous[1]) else None
        state.wetness_airprobes.clear()
        for i, probe in enumerate(rows):
            exposure = {True: 'Exposed', False: 'Sheltered', None: 'No wetness data'}[probe.exposed]
            label = f'Sample {i + 1}' if group else probe.name or f'Airprobe {probe.index}'
            state.wetness_airprobes.add().name = f'{label} · {exposure}'
        selection = 0
        if old is not None:
            matches = [i for i, probe in enumerate(rows) if (probe.name, probe.position) == (old.name, old.position)]
            selection = next((i for i in matches if rows[i].index == old.index), matches[0] if len(matches) == 1 else 0)
        state.wetness_airprobe = selection
    _airprobes = key, rows, group, mask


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
                                      tuple(tuple(probe) for probe in row.get('probes', ())), row.get('probe_stamp', ''),
                                      tuple(tuple(probe) for probe in row.get('airprobes', ())), row.get('airprobe_layout', ''),
                                      row.get('airprobes_enabled'))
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
    from . import airprobe_build, save_history
    return scenario_wetness_build.preview_reads(wetness_build.build_for(scene, path, root), save_history.floor_reads(scene, path),
                                               airprobe_build=airprobe_build.build_for(scene, path))


def desired_surface(surface, edit):
    if (surface.bitmap, surface.stamp, surface.layout) != (edit.bitmap, edit.stamp, edit.layout):
        raise ValueError('The wetness data changed on disk. Reopen the original mask or discard the staged changes.')
    exposure = surface.exposed.copy()
    if edit.samples:
        changes = np.asarray(edit.samples, dtype=np.int64)
        slots, present = surface.sample_slots(changes[:, 0])
        exposure[slots] = changes[present, 1]
    return replace(surface, exposed=exposure)


def load_preview(scene, state, bsp):
    global _surface, _baseline, _preview_key, _brush_patch
    path, root = Path(state.source), Path(state.root)
    with transaction(preview_reads(scene, path, root)):
        if state.wetness_target == 'INSTANCE':
            selection = {'instance': state.wetness_instance}
        else:
            selection = {'cluster': state.cluster, 'all_clusters': state.wetness_all_clusters,
                         'include_instances': state.wetness_include_instances}
        base = scenario_wetness.read(path, root, bsp.path, **selection)
    edit = next((row for row in edit_for(scene, path, root) if row.bsp == bsp.path), None)
    _surface = desired_surface(base, edit) if edit and edit.samples else base
    _baseline = base
    _brush_patch = None
    _preview_key = preview_key(state, bsp)


def brush_patch():
    global _brush_patch
    if _brush_patch is None:
        from .wetness_brush import Patch, PartitionedPatch
        _brush_patch = PartitionedPatch(_baseline) if _baseline.parts else Patch(_baseline)
    return _brush_patch


def set_preview(exposure):
    global _surface
    _surface = replace(_baseline, exposed=exposure)


def displayed_surface(context):
    from . import clusters, workspaces
    if workspaces.mode(context.workspace) != 'BSP' or _baseline is None:
        return None
    state = clusters.browser(context)
    if state is None or state.view != 'WETNESS':
        return None
    bsp = clusters.selected_bsp(state)
    if bsp is not None and _preview_key == preview_key(state, bsp):
        return state, bsp
    return None


def require_owned_bitmap(state):
    if (Path(state.root) / _baseline.bitmap).resolve().parent != Path(state.source).resolve().parent:
        raise ValueError('Give this scenario its own wetness bitmap in its scenario folder before editing exposure.')


def stage_stroke(scene, state, bsp, exposure):
    base = _baseline
    changes = drafts(scene)
    masks = changes.setdefault(state.source, {'root': state.root, 'masks': {}})['masks']
    row = masks.setdefault(bsp.path, {})
    before = dict(row.get('samples', ()))
    _, present = base.sample_slots(np.fromiter(before, dtype=np.int64, count=len(before)))
    after = {sample: value for (sample, value), inside in zip(before.items(), present) if not inside}
    changed = np.flatnonzero(exposure != base.exposed)
    after.update(zip(base.samples[changed].tolist(), exposure[changed].tolist()))
    if after == before:
        return False
    row.update(bitmap=base.bitmap, stamp=base.stamp, layout=base.layout, samples=sorted(after.items()))
    store(scene, state, bsp, changes, masks, row)
    refresh_atlases(scene, source=state.source, bsp=bsp.path)
    return True


def store(scene, state, bsp, changes, masks, row):
    if not (row.get('samples') or row.get('probes') or has_airprobe_draft(row)):
        masks.pop(bsp.path, None)
        if not masks:
            del changes[state.source]
    scene[DRAFT] = json.dumps(changes, separators=(',', ':'))
    notify_live(scene, state.source)


def probe_state(scene, state, bsp, instance):
    mask = _instances[1]
    scenario = cached_drafts(scene.get(DRAFT, '{}')).get(state.source, {})
    if scenario and Path(scenario['root']) != Path(state.root):
        raise ValueError('Open the original project before editing its wetness probes.')
    draft = scenario.get('masks', {}).get(bsp.path, {})
    probes = draft.get('probes', ())
    if (draft and draft['layout'] != mask.layout
            or (probes or has_airprobe_draft(draft)) and draft.get('probe_stamp') != mask.probe_stamp):
        raise ValueError('The wetness probe tag changed on disk. Reload the instances before editing.')
    for index, value in probes:
        if index == instance.probe:
            return value, True
    saved = mask.probes[instance.probe]
    return (saved if 0 <= saved <= 127 else 0), False


def probe_value(scene, state, bsp, instance):
    return probe_state(scene, state, bsp, instance)[0]


@persistent
def refresh(_=None):
    global _airprobes
    from . import clusters
    context = bpy.context
    refresh_atlases()
    state = clusters.browser(context) if context.scene else None
    bsp = clusters.selected_bsp(state) if state else None
    from . import object_probes
    object_probes.refresh(state, bsp)
    if baked_airprobes(state, bsp) is not None:
        try:
            load_airprobes(context.scene, state, bsp)
        except (OSError, ValueError, RuntimeError):
            clear_instances(state)
    else:
        _airprobes = None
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
    if (updates or (_preview_key and _preview_key[1] == str(path))
            or (_airprobes and _airprobes[0][1] == str(path)) or any(open_atlases(scene, source=str(path)))):
        refresh_after_save()

    def restore():
        if updates:
            scene[DRAFT] = prior
        notify_live(scene, path)
        refresh_after_save()

    return restore


def draw_exposure(context, state, bsp):
    probes = baked_airprobes(state, bsp)
    if probes:
        from .structure_inspection import marker_lines
        coordinates = CoordinateSystem.from_scene(context.scene.nwo)
        def vertices():
            groups = ([], [], [], [])
            for i, probe in enumerate(probes):
                center = coordinates.position(probe.position, world_units=True)
                size = coordinates.distance(.12, world_units=True)
                groups[2 if probe.exposed is None else int(probe.exposed)].extend(marker_lines(center, size))
                if i == state.wetness_airprobe:
                    groups[3].extend(marker_lines(center, size * 1.8))
            return groups
        _probe_overlay.draw_geometry((probes, state.wetness_airprobe, coordinates), vertices,
                                     (True, True, True, True), ((.95,.57,.14,1.), (.16,.66,1.,1.), (.6,.6,.6,1.), (1.,1.,1.,.9)),
                                     (3., 3., 3., 1.), xray=state.xray)
        return
    if bsp is not None and _preview_key == preview_key(state, bsp):
        coordinates = CoordinateSystem.from_scene(context.scene.nwo)
        _overlay.draw_wetness(_surface, coordinates, xray=state.xray)
        if brush_cursor is not None and brush_cursor.surface is _baseline:
            brush_cursor.draw(context, coordinates, state.xray)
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
        layout.prop(state, 'wetness_all_clusters')
        if state.wetness_all_clusters:
            layout.prop(state, 'wetness_include_instances')
        else:
            layout.template_list('UI_UL_list', 'foundry_wetness_clusters', state, 'clusters', state, 'cluster', rows=5)
    elif state.wetness_target == 'AIR':
        probes = baked_airprobes(state, bsp)
        if probes is None:
            layout.operator('nwo.load_wetness_airprobes', icon='LIGHTPROBE_SPHERE')
        else:
            row = layout.row(align=True)
            group = _airprobes[2]
            row.label(text=f'{group} · {len(probes)} samples' if group else f'{len(probes)} baked airprobes')
            row.operator('nwo.load_wetness_airprobes', text='', icon='FILE_REFRESH')
            if group:
                layout.operator('nwo.load_wetness_airprobes', text='Show All BSP Airprobes', icon='FILTER').scope = 'ALL'
            if probes:
                layout.template_list('UI_UL_list', 'foundry_wetness_airprobes', state, 'wetness_airprobes', state, 'wetness_airprobe', rows=6)
                row = layout.row(align=True)
                row.operator('nwo.frame_wetness_instance', text='Frame Airprobe', icon='VIEWZOOM')
                row.operator('nwo.edit_wetness_airprobe', icon='GREASEPENCIL')
                if group and len(probes) > 1:
                    layout.operator('nwo.frame_wetness_instance', text='Frame Group', icon='VIEWZOOM').group = True
                elif not group and 0 <= state.wetness_airprobe < len(probes) and probes[state.wetness_airprobe].name:
                    layout.operator('nwo.load_wetness_airprobes', text='Show Selected Group', icon='FILTER').scope = 'SELECTED_GROUP'
                if _airprobes[3] is not None and 0 <= state.wetness_airprobe < len(probes):
                    probe = probes[state.wetness_airprobe]
                    mask = _airprobes[3]
                    try:
                        draft = airprobe_draft(state.scene, state, bsp, mask)
                        enabled = scenario_wetness.airprobe_offset(mask.airprobes, draft.get('airprobes_enabled')) == 0
                    except ValueError as exc:
                        layout.label(text=str(exc), icon='ERROR')
                        enabled = mask.airprobes.offset == 0
                    controls = layout.row(align=True)
                    controls.operator_context = 'EXEC_DEFAULT'
                    mode = controls.operator('nwo.set_wetness_airprobe', text='Use Baked Exposure', depress=enabled)
                    mode.mode = 'DISABLE' if enabled else 'ENABLE'
                    controls = layout.row(align=True)
                    controls.operator_context = 'EXEC_DEFAULT'
                    controls.operator('nwo.set_wetness_airprobe', text='Exposed', depress=probe.exposed).mode = 'EXPOSED'
                    controls.operator('nwo.set_wetness_airprobe', text='Sheltered', depress=not probe.exposed).mode = 'SHELTERED'
                    restore = controls.row(align=True)
                    restore.enabled = probe.exposed != mask.airprobes.rows[probe.index].exposed
                    restore.operator('nwo.set_wetness_airprobe', text='', icon='LOOP_BACK').mode = 'RESTORE'
                    if group and len(probes) > 1:
                        layout.menu('NWO_MT_AirprobeGroupExposure', icon='MOD_MASK')
                layout.prop(state, 'xray')
        layout.operator('nwo.load_bsp_object_probes', text='Inspect Object Lighting Probes', icon='LIGHTPROBE_SPHERE')
    elif instance is None:
        layout.operator('nwo.load_wetness_instances', icon='FILE_REFRESH')
    else:
        layout.template_list('UI_UL_list', 'foundry_wetness_instances', state, 'wetness_instances', state, 'wetness_instance', rows=6)
        layout.operator('nwo.frame_wetness_instance', icon='VIEWZOOM')
    if instance is not None and instance.probe is not None:
        row = layout.row(align=True)
        row.operator_context = 'INVOKE_DEFAULT'
        try:
            value, edited = probe_state(state.scene, state, bsp, instance)
        except ValueError as exc:
            layout.label(text=str(exc), icon='ERROR')
        else:
            row.operator('nwo.set_wetness_probe', text=f'Set Probe Exposure ({value / 127:.0%})', icon='LIGHTPROBE_SPHERE')
            restore = row.row(align=True)
            restore.enabled = edited
            restore.operator('nwo.set_wetness_probe', text='', icon='LOOP_BACK').restore_saved = True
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
        row.operator('nwo.wetness_brush', text='Restore Brush').restore_saved = True
        row = layout.row(align=True)
        row.operator('nwo.set_surface_wetness', text='Fill Exposed').action = 'EXPOSE'
        row.operator('nwo.set_surface_wetness', text='Fill Sheltered').action = 'SHELTER'
        row.operator('nwo.set_surface_wetness', text='', icon='LOOP_BACK').action = 'RESTORE'


def open_atlases(scene=None, *, source=None, bsp=None):
    images = {area.spaces.active.image for window in bpy.context.window_manager.windows if window.screen
              for area in window.screen.areas if area.type == 'IMAGE_EDITOR'}
    return (image for image in images if image and image.get('foundry_wetness_scene')
            and (scene is None or image['foundry_wetness_scene'] == scene)
            and (source is None or image.get('foundry_wetness_source') == source)
            and (bsp is None or image.get('foundry_wetness_bsp') == bsp))


def preview_image(mask, tags_root, *, scene=None, source=None, edit=None, image=None):
    if edit is not None:
        scenario_wetness.validate_edit(mask, edit)
    pixels = mask.pixels()
    if edit is not None and edit.samples:
        pixels = np.array(pixels, copy=True, order='C')
        scenario_wetness.apply_samples(pixels, edit.samples)
    pixels = pixels[::-1].astype(np.float32)
    pixels *= 1. / 255.
    key = str(Path(tags_root) / mask.bitmap)
    if image is None:
        if scene is None:
            image = next((item for item in bpy.data.images if item.get('foundry_wetness_atlas') == key), None)
        else:
            image = next((item for item in bpy.data.images if item.get('foundry_wetness_scene') == scene
                          and item.get('foundry_wetness_source') == source
                          and item.get('foundry_wetness_root') == str(tags_root)
                          and item.get('foundry_wetness_bsp') == mask.bsp), None)
    if image is None:
        image = bpy.data.images.new(f'{Path(mask.bsp).stem} Wetness', mask.width, mask.height,
                                    alpha=True, float_buffer=True, is_data=True)
    elif tuple(image.size) != (mask.width, mask.height):
        image.scale(mask.width, mask.height)
    image['foundry_wetness_atlas'] = key
    if scene is not None:
        image['foundry_wetness_scene'] = scene
        image['foundry_wetness_source'] = source
        image['foundry_wetness_root'] = str(tags_root)
        image['foundry_wetness_bsp'] = mask.bsp
    if 'foundry_wetness_error' in image:
        del image['foundry_wetness_error']
        image.name = f'{Path(mask.bsp).stem} Wetness'
    image.alpha_mode = 'CHANNEL_PACKED'
    image.pixels.foreach_set(pixels.ravel())
    image.update()
    return image


def load_atlas(scene, source, root, bsp, *, image=None, cached=False):
    global _atlas_cache
    key = scene.session_uid, source, root, bsp
    mask = _atlas_cache[1] if cached and _atlas_cache and _atlas_cache[0] == key else None
    if (mask is None or _baseline is None
            or (mask.bitmap, mask.stamp, mask.layout) != (_baseline.bitmap, _baseline.stamp, _baseline.layout)):
        with transaction(preview_reads(scene, Path(source), Path(root))):
            mask = scenario_wetness.read(source, root, bsp)
    edit = next((row for row in edit_for(scene, Path(source), Path(root)) if row.bsp == bsp), None)
    image = preview_image(mask, root, scene=scene, source=source, edit=edit, image=image)
    _atlas_cache = key, mask
    return image


def unavailable(image, message):
    image.scale(1, 1)
    image.pixels.foreach_set((0., 0., 0., 0.))
    image.update()
    image['foundry_wetness_error'] = message
    image.name = f'{Path(image["foundry_wetness_bsp"]).stem} Wetness (Unavailable)'


def refresh_atlases(scene=None, *, source=None, bsp=None):
    # Committing a stroke can reuse the current mask source. Rebuild and history
    # changes must reopen the source through the current save checkpoint.
    for image in open_atlases(scene, source=source, bsp=bsp):
        try:
            load_atlas(image['foundry_wetness_scene'], image['foundry_wetness_source'], image['foundry_wetness_root'],
                       image['foundry_wetness_bsp'], image=image, cached=bsp is not None)
        except (OSError, ValueError, RuntimeError) as exc:
            unavailable(image, str(exc))


class NWO_OT_InspectWetnessMask(bpy.types.Operator):
    bl_idname = 'nwo.inspect_wetness_mask'
    bl_label = 'Open Wetness Mask'
    bl_description = 'Inspect the vertex wetness texture with this scene’s staged paint'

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
            image = load_atlas(context.scene, state.source, state.root, bsp.path)
        except (OSError, ValueError, RuntimeError) as exc:
            for image in open_atlases(context.scene, source=state.source, bsp=bsp.path):
                unavailable(image, str(exc))
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        try:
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
    bl_description = 'Show exposure values for the chosen clusters or instance'

    hide: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        from . import clusters
        state = clusters.browser(context)
        bsp = clusters.selected_bsp(state) if state else None
        if not (bsp and state.view == 'WETNESS'):
            return False
        if state.wetness_target == 'CLUSTER':
            return state.wetness_all_clusters or state.cluster >= 0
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


class NWO_OT_SetSurfaceWetness(bpy.types.Operator):
    bl_idname = 'nwo.set_surface_wetness'
    bl_label = 'Set Surface Exposure'
    bl_options = {'UNDO'}

    action: bpy.props.EnumProperty(name='Exposure', items=(
        ('EXPOSE', 'Fill Exposed', 'Expose every vertex on the displayed surface to rain'),
        ('SHELTER', 'Fill Sheltered', 'Shelter every vertex on the displayed surface from rain'),
        ('RESTORE', 'Restore Saved Exposure', 'Restore each vertex on the displayed surface to its saved exposure')),
        options={'SKIP_SAVE'})

    @classmethod
    def description(cls, context, properties):
        return properties.bl_rna.properties['action'].enum_items[properties.action].description

    @classmethod
    def poll(cls, context):
        return displayed_surface(context) is not None

    def execute(self, context):
        from . import clusters
        target = displayed_surface(context)
        if target is None:
            return {'CANCELLED'}
        state, bsp = target
        try:
            require_owned_bitmap(state)
        except ValueError as exc:
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}
        exposure = _baseline.exposed
        if self.action != 'RESTORE':
            exposure = np.full_like(exposure, self.action == 'EXPOSE')
        if not stage_stroke(context.scene, state, bsp, exposure):
            return {'CANCELLED'}
        set_preview(exposure)
        clusters.redraw()
        return {'FINISHED'}


class NWO_OT_SetWetnessProbe(bpy.types.Operator):
    bl_idname = 'nwo.set_wetness_probe'
    bl_label = 'Set Probe Exposure'
    bl_description = 'Set the selected instance’s uniform exposure to rain'
    bl_options = {'UNDO'}

    exposure: bpy.props.FloatProperty(name='Exposure', min=0., max=1., subtype='FACTOR', options={'SKIP_SAVE'})
    restore_saved: bpy.props.BoolProperty(options={'SKIP_SAVE', 'HIDDEN'})

    @classmethod
    def description(cls, context, properties):
        if properties.restore_saved:
            return 'Restore the selected instance’s saved probe exposure'
        return cls.bl_description

    def invoke(self, context, event):
        if self.restore_saved:
            return self.execute(context)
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
            if mask.instance_offsets.count((instance.probe, True)) != 1:
                raise ValueError('Multiple instances share this wetness probe. Its exposure cannot be changed individually.')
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
        if self.restore_saved or value == mask.probes[instance.probe]:
            after.pop(instance.probe, None)
        else:
            after[instance.probe] = value
        if before == after:
            return {'CANCELLED'}
        row.update(probe_stamp=mask.probe_stamp, probes=sorted(after.items()))
        store(context.scene, state, bsp, changes, masks, row)
        clusters.redraw()
        return {'FINISHED'}


class NWO_OT_LoadWetnessAirprobes(bpy.types.Operator):
    bl_idname = 'nwo.load_wetness_airprobes'
    bl_label = 'Load Baked Airprobes'
    bl_description = 'Read airprobe positions and exposure from the selected BSP’s lightmap and wetness data'

    scope: bpy.props.EnumProperty(items=(('CURRENT', 'Current Group', ''), ('PLACEMENT', 'Placement Group', ''),
                                         ('SELECTED_GROUP', 'Selected Sample Group', ''),
                                         ('ALL', 'All BSP Airprobes', '')), options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def description(cls, context, properties):
        if properties.scope == 'PLACEMENT':
            return 'Open the assigned group and select the nearest baked sample in this BSP'
        if properties.scope == 'SELECTED_GROUP':
            return 'Show all baked samples that share the selected airprobe’s name'
        return cls.bl_description

    def execute(self, context):
        from . import clusters, object_probes
        state = clusters.browser(context)
        bsp = clusters.selected_bsp(state) if state else None
        if bsp is None:
            return {'CANCELLED'}
        group = None
        origin = None
        if self.scope == 'PLACEMENT':
            if state.view != 'PROBES' or state.probe_kind != 'OBJECTS':
                return {'CANCELLED'}
            selected = object_probes.selected(state, bsp)
            if not selected or not selected.placement:
                return {'CANCELLED'}
            try:
                group, origin = object_probes.assigned_airprobe(context, state, selected)
            except (OSError, ValueError, RuntimeError) as exc:
                self.report({'ERROR'}, str(exc))
                return {'CANCELLED'}
            if not group:
                self.report({'INFO'}, 'The placement uses automatic lighting.')
                return {'CANCELLED'}
        elif state.view != 'WETNESS' or state.wetness_target != 'AIR':
            return {'CANCELLED'}
        elif self.scope == 'ALL':
            group = ''
        elif self.scope == 'SELECTED_GROUP':
            rows = baked_airprobes(state, bsp)
            if not rows or not 0 <= state.wetness_airprobe < len(rows):
                return {'CANCELLED'}
            group = rows[state.wetness_airprobe].name
            if not group:
                self.report({'INFO'}, 'The selected sample has no airprobe group name.')
                return {'CANCELLED'}
        try:
            load_airprobes(context.scene, state, bsp, group=group)
        except (OSError, ValueError, RuntimeError) as exc:
            if self.scope != 'PLACEMENT':
                clear_instances(state)
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        if self.scope == 'PLACEMENT':
            state.view = 'WETNESS'
            state.wetness_target = 'AIR'
            rows = _airprobes[1]
            if not rows:
                self.report({'INFO'}, f'No baked samples for {group!r} in {bsp.name}.')
            elif origin is not None:
                state.wetness_airprobe = min(range(len(rows)),
                                             key=lambda i: (dist(origin, rows[i].position), -rows[i].index))
        clusters.redraw()
        return {'FINISHED'}


class NWO_OT_SetWetnessAirprobe(bpy.types.Operator):
    bl_idname = 'nwo.set_wetness_airprobe'
    bl_label = 'Set Airprobe Exposure'
    bl_options = {'UNDO'}

    mode: bpy.props.EnumProperty(items=(('EXPOSED', 'Exposed', 'Expose the selected airprobe to rain'),
                                        ('SHELTERED', 'Sheltered', 'Shelter the selected airprobe from rain'),
                                        ('RESTORE', 'Restore Saved', 'Restore the selected airprobe’s saved exposure'),
                                        ('ENABLE', 'Use Baked Exposure', 'Use the airprobe exposure samples for this BSP'),
                                        ('DISABLE', 'Use Default Exposure', 'Use Reach’s default airprobe exposure for this BSP')),
                                 options={'SKIP_SAVE'})
    group: bpy.props.BoolProperty(name='Edit Group', options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def description(cls, context, properties):
        if properties.group:
            return 'Change the exposure of every baked sample in the displayed airprobe group'
        return cls.bl_rna.properties['mode'].enum_items[properties.mode].description

    def execute(self, context):
        from . import clusters
        state = clusters.browser(context)
        bsp = clusters.selected_bsp(state) if state else None
        rows = baked_airprobes(state, bsp)
        if not rows or not 0 <= state.wetness_airprobe < len(rows) or _airprobes[3] is None:
            return {'CANCELLED'}
        selected, group, loaded = rows[state.wetness_airprobe], _airprobes[2], _airprobes[3]
        if self.group and (not group or self.mode in {'ENABLE', 'DISABLE'}):
            return {'CANCELLED'}
        indices = tuple(probe.index for probe in rows) if self.group else (selected.index,)
        path, root = Path(state.source), Path(state.root)
        try:
            with transaction(preview_reads(context.scene, path, root)):
                rows, mask = scenario_wetness.read_airprobes(path, root, bsp.path, with_mask=True)
            if (mask.layout != loaded.layout or mask.probe_stamp != loaded.probe_stamp
                    or mask.airprobes.stamp != loaded.airprobes.stamp):
                raise ValueError('The baked airprobe or wetness binding changed. Reopen the mask before editing exposure.')
            if (root / mask.data).resolve().parent != path.parent:
                raise ValueError('Give this scenario its own wetness data tag before editing its probes.')
            draft = airprobe_draft(context.scene, state, bsp, mask)
        except (OSError, RuntimeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        before = dict(draft.get('airprobes', ()))
        after = before.copy()
        enabled_before = draft.get('airprobes_enabled')
        enabled = enabled_before
        if self.mode in {'ENABLE', 'DISABLE'}:
            use_baked = self.mode == 'ENABLE'
            enabled = None if use_baked == (mask.airprobes.offset == 0) else use_baked
        else:
            value = self.mode == 'EXPOSED'
            for index in indices:
                if self.mode == 'RESTORE' or value == rows[index].exposed:
                    after.pop(index, None)
                else:
                    after[index] = value
        if after == before and enabled is enabled_before:
            return {'CANCELLED'}
        changes = drafts(context.scene)
        masks = changes.setdefault(state.source, {'root': state.root, 'masks': {}})['masks']
        row = masks.setdefault(bsp.path, dict(bitmap=mask.bitmap, stamp=mask.stamp, layout=mask.layout))
        row.update(probe_stamp=mask.probe_stamp, airprobes=sorted(after.items()), airprobe_layout=mask.airprobes.stamp,
                   airprobes_enabled=enabled)
        store(context.scene, state, bsp, changes, masks, row)
        cache_airprobes(context.scene, state, bsp, rows, mask)
        clusters.redraw()
        return {'FINISHED'}


class NWO_MT_AirprobeGroupExposure(bpy.types.Menu):
    bl_idname = 'NWO_MT_AirprobeGroupExposure'
    bl_label = 'Group Exposure'

    def draw(self, context):
        layout = self.layout
        layout.operator_context = 'EXEC_DEFAULT'
        for mode, label in (('EXPOSED', 'Expose Group'), ('SHELTERED', 'Shelter Group'), ('RESTORE', 'Restore Saved Group')):
            op = layout.operator('nwo.set_wetness_airprobe', text=label)
            op.mode, op.group = mode, True


class NWO_OT_EditWetnessAirprobe(bpy.types.Operator):
    bl_idname = 'nwo.edit_wetness_airprobe'
    bl_label = 'Edit Source Airprobe'
    bl_description = 'Select the matching scenario marker in Lighting Probes'
    bl_options = {'UNDO'}

    def execute(self, context):
        from . import airprobe_build, airprobes, clusters, workspaces
        state = clusters.browser(context)
        bsp = clusters.selected_bsp(state) if state else None
        rows = baked_airprobes(state, bsp)
        if not rows or state.view != 'WETNESS' or not 0 <= state.wetness_airprobe < len(rows):
            return {'CANCELLED'}
        selected = rows[state.wetness_airprobe]
        path, root = Path(state.source), Path(state.root)
        try:
            collection = airprobes.collection_for(context.scene, path)
            if collection is not None and Path(collection[airprobes.ROOT]) != root:
                raise ValueError('The airprobe markers belong to a different project.')
            masks = wetness_build.build_for(context.scene, path, root)
            bake = airprobe_build.build_for(context.scene, path)
            staged_rows = {sample.row for sample in bake.samples if sample.baked is not None} if bake else set()
            def matches(point):
                return point.name == selected.name and airprobes.same_position(point.position, selected.position)
            if collection is not None and masks and any(s.bsp == bsp.path and s.row in staged_rows for s in masks.sources):
                draft, objects = airprobes.collect(context, collection)
                markers = [ob for point, ob in zip(draft.after, objects, strict=True) if matches(point)]
            else:
                with transaction(preview_reads(context.scene, path, root)), read_only_tags(), \
                        ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as doc:
                    baseline = airprobes.decode(collection[airprobes.BASELINE]) if collection else airprobes.tags.read(doc)
                    indices = [point.index for point in baseline if matches(point)]
                    if len(indices) != 1:
                        raise ValueError('This baked position and name do not match a unique scenario airprobe.')
                    if collection is None:
                        airprobes.to_blender(doc, context.scene, context.scene.collection)
                        collection = airprobes.collection_for(context.scene, path)
                markers = [ob for ob in collection.objects if ob.nwo.marker_type == airprobes.tags.MARKER
                           and ob.nwo_airprobe.index == indices[0]]
            if len(markers) != 1:
                raise ValueError('This baked airprobe has no unique source marker in the current scene.')
            state.airprobe_collection = collection
            state.probe_kind = 'AIRPROBES'
            state.view = 'PROBES'
            workspaces.visibility_changed(None, context)
            airprobes.NWO_OT_AirprobeEdit.select(context, state, markers[0])
        except (OSError, RuntimeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        clusters.redraw()
        return {'FINISHED'}


class NWO_OT_FrameWetnessInstance(bpy.types.Operator):
    bl_idname = 'nwo.frame_wetness_instance'
    bl_label = 'Frame Instance'

    group: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def description(cls, context, properties):
        if properties.group:
            return 'Fit the viewport to all baked samples in the displayed airprobe group'
        return 'Fit the viewport to the selected instance or airprobe'

    def execute(self, context):
        from . import clusters
        from .objectives import frame_points
        from .. import game_view
        state = clusters.browser(context)
        bsp = clusters.selected_bsp(state) if state else None
        instance = selected_instance(state, bsp)
        probes = baked_airprobes(state, bsp)
        if self.group and (not probes or not _airprobes[2]):
            return {'CANCELLED'}
        if instance is None and not (probes and 0 <= state.wetness_airprobe < len(probes)):
            return {'CANCELLED'}
        coordinates = CoordinateSystem.from_scene(context.scene.nwo)
        live = game_view._live
        if live is not None and live.window == context.window and live.camera_source == 'GAME':
            live.set_camera_source('BLENDER')
        if probes:
            bounds = tuple(probe.position for probe in probes) if self.group else (probes[state.wetness_airprobe].position,)
        elif _preview_key == preview_key(state, bsp):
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
    bpy.app.handlers.load_post.append(reopen_atlases)
    bpy.app.handlers.undo_post.append(refresh)
    bpy.app.handlers.redo_post.append(refresh)


def unregister_history():
    global _atlas_cache
    _atlas_cache = None
    bpy.app.handlers.load_post.remove(reopen_atlases)
    for handlers in (bpy.app.handlers.undo_post, bpy.app.handlers.redo_post):
        handlers.remove(refresh)
    if bpy.app.timers.is_registered(refresh):
        bpy.app.timers.unregister(refresh)


@persistent
def reopen_atlases(_):
    global _atlas_cache
    _atlas_cache = None
    if any(open_atlases()):
        refresh_after_save()
