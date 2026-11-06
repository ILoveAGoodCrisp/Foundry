"""Undoable marker placement using game depth and engine collision."""
from concurrent.futures import Future
from dataclasses import dataclass
import time

import bpy
import numpy as np
from mathutils import Matrix, Vector

from .. import utils
from ..coordinate_system import CoordinateSystem
from ..game.game_view_surfaces import Surfaces, Hit


class NWO_GamePlacementProperties(bpy.types.PropertyGroup):
    align: bpy.props.BoolProperty(name='Align to Surface', default=False,
        description='Align the object up axis to the surface, preserving its heading', options={'SKIP_SAVE'})
    offset: bpy.props.FloatProperty(name='Surface Offset', default=0, min=-100, max=100,
        description='Distance from the surface in Halo world units; placement uses the marker origin', options={'SKIP_SAVE'})
    distance: bpy.props.FloatProperty(name='Floor Search Distance', default=100, min=.01, max=10000,
        description='Maximum distance downward in Halo world units', options={'SKIP_SAVE'})


def basis(pose):
    f,u = Vector(pose.forward),Vector(pose.up)
    return Matrix((f,u.cross(f),u)).transposed()


def aligned(pose, normal):
    up = Vector(normal).normalized()
    forward = Vector(pose.forward)
    forward -= up*forward.dot(up)
    if forward.length < 1e-6:
        forward = Vector(pose.up).cross(up)
    if forward.length < 1e-6: raise ValueError('Cannot align this object to the surface')
    return Matrix((forward.normalized(),up.cross(forward).normalized(),up)).transposed()


def placement_matrices(matrices, hits, convention, *, align=False, offset=0, active=0, group=False):
    from . import haloscript_dropped as drops
    if (not matrices or len(hits) != (1 if group else len(matrices))
            or not 0 <= active < len(matrices)):
        raise ValueError('Incomplete surface placement result')
    poses = [drops.matrix_pose(matrix,convention) for matrix in matrices]
    result = []
    if group:
        pivot = poses[active]
        hit = hits[0]
        rotation = aligned(pivot,hit.normal) @ basis(pivot).transposed() if align else Matrix.Identity(3)
        position = Vector(hit.position)+Vector(hit.normal)*offset
        for pose in poses:
            axes = rotation @ basis(pose)
            moved = position+rotation@(Vector(pose.position)-Vector(pivot.position))
            result.append(drops.pose_matrix(drops.sync.Pose(tuple(moved),tuple(axes.col[0]),tuple(axes.col[2]),pose.scale),convention))
    else:
        for pose,hit in zip(poses,hits):
            axes = aligned(pose,hit.normal) if align else basis(pose)
            position = Vector(hit.position)+Vector(hit.normal)*offset
            result.append(drops.pose_matrix(drops.sync.Pose(tuple(position),tuple(axes.col[0]),tuple(axes.col[2]),pose.scale),convention))
    return result


@dataclass
class Target:
    marker: object
    matrix: object
    address: object


def targets(context, view):
    from . import game_view, haloscript_dropped as drops, haloscript_transform as transforms
    from ..game.game_view_editing import target_key
    selected = []
    for marker in context.selected_objects:
        link = next((link for link in drops._links if link.marker == marker and link.stream.session is view.session),None)
        if link is not None:
            link.sample()
            address = ('DROP',link.stream.target)
        elif game_view.eligible(marker):
            binding = view.edits.bindings.get(marker.session_uid) if view.edits else None
            value = transforms.sample(context,ob=marker,selected_only=False)
            if (binding is None or binding.error or binding.recovering
                    or getattr(binding,'blocked','') or binding.identity != target_key(value)):
                raise ValueError(f'{marker.name}: wait for its Game View object link before placing')
            address = ('SCENARIO',binding.handle,target_key(value))
        else: continue
        matrix = marker.evaluated_get(context.evaluated_depsgraph_get()).matrix_world.copy()
        transforms.matrix_components(matrix)
        selected.append(Target(marker,matrix,address))
    if not selected: raise ValueError('Select a linked drop or scenario object in Game View')
    return selected


def verify(context, view, selected, token):
    from . import game_view, haloscript_dropped as drops
    if (game_view._live is not view or view.undoing or getattr(view,'suspended',False)
            or view.session.info().state != 'connected'
            or (view.session.process.model_context(),view.session.info().connections) != token):
        raise ValueError('The game view changed; place the objects again')
    if view.camera_source != 'BLENDER': raise ValueError('Switch Game View camera control to Blender before placing')
    current = targets(context,view)
    if len(current) != len(selected): raise ValueError('The selected objects changed; place them again')
    for before,now in zip(selected,current):
        if before.marker != now.marker or before.address != now.address or not drops.same_matrix(before.matrix,now.matrix):
            raise ValueError('An object changed while finding the surface; place it again')


def apply(context, selected, matrices):
    if len(selected) != len(matrices): raise ValueError('Incomplete surface placement result')
    # Assign parents first so a selected child receives its final world matrix.
    def depth(marker):
        count = 0
        while marker.parent is not None:
            marker = marker.parent
            count += 1
        return count
    try:
        for target,matrix in sorted(zip(selected,matrices),key=lambda pair: depth(pair[0].marker)):
            target.marker.matrix_world = matrix
            context.view_layer.update()
    except Exception:
        for target in sorted(selected,key=lambda target: depth(target.marker)):
            target.marker.matrix_world = target.matrix
            context.view_layer.update()
        raise


def depth_frame(view):
    """GPU sharing reads depth back only when a placement asks for it."""
    future = Future()
    if view.frame is None or time.monotonic()-view.last_frame > .5:
        raise ValueError('Wait for a fresh game frame')
    if view.frame[3] is not None:
        future.set_result((view.frame,view.last_frame))
    else:
        pending = getattr(view,'surface_future',None)
        if pending is not None and not pending.done(): raise ValueError('Another surface query is pending')
        view.surface_future = future
        view.area.tag_redraw()
    return future


def read_shared_depth(view, texture):
    future = getattr(view,'surface_future',None)
    if future is None or future.done(): return
    try:
        raw = np.asarray(texture.read(),dtype='<f4').tobytes()
        frame = (*view.frame[:3],raw,view.frame[4],40,*view.frame[6:8])
        future.set_result((frame,view.last_frame))
    except Exception as exc:
        future.set_exception(ValueError(f'Could not read shared game depth: {exc}'))


def surface_uv(context,frame,position):
    from . import camera_sync
    from ..game import game_view_geometry as geometry
    if camera_sync.current_cinematic_anchor(context) is not None:
        raise ValueError('Use a scenario scene for game surface placement')
    projection,camera,_ = geometry.matrices(frame[6])
    desired = camera_sync.state_from_blender_matrix(context.region_data.view_matrix.inverted_safe(),1)
    if (not np.allclose(camera[:3,3],desired.location,atol=.002,rtol=0)
            or not np.allclose(-camera[:3,2],desired.forward,atol=.002,rtol=0)
            or not np.allclose(camera[:3,1],desired.up,atol=.002,rtol=0)):
        raise ValueError('Wait for the game camera to catch up before placing')
    u0,v0,u1,v1 = geometry.crop(projection,context.region_data.window_matrix)
    return (u0+(u1-u0)*position[0]/context.region.width,
            v1-(v1-v0)*position[1]/context.region.height)


def engine_floors(view, positions, distance, align, handles=None):
    from ..game import engine_collision
    reach=view.session.protocol.game=='reach'
    if reach:
        from ..mantini import mantini_spatial_native as native
        expected=native.map_snapshot(view.session)
    else:engine_collision.require(view.session)
    handles=list(handles) if handles is not None else [0xffffffff]*len(positions)
    if len(handles)!=len(positions):raise ValueError('Incomplete floor snap targets')
    token = view.map,view.connections
    def query(client,deadline):
        def cast(origin,ignore):
            if reach:
                hit=native._request(view.session,client,deadline,1,origin,(0,0,-distance),expected=expected,details=True)
                return hit.position if hit is not None else None
            return engine_collision.cast(view.session,client,deadline,view.map,origin,(0,0,-distance),ignore=ignore)
        results = []
        for position,ignore in zip(positions,handles):
            if (view.session.process.model_context(),view.session.info().connections) != token:
                raise ValueError('The map changed during floor snapping')
            origin = (position[0],position[1],position[2]+.001)
            hit = cast(origin,ignore)
            if hit is None: raise ValueError('No game collision surface below one of the selected objects')
            normal = Vector((0,0,1))
            if align:
                dx,dy = cast((origin[0]+.01,origin[1],origin[2]),ignore),cast((origin[0],origin[1]+.01,origin[2]),ignore)
                if dx is None or dy is None: raise ValueError('Floor edge is too uncertain for surface alignment')
                # Subtract in Python precision before constructing float32
                # mathutils vectors; large world positions hide .01 offsets.
                tangent_x=Vector(tuple(a-b for a,b in zip(dx,hit)))
                tangent_y=Vector(tuple(a-b for a,b in zip(dy,hit)))
                normal = tangent_x.cross(tangent_y).normalized()
                if normal.z < .2: raise ValueError('Floor edge is too steep or uncertain for surface alignment')
            results.append(Hit(hit,tuple(normal)))
        return results
    return view.session._submit_operation(query,10)


def live(context):
    from . import game_view
    view = game_view._live
    if not game_view.editing_available(context) or view.undoing or getattr(view,'suspended',False):
        raise ValueError('Start Game View with Blender camera control in this viewport')
    return view


class NWO_OT_GameSurfacePlace(bpy.types.Operator):
    bl_idname = 'nwo.game_surface_place'
    bl_label = 'Place on Game Surface'
    bl_description = 'Click a rendered game surface to move the selected linked markers there as a group; placement uses the active marker origin'
    bl_options = {'UNDO'}
    floor: bpy.props.BoolProperty(default=False,options={'HIDDEN','SKIP_SAVE'})

    @classmethod
    def poll(cls,context):
        try:
            view = live(context)
            return bool(targets(context,view))
        except (ValueError,RuntimeError,ReferenceError): return False

    def invoke(self,context,event):
        self.owns_modal = False
        try:
            self.view = live(context)
            if getattr(self.view,'placing',False): raise ValueError('Finish the current placement first')
            self.region = self.view.region
            self.selected = targets(context,self.view)
            self.token = self.view.map,self.view.connections
            self.camera = self.view.last_text
            self.convention = CoordinateSystem.from_scene(utils.get_scene_props())
            props = context.window_manager.nwo_game_placement
            self.align,self.offset,self.distance = props.align,props.offset,props.distance
            self.active = next((i for i,target in enumerate(self.selected) if target.marker == context.view_layer.objects.active),0)
            self.future = None
            self.stage = 'CLICK'
            self.started = time.monotonic()
            self.timer = context.window_manager.event_timer_add(.03,window=context.window)
            self.window,self.workspace = context.window,context.workspace
            context.window_manager.modal_handler_add(self)
            self.owns_modal = True
            context.window.cursor_modal_set('CROSSHAIR')
            context.workspace.status_text_set(
                'Finding game collision below selected objects · Esc / Right Mouse: Cancel' if self.floor else
                'Click a game surface to place selected objects · Esc / Right Mouse: Cancel')
            self.view.placing = True
            if self.floor:
                from .haloscript_dropped import matrix_pose
                positions = [matrix_pose(target.matrix,self.convention).position for target in self.selected]
                handles=[target.address[1].entry[1] if target.address[0]=='DROP' else target.address[1] for target in self.selected]
                self.future = engine_floors(self.view,positions,self.distance,self.align or self.offset != 0,handles)
                self.stage = 'FLOOR'
            return {'RUNNING_MODAL'}
        except (ValueError,RuntimeError,OSError) as exc:
            self.finish(context)
            self.report({'ERROR'},str(exc))
            return {'CANCELLED'}

    def finish(self,context):
        if getattr(self,'future',None) is not None: self.future.cancel()
        if getattr(self,'timer',None) is not None:
            context.window_manager.event_timer_remove(self.timer)
            self.timer = None
        if getattr(self,'owns_modal',False):
            self.view.placing = False
            try:
                self.window.cursor_modal_restore()
                self.workspace.status_text_set(None)
            except (ReferenceError,RuntimeError): pass
            self.owns_modal = False

    def modal(self,context,event):
        try:
            if event.type in {'ESC','RIGHTMOUSE','WINDOW_DEACTIVATE'}:
                self.finish(context)
                return {'CANCELLED'}
            with context.temp_override(area=self.view.area,region=self.region):
                verify(context,self.view,self.selected,self.token)
                if not self.floor and self.view.last_text != self.camera:
                    raise ValueError('The camera moved; place the objects again')
                if event.type == 'LEFTMOUSE' and event.value == 'PRESS' and self.stage == 'CLICK':
                    x,y = event.mouse_x-self.region.x,event.mouse_y-self.region.y
                    if not 0 <= x < self.region.width or not 0 <= y < self.region.height:
                        raise ValueError('Click inside the game viewport')
                    self.view.picking_ray(context,(x,y))
                    self.position = x,y
                    self.future = depth_frame(self.view)
                    self.started = time.monotonic()
                    self.stage = 'DEPTH'
                if self.future is not None and self.future.done():
                    value = self.future.result()
                    if self.stage == 'DEPTH':
                        frame,stamp = value
                        if time.monotonic()-stamp > .5: raise ValueError('The depth frame expired; place the objects again')
                        surfaces = Surfaces(frame)
                        if self.floor:raise ValueError('Floor snapping requires an engine collision result')
                        hits = [surfaces.at(surface_uv(context,frame,self.position))]
                    else: hits = value
                    matrices = placement_matrices([target.matrix for target in self.selected],hits,self.convention,
                        align=self.align,offset=self.offset,active=self.active,group=not self.floor)
                    verify(context,self.view,self.selected,self.token)
                    apply(context,self.selected,matrices)
                    self.finish(context)
                    self.view.message = 'Snapped to game floor' if self.floor else 'Placed on game surface'
                    return {'FINISHED'}
                if self.future is not None and time.monotonic()-self.started > 15:
                    raise ValueError('Surface query timed out; try again')
            return {'RUNNING_MODAL'}
        except (ValueError,RuntimeError,OSError,ReferenceError) as exc:
            self.finish(context)
            self.report({'WARNING'},str(exc))
            return {'CANCELLED'}

    def cancel(self,context): self.finish(context)


def draw(layout,context, *, actions=True, settings=True):
    from . import game_view
    if not game_view.editing_available(context): return
    props = context.window_manager.nwo_game_placement
    box = layout.box()
    if actions:
        row = box.row(align=True)
        row.operator_context = 'INVOKE_DEFAULT'
        row.operator('nwo.game_surface_place',text='Place on Surface',icon='PIVOT_CURSOR')
        row.operator('nwo.game_surface_place',text='Drop to Floor',icon='TRIA_DOWN').floor = True
    else: box.label(text='Surface Placement')
    if settings:
        box.prop(props,'align')
        box.prop(props,'offset')
        box.prop(props,'distance')


classes = (NWO_GamePlacementProperties,NWO_OT_GameSurfacePlace)
