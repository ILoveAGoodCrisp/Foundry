"""Reach animation recording and JMM import on Blender's main thread."""
from pathlib import Path

import bpy
from bpy_extras.io_utils import ImportHelper
from mathutils import Matrix

from ..game import animation_capture, remote_quick
from .. import import_transform, utils
from ..animation_events import set_animation_enum
from . import haloscript_custom, haloscript_quick, haloscript_toggle

recorder = animation_capture.Recorder()


def _origin_names(self, context, edit_text):
    try:
        return haloscript_custom.object_source(context)[1].names
    except (OSError, ValueError, RuntimeError):
        return ()


class NWO_HaloScriptCaptureProperties(bpy.types.PropertyGroup):
    filename: bpy.props.StringProperty(name='Filename', default='animation_capture', maxlen=59,
        options={'SKIP_SAVE'}, description='JMM filename in the project root; each recording overwrites this file. Change the name to keep separate takes')
    origin_mode: bpy.props.EnumProperty(name='Origin Object', items=animation_capture.ORIGIN_ITEMS,
        default='NONE', options={'SKIP_SAVE'})
    origin: bpy.props.StringProperty(name='Scenario Object', options={'SKIP_SAVE'}, search=_origin_names,
        search_options={'SUGGESTION'}, description='Named object in the loaded scenario used as the capture origin')
    origin_expression: bpy.props.StringProperty(name='Object Expression', default='(player_get 0)',
        options={'SKIP_SAVE'}, description='HaloScript expression returning the capture origin object')
    auto_import: bpy.props.BoolProperty(name='Import on Completion', default=True, options={'SKIP_SAVE'},
        description='Import the completed JMM onto the chosen armature after Stop Recording')
    downsample: bpy.props.BoolProperty(name='Downsample to 30 FPS', default=True, options={'SKIP_SAVE'},
        description='Keep every other captured frame for correct playback at 30 fps; the game records 60 samples per second even though the JMM header says 30')
    armature: bpy.props.PointerProperty(name='Import Armature', type=bpy.types.Object,
        poll=lambda self, ob: ob.type == 'ARMATURE', options={'SKIP_SAVE'},
        description='Armature matching the possessed character; if empty, use the active or scene armature')
    filepath: bpy.props.StringProperty(name='Captured JMM', subtype='FILE_PATH', options={'SKIP_SAVE'})


def import_armature(context, props):
    armature = props.armature or utils.get_rig_prioritize_active(context)
    if armature is None or armature.type != 'ARMATURE' or armature.name not in context.scene.objects:
        raise ValueError('Select an armature matching the recorded character in this scene')
    if armature.mode == 'EDIT':
        raise ValueError('Leave armature Edit Mode before importing the capture')
    return armature


def import_capture(context, path, armature, downsample=True):
    from ..legacy.jma import JMA

    path = Path(path)
    if path.suffix.lower() != '.jmm' or not animation_capture.complete_jmm(path):
        raise ValueError('Choose a completed animation capture JMM; stop recording before importing')
    if armature is None or armature.name not in context.scene.objects or armature.type != 'ARMATURE':
        raise ValueError('The capture armature is no longer in this scene')
    if armature.mode == 'EDIT':
        raise ValueError('Leave armature Edit Mode before importing the capture')
    jma = JMA()
    jma.from_file(path)
    bone_names = {utils.remove_node_prefix(b.name) for b in armature.pose.bones}
    missing = [node.name for node in jma.nodes if utils.remove_node_prefix(node.name) not in bone_names]
    if missing:
        raise ValueError(f'The armature does not match this capture: missing {", ".join(missing[:4])}')
    if downsample:
        jma.transforms = jma.transforms[::2]
        jma.frame_count = len(jma.transforms)
        jma.fps = 30
    # JMA already converted world node matrices to parent-relative transforms.
    # Convert only root orientation; scale all translations into scene units.
    scene_nwo = utils.get_scene_props()
    for frame in jma.transforms:
        for node, matrix in frame.items():
            frame[node] = import_transform.armature_bone_matrix(matrix, scene_nwo, root=node.parent is None)
    old_action = armature.animation_data.action if armature.animation_data else None
    old_slot = armature.animation_data.action_slot if armature.animation_data else None
    old_pose = {bone.name: bone.matrix_basis.copy() for bone in armature.pose.bones}
    old_modes = {bone.name: bone.rotation_mode for bone in armature.pose.bones}
    animation_count = len(scene_nwo.animations)
    before = set(bpy.data.actions)
    try:
        # The legacy writer computes pose deltas against the current bone pose.
        # Supply the rest pose regardless of the scene's current animation.
        if armature.animation_data:
            armature.animation_data.action = None
        for bone in armature.pose.bones:
            bone.matrix_basis = Matrix.Identity(4)
            bone.rotation_mode = 'QUATERNION'
        context.view_layer.update()
        action = jma.to_armature_action(armature)
        action.use_fake_user = True
        action.use_frame_range = True
        action.frame_start, action.frame_end = 1, jma.frame_count
        slot = armature.animation_data.action_slot
        for curve in utils.get_fcurves(action, slot):
            for point in curve.keyframe_points:
                point.interpolation = 'LINEAR'
            curve.update()
        animation = scene_nwo.animations.add()
        animation.name = action.name
        animation.frame_start, animation.frame_end = 1, jma.frame_count
        set_animation_enum(animation, 'animation_type', 'base')
        set_animation_enum(animation, 'animation_movement_data', 'none')
        track = animation.action_tracks.add()
        track.object, track.action = armature, action
        scene_nwo.active_animation_index = len(scene_nwo.animations) - 1
        if downsample:
            context.scene.render.fps, context.scene.render.fps_base = 30, 1
        context.scene.frame_set(animation.frame_start)
        return animation
    except Exception:
        if armature.animation_data:
            armature.animation_data.action = old_action
            if old_action and old_slot:
                armature.animation_data.action_slot = old_slot
        for bone in armature.pose.bones:
            bone.rotation_mode = old_modes[bone.name]
            bone.matrix_basis = old_pose[bone.name]
        while len(scene_nwo.animations) > animation_count:
            scene_nwo.animations.remove(len(scene_nwo.animations) - 1)
        for action in set(bpy.data.actions) - before:
            bpy.data.actions.remove(action)
        raise


def prepare(context, session, operator):
    props = context.window_manager.nwo_haloscript.capture
    operator._capture_scene = context.scene
    operator._capture_session = session
    operator._capture_connections = session.info().connections
    if operator.action == 'POSSESS':
        if session.protocol.game not in {'halo4', 'halo2a'}:
            raise ValueError('Direct AI possession requires Halo 4 or Halo 2AMP')
        map_context = session.process.model_context()
        connections = session.info().connections
        quick = context.window_manager.nwo_haloscript.quick
        source = haloscript_quick.ai_scenario(quick, session)
        squad = quick.squad
        if squad not in remote_quick.read_squads(utils.get_tags_path(), source, session.protocol.game):
            raise ValueError('Choose an AI squad from the loaded scenario')
        expression = f'(player_possess_ai 0 {animation_capture.quote(squad)})'
        def possess(client, deadline):
            import time
            if session.info().connections != connections or session.process.model_context() != map_context:
                raise ValueError('The loaded scenario or connection changed; select the AI again')
            return client.request(expression, max(.01, deadline - time.monotonic()))
        return session._submit_operation(possess, 5)
    if operator.action == 'START':
        origin = props.origin.strip()
        origin_binding, catalog = None, None
        if props.origin_mode == 'NAMED':
            binding, catalog = haloscript_custom.object_source(context)
            if binding[0] is not session or origin not in catalog.names:
                raise ValueError('Choose an origin object from the loaded scenario')
            origin_binding = binding[1], binding[-1]
        target = None
        if props.origin_mode == 'SELECTED':
            from . import haloscript_target
            target = haloscript_target.selected(context, session)
        future = recorder.start(session, props.filename, origin, origin_binding=origin_binding,
            origin_mode=props.origin_mode, origin_expression=props.origin_expression, origin_catalog=catalog,
            object_target=target)
        props.filepath = str(recorder.get(session).path)
        return future
    # Never prevent Stop from saving the capture because an import target is
    # missing. Offer the manual import after the file has been finalized.
    operator._capture_armature = None
    operator._capture_import_error = ''
    operator._capture_auto_import = props.auto_import
    operator._capture_downsample = props.downsample
    if props.auto_import:
        try:
            operator._capture_armature = import_armature(context, props)
        except ValueError as exc:
            operator._capture_import_error = str(exc)
    return recorder.stop(session)


def completed(context, operator, capture):
    if operator.action == 'POSSESS':
        return 'AI possession requested for player 0'
    if operator.action == 'START':
        return f'Recording animation: {capture.path.name}'
    if not operator._capture_auto_import:
        return f'Capture saved: {capture.path}'
    from . import haloscript
    try:
        current = haloscript._selected(context)
        unchanged = (current is operator._capture_session and context.scene == operator._capture_scene
                     and current.info().connections == operator._capture_connections)
    except (OSError, ValueError):
        unchanged = False
    if not unchanged:
        return f'Capture saved; scene or connection changed. Import manually: {capture.path}'
    try:
        if operator._capture_import_error:
            raise ValueError(operator._capture_import_error)
        animation = import_capture(context, capture.path, operator._capture_armature, operator._capture_downsample)
    except (OSError, ValueError, RuntimeError, ReferenceError) as exc:
        return f'Capture saved; import manually ({exc}): {capture.path}'
    return f'Imported {animation.name}: {animation.frame_end} frames'


class NWO_OT_HaloScriptImportCapture(bpy.types.Operator, ImportHelper):
    bl_idname = 'nwo.haloscript_import_capture'
    bl_label = 'Import Captured JMM'
    bl_description = 'Import the captured JMM onto the chosen armature'
    bl_options = {'REGISTER', 'UNDO'}
    filter_glob: bpy.props.StringProperty(default='*.jmm;*.JMM', options={'HIDDEN'})
    choose_file: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def description(cls, context, properties):
        if properties.choose_file:
            return 'Browse for a JMM recording to import onto the chosen armature'
        return cls.bl_description

    def invoke(self, context, event):
        props = context.window_manager.nwo_haloscript.capture
        self.filepath = props.filepath
        if self.filepath and not self.choose_file:
            return self.execute(context)
        if not self.filepath:
            project = utils.get_project()
            self.filepath = str(Path(project.project_path) / (props.filename + '.jmm')) if project else ''
        return ImportHelper.invoke(self, context, event)

    def execute(self, context):
        props = context.window_manager.nwo_haloscript.capture
        try:
            path = Path(bpy.path.abspath(self.filepath or props.filepath))
            for capture in recorder.captures.values():
                if capture.path == path.resolve() and capture.status in {'STARTING', 'RECORDING', 'STOPPING'}:
                    raise ValueError('Stop recording before importing this capture')
            animation = import_capture(context, path, import_armature(context, props), props.downsample)
            props.filepath = str(path)
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        self.report({'INFO'}, f'Imported {animation.name}: {animation.frame_end} frames')
        return {'FINISHED'}


def draw(layout, context, session, busy):
    layout = layout.column(align=True)
    props = context.window_manager.nwo_haloscript.capture
    game = session.protocol.game if session else utils.get_game()
    supported = animation_capture.supported(session) if session else game == 'reach'
    capture = recorder.get(session)
    recording = capture is not None and capture.status in {'STARTING', 'RECORDING', 'STOPPING'}
    if not supported:
        message = ('Connect to a supported TagTest' if game in animation_capture.GAMES
                   else 'Recording is unavailable for this game')
        layout.label(text=message, icon='INFO')
    setup = layout.column(align=True)
    setup.enabled = supported and not recording and not busy
    setup.prop(props, 'filename', text='File')
    setup.prop(props, 'origin_mode', text='Origin')
    if props.origin_mode == 'NAMED':
        setup.prop(props, 'origin')
    elif props.origin_mode == 'CUSTOM':
        setup.prop(props, 'origin_expression')
    elif props.origin_mode == 'SELECTED':
        from . import haloscript_target
        try:
            setup.label(text=haloscript_target.selected(context, session).label)
        except (OSError, ValueError, RuntimeError) as exc:
            setup.label(text=str(exc), icon='INFO')
    elif props.origin_mode == 'DROPPED':
        target = getattr(session, 'model_target', None)
        setup.label(text='Origin: ' + Path(target.tag).name if target else 'Drop an object in the selected tool first')
    row = layout.row(align=True)
    row.enabled = supported and session is not None and session.info().state == 'connected' and not busy
    start = row.row(align=True)
    start.enabled = not recording
    start.operator('nwo.haloscript_capture', text='Record', icon='REC').action = 'START'
    stop = row.row(align=True)
    stop.enabled = capture is not None and capture.status in {'RECORDING', 'FAILED'}
    stop.operator('nwo.haloscript_capture', text='Stop', icon='PAUSE').action = 'STOP'
    if recording:
        layout.label(text=f'{capture.status.title()}: {capture.path.name}', icon='REC')
    imports = layout.box().column(align=True)
    imports.prop(props, 'armature', text='Rig')
    imports.prop(props, 'auto_import')
    imports.prop(props, 'downsample')
    imports.prop(props, 'filepath', text='JMM')
    row = imports.row(align=True)
    row.enabled = not recording and not busy
    row.operator('nwo.haloscript_import_capture', icon='IMPORT')
    row.operator('nwo.haloscript_import_capture', text='', icon='FILE_FOLDER').choose_file = True
    possession = layout.box()
    possession.label(text='Character Possession')
    possession = possession.column(align=True)
    haloscript_toggle.draw(possession, context, 'QUICK:CHEAT_BUMP_POSSESSION', 'Bump Possession', session)
    if game in {'halo4', 'halo2a'}:
        quick = context.window_manager.nwo_haloscript.quick
        possession.prop(quick, 'squad')
        row = possession.row()
        row.enabled = session is not None and session.info().state == 'connected' and not busy and not recording
        row.operator('nwo.haloscript_capture', text='Possess AI (Player 0)', icon='USER').action = 'POSSESS'


property_classes = (NWO_HaloScriptCaptureProperties,)
operator_classes = (NWO_OT_HaloScriptImportCapture,)
