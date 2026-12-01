"""Project or reapply explicitly selected points with the camera anywhere."""
from concurrent.futures import CancelledError

import bpy

from ...tags import scenario_decorator_brush as kernel,scenario_decorator_reapply as reapply
from . import decorators,workspaces,decal_brush,decorator_brush


def project(session,expected,before,samples,metadata,radius,sets,operation,distance,*,shape='FLAT',
            entire_scope=False,selected=None,flags=0,seed=0,global_up=False,progress,cancel):
    """Project one draft in windows while the game connection services other requests."""
    from ...game.sapien_navigation import DECORATOR_FLOOR_WINDOW, decorator_floor_chunk
    from ...game import sapien_sync_native as native

    def request(query):
        if cancel.is_set():raise CancelledError()
        job=session._submit_operation(query,timeout=20)
        while not job.done():
            if cancel.wait(.025):
                job.cancel()
                raise CancelledError()
        return job.result()

    targets,rays=kernel.projection_plan(before,samples,metadata,radius,sets,operation,distance,shape=shape,
                                        entire_scope=entire_scope,selected=selected,cancel=cancel)
    if not targets:raise ValueError('No valid decorators are inside the floor projection.')
    hits=[];bound=None
    for start in range(0,len(rays),DECORATOR_FLOOR_WINDOW):
        if cancel.is_set():raise CancelledError()
        progress[0]=f'Checking game floors: {start:,} / {len(rays):,}; Esc cancels'
        window=rays[start:start+DECORATOR_FLOOR_WINDOW]
        def query(client,deadline,window=window,bound=bound):
            return decorator_floor_chunk(session,window,deadline,expected,context=bound,cancel=cancel)
        reply,bound=request(query);hits.extend(reply)
    if cancel.is_set():raise CancelledError()
    found=sum(hit is not None for hit in hits)
    if not found:raise ValueError('None of the decorators hit a floor in the loaded game geometry.')
    progress[0]=f'Applying {found:,} floor hits; Esc cancels'
    after=kernel.projected(before,targets,hits,metadata,operation,flags=flags,seed=seed,global_up=global_up,cancel=cancel)
    guard,active=bound
    def active_bsps(client,deadline):
        return native.exchange(session,expected,[guard],[],deadline,operations=[(19,0,0,0,0)])[0]
    if request(active_bsps)!=active:
        raise ValueError('The loaded BSP set changed during floor projection. Start the stroke again.')
    return after,found,len(rays)


class NWO_OT_ProjectSelectedDecorators(bpy.types.Operator):
    bl_idname='nwo.project_selected_decorators'
    bl_label='Project Selected Decorators'
    bl_description='Edit selected decorator points, including when the ground is off-screen; Esc cancels'
    bl_options={'REGISTER','UNDO'}
    operation:bpy.props.EnumProperty(name='Operation',items=(('DROP','Drop to Floor','Search below each point'),
        ('RAISE','Raise to Floor','Search above each point'),('REAPPLY','Reapply Tag Settings','Reapply checked type properties')))

    @classmethod
    def poll(cls,context):
        from .. import game_view
        view=game_view._live;ob=context.object;d=decorators.draft_for(context.scene)
        return bool(workspaces.mode(context.workspace)=='DRESSING' and ob and decorators.ROW in ob and d and d.collection
                    and view and view.session.process.image.profile.tool=='sapien' and view.camera_source=='BLENDER'
                    and not getattr(view,'placing',False) and not view.undoing)

    def invoke(self,context,event):
        from .. import game_view
        from ...game import sapien_sync_native as native
        from pathlib import Path
        self.owns=False;self.future=None;self.timer=None;self.calculation_cancel=None;self.progress=None
        try:
            self.view=game_view._live;d=decorators.draft_for(context.scene)
            if (self.view.sapien_sync.root/self.view.sapien_sync.source).resolve()!=Path(d.source).resolve():
                raise ValueError('Decorator editing and Live View must show the same scenario.')
            self.before=decorators.collect(context,d).after;row=decorators.active_row(context,self.before)
            self.keys=decorators.selected_keys(context,row) if row is not None else set()
            if not self.keys:raise ValueError('Select decorator points in Edit Mode first.')
            self.uid=row.uid;self.metadata={row.uid:decorators.types(d.tags_root,row.path)}
            self.scene,self.window,self.workspace=context.scene,context.window,context.workspace
            self.source,self.draft_layout=d.source,d.layout
            session=self.view.session
            expected=(session.info().connections,native.model_context(session.process))
            self.map_token=expected
            props=context.scene.nwo_decorator_brush
            selected={row.uid:frozenset(self.keys)}
            if self.operation=='REAPPLY':
                flags=sum(1<<i for i,name in enumerate(reapply.FIELDS) if getattr(props,'reapply_'+name))
                self.future,self.calculation_cancel=decorator_brush.calculate_async(
                    reapply.apply,'Foundry Reapply Decorators',self.before,(),self.metadata,1.,selected,
                    selected=selected,flags=flags,seed=props.seed)
                message=f'Reapplying type settings on {len(self.keys):,} selected decorators'
            else:
                message=f'Finding game floors for {len(self.keys):,} selected decorators'
                self.progress=[message+'; Esc cancels']
                self.future,self.calculation_cancel=decorator_brush.calculate_async(
                    project,'Foundry Project Decorators',session,expected,self.before,(),self.metadata,1.,selected,
                    self.operation,props.distance,selected=selected,progress=self.progress)
            self.timer=context.window_manager.event_timer_add(.05,window=context.window)
            context.window_manager.modal_handler_add(self);self.window.cursor_modal_set('WAIT')
            self.owns=True;self.view.placing=True
            self.workspace.status_text_set(message+'; Esc cancels')
            return {'RUNNING_MODAL'}
        except (OSError,ValueError,RuntimeError) as exc:
            self.finish(context);self.report({'WARNING'},str(exc));return {'CANCELLED'}

    def finish(self,context):
        if self.calculation_cancel is not None:self.calculation_cancel.set()
        decal_brush.NWO_OT_ScenarioDecalBrush.finish(self,context)

    cancel=decal_brush.NWO_OT_ScenarioDecalBrush.cancel

    def modal(self,context,event):
        from .. import game_view
        from ...game import sapien_sync_native as native
        try:
            if event.type in {'ESC','RIGHTMOUSE','WINDOW_DEACTIVATE'}:self.finish(context);return {'CANCELLED'}
            d=decorators.draft_for(context.scene)
            if (game_view._live is not self.view or self.view.undoing or self.view.suspended or context.scene!=self.scene or context.workspace!=self.workspace
                    or d.source!=self.source or d.layout!=self.draft_layout):raise ValueError('The decorator draft changed. Start the projection again.')
            if event.type=='TIMER':
                decal_brush.NWO_OT_ScenarioDecalBrush.tick_stroke(self,context)
                if self.progress:self.workspace.status_text_set(self.progress[0])
                if self.future.done():
                    session=self.view.session
                    if (session.info().connections,native.model_context(session.process))!=self.map_token:
                        raise ValueError('The game connection changed. Start the decorator edit again.')
                    result=self.future.result()
                    after=result if self.operation=='REAPPLY' else result[0]
                    decorators.commit(context,after,{self.uid:self.keys},expected=self.before)
                    if self.operation!='REAPPLY' and result[1]!=result[2]:
                        self.report({'INFO'},f'Projected {result[1]:,} of {result[2]:,} selected decorators')
                    self.finish(context);return {'FINISHED'}
            return {'RUNNING_MODAL'}
        except (OSError,ValueError,RuntimeError,ReferenceError,CancelledError) as exc:
            self.finish(context)
            if str(exc):self.report({'WARNING'},str(exc))
            return {'CANCELLED'}
