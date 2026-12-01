"""Assign and preview Reach mission dialogue in Halo Mission Editing."""
from functools import lru_cache
import json
from pathlib import Path

import bpy

from ...tags import scenario_mission_dialogue as tags
from ..haloscript import _HaloScriptOperation
from . import save_history, workspaces


_saved = {}


def draft_for(scene):
    return getattr(scene, 'nwo_mission_dialogue_draft', None)


def changed(scene):
    from .. import game_view
    controller = getattr(game_view._live, 'sapien_sync', None)
    if controller and controller.view.scene == scene:
        controller.mission_dialogue.dirty = True


def edit_for(scene, path, root, *, include_unchanged=False):
    draft = draft_for(scene)
    if not draft or (draft.source, draft.root) != (str(path), str(root)):
        return None
    before = _saved.get(save_history.key(scene, path)) or tags.Reference.decode(draft.baseline)
    after = tags.Reference(draft.present, draft.path)
    return tags.Edit(before, after) if include_unchanged or before != after else None


def protects(context, path, root, reload=False):
    draft = draft_for(context.scene)
    return bool(draft and draft.source and (reload or (draft.source, draft.root) != (str(path), str(root)))
                and edit_for(context.scene, draft.source, draft.root))


def load(context, path, root, *, reload=False, discard=False):
    draft = draft_for(context.scene)
    identity = str(path), str(root)
    if (draft.source, draft.root) == identity and not reload:
        return
    if not discard and protects(context, path, root, reload):
        raise ValueError('Save mission dialogue changes or confirm discarding them before reloading.')
    saved = tags.read(path, root)
    try:
        lines = tags.lines(root, saved.path)
        error = ''
    except (OSError, RuntimeError, ValueError) as exc:
        lines, error = (), str(exc)
    draft.source, draft.root = identity
    draft.baseline, draft.present, draft.path = saved.encode(), saved.present, saved.path
    draft.lines, draft.read_error = json.dumps(lines), error
    _saved[save_history.key(context.scene, path)] = saved
    changed(context.scene)


def accept_saved(scene, saved):
    if saved is None:
        return lambda: None
    draft = draft_for(scene)
    identity = save_history.key(scene, draft.source)
    before = draft.baseline, _saved.get(identity)
    draft.baseline, _saved[identity] = saved.encode(), saved
    changed(scene)

    def rollback():
        draft.baseline, previous = before
        if previous is None:
            _saved.pop(identity, None)
        else:
            _saved[identity] = previous
        changed(scene)
    return rollback


def controller_for(context):
    from .ai_authoring import live_controller
    draft = draft_for(context.scene)
    controller = live_controller(context)
    if controller and draft and (controller.root/controller.source).resolve() == Path(draft.source):
        return controller
    return None


class NWO_MissionDialogueDraft(bpy.types.PropertyGroup):
    source: bpy.props.StringProperty()
    root: bpy.props.StringProperty()
    baseline: bpy.props.StringProperty(default='[false, ""]')
    path: bpy.props.StringProperty()
    present: bpy.props.BoolProperty()
    lines: bpy.props.StringProperty(default='[]')
    read_error: bpy.props.StringProperty()


class NWO_OT_MissionDialogueTag(bpy.types.Operator):
    bl_idname = 'nwo.mission_dialogue_tag'
    bl_label = 'Choose Mission Dialogue'
    bl_options = {'UNDO'}
    filepath: bpy.props.StringProperty(subtype='FILE_PATH', options={'SKIP_SAVE'})
    filter_glob: bpy.props.StringProperty(default='*'+tags.EXTENSION, options={'HIDDEN'})
    source: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    clear: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        draft = draft_for(context.scene)
        return bool(draft and draft.source)

    def invoke(self, context, event):
        if self.clear:
            return self.execute(context)
        draft = draft_for(context.scene)
        self.source = draft.source
        self.filepath = str(Path(draft.root)/draft.path) if draft.path else draft.root+'\\'
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        try:
            draft = draft_for(context.scene)
            if self.source and self.source != draft.source:
                raise ValueError('The scenario changed. Open the mission dialogue picker again.')
            path = '' if self.clear else tags.relative(str(Path(self.filepath).relative_to(draft.root)))
            names = tags.lines(draft.root, path)
            draft.path, draft.present, draft.lines = path, bool(path), json.dumps(names)
            draft.read_error = ''
            changed(context.scene)
        except (OSError, RuntimeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


@lru_cache(maxsize=8)
def line_items(data):
    return tuple((f'L{i}', line, '', i) for i, line in enumerate(json.loads(data)))


def preview_items(operator, context):
    draft = draft_for(context.scene) if context else None
    return line_items(draft.lines) if draft else ()


class NWO_OT_PreviewMissionDialogue(_HaloScriptOperation, bpy.types.Operator):
    bl_idname = 'nwo.preview_mission_dialogue'
    bl_label = 'Preview Dialogue Line'
    bl_description = 'Play the chosen entry through the player in Sapien Live View'
    bl_property = 'line'
    line: bpy.props.EnumProperty(items=preview_items, options={'SKIP_SAVE'})
    source: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    path: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        draft = draft_for(context.scene)
        return bool(draft and line_items(draft.lines) and controller_for(context))

    def invoke(self, context, event):
        draft = draft_for(context.scene)
        self.source, self.path = draft.source, draft.path
        context.window_manager.invoke_search_popup(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        from ..haloscript import _busy
        draft = draft_for(context.scene)
        if self.source and (self.source, self.path) != (draft.source, draft.path):
            self.report({'ERROR'}, 'The mission dialogue changed. Open the line picker again.')
            return {'CANCELLED'}
        controller = controller_for(context)
        writer = controller.state.get('mission_dialogue') if controller else None
        if (not writer or controller.failed or controller.mission_dialogue.error or controller.mission_dialogue.dirty
                or writer.current != tags.Reference(draft.present, draft.path)):
            self.report({'ERROR'}, 'Wait for the mission dialogue to sync before previewing.')
            return {'CANCELLED'}
        if _busy(controller.session.pid):
            self.report({'ERROR'}, 'Wait for the current Halo Bridge command.')
            return {'CANCELLED'}
        line = next((name for ident, name, _, _ in line_items(draft.lines) if ident == self.line), None)
        if line is None:
            return {'CANCELLED'}
        expected = writer.current

        def run(client, deadline):
            if writer.current != expected:
                raise ValueError('The loaded mission dialogue changed. Choose the line again.')
            writer.preview(client, deadline, line)
            return f'Played {line}.'
        return self._start(context, controller.session, controller.session._submit_operation(run, timeout=12))


class NWO_OT_RetryMissionDialogue(bpy.types.Operator):
    bl_idname = 'nwo.retry_mission_dialogue'
    bl_label = 'Retry Mission Dialogue'

    def execute(self, context):
        controller = controller_for(context)
        if controller is None:
            return {'CANCELLED'}
        controller.mission_dialogue.sent = None
        controller.mission_dialogue.dirty = True
        return {'FINISHED'}


class NWO_PT_MissionDialogue(bpy.types.Panel):
    bl_label = 'Mission Dialogue'
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = workspaces.INSPECTOR_TAB
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        draft = draft_for(context.scene)
        return bool(draft and draft.source and workspaces.mode(context.workspace) == 'MISSION')

    def draw(self, context):
        draft = draft_for(context.scene)
        row = self.layout.row(align=True)
        row.operator('nwo.mission_dialogue_tag', text=Path(draft.path).stem if draft.path else 'Choose Mission Dialogue', icon='FILE_FOLDER')
        if draft.present:
            row.operator('nwo.mission_dialogue_tag', text='', icon='X').clear = True
        if line_items(draft.lines):
            self.layout.operator('nwo.preview_mission_dialogue', icon='PLAY')
        controller = controller_for(context)
        error = controller.mission_dialogue.error if controller else ''
        if error or draft.read_error:
            self.layout.label(text=str(error or draft.read_error), icon='ERROR')
        if error and not controller.failed:
            self.layout.operator('nwo.retry_mission_dialogue', icon='FILE_REFRESH')


classes = (NWO_MissionDialogueDraft, NWO_OT_MissionDialogueTag, NWO_OT_PreviewMissionDialogue,
           NWO_OT_RetryMissionDialogue, NWO_PT_MissionDialogue)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Scene.nwo_mission_dialogue_draft = bpy.props.PointerProperty(type=NWO_MissionDialogueDraft)


def unregister():
    del bpy.types.Scene.nwo_mission_dialogue_draft
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
    _saved.clear()
    line_items.cache_clear()
