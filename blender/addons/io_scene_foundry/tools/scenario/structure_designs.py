"""Inspect Reach structure design slots and their zone-set membership."""
from pathlib import Path
from textwrap import wrap

import bpy

from ...coordinate_system import CoordinateSystem
from ...tags.scenario_structure_inspection import dependency_path, read_design_boundaries
from . import boundaries, workspaces, zone_sets
from .objective_overlay import Overlay


LIVE_PROBE = 'LIVE_STRUCTURE_DESIGN'
BOUNDARY_PREVIEW = 'STRUCTURE_DESIGN_BOUNDARIES'
VARIANTS = ('Shared', 'Local')
_probe_key = None
_preview_key = None
_outline = Overlay()


def clear():
    global _probe_key, _preview_key
    _probe_key = _preview_key = None
    _outline.clear()


def populate(state, designs):
    previous = state.design_index
    state.designs.clear()
    for index, design in enumerate(designs):
        row = state.designs.add()
        row.index, row.name = index, f'{index + 1} · {design.label}'
    state.design_index = min(max(0, previous), len(designs) - 1)


def selected(state, designs):
    if designs and 0 <= state.design_index < len(designs):
        return designs[state.design_index]


def current(context):
    from . import clusters, structure_inspection
    state = clusters.browser(context)
    if (state is None or state.view != 'DESIGNS' or workspaces.mode(context.workspace) != 'BSP'
            or not workspaces.editing_source(context.workspace, state.source)):
        return None, None, None
    designs = structure_inspection._catalogs.get('DESIGNS')
    draft = zone_sets.draft_for(context.scene)
    if not draft or not draft.baseline or (draft.source, draft.tags_root) != (state.source, state.root):
        return None, None, None
    return state, selected(state, designs), draft


def live_controller(context, state):
    from .. import game_view
    live = game_view._live
    controller = getattr(live, 'sapien_sync', None)
    if (controller and live.scene == context.scene and controller.root is not None and controller.source
            and (controller.root / controller.source) == Path(state.source)):
        return controller


def probe_key(controller, state, design):
    return id(controller), state.source, state.root, state.design_index, design


class NWO_OT_InspectLiveStructureDesign(bpy.types.Operator):
    bl_idname = 'nwo.inspect_live_structure_design'
    bl_label = 'Check Sapien Variant'
    bl_description = 'Ask Sapien which reference it resolves for this design slot'
    bl_options = {'INTERNAL'}

    def execute(self, context):
        global _probe_key
        from ...game import sapien_ceiling_collision
        from . import structure_inspection

        state, design, _ = current(context)
        controller = live_controller(context, state) if design else None
        if (controller is None or controller.failed or controller.future is not None
                or LIVE_PROBE in structure_inspection._pending):
            self.report({'INFO'}, 'Wait for the current Sapien operation to finish.')
            return {'CANCELLED'}
        session, source = controller.session, controller.source
        index, paths = state.design_index, (design.shared, design.local)

        def inspect(client, deadline):
            return sapien_ceiling_collision.inspect_variant(session, source, index, paths, deadline)

        _probe_key = probe_key(controller, state, design)
        structure_inspection.track(LIVE_PROBE, session._submit_operation(inspect, timeout=10))
        return {'FINISHED'}


class NWO_OT_OpenStructureDesignDetail(bpy.types.Operator):
    bl_idname = 'nwo.open_structure_design_detail'
    bl_label = 'Open Design Details'
    bl_options = {'INTERNAL'}

    zone_uid: bpy.props.StringProperty(options={'SKIP_SAVE', 'HIDDEN'})
    design_path: bpy.props.StringProperty(options={'SKIP_SAVE', 'HIDDEN'})

    @classmethod
    def description(cls, context, properties):
        if properties.zone_uid:
            return 'Open this zone set to edit its properties or activate it in Sapien'
        return 'Open Soft Boundaries with this exact design reference selected'

    def execute(self, context):
        state, design, draft = current(context)
        if design is None:
            return {'CANCELLED'}
        if self.zone_uid:
            for index, row in enumerate(draft.sets):
                if row.uid == self.zone_uid:
                    draft.index, state.view = index, 'ZONES'
                    return {'FINISHED'}
            self.report({'WARNING'}, 'This zone set was removed.')
            return {'CANCELLED'}
        if not any(self.design_path == path and editable for path, editable in (
                (design.shared, design.shared_editable), (design.local, design.local_editable))):
            self.report({'WARNING'}, 'Ceiling editing requires a design in the current project’s tags.')
            return {'CANCELLED'}
        try:
            path = dependency_path(state.root, self.design_path)
            boundaries.load(context, state.source, state.root)
            boundary = context.scene.nwo_boundary_draft
            choice = next((item.name for item in boundary.designs if Path(item.path) == path), '')
            if not choice:
                raise ValueError('The design is missing or outside the current project’s editable tags.')
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}
        boundary.design = choice
        state.view = 'BOUNDARIES'
        return {'FINISHED'}


class NWO_OT_OpenZoneSetDesign(bpy.types.Operator):
    bl_idname = 'nwo.open_zone_set_design'
    bl_label = 'Inspect Structure Design'
    bl_description = 'Show this design’s tag references and its membership across all zone sets'
    bl_options = {'INTERNAL'}

    index: bpy.props.IntProperty(min=0, max=31, options={'SKIP_SAVE'})

    def execute(self, context):
        from . import clusters
        state = clusters.browser(context)
        draft = zone_sets.draft_for(context.scene)
        if (not state or state.view != 'ZONES' or workspaces.mode(context.workspace) != 'BSP'
                or not draft or not draft.baseline
                or (state.source, state.root) != (draft.source, draft.tags_root)
                or not workspaces.editing_source(context.workspace, state.source)
                or self.index >= len(zone_sets.decode(draft.baseline).designs)):
            return {'CANCELLED'}
        state.design_index = self.index
        state.view = 'DESIGNS'
        return {'FINISHED'}


class NWO_OT_PreviewDesignBoundaries(bpy.types.Operator):
    bl_idname = 'nwo.preview_design_boundaries'
    bl_label = 'Preview Compiled Boundaries'
    bl_description = 'Show only the boundary triangles compiled into this structure design'
    bl_options = {'INTERNAL'}

    design_path: bpy.props.StringProperty(options={'SKIP_SAVE', 'HIDDEN'})

    def execute(self, context):
        global _preview_key
        from . import clusters, structure_inspection
        state, design, _ = current(context)
        if design is None or not self.design_path or self.design_path not in (design.shared, design.local):
            return {'CANCELLED'}
        key = (state.source, state.root, state.design_index, self.design_path)
        _outline.clear()
        if key == _preview_key and BOUNDARY_PREVIEW in structure_inspection._catalogs:
            _preview_key = None
        else:
            _preview_key = key
            structure_inspection.submit(BOUNDARY_PREVIEW, read_design_boundaries, self.design_path, state.root)
        clusters.redraw()
        return {'FINISHED'}


def draw_browser(layout, state, designs, error):
    if designs is None:
        for line in wrap(error or 'Reading structure designs…', 54):
            layout.label(text=line, icon='ERROR' if error else 'INFO')
    elif not designs:
        layout.label(text='This scenario has no structure designs.')
    else:
        layout.template_list('UI_UL_list', 'foundry_structure_designs', state, 'designs', state, 'design_index',
                             rows=5)


def draw_inspector(layout, context, state, designs):
    design = selected(state, designs)
    draft = zone_sets.draft_for(context.scene)
    if design is None or not draft or not draft.baseline or (draft.source, draft.tags_root) != (state.source, state.root):
        return
    index = state.design_index
    catalog = zone_sets.decode(draft.baseline)
    layout.label(text=design.label, icon='FILE_3D')
    from . import structure_inspection
    for label, path, exists, editable in (
            ('Shared', design.shared, design.shared_exists, design.shared_editable),
            ('Local', design.local, design.local_exists, design.local_editable)):
        box = layout.box()
        row = box.row(align=True)
        row.label(text=label, icon='ERROR' if (path or label == 'Shared') and not exists else 'FILE')
        if path:
            copy = row.operator('wm.context_set_string', text='', icon='COPYDOWN')
            copy.data_path, copy.value = 'window_manager.clipboard', path
        for line in wrap(path or 'Unassigned', 50, break_on_hyphens=False):
            box.label(text=line)
        if exists:
            preview = (state.source, state.root, index, path) == _preview_key
            waiting = preview and BOUNDARY_PREVIEW in structure_inspection._pending
            outline = box.row()
            outline.enabled = not waiting
            text = 'Reading Compiled Boundaries…' if waiting else 'Preview Compiled Boundaries'
            if preview and BOUNDARY_PREVIEW in structure_inspection._catalogs:
                text = 'Hide Compiled Boundaries'
                if not structure_inspection._catalogs[BOUNDARY_PREVIEW]:
                    box.label(text='No compiled boundary triangles.')
                else:
                    box.prop(state, 'xray')
            outline.operator('nwo.preview_design_boundaries', text=text, icon='MESH_DATA').design_path = path
            if preview and (error := structure_inspection._errors.get(BOUNDARY_PREVIEW)):
                for line in wrap(error, 54):
                    box.label(text=line, icon='ERROR')
        if editable:
            box.operator('nwo.open_structure_design_detail', text='Open Soft Boundaries',
                         icon='MESH_PLANE').design_path = path
        elif path and not exists:
            box.label(text='Missing tag', icon='ERROR')
    controller = live_controller(context, state)
    if controller:
        draw_live(layout, state, design, controller)
    if not 0 <= index < min(len(catalog.designs), 32):
        return
    bit = 1 << index
    box = layout.box()
    box.label(text='Zone Set Membership', icon='GROUP')
    if len(draft.sets) > 8:
        box.prop(state, 'design_zone_filter', text='', icon='VIEWZOOM')
        search = state.design_zone_filter.casefold()
    else:
        search = ''
    writer = controller.state.get('zone_sets') if controller else None
    active_uid = writer.active_uid if writer else None
    matches = [zone for zone in draft.sets if search in zone.name.casefold()]
    if not matches:
        box.label(text='No matching zone sets.')
    for zone in matches:
        row = box.row(align=True)
        on = bool(zone.designs & bit)
        toggle = row.row(align=True)
        toggle.enabled = (on or design.shared_exists) and not (context.scene.library or context.scene.override_library)
        button = toggle.operator('nwo.zone_set_membership', text=zone.name,
                                 icon='CHECKBOX_HLT' if on else 'CHECKBOX_DEHLT', depress=on)
        button.field, button.index = 'designs', index
        button.zone_uid, button.source, button.revision = zone.uid, draft.source, catalog.revision
        row.operator('nwo.open_structure_design_detail', text='', icon='FORWARD').zone_uid = zone.uid
        if zone.uid == active_uid:
            row.label(text='', icon='PLAY')
        if on:
            bsps = ', '.join(name for i, name in enumerate(catalog.bsps) if zone.bsps & (1 << i))
            for line in wrap(bsps or 'No BSPs in this zone set', 48):
                box.label(text=line, icon='MESH_DATA')
    if controller:
        for line in wrap(controller.zone_sets.error or '', 54):
            box.label(text=line, icon='INFO')


def draw_live(layout, state, design, controller):
    from . import structure_inspection
    row = layout.row()
    waiting = LIVE_PROBE in structure_inspection._pending
    row.enabled = not waiting and not controller.failed and controller.future is None
    row.operator('nwo.inspect_live_structure_design', text='Checking Sapien…' if waiting else '',
                 icon='FILE_REFRESH')
    if _probe_key != probe_key(controller, state, design) or waiting:
        return
    error = structure_inspection._errors.get(LIVE_PROBE)
    reading = structure_inspection._catalogs.get(LIVE_PROBE)
    if error:
        for line in wrap(error, 54):
            layout.label(text=line, icon='INFO')
    elif reading is not None:
        variant, has_datum = reading
        label = f'Sapien resolved {VARIANTS[variant].lower()}'
        if not has_datum:
            label += ' · no loaded tag datum'
        layout.label(text=label, icon='INFO')


def draw_overlay(context, state, surfaces):
    if not surfaces or _preview_key is None or _preview_key[:3] != (state.source, state.root, state.design_index):
        return
    coordinates = CoordinateSystem.from_scene(context.scene.nwo)

    def lines():
        by_kind = ([], [], [])
        for surface in surfaces:
            if 0 <= surface.kind < len(by_kind):
                by_kind[surface.kind].extend(boundaries.triangle_lines(surface.triangles, coordinates))
        return by_kind

    _outline.draw_geometry((id(surfaces), coordinates), lines, (True, True, True), boundaries.OVERLAY_COLOURS,
                           (1.8, 1.8, 1.8), xray=state.xray)


classes = (NWO_OT_InspectLiveStructureDesign, NWO_OT_OpenStructureDesignDetail, NWO_OT_OpenZoneSetDesign,
           NWO_OT_PreviewDesignBoundaries)
