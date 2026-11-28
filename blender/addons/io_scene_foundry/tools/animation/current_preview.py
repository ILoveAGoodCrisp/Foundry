from dataclasses import dataclass
from uuid import uuid4

import bpy
from bpy.app.handlers import persistent

from ...tags.animation import AnimationType
from ...tags.animation_names import animation_name_key
from . import preview_objects
from .preview import (
    SETTINGS_FIELDS, SETTINGS_KEY, TAG_ERRORS, PlaybackState, PreviewOptions, _animation_panel_target,
    _preview_graph_info, draw_preview_options, resolve_preview_graph, run_preview,
)


_sessions = {}


class CurrentPreviewOptions(PreviewOptions):
    recompile: bpy.props.BoolProperty(
        name='Update Compiled Animation',
        description='Export the current animation even when it is already in the graph',
        options={'SKIP_SAVE'},
    )


class NWO_CurrentPreviewOptions(CurrentPreviewOptions, bpy.types.PropertyGroup):
    pass


@dataclass
class _PreviewSession:
    scene: bpy.types.Scene
    armature: bpy.types.Object
    animation_name: str
    animation_type: str
    state: PlaybackState
    owner: str
    active_action: bpy.types.Action | None = None


def current_preview(scene):
    return _sessions.get(scene.as_pointer())


def _session_armature(session):
    try:
        return session.scene.objects.get(session.armature.name)
    except ReferenceError:
        return None


def _remove_preview_action(action):
    try:
        if action is not None and not action.users:
            bpy.data.actions.remove(action)
    except ReferenceError:
        pass


def _end_preview(scene):
    session = _sessions.pop(scene.as_pointer(), None)
    if session is not None:
        session.state.restore(scene, _session_armature(session))
        preview_objects.clear_temporary_objects(scene, owner=session.owner)
        _remove_preview_action(session.active_action)


def _draw_options(layout, props, armature, animation_type):
    authored_type = {'replacement': AnimationType.REPLACEMENT, 'overlay': AnimationType.OVERLAY}.get(animation_type)
    draw_preview_options(layout, props, armature, managed=True, authored_type=authored_type)
    layout.prop(props, 'recompile')


def draw_current_preview(context, layout):
    session = current_preview(context.scene)
    if session is None:
        return False
    props = context.scene.nwo_current_preview
    layout.operator_context = 'EXEC_DEFAULT'
    armature = _session_armature(session)
    if armature is not None:
        _draw_options(layout, props, armature, session.animation_type)
    row = layout.row(align=True)
    if armature is not None:
        row.operator('nwo.preview_current_animation', text='Refresh Preview', icon='FILE_REFRESH')
    row.operator('nwo.exit_current_animation_preview', icon='LOOP_BACK')
    return True


def _play(context, session, props, report):
    armature = _session_armature(session)
    if (armature is None or armature.name not in context.view_layer.objects
            or armature.mode == 'EDIT' or (armature.animation_data and armature.animation_data.use_tweak_mode)):
        report({'ERROR'}, 'Make the preview armature available and leave Edit or NLA Tweak Mode to refresh')
        return False

    scene = context.scene
    name_key = animation_name_key(session.animation_name)
    try:
        graph, render = resolve_preview_graph(armature, props.graph_path, allow_missing=True)
        available = graph.is_file() and any(animation_name_key(name) == name_key
                                             for name in _preview_graph_info(graph)[0])
        if props.recompile or not available:
            from ...export.animation_preview import compile_preview_animation

            animation = scene.nwo.animations.get(session.animation_name)
            if animation is None:
                raise ValueError('The authored animation was renamed or removed')
            before_export = PlaybackState(scene, armature)
            try:
                if session.active_action is not None:
                    session.state.restore(scene, armature)
                compile_preview_animation(context, armature, animation, graph)
            finally:
                before_export.restore(scene, armature)
            props.recompile = False
    except TAG_ERRORS as exc:
        report({'ERROR'}, str(exc))
        return False

    old_collections = set(scene.collection.children)
    props.animation_name = session.animation_name
    action = run_preview(context, armature, props, report, resolved=(graph, render))
    if action is None:
        return False
    for collection in scene.collection.children:
        if collection not in old_collections and collection.get(preview_objects.TEMP_KEY):
            collection[preview_objects.OWNER_KEY] = session.owner
    armature.animation_data.use_nla = False
    _remove_preview_action(session.active_action)
    session.active_action = action
    scene.frame_set(scene.frame_current)
    return True


class NWO_OT_PreviewCurrentAnimation(CurrentPreviewOptions, bpy.types.Operator):
    bl_idname = 'nwo.preview_current_animation'
    bl_label = 'Preview Current Animation'
    bl_description = 'Play the selected Foundry animation as compiled in its Halo graph'

    @classmethod
    def poll(cls, context):
        if current_preview(context.scene) is not None:
            return True
        animation, armature = _animation_panel_target(context)
        return animation is not None and armature is not None

    def invoke(self, context, event):
        if current_preview(context.scene) is not None:
            return self.execute(context)
        animation, _ = _animation_panel_target(context)
        settings = context.scene.nwo.get(SETTINGS_KEY, {})
        for field in SETTINGS_FIELDS:
            if field in settings and not self.properties.is_property_set(field):
                setattr(self, field, settings[field])
        self.animation_name = animation.name
        return context.window_manager.invoke_props_dialog(self, width=510, confirm_text='Preview')

    def draw(self, context):
        animation, armature = _animation_panel_target(context)
        if armature is not None:
            _draw_options(self.layout, self, armature, animation.animation_type)

    def execute(self, context):
        scene = context.scene
        props = scene.nwo_current_preview
        session = current_preview(scene)
        if session is None:
            animation, armature = _animation_panel_target(context)
            if armature is None:
                return {'CANCELLED'}
            session = _PreviewSession(scene, armature, animation.name, animation.animation_type,
                                       PlaybackState(scene, armature), uuid4().hex)
            for field in SETTINGS_FIELDS + ('recompile',):
                setattr(props, field, getattr(self, field))
        try:
            played = _play(context, session, props, self.report)
        except TAG_ERRORS as exc:
            self.report({'ERROR'}, str(exc))
            played = False
        if not played:
            return {'CANCELLED'}
        _sessions[scene.as_pointer()] = session
        return {'FINISHED'}


class NWO_OT_ExitCurrentAnimationPreview(bpy.types.Operator):
    bl_idname = 'nwo.exit_current_animation_preview'
    bl_label = 'Exit Preview'
    bl_description = 'Remove the preview objects and restore the authored animation'

    @classmethod
    def poll(cls, context):
        session = current_preview(context.scene)
        return session is not None and (_session_armature(session) is None or session.armature.mode != 'EDIT')

    def execute(self, context):
        _end_preview(context.scene)
        return {'FINISHED'}


@persistent
def _end_previews(_):
    for key, session in tuple(_sessions.items()):
        try:
            _end_preview(session.scene)
        except ReferenceError:
            _sessions.pop(key, None)


_classes = (NWO_CurrentPreviewOptions, NWO_OT_PreviewCurrentAnimation, NWO_OT_ExitCurrentAnimationPreview)


def register():
    for cls in _classes:
        bpy.utils.register_class(cls)
    bpy.types.Scene.nwo_current_preview = bpy.props.PointerProperty(type=NWO_CurrentPreviewOptions, options={'SKIP_SAVE'})
    bpy.app.handlers.save_pre.append(_end_previews)
    bpy.app.handlers.load_pre.append(_end_previews)
    bpy.app.handlers.undo_pre.append(_end_previews)


def unregister():
    _end_previews(None)
    bpy.app.handlers.undo_pre.remove(_end_previews)
    bpy.app.handlers.load_pre.remove(_end_previews)
    bpy.app.handlers.save_pre.remove(_end_previews)
    del bpy.types.Scene.nwo_current_preview
    for cls in reversed(_classes):
        bpy.utils.unregister_class(cls)
