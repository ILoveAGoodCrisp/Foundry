"""Blender-owned player control. No window activation or global input hooks."""
import time
from types import SimpleNamespace
import bpy
from ..game import game_input,remote_quick,game_controller,sapien_play

_active=None
_reader=game_controller.Reader()
_chord=game_controller.Chord()
_controller=None
_controller_view=None


def reset_controller():
    global _controller,_controller_view
    _controller=None;_controller_view=None;_chord.reset()


def navigation_running(view):
    return any(op.bl_idname in {'VIEW3D_OT_fly','VIEW3D_OT_walk','VIEW3D_OT_navigate'} for op in view.window.modal_operators)


def navigation_shortcut(context,event):
    config=context.window_manager.keyconfigs.user
    keymap=config.keymaps.get('3D View') if config else None
    if keymap is None:return False
    for item in keymap.keymap_items:
        if not item.active or item.idname not in {'view3d.fly','view3d.walk','view3d.navigate'}:continue
        if item.type!=event.type or item.value not in {'ANY',event.value}:continue
        if not item.any and any(getattr(item,k)!=bool(getattr(event,k,False)) for k in ('shift','ctrl','alt','oskey')):continue
        if item.key_modifier!='NONE' and item.key_modifier!=getattr(event,'key_modifier','NONE'):continue
        return True
    return False


def poll_controller(context,view):
    global _controller,_controller_view
    cleanup=getattr(view,'sapien_player_release',None)
    if cleanup is not None and cleanup.done():
        view.sapien_player_release=None
        try:cleanup.result()
        except Exception as exc:view.message='Player controls released; Sapien cleanup failed: '+str(exc)
    try:game_input.foreground()
    except ValueError:reset_controller();return
    if (not live_view_session(view.session) or context.mode!='OBJECT' or navigation_running(view)):
        reset_controller();return
    if _controller_view is not view:
        reset_controller();_controller_view=view
    _controller,toggle=_chord.update(_reader.poll(),time.monotonic())
    if toggle:
        with context.temp_override(window=view.window,area=view.area,region=view.region):
            if NWO_OT_GameViewPlayToggle.poll(context):bpy.ops.nwo.game_view_play_toggle('INVOKE_DEFAULT')


def live_view_session(session):
    from .game_view import live_session
    return live_session(session)


def active(view=None):return _active is not None and (view is None or _active.view is view)


def stop(message='Player controls released',*,restore_camera=True):
    if _active is not None:_active.release(message,restore_camera=restore_camera)


class NWO_OT_GameViewPlay(bpy.types.Operator):
    bl_idname='nwo.game_view_play'
    bl_label='Play Game'
    bl_description='Play in Blender with keyboard, mouse or Xbox controller using the game bindings; Escape releases controls'
    bl_options={'BLOCKING','GRAB_CURSOR'}

    @classmethod
    def poll(cls,context):
        from . import haloscript,game_view
        if (_active is not None or context.area is None or context.area.type!='VIEW_3D'
                or context.mode!='OBJECT'):return False
        try:
            session=haloscript._selected(context)
            if not live_view_session(session):return False
            if getattr(session,'script_compile_busy',False):
                cls.poll_message_set('Wait for script compilation before placing the player')
                return False
            if game_view.sapien_session(session) and not sapien_play.supported(session):
                cls.poll_message_set('Relaunch a supported Sapien Live View to place the player')
                return False
            controller=game_view.sapien_object_sync(session)
            cleanup=getattr(game_view._live,'sapien_player_release',None)
            if controller is not None and (controller.failed or controller.future is not None
                    or controller.placements.dirty or cleanup is not None and not cleanup.done()):
                cls.poll_message_set('Wait for Sapien scenario edits to finish syncing before placing the player')
                return False
            if session is not None and session.protocol.game in game_input.native.SUPPORTED_GAMES and not game_input.available(session):
                cls.poll_message_set('Restart Blender and relaunch Live View to enable player controls')
                return False
            return game_input.available(session) and (game_view._live is None
                or game_view._live.session is session and game_view._live.area==context.area)
        except (OSError,ValueError,RuntimeError):return False

    def invoke(self,context,event):
        global _active
        from . import game_view,haloscript
        self.input=self.future=self.timer=self.sapien_player=None;self.released=False;self.captured=False;self.view=None
        self.wm=context.window_manager;self.window=context.window;self.area=context.area
        self.previous_source='GAME';self.origin=(event.mouse_x,event.mouse_y)
        try:
            if not self.poll(context):raise ValueError('Launch Live View before starting Play Game')
            self.hwnd=game_input.foreground()
            session=haloscript._selected(context)
            if haloscript._busy(session.pid):raise ValueError('Wait for the current game command to finish')
            if game_view._live is None:
                with context.temp_override(region=next(r for r in self.area.regions if r.type=='WINDOW')):
                    if bpy.ops.nwo.game_view(camera_source='BLENDER' if game_view.sapien_session(session) else 'PLAYER')!={'FINISHED'}:raise ValueError('Game View could not start')
            self.view=game_view._live;self.previous_source=self.view.camera_source
            if game_view.sapien_session(session):self.previous_source='BLENDER'
            self.region=self.view.region
            if not self.view.check(context):raise ValueError('Wait for Game View to reconnect')
            self.input=game_input.Input(session)
            camera_text=self.view.camera_text(context) if game_view.sapien_session(session) else None
            self.view.set_camera_source('GAME')
            haloscript._release_camera_control(context,session.pid)
            self.future=self.view.player_camera_future
            if camera_text is not None:
                self.sapien_player=sapien_play.Player(session)
                self.future=self.sapien_player.start(camera_text)
                self.view.player_camera_future=self.future
            elif self.future is None:
                self.future=session.submit(remote_quick.gameplay_camera_command(session.protocol.game))
                self.view.player_camera_future=self.future
            self.started=time.monotonic()
            self.timer=self.wm.event_timer_add(1/60,window=self.window)
            self.wm.modal_handler_add(self)
            _active=self
            self.view.message='Switching to player controls…'
            return {'RUNNING_MODAL'}
        except Exception as exc:
            self.release(str(exc));self.remove_timer();self.report({'ERROR'},str(exc));return {'CANCELLED'}

    def execute(self,context):
        # Scripted calls have no mouse event; use the viewport centre as the
        # restoration position and start with every input released.
        region=next(r for r in context.area.regions if r.type=='WINDOW')
        return self.invoke(context,SimpleNamespace(mouse_x=region.x+region.width//2,mouse_y=region.y+region.height//2))

    def validate(self,context):
        from . import game_view,haloscript
        if (game_view._live is not self.view or context.window!=self.window
                or self.window.scene!=self.view.scene or self.area.type!='VIEW_3D'
                or self.area.spaces.active!=self.view.space
                or context.mode!='OBJECT'
                or self.view.camera_source!='GAME' or self.view.suspended
                or self.view.scene.render.engine!=game_view.ENGINE
                or self.view.space.shading.type!='RENDERED'
                or haloscript._selected(context) is not self.view.session):
            raise ValueError('Player controls released because the game view changed')
        if game_input.foreground()!=self.hwnd:raise ValueError('Player controls released because Blender lost focus')
        if self.input.started:self.input.check()
        else:self.input.check_context()

    def capture(self,context):
        self.input.begin(self.hwnd)
        self.center=(self.region.x+self.region.width//2,self.region.y+self.region.height//2)
        self.last=self.center;self.warp_pending=True
        self.continuous=context.preferences.inputs.use_mouse_continuous
        self.window.cursor_modal_set('NONE');self.captured=True
        self.window.cursor_warp(*self.center)
        self.area.header_text_set('Playing in Blender — '+shortcut_label(context)+' / Esc releases controls • Hold View + Menu to toggle')
        self.view.message='Playing in Blender — Esc to release controls'

    def mouse_motion(self,event):
        position=(event.mouse_x,event.mouse_y)
        if self.warp_pending:
            # Ignore pre-warp events still queued from the launch button.
            if abs(position[0]-self.center[0])>self.region.width/4 or abs(position[1]-self.center[1])>self.region.height/4:return
            self.last=self.center;self.warp_pending=False
        dx,dy=position[0]-self.last[0],position[1]-self.last[1]
        self.last=position;self.input.move(dx,dy)
        if not self.continuous and not (self.region.x+24<position[0]<self.region.x+self.region.width-24
                and self.region.y+24<position[1]<self.region.y+self.region.height-24):
            self.warp_pending=True;self.window.cursor_warp(*self.center)

    def modal(self,context,event):
        if self.released:self.remove_timer();return {'FINISHED'}
        if event.type == 'F12' and not (event.ctrl or event.shift or event.alt or event.oskey):
            return {'RUNNING_MODAL', 'PASS_THROUGH'}
        try:
            if event.type in {'ESC','WINDOW_DEACTIVATE'}:
                message='Player controls released' if event.type=='ESC' else 'Player controls released because Blender lost focus'
                self.release(message);self.remove_timer();return {'FINISHED'}
            if navigation_running(self.view) or navigation_shortcut(context,event):
                self.release('Player controls released for Blender navigation',restore_camera=False)
                self.view.set_camera_source('BLENDER');self.remove_timer()
                return {'FINISHED','PASS_THROUGH'}
            if play_shortcut(context,event) or sapien_spawn_shortcut(context,event):
                self.release('Player controls released');self.remove_timer();return {'FINISHED'}
            self.validate(context)
            if self.future is not None:
                if not self.future.done():
                    if time.monotonic()-self.started>10:raise TimeoutError('The player camera did not become ready')
                    return {'RUNNING_MODAL'}
                self.future.result()
                try:self.capture(context)
                except game_input.Releasing:
                    if time.monotonic()-self.started>10:raise TimeoutError('The previous player controls did not release')
                    return {'RUNNING_MODAL'}
                self.future=None
                # The invocation click and queued editor keys never reach the player.
                return {'RUNNING_MODAL'}
            self.input.controller(_controller)
            if event.type in {'MOUSEMOVE','INBETWEEN_MOUSEMOVE'}:self.mouse_motion(event)
            elif event.type in {'WHEELUPMOUSE','WHEELDOWNMOUSE'} and event.value=='PRESS':
                self.input.move(wheel=-1 if event.type=='WHEELUPMOUSE' else 1)
            elif event.value in {'PRESS','RELEASE'}:
                self.input.key(event.type,event.value=='PRESS')
            self.input.publish(check=False) # validate already checked ownership and native disarm status.
            return {'RUNNING_MODAL'}
        except Exception as exc:
            self.release(str(exc));self.remove_timer();self.report({'WARNING'},str(exc));return {'FINISHED'}

    def remove_timer(self):
        if self.timer is not None:
            try:self.wm.event_timer_remove(self.timer)
            except (ReferenceError,RuntimeError):pass
            self.timer=None

    def release(self,message,*,restore_camera=True):
        global _active
        if self.released:return
        self.released=True
        if _active is self:_active=None
        if self.input is not None:self.input.close()
        if self.future is not None:
            if self.view is not None and self.view.player_camera_future is self.future:self.view.cancel_player_camera()
            self.future.cancel();self.future=None
        if self.sapien_player is not None:
            try:self.view.sapien_player_release=self.sapien_player.close()
            except (OSError,ValueError,RuntimeError) as exc:message+='; Sapien cleanup failed: '+str(exc)
        try:
            if self.captured:
                self.window.cursor_modal_restore()
                try:
                    if game_input.foreground()==self.hwnd:self.window.cursor_warp(*self.origin)
                except ValueError:pass
            self.area.header_text_set(None)
            if self.view is not None:
                from . import game_view
                if restore_camera and game_view._live is self.view:self.view.set_camera_source(self.previous_source)
                self.view.message=message;self.area.tag_redraw()
        except (ReferenceError,RuntimeError):pass

    def cancel(self,context):self.release('Player controls released');self.remove_timer()


class NWO_OT_GameViewPlayStop(bpy.types.Operator):
    bl_idname='nwo.game_view_play_stop'
    bl_label='Release Controls'
    bl_description='Release keyboard, mouse and controller input; Escape also releases control'
    @classmethod
    def poll(cls,context):return active()
    def execute(self,context):stop();return {'FINISHED'}


def shortcut_label(context):
    config=context.window_manager.keyconfigs.user
    keymap=config.keymaps.get('3D View') if config else None
    if keymap:
        assigned=False
        for item in keymap.keymap_items:
            if item.idname=='nwo.game_view_play_toggle':
                assigned=True
                if item.active:return item.to_string()
        if assigned:return 'Unassigned'
    return 'F5'


def play_shortcut(context,event):
    if getattr(event,'is_repeat',False):return False
    config=context.window_manager.keyconfigs.user
    keymap=config.keymaps.get('3D View') if config else None
    if keymap is None:return False
    return any(item.active and item.idname=='nwo.game_view_play_toggle' and item.type==event.type
        and item.value in {'ANY',event.value} and (item.any or all(getattr(item,k)==bool(getattr(event,k,False))
            for k in ('shift','ctrl','alt','oskey'))) and (item.key_modifier=='NONE' or
            item.key_modifier==getattr(event,'key_modifier','NONE')) for item in keymap.keymap_items)


def sapien_spawn_shortcut(context,event):
    from .game_view import sapien_session
    if _active is None or not sapien_session(_active.view.session):return False
    if getattr(event,'is_repeat',False):return False
    config=context.window_manager.keyconfigs.user
    keymap=config.keymaps.get('3D View') if config else None
    if keymap is None:return False
    return any(item.active and item.idname=='nwo.game_view_sapien_player' and item.type==event.type
        and item.value in {'ANY',event.value} and (item.any or all(getattr(item,k)==bool(getattr(event,k,False))
            for k in ('shift','ctrl','alt','oskey'))) and (item.key_modifier=='NONE' or
            item.key_modifier==getattr(event,'key_modifier','NONE')) for item in keymap.keymap_items)


class NWO_OT_GameViewPlayToggle(bpy.types.Operator):
    bl_idname='nwo.game_view_play_toggle'
    bl_label='Toggle Play Game'
    bl_description='Switch between editing and playing in Live View; hold Xbox View/Back + Menu/Start to toggle with a controller'
    @classmethod
    def poll(cls,context):
        return (active() and context.area==_active.area) or NWO_OT_GameViewPlay.poll(context)
    def invoke(self,context,event):
        if active():stop();return {'FINISHED'}
        result=bpy.ops.nwo.game_view_play('INVOKE_DEFAULT')
        return {'FINISHED'} if result=={'RUNNING_MODAL'} else result
    def execute(self,context):
        if active():stop();return {'FINISHED'}
        result=bpy.ops.nwo.game_view_play()
        return {'FINISHED'} if result=={'RUNNING_MODAL'} else result


class NWO_OT_GameViewSapienPlayer(bpy.types.Operator):
    bl_idname='nwo.game_view_sapien_player'
    bl_label='Place Sapien Player at Camera'
    bl_description='Place the Sapien preview player at the current camera and play in Blender; press again to release controls'

    @classmethod
    def poll(cls,context):
        from . import haloscript,game_view
        try:session=haloscript._selected(context)
        except (OSError,ValueError):return False
        return game_view.sapien_session(session) and NWO_OT_GameViewPlayToggle.poll(context)

    invoke=NWO_OT_GameViewPlayToggle.invoke
    execute=NWO_OT_GameViewPlayToggle.execute


def draw(layout,context,session):
    from .game_view import sapien_session
    if active():layout.operator('nwo.game_view_play_stop',text='Release Controls (Esc)',icon='PAUSE')
    elif live_view_session(session) and session.protocol.game in game_input.native.SUPPORTED_GAMES and session.info().state=='connected':
        row=layout.row(align=True);row.enabled=NWO_OT_GameViewPlay.poll(context)
        row.operator_context='INVOKE_REGION_WIN'
        label='Place Player & Play' if sapien_session(session) else 'Play Game'
        row.operator('nwo.game_view_play',text=label+' ('+shortcut_label(context)+')',icon='PLAY')


classes=(NWO_OT_GameViewPlay,NWO_OT_GameViewPlayStop,NWO_OT_GameViewPlayToggle,NWO_OT_GameViewSapienPlayer)
