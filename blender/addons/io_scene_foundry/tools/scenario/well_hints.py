"""Author Reach AI wells, sector outlines and cookie cutters in Navigation Hints."""
import json
from dataclasses import dataclass
from functools import lru_cache
from math import cos, pi, sin
from pathlib import Path
from uuid import uuid4

import bpy
from mathutils import Vector

from ...coordinate_system import CoordinateSystem
from ...tags import scenario_reference_frames as frames, scenario_well_hints as tags
from ...tags.scenario_navigation import vector
from ...tags.scenario_objective_edits import encode
from . import jump_hint_frames, objective_overlay


_overlay = objective_overlay.Overlay()
LABELS = {'WELL':'Well', 'GIANT':'Giant Sector', 'FLOOD':'Flood Sector', tags.COOKIE:'Cookie Cutter'}
ACTIONS = {
    'LOAD': 'Load Wells, Sectors and Cookie Cutters',
    'NEW': 'Add Outline Hint',
    'DELETE': 'Delete Selected Hint',
    'BOTH': 'Toggle Bidirectional Well',
    'EXTENTS': 'Edit Cookie Cutter Height and Sink',
    'ADD': 'Add Point at Cursor',
    'REMOVE': 'Remove Selected Point',
    'UP': 'Move Point Earlier',
    'DOWN': 'Move Point Later',
    'EDIT': 'Edit Point Coordinates, BSP and Normal',
    'ATTACH': 'Set Reference Frame and Keep World Pose',
    'CURSOR': 'Move Selected Point to Cursor',
    'MOVE': 'Move Entire Hint to Cursor',
    'LOCATE': 'Frame Hint at Current Pose',
    'CHECK': 'Query Saved Giant Navigation at the Cursor’s Horizontal Position',
}


def load_rows(draft, rows, table):
    draft.well_frames = encode_frames(table)
    draft.well_baseline = draft.wells = encode(rows)
    draft.includes_cookie_cutters = True
    draft.well_index = draft.well_point = 0


def load_missing_cutters(draft):
    from . import ai_frame_preview

    with ai_frame_preview.frame_document(draft.id_data, Path(draft.source), Path(draft.tags_root)) as doc:
        cutters, table = tags.cookie_cutters(doc)
    existing = decoded_frames(draft.well_frames)
    if table[:len(existing)] != existing:
        raise ValueError('The saved reference frame table changed. Reload Navigation Hints.')
    draft.well_frames = encode_frames(table)
    draft.well_baseline = encode([*json.loads(draft.well_baseline), *cutters])
    draft.wells = encode([*json.loads(draft.wells), *cutters])
    draft.includes_cookie_cutters = True


def edit_for(draft, path, root):
    if (not draft or not draft.collection or (draft.source, draft.tags_root) != (str(path), str(root))
            or not draft.well_baseline or draft.well_baseline == draft.wells):
        return None
    return json.loads(draft.well_baseline), json.loads(draft.wells)


def accept(draft, saved):
    if not saved:
        return lambda: None
    old = draft.well_baseline, draft.wells, draft.revision, draft.well_frames, draft.includes_cookie_cutters
    draft.well_baseline = draft.wells = encode(saved.rows)
    draft.well_frames = encode_frames(saved.frames)
    draft.includes_cookie_cutters = True
    if draft.revision == saved.previous_revision:
        draft.revision = saved.revision

    def restore():
        draft.well_baseline, draft.wells, draft.revision, draft.well_frames, draft.includes_cookie_cutters = old
    return restore


def encode_frames(table):
    return encode([frames.identity(table, i) for i in range(len(table))])


@lru_cache(maxsize=8)
def decoded_frames(encoded):
    return tuple(frames.Frame.decode(bytes.fromhex(raw)) if raw else None for raw in json.loads(encoded))


def frame_menu(_operator, context):
    from . import jump_hints, task_directions
    try:
        draft = jump_hints.draft_for(context.scene)
        if not draft or not draft.collection:
            return ()
        selection = json.loads(draft.wells)[draft.well_index]['points'][draft.well_point]
        return task_directions.attachment_items(jump_hint_frames.frame_table(draft), selection['frame'] >= frames.DRAFT_FRAME)
    except (AttributeError, IndexError, OSError, RuntimeError, ValueError):
        return ()


def bsp_menu(_self, context):
    from . import jump_hints
    return jump_hints.bsp_items(_self, context)


def preview_data(points, table):
    for point in points:
        try:
            frame = tags.point_frame(point, table)
        except ValueError:
            yield None
        else:
            yield tuple(point['position']), tuple(point['normal']), frame


def project(points, poses):
    for entry in points:
        if entry is None:
            yield None
            continue
        position, normal, frame = entry
        if frame is None:
            yield position, normal
        elif frame in poses:
            yield frames.reframe(position, normal, poses[frame], None)
        else:
            yield None


def preview(draft, points, table, poses):
    draft.well_preview = encode(list(project(preview_data(points, table), poses)))


@dataclass(frozen=True)
class Guide:
    key: str
    closed: bool
    points: tuple
    frames: tuple
    extents: tuple | None = None


@lru_cache(maxsize=12)
def guide(data, index, encoded_frames):
    from .navigation_edit import display_data
    rows = display_data(data)
    if not 0 <= index < len(rows):
        return None
    shape = rows[index]
    points = tuple(preview_data(shape['points'], decoded_frames(encoded_frames)))
    requested = tuple(dict.fromkeys(p[2] for p in points if p is not None and p[2] is not None))
    extents = (shape['z_height'], shape['z_sink']) if shape['kind'] == tags.COOKIE else None
    return Guide(shape['id'], shape['kind'] != 'WELL', points, requested, extents)


def active_guide(draft):
    if draft and draft.collection and draft.wells and draft.well_visible:
        return guide(draft.wells, draft.well_index, draft.well_frames)


def frame_draft(scene):
    from . import jump_hints
    return jump_hints.draft_for(scene)


def refresh(context, draft):
    from . import script_point_frames
    if not draft.wells:
        return
    current = guide(draft.wells, draft.well_index, draft.well_frames)
    if current is None:
        draft.well_preview = ''
        return
    draft.well_closed = current.closed
    poses = {}
    if current.frames and script_point_frames.offline(context):
        try:
            poses = script_point_frames.saved_poses(draft, current.frames)
        except (OSError, ValueError):
            # Keep the authored coordinates while their map or model is unavailable.
            pass
    draft.well_preview = encode(list(project(current.points, poses)))


def select_well(draft, context):
    from .navigation_edit import display_data
    if draft.wells:
        rows = display_data(draft.wells)
        maximum = max(0, len(rows)-1)
        if draft.well_index > maximum:
            draft.well_index = maximum
            return
        draft.well_point = 0
        refresh(context, draft)


def select_point(draft, _context):
    from .navigation_edit import display_data
    if draft.wells:
        rows = display_data(draft.wells)
        if draft.well_index < len(rows):
            maximum = max(0,len(rows[draft.well_index]['points'])-1)
            if draft.well_point > maximum:
                draft.well_point = maximum


def draw_geometry(context, draft):
    from . import objectives, script_point_frames
    current = active_guide(draft)
    if current is None:
        return
    cs = CoordinateSystem.from_scene(context.scene.nwo)
    projection = None
    if current.frames:
        if script_point_frames.offline(context):
            projection = objectives.saved_projection(context, draft, frame_draft, current, lambda: current.frames, defer=True)
        else:
            overlay = objectives.reference_overlay(context)
            projection = objectives.reference_projection(context, overlay) if overlay else None
    revision, poses = projection or (None, {})

    def lines():
        route, normals, selected = [], [], []
        previous = None
        projected = tuple(project(current.points, poses))
        for i, row in enumerate(projected):
            if row is None:
                previous = None
                continue
            pos, (yaw, pitch) = row
            co = cs.position(pos, world_units=True)
            axis = Vector((cos(pitch)*cos(yaw), cos(pitch)*sin(yaw), sin(pitch)))
            end = cs.position(Vector(pos) + axis*.15, world_units=True)
            (selected if i == draft.well_point else normals).extend((co, end))
            if previous is not None:
                route.extend((previous, co))
            previous = co
        if current.closed and len(projected) > 2 and projected[0] and projected[-1]:
            route.extend((previous, cs.position(projected[0][0], world_units=True)))
        if current.extents and any(current.extents):
            height, sink = current.extents
            rims = []
            for row in projected:
                if row is None:
                    rims.append(None)
                    continue
                (x, y, z), _ = row
                top = cs.position((x, y, z + height), world_units=True)
                bottom = cs.position((x, y, z - sink), world_units=True)
                rims.append((top, bottom))
                route.extend((top, bottom))
            for a, b in zip(rims, rims[1:] + rims[:1]):
                if a is not None and b is not None:
                    if height:
                        route.extend((a[0], b[0]))
                    if sink:
                        route.extend((a[1], b[1]))
        return route, normals, selected
    _overlay.draw_geometry((current, revision, draft.well_point, cs), lines, (True, True, True),
                           ((.21,.8,.74,1.),(.91,.68,.3,1.),(1.,.9,.25,1.)),(2.5,2.,4.))


class NWO_OT_WellHint(jump_hint_frames.HintFrameRequest, bpy.types.Operator):
    bl_idname = 'nwo.well_hint'
    bl_label = 'Edit Outline Hint'
    bl_options = {'UNDO'}
    action: bpy.props.EnumProperty(items=tuple((key, label, '') for key, label in ACTIONS.items()))
    kind: bpy.props.EnumProperty(name='Hint Type',items=tuple((kind,name,'') for kind,name in LABELS.items()),default='WELL')
    point_type: bpy.props.EnumProperty(name='Point Type', items=tuple((t,t.title(),'') for t in tags.options(tags.POINT_TYPES)))
    bsp: bpy.props.EnumProperty(name='Structure BSP', items=bsp_menu)
    frame: bpy.props.EnumProperty(name='Reference Frame', items=frame_menu)
    anchor: bpy.props.StringProperty(name='Anchor Object', search=jump_hint_frames.search_anchor, options={'SKIP_SAVE'})
    node: bpy.props.StringProperty(name='Model Node', search=jump_hint_frames.search_node, options={'SKIP_SAVE'})
    axes: bpy.props.EnumProperty(name='Projection Axes', items=jump_hint_frames.node_axes, options={'SKIP_SAVE'})
    position: bpy.props.FloatVectorProperty(name='Point Coordinates',size=3,precision=4)
    yaw: bpy.props.FloatProperty(name='Normal Yaw', subtype='ANGLE',min=-pi,max=pi)
    pitch: bpy.props.FloatProperty(name='Normal Pitch',subtype='ANGLE',min=-pi/2,max=pi/2)
    z_height: bpy.props.FloatProperty(name='Height (WU)', default=1.0, min=0.0, precision=3)
    z_sink: bpy.props.FloatProperty(name='Sink (WU)', default=1.0, min=0.0, precision=3)

    @classmethod
    def description(cls, _context, properties):
        return ACTIONS.get(properties.action, cls.bl_label)

    def selection(self, context):
        from . import jump_hints
        draft = jump_hints.draft_for(context.scene)
        if (not draft or not draft.collection or not draft.well_baseline and self.action != 'LOAD' or context.mode != 'OBJECT'
                or context.scene.library or context.scene.override_library or draft.collection.users != 2):
            raise ValueError('Load local navigation hints in Object Mode.')
        coordinates = CoordinateSystem.from_scene(context.scene.nwo)
        if (coordinates.scale, coordinates.forward) != (draft.scale, draft.forward):
            raise ValueError('Restore the scene units and forward axis used to load the navigation hints.')
        return draft, (context.scene.session_uid, draft.source, draft.collection.session_uid, draft.wells,
                       draft.well_frames, draft.well_index, draft.well_point, coordinates)

    def invoke(self, context, _event):
        try:
            draft, self._opened = self.selection(context)
            if self.action == 'DELETE':
                return context.window_manager.invoke_confirm(self, _event)
            if self.action == 'NEW':
                self.bsp = '-1'
                return context.window_manager.invoke_props_dialog(self)
            if self.action == 'EXTENTS':
                shape = json.loads(draft.wells)[draft.well_index]
                if shape['kind'] != tags.COOKIE:
                    raise ValueError('Select a cookie cutter first.')
                self.z_height, self.z_sink = shape['z_height'], shape['z_sink']
                return context.window_manager.invoke_props_dialog(self)
            if self.action in {'EDIT','ATTACH','ADD'}:
                well = json.loads(draft.wells)[draft.well_index]
                self.kind = well['kind']
                points = well['points']
                if self.action != 'ADD':
                    p = points[draft.well_point]
                    if self.action == 'ATTACH':
                        self.frame = 'CURRENT_NODE' if p['frame'] >= frames.DRAFT_FRAME else str(p['frame'])
                        self.axes = 'AUTO'
                    self.position, (self.yaw, self.pitch) = p['position'], p['normal']
                    if self.kind == 'WELL':
                        self.point_type = p['type']
                    self.bsp = str(p['bsp'])
                elif points:
                    self.bsp = str(points[draft.well_point]['bsp'])
                return context.window_manager.invoke_props_dialog(self)
            return self.execute(context)
        except (IndexError,ValueError,TypeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

    def draw(self, _context):
        if self.action == 'NEW':
            self.layout.prop(self, 'kind')
            if self.kind == tags.COOKIE:
                self.layout.prop(self, 'bsp')
        elif self.action == 'ATTACH':
            jump_hint_frames.draw_frame_picker(self.layout, self)
        elif self.action != 'EXTENTS':
            if self.kind == 'WELL':
                self.layout.prop(self,'point_type')
            self.layout.prop(self,'bsp')
            if self.action == 'EDIT':
                self.layout.prop(self,'position')
                self.layout.prop(self,'yaw')
                self.layout.prop(self,'pitch')
        if self.action == 'EXTENTS' or self.action == 'NEW' and self.kind == tags.COOKIE:
            self.layout.prop(self, 'z_height')
            self.layout.prop(self, 'z_sink')

    def execute(self, context):
        from .task_directions import cursor
        try:
            draft, token = self.selection(context)
            if getattr(self,'_opened',token) != token:
                raise ValueError('The selected hint changed while the editor was open.')
            self._opened = token
            if self.action == 'LOAD':
                if draft.well_baseline:
                    if not draft.includes_cookie_cutters:
                        load_missing_cutters(draft)
                    return {'FINISHED'}
                from .ai_frame_preview import frame_document
                with frame_document(context.scene, Path(draft.source), Path(draft.tags_root)) as doc:
                    load_rows(draft, tags.catalog(doc), frames.catalog(doc))
                return {'FINISHED'}
            if self.action == 'NEW' and self.kind == tags.COOKIE and not draft.includes_cookie_cutters:
                load_missing_cutters(draft)
            rows = json.loads(draft.wells)
            action = self.action
            if action == 'NEW':
                limit = tags.COOKIE_LIMIT if self.kind == tags.COOKIE else 1000
                if sum(w['kind'] == self.kind for w in rows) >= limit:
                    raise ValueError(f'Reach supports {limit} {LABELS[self.kind].lower()} hints.')
                index = sum(tags.KINDS.index(w['kind']) <= tags.KINDS.index(self.kind) for w in rows)
                shape = dict(id=uuid4().hex, kind=self.kind, bidirectional=False, points=[])
                if self.kind == tags.COOKIE:
                    x, y, z = cursor(context)
                    bsp = int(self.bsp or '-1')
                    shape.update(z_height=self.z_height, z_sink=self.z_sink, points=[
                        dict(id=uuid4().hex, position=[x + dx, y + dy, z], normal=[0., pi / 2],
                             type='', bsp=bsp, frame=-1, binding='')
                        for dx, dy in ((-1., -1.), (1., -1.), (1., 1.), (-1., 1.))
                    ])
                rows.insert(index, shape)
                draft.wells = encode(rows)
                draft.well_index, draft.well_point = index, 0
            else:
                well = rows[draft.well_index]
                points, i = well['points'], draft.well_point
                if action == 'DELETE':
                    rows.pop(draft.well_index)
                    draft.well_index, draft.well_point = max(0,min(draft.well_index,len(rows)-1)), 0
                elif action == 'BOTH':
                    if well['kind'] != 'WELL':
                        raise ValueError('Bidirectional is a well setting.')
                    well['bidirectional'] = not well['bidirectional']
                elif action == 'EXTENTS':
                    if well['kind'] != tags.COOKIE:
                        raise ValueError('Select a cookie cutter first.')
                    well.update(z_height=self.z_height, z_sink=self.z_sink)
                elif action == 'ADD':
                    limit = 1000 if well['kind'] == 'WELL' else 32
                    if len(points) >= limit:
                        raise ValueError(f'This hint supports up to {limit} points.')
                    normal = [0., pi / 2] if well['kind'] == tags.COOKIE else [0., 0.]
                    points.append(dict(id=uuid4().hex,position=cursor(context),normal=normal,
                                       type=self.point_type if well['kind'] == 'WELL' else '',
                                       bsp=int(self.bsp),frame=-1,binding=''))
                    draft.wells = encode(rows)
                    draft.well_point = len(points)-1
                elif action == 'EDIT':
                    points[i].update(position=vector(self.position),normal=[self.yaw,self.pitch],
                                     type=self.point_type if well['kind'] == 'WELL' else '',bsp=int(self.bsp))
                elif action == 'REMOVE':
                    if well['kind'] == tags.COOKIE and len(points) <= 3:
                        raise ValueError('A cookie cutter outline needs at least three points.')
                    points.pop(i)
                    draft.well_point = max(0,min(i,len(points)-1))
                elif action in {'UP','DOWN'}:
                    other = i + (1 if action == 'DOWN' else -1)
                    if not 0 <= other < len(points):
                        raise ValueError('The selected point is already at the end of the outline.')
                    points[i], points[other] = points[other], points[i]
                    draft.well_point = other
                elif action == 'CHECK':
                    if well['kind'] != 'GIANT':
                        raise ValueError('Select a giant sector hint.')
                    from ...tags.scenario import ScenarioDocument
                    from ...tags.backend import read_only_tags
                    bsp = points[i]['bsp']
                    with read_only_tags(), ScenarioDocument(Path(draft.source), tags_root=Path(draft.tags_root),
                                                             game='reach', must_exist=True) as doc:
                        roots, found = tags.giant_sectors_at_xy(doc, bsp, cursor(context)[:2])
                    if not roots:
                        message = f'BSP {bsp} has no saved giant navigation.'
                    elif found:
                        sectors = ', '.join(map(str, found))
                        message = f'Cursor XY is in saved giant navigation sector {sectors} of BSP {bsp}.'
                    else:
                        message = f'The cursor lies outside the saved giant sectors in BSP {bsp}.'
                    self.report({'INFO'}, message)
                    return {'FINISHED'}
                else:
                    table = (jump_hint_frames.frame_table(draft) if action == 'ATTACH' else decoded_frames(draft.well_frames))
                    self._table = table
                    self._cursor = cursor(context)
                    if action in {'LOCATE', 'MOVE'}:
                        requested = {tags.point_frame(p, table) for p in points}
                    else:
                        requested = {tags.point_frame(points[i], table)}
                        if action == 'ATTACH':
                            self._target = jump_hint_frames.choose_frame(draft, table, self.frame, points[i]['frame'],
                                                                         self.anchor, self.node, self.axes)
                            if self._target[0] == points[i]['frame']:
                                return {'CANCELLED'}
                            requested.add(self._target[1])
                    return self.request_poses(context, draft, requested - {None})
            draft.wells = encode(rows)
            refresh(context, draft)
            return {'FINISHED'}
        except (ValueError,IndexError,OSError,RuntimeError,ReferenceError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

    def finish(self, context, poses):
        from . import objectives
        draft, token = self.selection(context)
        if token != self._opened:
            raise ValueError('The hint selection changed. Try again.')
        rows = json.loads(draft.wells)
        points = rows[draft.well_index]['points']
        table = self._table
        if self.action == 'LOCATE':
            preview(draft, points, table, poses)
            cs = CoordinateSystem.from_scene(context.scene.nwo)
            locations = [cs.position(p[0], world_units=True) for p in json.loads(draft.well_preview) if p]
            if len(locations) != len(points) or not locations:
                raise ValueError('Load the hint’s BSP and anchor objects to locate every point.')
            if rows[draft.well_index]['kind'] == tags.COOKIE:
                shape = rows[draft.well_index]
                vertical = tuple(cs.position((0., 0., z), world_units=True) for z in (shape['z_height'], -shape['z_sink']))
                locations = [point + offset for point in locations for offset in vertical]
            if not objectives.frame_points(context.screen,locations,cs.distance(1,world_units=True)):
                raise ValueError('A 3D view is required to frame this hint.')
            return {'FINISHED'}
        if self.action == 'MOVE':
            projected = tuple(project(preview_data(points, table), poses))
            if not projected or any(row is None for row in projected):
                raise ValueError('Load the hint’s BSP and anchor objects to move every point.')
            positions = [Vector(row[0]) for row in projected]
            offset = Vector(self._cursor) - sum(positions, Vector((0., 0., 0.))) / len(positions)
            for point, position in zip(points, positions, strict=True):
                frame = tags.point_frame(point, table)
                moved = position + offset
                point['position'] = vector(poses[frame].point(moved, to_world=False) if frame else moved)
            draft.wells = encode(rows)
            preview(draft, points, table, poses)
            return {'FINISHED'}
        point = points[draft.well_point]
        old = tags.point_frame(point, table)
        slot, new = self._target if self.action == 'ATTACH' else (point['frame'], old)
        if any(f not in poses for f in (old,new) if f is not None):
            raise ValueError('The point’s anchor has no available model-node pose.')
        if self.action == 'ATTACH':
            position, normal = frames.reframe(point['position'],point['normal'],poses.get(old),poses.get(new))
            point.update(frame=slot, binding=new.pack().hex() if new else '', position=vector(position), normal=list(normal))
            draft.well_frames = encode_frames(table)
        else:
            point['position'] = vector(poses[old].point(self._cursor,to_world=False) if old else self._cursor)
        draft.wells = encode(rows)
        preview(draft, points, table, poses)
        return {'FINISHED'}


def draw(layout, draft):
    from .navigation_edit import display_data
    if not draft.well_baseline:
        layout.operator('nwo.well_hint',text='Load Outline Hints').action = 'LOAD'
        return
    rows = display_data(draft.wells)
    box = layout.box()
    box.operator_context = 'INVOKE_DEFAULT'
    line = box.row(align=True)
    line.prop(draft,'well_visible',text='Outline Hints',icon='HIDE_OFF' if draft.well_visible else 'HIDE_ON',toggle=True)
    line.operator('nwo.well_hint',text='',icon='ADD').action = 'NEW'
    if not draft.includes_cookie_cutters:
        box.operator('nwo.well_hint', text='Load Cookie Cutters', icon='IMPORT').action = 'LOAD'
    if not rows:
        return
    line.operator('nwo.well_hint',text='',icon='REMOVE').action = 'DELETE'
    line = box.row(align=True)
    well = rows[draft.well_index] if draft.well_index < len(rows) else None
    if not well:
        return
    line.prop(draft,'well_index',text=f"{LABELS[well['kind']]} (0–{len(rows)-1})")
    if well['kind'] == 'WELL':
        line.operator('nwo.well_hint',text='Bidirectional',depress=well['bidirectional']).action = 'BOTH'
    elif well['kind'] == tags.COOKIE:
        box.operator('nwo.well_hint', text=f"Height {well['z_height']:.3g} · Sink {well['z_sink']:.3g} WU",
                     icon='PREFERENCES').action = 'EXTENTS'
    points = well['points']
    line = box.row(align=True)
    line.operator('nwo.well_hint',text='Add Point',icon='PIVOT_CURSOR').action = 'ADD'
    if not points or not draft.well_point < len(points):
        return
    line.operator('nwo.well_hint',text='Frame Hint',icon='VIEWZOOM').action = 'LOCATE'
    line.operator('nwo.well_hint',text='',icon='CURSOR').action = 'MOVE'
    line = box.row(align=True)
    line.prop(draft,'well_point',text=f'Point (0–{len(points)-1})')
    for action,icon in (('UP','TRIA_UP'),('DOWN','TRIA_DOWN'),('REMOVE','X')):
        col=line.row(align=True)
        col.enabled = (action!='UP' or draft.well_point>0) and (action!='DOWN' or draft.well_point+1<len(points))
        if action == 'REMOVE' and well['kind'] == tags.COOKIE:
            col.enabled = len(points) > 3
        col.operator('nwo.well_hint',text='',icon=icon).action = action
    p=points[draft.well_point]
    line=box.row(align=True)
    line.operator('nwo.well_hint',text=p['type'].title() or 'Edit Point',icon='GREASEPENCIL').action='EDIT'
    name = 'World' if p['frame'] < 0 else 'Object Node' if p['frame'] >= frames.DRAFT_FRAME else f"Frame {p['frame']}"
    line.operator('nwo.well_hint',text=name,icon='CONSTRAINT').action='ATTACH'
    line.operator('nwo.well_hint',text='',icon='PIVOT_CURSOR').action='CURSOR'
    if well['kind'] == 'GIANT':
        box.operator('nwo.well_hint', text='Check Saved Giant Sector at Cursor', icon='VIEWZOOM').action = 'CHECK'
