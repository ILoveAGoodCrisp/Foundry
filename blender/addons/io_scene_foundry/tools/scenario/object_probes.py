"""Inspect baked scenery and machine lighting in the BSP workspace."""
from pathlib import Path

import bpy

from ...tags import scenario_structure_inspection as tags
from ...tags.scenario_save_history import transaction


_binding = None
_rows = ()


def binding(state, bsp):
    return (state.scene.session_uid, state.source, state.root, bsp.path) if bsp and state.scene else None


def clear(state=None):
    global _binding, _rows
    _binding, _rows = None, ()
    if state is not None:
        state.object_probes.clear()


def selected(state, bsp):
    if _binding and _binding == binding(state, bsp) and 0 <= state.object_probe < len(_rows):
        return _rows[state.object_probe]
    return None


def assigned_airprobe(context, state, probe):
    """Use the current placement marker when the author has imported it."""
    from ..haloscript_transform import sample
    from . import object_edits, objects

    path, root = Path(state.source), Path(state.root)
    marker = object_edits.find_placement(context.scene, path, root, probe.identifier.encode(), allow_unloaded=True)
    if marker is None:
        return probe.placement.lighting_group, probe.placement.origin
    field = objects.placement_probe_property('reach', probe.block)
    group = getattr(marker.nwo, field, '') if field else ''
    if not group:
        return '', None
    transform = sample(context, ob=marker, selected_only=False, include_dropped=True, game='reach')
    return group, transform.position


def load(state, bsp):
    global _binding, _rows
    from .wetness import preview_reads
    with transaction(preview_reads(state.scene, Path(state.source), Path(state.root))):
        rows = tags.read_object_probes(state.source, state.root, bsp.path)
    previous = selected(state, bsp)
    state.object_probes.clear()
    for row in rows:
        state.object_probes.add().name = row.label
    _binding, _rows = binding(state, bsp), rows
    # Refresh can insert or reorder baked rows. Keep the same object selected.
    matches = [i for i, row in enumerate(rows) if previous and previous.identifier and row.identifier
               and (row.block, row.identifier.key) == (previous.block, previous.identifier.key)]
    state.object_probe = matches[0] if len(matches) == 1 else 0


def refresh(state, bsp):
    from . import workspaces
    if not _binding:
        return
    workspace = bpy.context.workspace
    if (state and workspaces.mode(workspace) == 'BSP' and workspaces.editing_source(workspace, state.source)
            and state.view == 'PROBES' and state.probe_kind == 'OBJECTS' and _binding == binding(state, bsp)):
        try:
            load(state, bsp)
            return
        except (OSError, RuntimeError, ValueError) as exc:
            state.status = str(exc)
    clear(state)


class NWO_OT_LoadBspObjectProbes(bpy.types.Operator):
    bl_idname = 'nwo.load_bsp_object_probes'
    bl_label = 'Load Object Probes'
    bl_description = 'Inspect the baked scenery and machine lighting records for this BSP'

    def execute(self, context):
        from . import clusters
        state = clusters.browser(context)
        bsp = clusters.selected_bsp(state) if state else None
        if not bsp or state.view not in {'WETNESS', 'PROBES'}:
            return {'CANCELLED'}
        try:
            load(state, bsp)
        except (OSError, ValueError, RuntimeError) as exc:
            clear(state)
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        state.probe_kind = 'OBJECTS'
        state.view = 'PROBES'
        clusters.redraw()
        return {'FINISHED'}


def draw_list(layout, context, state, bsp):
    layout.prop_search(state, 'bsp', state, 'bsps')
    if not bsp:
        return
    if _binding != binding(state, bsp):
        layout.operator('nwo.load_bsp_object_probes', icon='LIGHTPROBE_SPHERE')
        return
    row = layout.row(align=True)
    row.label(text=f'{len(_rows)} baked object probes')
    row.operator('nwo.load_bsp_object_probes', text='', icon='FILE_REFRESH')
    if not _rows:
        return
    layout.template_list('UI_UL_list', 'foundry_object_probes', state, 'object_probes', state, 'object_probe', rows=6)
    probe = selected(state, bsp)
    if probe is None:
        return
    if frame_positions(probe):
        layout.operator('nwo.frame_bsp_inspection', text='Frame Machine Samples' if probe.bounds else 'Frame Placement Origin',
                        icon='VIEWZOOM')
        layout.prop(state, 'xray')
    if probe.placement:
        row = layout.row()
        row.enabled = context.mode == 'OBJECT'
        op = row.operator('nwo.scenario_editing', text='Edit Source Placement', icon='OBJECT_DATA')
        op.mode, op.scenario, op.placement_identifier = 'OBJECTS', state.source, probe.identifier.encode()


def draw_inspector(layout, probe):
    if probe is None:
        return
    layout.label(text=probe.label)
    if probe.identifier:
        layout.label(text=f'Scenario object ID {probe.identifier.uid:08X}')
    if not probe.placement:
        layout.label(text='Multiple placements share this ID.' if probe.placements else 'No matching source placement.', icon='INFO')
    else:
        if probe.placement.lighting_group:
            layout.label(text=f'Saved lighting group · {probe.placement.lighting_group}')
        else:
            layout.label(text='Saved placement uses automatic lighting.')
        layout.operator('nwo.load_wetness_airprobes', text='Inspect Assigned Airprobes',
                        icon='LIGHTPROBE_SPHERE').scope = 'PLACEMENT'
    if probe.block == 'machines':
        layout.label(text=f'{len(probe.samples)} baked sample positions')
    elif probe.placement and probe.placement.origin is not None:
        layout.label(text='Cross marks the saved placement origin.')


def frame_positions(probe):
    if probe.bounds:
        return (*probe.bounds, *probe.samples)
    return (probe.placement.origin,) if probe.placement and probe.placement.origin is not None else ()


def lines(probe, coordinates):
    from .navigation import box_lines
    from .structure_inspection import marker_lines
    positions = probe.samples if probe.bounds else frame_positions(probe)
    size = coordinates.distance(.12, world_units=True)
    markers = [vertex for point in positions for vertex in marker_lines(coordinates.position(point, world_units=True), size)]
    return markers, box_lines(probe.bounds, coordinates)
