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
    objects:bpy.props.BoolProperty(name='Include Object Surfaces',default=False,
        description='Include game objects in Sapien floor queries, ignoring the selected object itself',options={'SKIP_SAVE'})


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


def placement_matrices(matrices, hits, convention, *, align=False, offset=0, active=0, group=False, allow_mirrored=False):
    from . import haloscript_dropped as drops
    if (not matrices or len(hits) != (1 if group else len(matrices))
            or not 0 <= active < len(matrices)):
        raise ValueError('Incomplete surface placement result')
    reflection = Matrix.Scale(-1., 4)
    mirrors = [allow_mirrored and matrix.is_negative for matrix in matrices]
    poses = [drops.matrix_pose(matrix @ reflection if mirror else matrix, convention)
             for matrix, mirror in zip(matrices, mirrors)]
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
    return [matrix @ reflection if mirror else matrix for matrix, mirror in zip(result, mirrors)]


@dataclass
class Target:
    marker: object
    matrix: object
    address: object


def targets(context, view):
    from . import game_view, haloscript_dropped as drops, haloscript_transform as transforms
    from ..game.game_view_editing import target_key
    from .scenario import attachments

    sapien = getattr(view, 'sapien_sync', None)
    graph = context.evaluated_depsgraph_get()
    selected = []
    markers = tuple(context.selected_objects)
    scenario_selection = {marker for marker in markers if game_view.eligible(marker)}
    for marker in markers:
        link = next((link for link in drops._links if link.marker == marker and link.stream.session is view.session),None)
        if link is not None:
            link.sample()
            address = ('DROP',link.stream.target)
            matrix = marker.evaluated_get(graph).matrix_world.copy()
        elif marker in scenario_selection:
            matrix = marker.evaluated_get(graph).matrix_world.copy()
            if sapien is not None:
                from ..game.object_transform import key
                if attachments.attached(marker):
                    if attachments.selected_ancestor(marker, scenario_selection) is not None:
                        continue
                    raise ValueError(f'{marker.name}: move its attachment parent or detach it before placing')
                identity = marker.nwo.scenario_object_identifier
                point = sapien.state['placements'].model.get(identity)
                if (point is None or key(marker.nwo.scenario_object_source_scenario) != key(sapien.source)
                        or key(marker.nwo.marker_game_instance_tag_name) != key(point.definition)
                        or matrix.is_negative != point.mirrored):
                    raise ValueError(f'{marker.name}: wait for Sapien to sync this placement before placing')
                if point.identifier.source == 0:
                    raise ValueError(f'{marker.name}: change its compiled placement in the BSP source and rebuild the BSP')
                proper = matrix @ Matrix.Scale(-1., 4) if point.mirrored else matrix
                value = transforms.sample(context, ob=marker, selected_only=False, matrix=proper, game='reach')
                address = ('SAPIEN', value)
            else:
                binding = view.edits.bindings.get(marker.session_uid) if view.edits else None
                value = transforms.sample(context, ob=marker, selected_only=False, matrix=matrix)
                if (binding is None or binding.error or binding.recovering
                        or getattr(binding,'blocked','') or binding.identity != target_key(value)):
                    raise ValueError(f'{marker.name}: wait for its Game View object link before placing')
                address = ('SCENARIO',binding.handle,target_key(value))
        else: continue
        if marker.library or marker.override_library or marker.nwo.get('runtime_read_only'):
            raise ValueError(f'{marker.name}: select a local authored placement')
        if link is not None:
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
        from ..game.game_view_depth import DepthFrame
        from ..game.game_view_geometry import source_size

        raw = np.asarray(texture.read(),dtype='<f4').tobytes()
        frame = (*view.frame[:3],raw,view.frame[4],40,*view.frame[6:8])
        future.set_result((DepthFrame(frame, source_size(view.frame)), view.last_frame))
    except Exception as exc:
        future.set_exception(ValueError(f'Could not read shared game depth: {exc}'))


class SurfaceCameraPending(ValueError):
    pass


def surface_uv(context,frame,position):
    from . import camera_sync
    from ..game.game_view_display import display_rect, contains
    from ..game import game_view_geometry as geometry
    if not contains(display_rect(context.area, context.region, context.window_manager), position):
        raise ValueError('Click inside the Live View display')
    if camera_sync.current_cinematic_anchor(context) is not None:
        raise ValueError('Use a scenario scene for game surface placement')
    projection,camera,_ = geometry.matrices(frame[6])
    desired = camera_sync.state_from_blender_matrix(context.region_data.view_matrix.inverted_safe(),1)
    if (not np.allclose(camera[:3,3],desired.location,atol=.002,rtol=0)
            or not np.allclose(-camera[:3,2],desired.forward,atol=.002,rtol=0)
            or not np.allclose(camera[:3,1],desired.up,atol=.002,rtol=0)):
        raise SurfaceCameraPending('Wait for the game camera to catch up before placing')
    u0,v0,u1,v1 = geometry.crop(projection,context.region_data.window_matrix)
    return (u0+(u1-u0)*position[0]/context.region.width,
            v1-(v1-v0)*position[1]/context.region.height)


def engine_floors(view, positions, distance, align, handles=None,*,objects=False):
    from .game_view import sapien_session
    from ..game import engine_collision
    reach=view.session.protocol.game=='reach'
    sapien=sapien_session(view.session)
    if sapien:
        from ..game import sapien_sync_native as authoring
        authoring.require_ready(view.session.process)
        expected=view.session.info().connections,authoring.model_context(view.session.process)
    elif reach:
        from ..mantini import mantini_spatial_native as native
        expected=native.map_snapshot(view.session)
    else:engine_collision.require(view.session)
    handles=list(handles) if handles is not None else [0xffffffff]*len(positions)
    if len(handles)!=len(positions):raise ValueError('Incomplete floor snap targets')
    token = view.map,view.connections
    def query(client,deadline):
        if sapien:
            from ..game.sapien_navigation import collision_rays

            ignores = []
            for item in handles:
                if not objects or type(item) is int:
                    ignores.append(item if type(item) is int else 0xffffffff)
                else:
                    try:
                        poses = view.sapien_sync.state['objects']
                        ignores.append(poses.apply(item, deadline, inspect=True)[0])
                    except ValueError as exc:
                        if 'no active object' not in str(exc):
                            raise
                        ignores.append(0xffffffff)
            rays = [((x, y, z + .001), (0, 0, -distance)) for x, y, z in positions]
            hits = collision_rays(view.session, rays, deadline, expected, ignores=ignores, objects=objects)
            if any(hit is None for hit in hits):
                raise ValueError('No game collision surface below one of the selected objects')
            return hits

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


def available(context):
    from . import game_view

    if game_view.editing_available(context):
        return True
    view = game_view._live
    controller = getattr(view, 'sapien_sync', None)
    if not (controller and not controller.failed and 'placements' in controller.state and 'objects' in controller.state
            and view.depth and view.frame is not None and view.editing_scenario()
            and view.loading_screen is None and context.scene == view.scene
            and context.mode == 'OBJECT' and view.camera_source == 'BLENDER'):
        return False
    from .scenario import workspaces
    return (context.area == view.area
            or context.window == view.window and workspaces.mode(context.workspace) == 'OBJECTS')


def floor_supported(session):
    from .game_view import sapien_session
    from ..game import engine_collision

    try:
        if sapien_session(session):
            from ..game.sapien_sync_native import require_ready
            require_ready(session.process)
        elif session.protocol.game == 'reach':
            from ..mantini.mantini_spatial_native import require
            require(session)
        elif session.protocol.game == 'halo1':
            # The full Halo 1 validation reads the native mailbox on invoke.
            return bool(getattr(session.process, 'h1_objects', None))
        else:
            engine_collision.require(session)
    except (ValueError, RuntimeError, OSError):
        return False
    return True


def live(context):
    from . import game_view
    view = game_view._live
    if not available(context) or view.undoing or getattr(view,'suspended',False):
        raise ValueError('Start Game View with Blender camera control in this viewport')
    return view


class NWO_OT_GameSurfacePlace(bpy.types.Operator):
    bl_idname = 'nwo.game_surface_place'
    bl_label = 'Place on Game Surface'
    bl_description = 'Click a game surface to move the selected objects there as a group'
    bl_options = {'UNDO'}
    floor: bpy.props.BoolProperty(default=False,options={'HIDDEN','SKIP_SAVE'})

    @classmethod
    def description(cls, context, properties):
        if properties.floor:
            return 'Lower each selected object onto the game surface below it'
        return cls.bl_description

    @classmethod
    def poll(cls,context):
        try:
            view = live(context)
            return bool(targets(context,view))
        except (ValueError,RuntimeError,ReferenceError): return False

    def invoke(self,context,event):
        from .game_view import sapien_session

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
            self.objects = props.objects and sapien_session(self.view.session)
            anchors = {target.marker: i for i, target in enumerate(self.selected)}
            active = context.view_layer.objects.active
            if getattr(self.view, 'sapien_sync', None) is not None and active and active not in anchors:
                from .scenario import attachments
                if attachments.attached(active):
                    active = attachments.selected_ancestor(active, anchors)
            self.active = anchors.get(active, 0)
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
                positions = [target.address[1].position if target.address[0] == 'SAPIEN'
                             else matrix_pose(target.matrix, self.convention).position for target in self.selected]
                handles=[target.address[1].entry[1] if target.address[0]=='DROP' else target.address[1] for target in self.selected]
                self.future = engine_floors(self.view,positions,self.distance,self.align or self.offset != 0,handles,objects=self.objects)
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
                if self.stage != 'CLICK' and time.monotonic()-self.started > 15:
                    raise ValueError('Surface query timed out; try again')
                if event.type == 'LEFTMOUSE' and event.value == 'PRESS' and self.stage == 'CLICK':
                    x,y = event.mouse_x-self.region.x,event.mouse_y-self.region.y
                    if not 0 <= x < self.region.width or not 0 <= y < self.region.height:
                        raise ValueError('Click inside the game viewport')
                    self.position = x,y
                    self.depth_serial = None
                    self.started = time.monotonic()
                    self.stage = 'DEPTH'
                if (self.stage == 'DEPTH' and self.future is None and self.depth_serial != self.view.serial
                        and self.view.frame is not None and time.monotonic() - self.view.last_frame <= .5):
                    self.depth_serial = self.view.serial
                    self.future = depth_frame(self.view)
                if self.future is not None and self.future.done():
                    value = self.future.result()
                    if self.stage == 'DEPTH':
                        frame,stamp = value
                        if time.monotonic()-stamp > .5: raise ValueError('The depth frame expired; place the objects again')
                        surfaces = Surfaces(frame)
                        if self.floor:raise ValueError('Floor snapping requires an engine collision result')
                        try:
                            uv = surface_uv(context, frame, self.position)
                        except SurfaceCameraPending:
                            # Capture can still contain an earlier engine camera
                            # after the Blender viewport has finished moving.
                            self.future = None
                            return {'RUNNING_MODAL'}
                        hits = [surfaces.at(uv)]
                    else: hits = value
                    matrices = placement_matrices([target.matrix for target in self.selected],hits,self.convention,
                        align=self.align,offset=self.offset,active=self.active,group=not self.floor,
                        allow_mirrored=getattr(self.view, 'sapien_sync', None) is not None)
                    verify(context,self.view,self.selected,self.token)
                    if getattr(self.view, 'sapien_sync', None) is not None:
                        from .scenario.placement_tools import apply_matrices
                        apply_matrices(context, [(target.marker, matrix) for target, matrix in zip(self.selected, matrices)])
                    else:
                        apply(context,self.selected,matrices)
                    self.finish(context)
                    self.view.message = 'Snapped to game floor' if self.floor else 'Placed on game surface'
                    return {'FINISHED'}
            return {'RUNNING_MODAL'}
        except (ValueError,RuntimeError,OSError,ReferenceError) as exc:
            self.finish(context)
            self.report({'WARNING'},str(exc))
            return {'CANCELLED'}

    def cancel(self,context): self.finish(context)


def draw(layout,context, *, actions=True, settings=True):
    if not available(context): return
    from . import game_view
    props = context.window_manager.nwo_game_placement
    box = layout.box()
    if actions:
        row = box.row(align=True)
        row.operator_context = 'INVOKE_DEFAULT'
        row.operator('nwo.game_surface_place',text='Place on Surface',icon='PIVOT_CURSOR')
        if floor_supported(game_view._live.session):
            row.operator('nwo.game_surface_place',text='Drop to Floor',icon='TRIA_DOWN').floor = True
    else: box.label(text='Surface Placement')
    if settings:
        box.prop(props,'align')
        box.prop(props,'offset')
        box.prop(props,'distance')
        view=game_view._live
        if view and game_view.sapien_session(view.session): box.prop(props, 'objects')


classes = (NWO_GamePlacementProperties,NWO_OT_GameSurfacePlace)
