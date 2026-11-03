"""Searchable marker selection from preview tags or the live reference model."""
from pathlib import Path
import uuid
import bpy

from . import mantini_help

from ..mantini import mantini_references as references
from . import haloscript_mantini_spatial as spatial

_choices = {}  # Keep enum strings alive until Blender closes its search popup.
_active = set()


def validate(context, entry):
    key, target, identity, names, session, generation, loaded_map = entry
    if spatial.scope(context) != key or spatial.target_identity(context, target) != identity:
        raise ValueError('Reference settings changed; browse markers again')
    if session is not None:
        from . import haloscript
        from ..mantini import mantini_spatial_native as native
        if (haloscript._selected(context) is not session or session.info().state != 'connected'
                or session.info().connections != generation or native.map_snapshot(session) != loaded_map):
            raise ValueError('Reference connection or map changed; browse markers again')


def items(self, context):
    entry = _choices.get(self.token)
    return entry[3] if entry else [('0', 'Object Root', 'No named marker')]


class NWO_OT_MantiniMarkerSelect(bpy.types.Operator):
    bl_idname = 'nwo.mantini_marker_select'
    description = classmethod(mantini_help.operator_description)
    bl_label = 'Choose Reference Marker'
    bl_property = 'choice'
    bl_options = {'INTERNAL'}
    token: bpy.props.StringProperty(options={'SKIP_SAVE'})
    choice: bpy.props.EnumProperty(items=items)

    def invoke(self, context, event):
        context.window_manager.invoke_search_popup(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        try:
            entry = _choices[self.token]
            validate(context, entry)
            index = int(self.choice)
            spatial.target_row(context, entry[1]).marker = '' if index == 0 else entry[3][index][1]
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


class NWO_OT_MantiniMarkerBrowse(bpy.types.Operator):
    bl_idname = 'nwo.mantini_marker_browse'
    bl_label = 'Browse Reference Markers'
    bl_description = 'Search markers on the reference model; preview references can be browsed before spawning'
    bl_options = {'INTERNAL'}
    target: bpy.props.EnumProperty(items=spatial.TARGETS[2:-1])

    def show(self, context, names, loaded_map=None):
        entries = [('0', 'Object Root', 'Use the object root')]
        entries.extend((str(i), name, 'Marker on the reference model') for i, name in enumerate(names, 1))
        entry = (self.key, self.target, self.identity, entries, self.session, self.generation, loaded_map)
        validate(context, entry)
        while len(_choices) >= 16: _choices.pop(next(iter(_choices)))
        token = uuid.uuid4().hex
        _choices[token] = entry
        bpy.ops.nwo.mantini_marker_select('INVOKE_DEFAULT', token=token)

    def invoke(self, context, event):
        try:
            from . import haloscript_mantini as ui
            if _active: raise ValueError('Wait for the current marker lookup')
            self.key = spatial.scope(context)
            self.identity = spatial.target_identity(context, self.target)
            point = spatial.relative_point(context, self.target)
            if point is None: raise ValueError('Choose a relative coordinate frame first')
            self.session, self.generation = None, 0
            if point.space in {'ACTOR', 'VEHICLE'}:
                main = ui._props(context)
                row = main if point.object_name == 'User Squad' else main.squads.get(point.object_name)
                if row is not None and getattr(row, 'inherit_user', False): row = main
                if row is None: raise ValueError('Configure the reference squad first')
                count = main.main_count if row is main else row.count
                if point.space == 'ACTOR' and point.actor_index > count: raise ValueError('The selected actor number is outside this squad')
                source = row.character if point.space == 'ACTOR' else row.vehicle
                if not source: raise ValueError('Choose the reference character or vehicle tag first')
                self.show(context, references.markers(Path(self.key[0])/'tags', source, game=ui._project().game))
                return {'FINISHED'}
            self.session = ui._session(context)
            self.generation = self.session.info().connections
            self.future = references.live_markers(self.session, point)
            self.manager = context.window_manager
            self.timer = self.manager.event_timer_add(.1, window=context.window)
            self.manager.modal_handler_add(self)
            _active.add(self)
            return {'RUNNING_MODAL'}
        except Exception as exc:
            self.finish()
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

    def finish(self):
        if getattr(self, 'timer', None) is not None:
            self.manager.event_timer_remove(self.timer); self.timer = None
        _active.discard(self)

    def modal(self, context, event):
        if self not in _active: return {'CANCELLED'}
        if event.type == 'ESC':
            self.future.cancel(); self.finish(); return {'CANCELLED'}
        if event.type != 'TIMER' or not self.future.done(): return {'RUNNING_MODAL'}
        try:
            names, loaded_map = self.future.result()
            self.finish()
            self.show(context, names, loaded_map)
            return {'FINISHED'}
        except Exception as exc:
            self.finish(); self.report({'ERROR'}, str(exc)); return {'CANCELLED'}


def clear():
    for op in tuple(_active):
        op.future.cancel(); op.finish()
    _choices.clear()


operator_classes = (NWO_OT_MantiniMarkerSelect, NWO_OT_MantiniMarkerBrowse)
