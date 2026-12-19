"""Assign and preview Reach mission dialogue in Halo Mission Editing."""
from functools import lru_cache
import json
from pathlib import Path

import bpy

from ...tags import scenario_mission_dialogue as tags
from ...file_browser import tag_file_filter
from ..haloscript import _HaloScriptOperation
from . import save_history, workspaces


_saved = {}


def draft_for(scene):
    return getattr(scene, 'nwo_mission_dialogue_draft', None)


def performance_choices(scene, source, root):
    draft = draft_for(scene)
    if draft and (draft.source, draft.root) == (str(source), str(root)):
        if draft.read_error:
            raise ValueError(draft.read_error)
        return draft.path, tuple(json.loads(draft.lines))
    reference = tags.read(source, root)
    return reference.path, tags.lines(root, reference.path)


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
    if (draft.source, draft.root) != identity:
        draft.speaker = 'PLAYER'
        draft.squad = ''
        draft.face_player = False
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


def squad_choices(controller):
    writer = controller.state.get('mission_dialogue') if controller else None
    return writer.speakers(controller.state.get('ai')) if writer is not None else {}


def search_squads(self, context, text):
    return tuple(squad_choices(controller_for(context))) if context else ()


class NWO_MissionDialogueDraft(bpy.types.PropertyGroup):
    source: bpy.props.StringProperty()
    root: bpy.props.StringProperty()
    baseline: bpy.props.StringProperty(default='[false, ""]')
    path: bpy.props.StringProperty()
    present: bpy.props.BoolProperty()
    lines: bpy.props.StringProperty(default='[]')
    read_error: bpy.props.StringProperty()
    speaker: bpy.props.EnumProperty(name='Speaker', items=(
        ('PLAYER', 'Player', 'Play the line on the player'),
        ('SQUAD', 'Squad', 'Play the line on a living squad member')), default='PLAYER', options={'SKIP_SAVE'})
    squad: bpy.props.StringProperty(name='Squad', search=search_squads, options={'SKIP_SAVE'})
    face_player: bpy.props.BoolProperty(name='Look at Player', description='Direct the speaker’s gaze at the nearest visible player',
                                        options={'SKIP_SAVE'})


class NWO_OT_MissionDialogueTag(bpy.types.Operator):
    bl_idname = 'nwo.mission_dialogue_tag'
    bl_label = 'Choose Mission Dialogue'
    bl_options = {'UNDO'}
    filepath: bpy.props.StringProperty(subtype='FILE_PATH', options={'SKIP_SAVE'})
    filter_glob: bpy.props.StringProperty(default=tag_file_filter(tags.EXTENSION), options={'HIDDEN'})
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
        self.selection = (context.scene.session_uid, draft.root, draft.present, draft.path)
        self.filepath = str(Path(draft.root)/draft.path) if draft.path else draft.root+'\\'
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        try:
            draft = draft_for(context.scene)
            selection = (context.scene.session_uid, draft.root, draft.present, draft.path)
            if (self.source and self.source != draft.source) or getattr(self, 'selection', selection) != selection:
                raise ValueError('The scenario or dialogue bank changed. Open the picker again.')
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
    bl_description = 'Audition a mission dialogue line on the selected speaker in Sapien Live View'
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
        self.speaker_selection = self.selection(draft, controller_for(context))
        if draft.speaker == 'SQUAD' and self.speaker_selection[2] is None:
            self.report({'WARNING'}, 'Choose a named squad from the loaded scenario.')
            return {'CANCELLED'}
        context.window_manager.invoke_search_popup(self)
        return {'RUNNING_MODAL'}

    def selection(self, draft, controller):
        squad = draft.squad if draft.speaker == 'SQUAD' else ''
        identity = squad_choices(controller).get(squad) if draft.speaker == 'SQUAD' else ''
        return draft.lines, squad, identity, bool(squad and draft.face_player)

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
        selected = self.selection(draft, controller)
        if selected != getattr(self, 'speaker_selection', selected) or selected[2] is None:
            self.report({'ERROR'}, 'The line list or squad selection changed. Choose a speaker and reopen the line picker.')
            return {'CANCELLED'}
        _, squad, identity, face_player = selected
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
            if squad:
                if writer.speakers(controller.state.get('ai')).get(squad) != identity:
                    raise ValueError('The selected squad changed in Sapien. Choose the speaker again.')
                writer.preview(client, deadline, line, squad=squad, face_player=face_player)
                return f'Played {line} on {squad}.'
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
        self.layout.operator('nwo.performance_browse', text='Find Performance Dialogue', icon='VIEWZOOM').find_dialogue = True
        controller = controller_for(context)
        if line_items(draft.lines):
            if controller:
                self.layout.prop(draft, 'speaker', expand=True)
                if draft.speaker == 'SQUAD':
                    self.layout.prop(draft, 'squad')
                    self.layout.prop(draft, 'face_player')
            self.layout.operator('nwo.preview_mission_dialogue', icon='PLAY')
        error = controller.mission_dialogue.error if controller else ''
        if error or draft.read_error:
            self.layout.label(text=str(error or draft.read_error), icon='ERROR')
        if getattr(error, 'waits_for_performance', False) and getattr(controller.performances.error, 'waits_for_dialogue', False):
            self.layout.label(text='Both the bank and its lines need to change together.')
            self.layout.label(text='Use Save Scenario Tag with Reload Live View After Save.')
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
