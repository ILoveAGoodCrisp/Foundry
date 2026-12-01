"""Live Mantini readback and the Bonobo-style two-dimensional blend control."""
from pathlib import Path
import json
import time

import bpy

from ..mantini import mantini_live as live, mantini_spatial
from .. import blend_pad
from . import haloscript_mantini_spatial as spatial

_dirty = set()
_versions = {}
_suppress = False
_writes = []
_read = None
_identity = None
_candidate = None
_confirmed = None
_applied = None
_samples = 0
_map_due = 0
_debug_due = 0
_map_revision = 0
_pad = None
_pad_resources = None


def changed(field):
    def update(self, context):
        if not _suppress:
            _dirty.add(field)
            _versions[field] = _versions.get(field, 0) + 1
    return update


def assign(props, values):
    global _suppress
    _suppress = True
    try:
        for name, value in values.items(): setattr(props, name, value)
    finally: _suppress = False


def identity(session):
    return session, session.info().connections, str(Path(session.project_path).resolve()).casefold()


def submitted(session, future, props, fields, values=None):
    """Only clear edits whose exact submitted revision actually completed."""
    fields = tuple(fields)
    for field in fields: _versions[field] = _versions.get(field, 0) + 1
    _writes.append((identity(session), future, {f: _versions[f] for f in fields},
                    dict(values) if values is not None else {f: getattr(props, f) for f in fields}))


def busy(pid):
    try: return _pad is not None and _pad.session.pid == pid
    except ReferenceError:
        close_pad(cancel=True)
        return False


def invalidate_map(context):
    global _map_revision, _read, _debug_due
    _map_revision += 1
    p = spatial.props(context)
    p.capture_id = ''
    for anchor in p.anchors: anchor.placed = False
    spatial.clear()
    if _pad is not None: _pad.finish(cancel=True)
    if _read is not None: _read[1].cancel()
    _read = None
    _debug_due = 0


def follow_map(context, name):
    name = mantini_spatial.scenario_key(name)
    p = spatial.props(context)
    project, old = spatial.scope(context)
    # Preserve the outgoing map's edited offset before selecting its successor.
    # A scope from another project must never be written into the new project.
    if old and p.scope == json.dumps((project.casefold(), old)):
        if tuple(p.offset) != mantini_spatial.profiles(project).get(old, (0, 0)):
            mantini_spatial.save_origin(project, old, tuple(p.offset))
    p.scenario = name + '.scenario' if name else ''
    spatial.sync(context)


def request_refresh(context, session, force=False):
    global _read
    if _read is not None: raise ValueError('A debug refresh is already running')
    p = context.window_manager.nwo_mantini
    names = (p.blend_screen, *p.blend_screens.keys())
    _read = identity(session), live.debug_snapshot(session, names), dict(_versions), _map_revision
    if force: _dirty.clear()
    p.live_debug_status = 'Reading settings from the tool…'


def tick(context, session):
    global _identity, _read, _candidate, _confirmed, _applied, _samples, _map_due, _debug_due
    p = context.window_manager.nwo_mantini
    now = time.monotonic()
    if _pad is not None:
        try: valid = bool(_pad.as_pointer())
        except ReferenceError: valid = False
        if not valid: close_pad(cancel=True)
    key = identity(session) if session is not None else None
    redraw = False
    if key != _identity:
        invalidate_map(context)
        _identity, _candidate, _confirmed, _applied = key, None, None, None
        _samples, _map_due, _debug_due = 0, 0, 0
        p.loaded_map = ''
        p.live_map_status = 'Detecting loaded map…' if session else 'Connect a Reach tool to detect its map'
        p.live_debug_status, p.live_filter_status, p.live_channel_status, p.live_camera_status = '', '', '', ''
        redraw = True
    for item in tuple(_writes):
        target, future, versions, values = item
        if not future.done(): continue
        _writes.remove(item)
        try: future.result()
        except Exception: continue
        if target == key:
            for field, version in versions.items():
                if _versions.get(field, 0) == version:
                    _dirty.discard(field)
                    assign(p, {field: values[field]})
            _debug_due = 0
            redraw = True
    if session is None: return redraw
    if now >= _map_due:
        _map_due = now + 1.0
        try:
            found = live.loaded_map(session)
            _samples = _samples + 1 if found == _candidate else 1
            _candidate = found
            if _samples >= 2:
                if found != _confirmed:
                    invalidate_map(context)
                    _confirmed = found
                    p.loaded_map = found.name
                if p.auto_map and _applied != found:
                    follow_map(context, found.name)
                    _applied = found
                if not p.auto_map: _applied = None
                p.live_map_status = ('Loaded: ' + found.name) if found.name else 'No scenario loaded'
        except (OSError, ValueError, RuntimeError, AttributeError) as exc:
            _candidate, _samples = None, 0
            p.live_map_status = str(exc)
        redraw = True
    if _read is not None and _read[1].done():
        target, future, versions, revision = _read
        _read = None
        try:
            values = future.result()
            if target == key and revision == _map_revision:
                assign(p, {f: values[f] for f in live.FIELDS if f in values and f not in _dirty
                           and _versions.get(f, 0) == versions.get(f, 0)})
                p.live_filter_status = values.get('_filter', '')
                p.live_channel_status = values.get('_channel', '')
                p.live_camera_status = values.get('_camera', '')
                p.live_debug_status = 'Settings refreshed from the tool'
        except Exception as exc:
            if target == key: p.live_debug_status = 'Refresh failed: ' + str(exc)
        _debug_due = now + 3.0
        redraw = True
    if p.auto_debug and _read is None and now >= _debug_due and _pad is None:
        from . import haloscript
        # Do not crowd task execution, screenshot capture or other modal tools.
        if not haloscript._busy(session.pid) and not _writes:
            try: request_refresh(context, session)
            except Exception as exc: p.live_debug_status = 'Refresh failed: ' + str(exc)
            _debug_due = now + 5.0
            redraw = True
    return redraw


def clear():
    global _identity, _read, _candidate, _confirmed, _applied
    if _pad is not None: _pad.finish(cancel=True)
    if _read is not None: _read[1].cancel()
    _read = _identity = _candidate = _confirmed = _applied = None
    _writes.clear()
    _dirty.clear()
    _versions.clear()


def close_pad(cancel=False):
    """Resources survive removal of an operator's RNA by Blender."""
    global _pad, _pad_resources
    if _pad_resources is not None:
        wm, timer, handler, area, pending = _pad_resources
        if cancel and pending is not None: pending.cancel()
        try: bpy.types.SpaceView3D.draw_handler_remove(handler, 'WINDOW')
        except (ReferenceError, RuntimeError, ValueError): pass
        try: wm.event_timer_remove(timer)
        except (ReferenceError, RuntimeError, ValueError): pass
        try: area.tag_redraw()
        except ReferenceError: pass
    _pad = _pad_resources = None


class NWO_OT_MantiniLiveRefresh(bpy.types.Operator):
    bl_idname = 'nwo.mantini_live_refresh'
    bl_label = 'Refresh From Tool'
    bl_description = 'Replace unapplied camera, debug and speed edits with settings read from the selected tool'

    def execute(self, context):
        from . import haloscript, haloscript_mantini as ui
        try:
            session = ui._session(context)
            if haloscript._busy(session.pid): raise ValueError('Finish the current operation before refreshing')
            request_refresh(context, session, force=True)
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


class NWO_OT_MantiniBlendPad(bpy.types.Operator):
    bl_idname = 'nwo.mantini_blend_pad'
    bl_label = 'Blend Pad'
    bl_description = 'Drag the blend input live, with Bonobo axis direction and snapping; Enter or Esc closes and keeps applied values'
    bl_options = {'INTERNAL'}

    def invoke(self, context, event):
        global _pad, _pad_resources, _read
        from . import haloscript, haloscript_mantini as ui
        try:
            if context.area is None or context.area.type != 'VIEW_3D': raise ValueError('Open the blend pad in a 3D View')
            if _pad is not None or spatial._active: raise ValueError('Close the open Mantini picker first')
            self.session = ui._session(context)
            if haloscript._busy(self.session.pid): raise ValueError('Finish the current operation first')
            p = context.window_manager.nwo_mantini
            if not p.blend_screen: raise ValueError('Select a blend screen first')
            self.channel = p.blend_screen
            self.key, self.revision = identity(self.session), _map_revision
            if _read is not None: _read[1].cancel()
            _read = None
            self.point = (p.blend_horizontal, p.blend_vertical)
            self.sent, self.future, self.dragging, self.closing = None, None, False, False
            self.next_send, self.message = 0, ''
            self.area, self.wm = context.area, context.window_manager
            self.region = next(r for r in self.area.regions if r.type == 'WINDOW')
            import gpu
            self.shader = gpu.shader.from_builtin('UNIFORM_COLOR')
            self.handler = bpy.types.SpaceView3D.draw_handler_add(self.draw_overlay, (), 'WINDOW', 'POST_PIXEL')
            self.timer = self.wm.event_timer_add(.1, window=context.window)
            _pad = self
            _pad_resources = self.wm, self.timer, self.handler, self.area, None
            self.wm.modal_handler_add(self)
            self.area.tag_redraw()
            return {'RUNNING_MODAL'}
        except Exception as exc:
            self.finish(cancel=True)
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

    def finish(self, cancel=False):
        if _pad is self:
            close_pad(cancel=cancel)
            self.handler = self.timer = None
            return
        # Also release partially initialized resources if invoke failed.
        if getattr(self, 'handler', None) is not None:
            bpy.types.SpaceView3D.draw_handler_remove(self.handler, 'WINDOW')
            self.handler = None
        if getattr(self, 'timer', None) is not None:
            self.wm.event_timer_remove(self.timer)
            self.timer = None
        try: self.area.tag_redraw()
        except (AttributeError, ReferenceError): pass

    def cancel(self, context): self.finish(cancel=True)

    def rect(self):
        return blend_pad.rectangle(self.region.width, self.region.height)

    def pump(self, context):
        global _pad_resources
        if self.future is not None:
            if not self.future.done(): return
            self.future.result()
            self.future = None
        if self.sent != self.point and time.monotonic() >= self.next_send:
            p = context.window_manager.nwo_mantini
            self.future = live.blend_input(self.session, self.channel, *self.point)
            _pad_resources = self.wm, self.timer, self.handler, self.area, self.future
            submitted(self.session, self.future, p, ('blend_screen', 'blend_horizontal', 'blend_vertical'),
                      dict(blend_screen=self.channel, blend_horizontal=self.point[0], blend_vertical=self.point[1]))
            self.sent = self.point
            self.next_send = time.monotonic() + .1

    def modal(self, context, event):
        from . import haloscript_mantini as ui
        try:
            if _pad is not self: return {'CANCELLED'}
            if (identity(ui._session(context)) != self.key or self.revision != _map_revision
                    or context.area != self.area or context.window_manager.nwo_mantini.blend_screen != self.channel):
                raise ValueError('Tool, map or blend channel changed; reopen the blend pad')
            if event.type in {'ESC', 'RIGHTMOUSE', 'RET', 'NUMPAD_ENTER'} and event.value == 'PRESS':
                self.closing, self.dragging = True, False
            if not self.closing:
                x, y = event.mouse_x-self.region.x, event.mouse_y-self.region.y
                left, bottom, size = self.rect()
                released = self.dragging and event.type == 'LEFTMOUSE' and event.value == 'RELEASE'
                if event.type == 'LEFTMOUSE':
                    if event.value == 'PRESS': self.dragging = left <= x <= left+size and bottom <= y <= bottom+size
                    elif event.value == 'RELEASE': self.dragging = False
                if released or self.dragging and event.type in {'LEFTMOUSE', 'MOUSEMOVE'}:
                    self.point = live.blend_point(self.rect(), x, y)
                    p = context.window_manager.nwo_mantini
                    p.blend_horizontal, p.blend_vertical = self.point
            self.pump(context)
            if self.closing and self.future is None and self.sent == self.point:
                self.finish()
                return {'FINISHED'}
            self.area.tag_redraw()
            return {'RUNNING_MODAL'}
        except Exception as exc:
            context.window_manager.nwo_mantini.live_debug_status = str(exc)
            self.finish(cancel=True)
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

    def draw_overlay(self):
        if _pad is not self or bpy.context.area != self.area: return
        blend_pad.draw(self.shader, self.rect(), self.point, self.channel,
                       title='Mantini Blend Pad', closing=self.closing)


def draw(layout, props, connected, *, section='ALL'):
    box = layout.box()
    if section in {'ALL', 'MAP'}:
        box.prop(props, 'auto_map')
        box.label(text=props.live_map_status or 'Waiting for map detection', icon='WORLD')
    if section == 'MAP': return
    row = box.row(align=True)
    row.prop(props, 'auto_debug')
    button = row.row(align=True)
    button.enabled = connected and _read is None and _pad is None
    button.operator('nwo.mantini_live_refresh', text='', icon='FILE_REFRESH')
    if _dirty: box.label(text='Unapplied edits are kept during refresh', icon='GREASEPENCIL')
    if props.live_debug_status: box.label(text=props.live_debug_status)
    for text in (props.live_filter_status, props.live_channel_status):
        if text: box.label(text=text, icon='INFO')


operator_classes = (NWO_OT_MantiniLiveRefresh, NWO_OT_MantiniBlendPad)
