"""BSP workspace views for compiled seams and scenario lighting probes."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from textwrap import wrap
from typing import TYPE_CHECKING

import bpy

from ...coordinate_system import CoordinateSystem
from ...tags import scenario_structure_inspection as tags
from . import airprobes, cubemaps, object_probes, seam_build, structure_designs
from .objective_overlay import Overlay

if TYPE_CHECKING:
    from ...game.sapien_structure_bindings import FloorContacts


VIEWS = {'SEAMS': tags.read_seams, 'PROBES': tags.read_probes, 'DESIGNS': tags.read_designs}
_executor = None
_pending, _catalogs, _errors = {}, {}, {}
_overlay = Overlay()
_issue_overlay = Overlay()
_seam_preview = None
_placement_issues = ()
_report_key = None


@dataclass(frozen=True)
class PlacementIssue:
    label: str
    detail: str
    position: tuple[float, float, float] | None
    edges: tuple[tuple[tuple[float, float, float], tuple[float, float, float]], ...] = ()
    exports: tuple[str, ...] = ()
    floors: 'FloorContacts | None' = None


def placement_issues(preview):
    if preview is None:
        return ()
    review = preview.decal_review
    paths = {item.index: Path(item.path).stem for item in preview.bsps}
    result = []
    for loss in review.projection_losses if review is not None else ():
        index = int(loss.placement.partition(':')[2]) + 1
        bsp = paths.get(loss.bsp, f'BSP {loss.bsp + 1}')
        result.append(PlacementIssue(f'Decal {index} · {bsp}', 'Zone sets ' + ', '.join(loss.zone_sets),
                                     loss.position))
    for point in review.firing_points.unverified if review is not None else ():
        zone = point.zone_name or f'Zone {point.zone + 1}'
        area = f'Area {point.area + 1}' if point.area >= 0 else 'Unassigned area'
        bsp = paths.get(point.bsp, f'BSP {point.bsp + 1}')
        detail = f'{area}. {point.review_detail}' if point.review_detail else area
        result.append(PlacementIssue(f'Firing Point {point.point + 1} · {zone} · {bsp}', detail,
                                     point.position, floors=point.floors))
    for issue in review.attachment_issues if review is not None else ():
        label = f'{issue.kind.title()} · {issue.label}'
        if issue.bsp >= 0:
            label += ' · ' + paths.get(issue.bsp, f'BSP {issue.bsp + 1}')
        result.append(PlacementIssue(label, issue.detail, issue.position, floors=issue.floors))
    for defect in preview.open_edges:
        count = len(defect.lines)
        label = f'Open Edges · {defect.name} · {defect.bsp}'
        detail = f'Reach Tool marked {count} open or degenerate edge{"s" if count != 1 else ""} on this collision mesh.'
        result.append(PlacementIssue(label, detail, None, defect.lines, defect.exports))
    return tuple(result)


def request(state):
    if state.view not in VIEWS or not state.source or state.view in _pending or state.view in _catalogs or state.view in _errors:
        return
    submit(state.view, VIEWS[state.view], state.source, state.root)


def submit(view, reader, source, root):
    global _executor
    if _executor is None:
        _executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='Foundry Structure Inspection')
    track(view, _executor.submit(reader, source, root))


def track(view, future):
    if (previous := _pending.get(view)) is not None:
        previous.cancel()
    _pending[view] = future
    _catalogs.pop(view, None)
    _errors.pop(view, None)
    if not bpy.app.timers.is_registered(finish):
        bpy.app.timers.register(finish, first_interval=.1)


def finish():
    from . import clusters
    state = bpy.context.window_manager.nwo_cluster_browser
    for view, future in tuple(_pending.items()):
        if not future.done():
            continue
        del _pending[view]
        try:
            _catalogs[view] = future.result()
        except Exception as exc:
            # Native tag parsing errors are also returned through this future.
            _errors[view] = str(exc)
        else:
            if view == 'SEAMS':
                populate_seams(state)
            elif view == 'PROBES':
                populate_probes(state)
            elif view == 'DESIGNS':
                structure_designs.populate(state, _catalogs[view])
            elif view == 'STRUCTURE_TAGS':
                state.structure_issues.clear()
                for index, item in enumerate(_catalogs[view].issues):
                    row = state.structure_issues.add()
                    row.index, row.name = index, f'{index + 1} · {item.owner}'
                state.structure_issue = state.structure_issues[0].name if state.structure_issues else ''
        clusters.redraw()
    return .1 if _pending else None


def clear(state=None):
    global _seam_preview, _placement_issues, _report_key
    if bpy.app.timers.is_registered(finish):
        bpy.app.timers.unregister(finish)
    for future in _pending.values():
        future.cancel()
    _pending.clear()
    _catalogs.clear()
    _errors.clear()
    structure_designs.clear()
    _seam_preview = None
    _placement_issues = ()
    _report_key = None
    _overlay.clear()
    _issue_overlay.clear()
    if state is not None:
        state.seam_preview = False
        state.seams.clear()
        state.seam_issues.clear()
        state.seam_issue = ''
        state.probes.clear()
        state.designs.clear()
        state.design_index = -1
        state.design_zone_filter = ''


class NWO_OT_CheckStructureTags(bpy.types.Operator):
    bl_idname = 'nwo.check_structure_tags'
    bl_label = 'Check Saved Structure Tags'
    bl_description = 'Check resource lists, BSPs, designs, seams, placed light dependencies, baked lighting, wetness and cubemaps'
    scenario: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    def execute(self, context):
        global _report_key
        from .trigger_volumes import source_path
        from ... import utils
        key = (context.scene.session_uid, self.scenario, str(utils.get_tags_path()))
        try:
            path, root = source_path(self.scenario)
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        view = 'STRUCTURE_TAGS'
        if view in _pending:
            if key == _report_key:
                return {'FINISHED'}
            _pending.pop(view).cancel()
        _report_key = key
        _errors.pop(view, None)
        _catalogs.pop(view, None)
        submit(view, tags.read_structure_report, path, root)
        return {'FINISHED'}


class NWO_OT_FrameStructureLight(bpy.types.Operator):
    bl_idname = 'nwo.frame_structure_light'
    bl_label = 'Frame Light'
    bl_description = 'Center the editor view on the selected problem in the saved structure report'
    scenario: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    def execute(self, context):
        from ... import utils
        from .. import game_view
        from .objectives import frame_points

        tags_root = str(utils.get_tags_path())
        key = context.scene.session_uid, self.scenario, tags_root
        report = _catalogs.get('STRUCTURE_TAGS')
        state = context.window_manager.nwo_cluster_browser
        row = state.structure_issues.get(state.structure_issue)
        if _report_key != key or report is None or row is None or row.index not in range(len(report.issues)):
            return {'CANCELLED'}
        position = report.issues[row.index].position
        if position is None:
            return {'CANCELLED'}
        live = game_view._live
        live_here = live and live.window == context.window and live.scene == context.scene
        if live_here:
            from ...game.object_transform import key as map_key
            root = Path(tags_root)
            relative = (root / self.scenario.strip().strip('"')).relative_to(root)
            loaded_map = map_key(live.map[0]).removesuffix('.scenario')
            if not game_view.sapien_session(live.session) or map_key(relative.with_suffix('')) != loaded_map:
                self.report({'WARNING'}, 'Open this scenario in Sapien Editor View to frame this location.')
                return {'CANCELLED'}
        coordinates = CoordinateSystem.from_scene(context.scene.nwo)
        point = coordinates.position(position, world_units=True)
        if not frame_points(context.screen, (point,), coordinates.distance(2, world_units=True)):
            return {'CANCELLED'}
        if live_here and live.camera_source == 'GAME':
            live.set_camera_source('BLENDER')
        return {'FINISHED'}


def draw_structure_check(layout, context, source):
    if not source:
        return
    header, box = layout.panel('foundry_bsp_saved_structure', default_closed=True)
    header.label(text='Structure Tag Check')
    if box is None:
        return
    from ... import utils
    view = 'STRUCTURE_TAGS'
    same = _report_key == (context.scene.session_uid, source, str(utils.get_tags_path()))
    button = box.row()
    button.enabled = not (same and view in _pending)
    button.operator('nwo.check_structure_tags', text='Checking…' if not button.enabled else 'Check Saved Structure Tags',
                    icon='VIEWZOOM').scenario = source
    if not same or view in _pending:
        return
    if error := _errors.get(view):
        for line in wrap(error, 55):
            box.label(text=line, icon='ERROR')
        return
    report = _catalogs.get(view)
    if report is None:
        return
    box.label(text=f'{report.checked} references checked · {len(report.issues)} issues')
    if report.issues:
        state = context.window_manager.nwo_cluster_browser
        box.prop_search(state, 'structure_issue', state, 'structure_issues', text='Issue')
        row = state.structure_issues.get(state.structure_issue)
        if row is not None and row.index in range(len(report.issues)):
            item = report.issues[row.index]
            for line in wrap(item.detail, 55):
                box.label(text=line)
            if item.position is not None:
                action = 'Frame Seam' if item.path.lower().endswith('.structure_seams') else 'Frame Light'
                box.operator('nwo.frame_structure_light', text=action, icon='VIEWZOOM').scenario = source
            if item.path:
                for line in wrap(item.path, 55):
                    box.label(text=line)
                copy = box.operator('wm.context_set_string', text='Copy Tag Path', icon='COPYDOWN')
                copy.data_path, copy.value = 'window_manager.clipboard', item.path


def shutdown():
    global _executor
    clear()
    if _executor is not None:
        _executor.shutdown(wait=False, cancel_futures=True)
        _executor = None


def set_seam_preview(state, review):
    global _seam_preview, _placement_issues
    _seam_preview = review
    _placement_issues = placement_issues(review)
    state.seam_issues.clear()
    for index, issue in enumerate(_placement_issues):
        row = state.seam_issues.add()
        row.index = index
        row.name = issue.label
    state.seam_issue = ''
    _issue_overlay.clear()
    state.seam_preview = review is not None


def seam_catalog(state):
    if state.seam_preview and _seam_preview is not None:
        return _seam_preview.topology
    return _catalogs.get('SEAMS')


def can_filter_seams(state):
    return not state.seam_preview or (_seam_preview is not None and bool(_seam_preview.compatible or _seam_preview.bsps))


def populate_seams(state, context=None):
    from . import clusters
    topology = seam_catalog(state)
    state.seams.clear()
    if topology is not None:
        bsp = clusters.selected_bsp(state, state.seam_bsp) if can_filter_seams(state) else None
        for index, seam in enumerate(topology.seams):
            if bsp is not None and not any(link.index == bsp.index for link in seam.links):
                continue
            row = state.seams.add()
            row.index = index
            source = 'Local' if seam.local else 'Seam'
            if state.seam_preview:
                source = 'Preview'
            row.name = f'{source} {seam.geometry.index}'
        if state.seam not in state.seams:
            state.seam = state.seams[0].name if state.seams else ''
    clusters.redraw()


def probe_rows(state):
    probes = _catalogs.get('PROBES')
    if probes is None or state.probe_kind == 'OBJECTS':
        return ()
    return probes.airprobes if state.probe_kind == 'AIRPROBES' else probes.cubemaps


def populate_probes(state, context=None):
    from . import clusters
    state.probes.clear()
    for i, probe in enumerate(probe_rows(state)):
        row = state.probes.add()
        row.index = i
        row.name = f'{i} · {probe.name}' if probe.name else f'{i} · Unnamed'
    if state.probe not in state.probes:
        state.probe = state.probes[0].name if state.probes else ''
    clusters.redraw()


def selected_seam(state):
    row = state.seams.get(state.seam)
    catalog = seam_catalog(state)
    return catalog.seams[row.index] if catalog is not None and row is not None and row.index in range(len(catalog.seams)) else None


def selected_probe(state):
    row = state.probes.get(state.probe)
    return probe_rows(state)[row.index] if row is not None else None


def selected_placement_issue(state):
    row = state.seam_issues.get(state.seam_issue) if state.seam_preview else None
    return _placement_issues[row.index] if row is not None and row.index in range(len(_placement_issues)) else None


def draw_browser(layout, context, state):
    if state.view == 'DESIGNS':
        structure_designs.draw_browser(layout, state, _catalogs.get('DESIGNS'), _errors.get('DESIGNS'))
        return
    issue = None
    if state.view == 'PROBES':
        layout.prop(state, 'probe_kind', expand=True)
        if state.probe_kind == 'OBJECTS':
            from .clusters import selected_bsp
            object_probes.draw_list(layout, context, state, selected_bsp(state))
            return
    if state.view == 'SEAMS':
        seam_build.draw(layout, state, _seam_preview)
        if state.seam_preview and state.seam_issues:
            row = layout.row(align=True)
            row.prop_search(state, 'seam_issue', state, 'seam_issues')
            issue = selected_placement_issue(state)
            if issue is not None and (issue.position is not None or issue.edges):
                row.operator('nwo.frame_bsp_inspection', text='', icon='VIEWZOOM').placement = True
            if issue is not None:
                for line in wrap(issue.detail, 55):
                    layout.label(text=line)
                if issue.floors is not None and any(issue.floors.positions()):
                    layout.operator('nwo.frame_bsp_inspection', text='Frame Floor Contacts', icon='VIEWZOOM').floor = True
                    labels = tuple(label for position, label in zip(issue.floors.positions(),
                                                                    ('Saved (blue)', 'Rebuilt (yellow)', 'Walkable (green)'))
                                   if position is not None)
                    for line in wrap(' · '.join(labels), 55):
                        layout.label(text=line)
                    if issue.floors.walkable is not None:
                        layout.operator('nwo.cursor_to_reviewed_floor', icon='CURSOR')
                for source in issue.exports:
                    for line in wrap(f'Export {source}', 55):
                        layout.label(text=line)
    catalog = seam_catalog(state) if state.view == 'SEAMS' else _catalogs.get(state.view)
    if catalog is None and state.view in _errors:
        for line in wrap(_errors[state.view], 55):
            layout.label(text=line, icon='ERROR')
        return
    if catalog is None:
        layout.label(text='Loading compiled seams…' if state.view == 'SEAMS' else 'Loading lighting probes…')
        return
    if state.view == 'SEAMS':
        if can_filter_seams(state):
            layout.prop_search(state, 'seam_bsp', state, 'bsps', text='BSP Filter')
        if state.seams:
            layout.prop_search(state, 'seam', state, 'seams')
            seam = selected_seam(state)
            if seam is not None and seam.geometry.vertices:
                layout.prop(state, 'seam_triangles')
                layout.operator('nwo.frame_bsp_inspection', text='Frame Seam', icon='VIEWZOOM')
            if seam is not None and any(link.centers for link in seam.links):
                layout.prop(state, 'seam_centers')
        else:
            filtered = state.seam_bsp and can_filter_seams(state)
            layout.label(text='No seams match the selected BSP.' if filtered else 'No compiled seams.')
    else:
        if state.probe_kind == 'AIRPROBES':
            collection = state.airprobe_collection
            airprobes.draw_controls(layout, context, state, collection)
            if collection is not None:
                if airprobes.selected(context, collection) is not None:
                    layout.operator('nwo.frame_bsp_inspection', text='Frame Probe', icon='VIEWZOOM')
                return
        else:
            cubemaps.draw_controls(layout, context, state)
            if state.cubemap_collection is not None:
                return
        if state.probes:
            layout.prop_search(state, 'probe', state, 'probes')
            layout.operator('nwo.frame_bsp_inspection', text='Frame Probe', icon='VIEWZOOM')
        else:
            layout.label(text='No probes in the scenario.')
    rows = state.seams if state.view == 'SEAMS' else state.probes
    if rows or issue is not None and (issue.position is not None or issue.edges):
        layout.prop(state, 'xray')


def bsp_names(paths, mask):
    return tuple(Path(paths[i]).stem if i < len(paths) and paths[i] else f'BSP {i} (unassigned)'
                 for i in range(mask.bit_length()) if mask & (1 << i))


def draw_inspector(layout, context, state):
    if state.view == 'DESIGNS':
        structure_designs.draw_inspector(layout, context, state, _catalogs.get('DESIGNS'))
        return
    if state.view == 'PROBES' and state.probe_kind == 'OBJECTS':
        from .clusters import selected_bsp
        object_probes.draw_inspector(layout, object_probes.selected(state, selected_bsp(state)))
        return
    if state.view == 'SEAMS':
        from . import seam_clusters
        seam = selected_seam(state)
        topology = seam_catalog(state)
        if seam is not None:
            status = 'Preview' if state.seam_preview else 'Compiled'
            layout.label(text=f'{Path(seam.path).name} · {status}', icon='LOCKED')
            g = seam.geometry
            layout.label(text=f'{len(g.edges)} edges · {len(g.triangles)} triangles')
            if not seam.links:
                layout.label(text='No matching compiled BSP attachments.')
            for link in seam.links:
                box = layout.box()
                box.label(text=Path(link.path).stem, icon='MESH_DATA')
                if link.clusters:
                    if state.seam_preview or not link.stamp:
                        for line in wrap('Clusters ' + ', '.join(map(str, link.clusters)), 55):
                            box.label(text=line)
                    else:
                        grid = box.grid_flow(columns=2, align=True)
                        stamp = seam_clusters.token(state, topology, seam)
                        for index in link.clusters:
                            op = grid.operator('nwo.open_seam_cluster', text=f'Cluster {index}', icon='FORWARD')
                            op.bsp, op.cluster, op.seam = link.index, index, stamp
                box.label(text=f'{link.mapped_edges} mapped edges')
            if seam_clusters.NWO_OT_CopySeamPreset.poll(context):
                row = layout.row()
                row.operator_context = 'INVOKE_DEFAULT'
                row.operator('nwo.copy_seam_preset', text='Copy Preset…', icon='COPYDOWN')
        if topology and topology.notices:
            detail = layout.box()
            for notice in topology.notices:
                for line in wrap(notice, 55):
                    detail.label(text=line, icon='INFO')
    else:
        if state.probe_kind == 'AIRPROBES':
            collection = state.airprobe_collection
            if collection is not None:
                airprobes.draw_properties(layout, context, state, collection)
                return
        elif state.cubemap_collection is not None:
            ob = cubemaps.selected(context, state.cubemap_collection)
            if ob is not None:
                cubemaps.draw_properties(layout, ob.nwo, 'reach')
            return
        probe = selected_probe(state)
        if probe is None:
            return
        layout.label(text=probe.name or 'Unnamed Probe')
        layout.label(text='Position ' + ', '.join(f'{value:.3f}' for value in probe.position))
        if state.probe_kind == 'AIRPROBES':
            layout.label(text=Path(probe.lighting).stem if probe.lighting else 'Automatic Lighting', icon='LIGHT')
            assignments = bsp_names(_catalogs['PROBES'].bsps, probe.bsp_mask)
        else:
            resolutions = tags.cubemaps.RESOLUTIONS
            resolution = f'{resolutions[probe.resolution]} px' if probe.resolution in range(len(resolutions)) else 'Unknown Resolution'
            layout.label(text=f'{resolution} · {len(probe.references)} reference points')
            assignments = tuple(Path(path).stem for path in probe.bsps)
        for line in wrap(' · '.join(assignments) if assignments else 'Automatic BSP Assignment', 55):
            layout.label(text=line)


def seam_lines(state, selected, coordinates):
    others, outline, mesh, centers = [], [], [], []
    catalog = seam_catalog(state)
    for row in state.seams:
        seam = catalog.seams[row.index]
        g = seam.geometry
        if not g.edges and seam is not selected:
            continue
        points = tuple(coordinates.position(p, world_units=True) for p in g.vertices)
        lines = outline if seam is selected else others
        for a, b in g.edges:
            lines.extend((points[a], points[b]))
        if seam is selected:
            edges = {tuple(sorted(pair)) for a, b, c in g.triangles for pair in ((a, b), (b, c), (c, a))}
            for a, b in sorted(edges):
                mesh.extend((points[a], points[b]))
            radius = coordinates.distance(.22, world_units=True)
            for link in seam.links:
                for _, point in link.centers:
                    centers.extend(marker_lines(coordinates.position(point, world_units=True), radius))
    return others, outline, mesh, centers


def probe_lines(rows, selected, coordinates):
    others, highlight = [], []
    radius = coordinates.distance(.15, world_units=True)
    for probe in rows:
        center = coordinates.position(probe.position, world_units=True)
        lines = highlight if probe is selected else others
        size = radius * (1.6 if probe is selected else 1)
        lines.extend(marker_lines(center, size))
    return others, highlight


def marker_lines(center, size):
    for axis in range(3):
        a, b = center.copy(), center.copy()
        a[axis] -= size
        b[axis] += size
        yield a
        yield b


def draw_overlay(context, state):
    if state.view == 'DESIGNS':
        structure_designs.draw_overlay(context, state, _catalogs.get(structure_designs.BOUNDARY_PREVIEW))
        return
    if state.view == 'PROBES' and state.probe_kind == 'OBJECTS':
        from .clusters import selected_bsp
        probe = object_probes.selected(state, selected_bsp(state))
        if probe is not None:
            coordinates = CoordinateSystem.from_scene(context.scene.nwo)
            _overlay.draw_geometry((probe, coordinates), lambda: object_probes.lines(probe, coordinates),
                                   (True, bool(probe.bounds)), ((1, .65, .2, 1), (.42, .8, 1, .85)),
                                   (2.5, 1.3), xray=state.xray)
        return
    catalog = seam_catalog(state) if state.view == 'SEAMS' else _catalogs.get(state.view)
    if catalog is None:
        return
    coordinates = CoordinateSystem.from_scene(context.scene.nwo)
    if state.view == 'SEAMS':
        seam = selected_seam(state)
        key = id(catalog), state.seam_bsp, state.seam, coordinates
        _overlay.draw_geometry(key, lambda: seam_lines(state, seam, coordinates),
                               (bool(state.seams), seam is not None, state.seam_triangles, state.seam_centers),
                               ((.25, .8, .8, .68), (1, .6, .2, 1), (.93, .77, .47, .55), (.44, .91, 1., 1.)),
                               (1.2, 3, 1, 2.5), xray=state.xray)
        issue = selected_placement_issue(state)
        if issue is not None and (issue.position is not None or issue.edges):
            _issue_overlay.draw_geometry((issue, coordinates), lambda: issue_lines(issue, coordinates),
                                         (True, True, True, True),
                                         ((1, .38, .2, 1), (.25, .7, 1, 1), (1, .8, .18, 1), (.35, 1, .35, 1)),
                                         (3, 2, 2, 2), xray=state.xray)
    else:
        if state.probe_kind == 'AIRPROBES' and state.airprobe_collection is not None:
            return
        if state.probe_kind == 'CUBEMAPS' and state.cubemap_collection is not None:
            return
        rows, probe = probe_rows(state), selected_probe(state)
        key = id(catalog), state.probe_kind, state.probe, coordinates
        _overlay.draw_geometry(key, lambda: probe_lines(rows, probe, coordinates),
                               (bool(rows), probe is not None), ((.41, .8, 1, .75), (1, .64, .2, 1)),
                               (1.45, 3), xray=state.xray)


def issue_lines(issue, coordinates):
    if issue.edges:
        return [coordinates.position(p, world_units=True) for edge in issue.edges for p in edge], [], [], []
    _, authored = probe_lines((issue,), issue, coordinates)
    if issue.floors is None:
        return authored, [], [], []
    contacts = []
    for position, radius in zip(issue.floors.positions(), (.07, .04, .03), strict=True):
        if position is None:
            contacts.append([])
            continue
        center = coordinates.position(position, world_units=True)
        contacts.append(list(marker_lines(center, coordinates.distance(radius, world_units=True))))
    return authored, *contacts


class NWO_OT_CursorToReviewedFloor(bpy.types.Operator):
    bl_idname = 'nwo.cursor_to_reviewed_floor'
    bl_label = 'Cursor to Walkable Floor'
    bl_description = 'Move the 3D cursor to a nearby walkable position verified in the rebuilt BSP preview'
    bl_options = {'UNDO'}

    def execute(self, context):
        from . import clusters

        state = clusters.browser(context)
        issue = selected_placement_issue(state) if state is not None and state.view == 'SEAMS' else None
        if issue is None or issue.floors is None or issue.floors.walkable is None:
            return {'CANCELLED'}
        coordinates = CoordinateSystem.from_scene(context.scene.nwo)
        context.scene.cursor.location = coordinates.position(issue.floors.walkable.position, world_units=True)
        return {'FINISHED'}


class NWO_OT_FrameBspInspection(bpy.types.Operator):
    bl_idname = 'nwo.frame_bsp_inspection'
    bl_label = 'Frame BSP Inspection Item'
    placement: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})
    floor: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})

    def execute(self, context):
        from . import clusters
        from .objectives import frame_points
        from .. import game_view

        state = clusters.browser(context)
        if state is None or self.floor and state.view != 'SEAMS':
            return {'CANCELLED'}
        catalog = seam_catalog(state) if state.view == 'SEAMS' else _catalogs.get(state.view)
        object_view = state.view == 'PROBES' and state.probe_kind == 'OBJECTS'
        if catalog is None and not object_view:
            return {'CANCELLED'}
        coordinates = CoordinateSystem.from_scene(context.scene.nwo)
        collection = state.airprobe_collection if state.view == 'PROBES' and state.probe_kind == 'AIRPROBES' else None
        if object_view:
            probe = object_probes.selected(state, clusters.selected_bsp(state))
            points = tuple(coordinates.position(point, world_units=True) for point in object_probes.frame_positions(probe)) if probe else ()
        elif collection is not None:
            ob = airprobes.selected(context, collection)
            points = (ob.matrix_world.translation,) if ob else ()
        elif state.view == 'PROBES' and state.probe_kind == 'CUBEMAPS' and state.cubemap_collection is not None:
            ob = cubemaps.selected(context, state.cubemap_collection)
            points = (ob.matrix_world.translation,) if ob else ()
        elif state.view == 'SEAMS':
            if self.floor:
                issue = selected_placement_issue(state)
                floors = issue.floors if issue is not None else None
                points = tuple(coordinates.position(position, world_units=True)
                               for position in floors.positions() if position is not None) if floors else ()
            elif self.placement:
                issue = selected_placement_issue(state)
                if issue is not None and issue.edges:
                    points, *_ = issue_lines(issue, coordinates)
                else:
                    points = (coordinates.position(issue.position, world_units=True),) if issue and issue.position else ()
            else:
                seam = selected_seam(state)
                points = tuple(coordinates.position(p, world_units=True) for p in seam.geometry.vertices) if seam else ()
        else:
            probe = selected_probe(state)
            points = (coordinates.position(probe.position, world_units=True),) if probe else ()
        if not points:
            return {'CANCELLED'}
        live = game_view._live
        if live is not None and live.scene == context.scene and live.window == context.window and live.camera_source == 'GAME':
            live.set_camera_source('BLENDER')
        minimum = .12 if self.floor else 2
        return {'FINISHED'} if frame_points(context.screen, points, coordinates.distance(minimum, world_units=True)) else {'CANCELLED'}
