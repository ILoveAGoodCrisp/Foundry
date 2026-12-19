"""Author the localized campaign objectives shown to the player."""
from functools import lru_cache
import json
from pathlib import Path
import re
from textwrap import wrap
import time

import bpy

from ...game.reach_model import quote
from ...file_browser import tag_file_filter
from ...tags import scenario_mission_text as tags
from ..haloscript import _HaloScriptOperation
from . import workspaces
from .titles import escape_translation, unescape_translation


# These controller icons render in Reach's objective HUD font.
CONTROL_GLYPHS = {
    'E104': 'Left Bumper', 'E105': 'Right Bumper',
}
PRIVATE_GLYPH = re.compile(r'[\uE000-\uF8FF]')
INPUT_ESCAPE = re.compile(r'\\(?:[nrt\\]|u[0-9a-fA-F]{4})')


def format_glyph(match, *, label=False):
    code = f'{ord(match[0]):04X}'
    return f'[{CONTROL_GLYPHS[code]}]' if label and code in CONTROL_GLYPHS else '\\u' + code


def prompt_input(text):
    return PRIVATE_GLYPH.sub(format_glyph, escape_translation(text))


def prompt_text(text):
    def decode(match):
        token = match[0]
        if len(token) == 2:
            return unescape_translation(token)
        value = int(token[2:], 16)
        return chr(value) if 0xE000 <= value <= 0xF8FF else token
    return INPUT_ESCAPE.sub(decode, text)


def append_control(self, context):
    if self.control in CONTROL_GLYPHS:
        self.text += '\\u' + self.control
        self.control = 'NONE'


def draft_for(scene):
    return getattr(scene, 'nwo_mission_text', None)


@lru_cache(maxsize=8)
def translations(encoded, changes):
    return tags.strings.Edit(tags.strings.Snapshot.decode(encoded), tuple(map(tuple, json.loads(changes))))


@lru_cache(maxsize=8)
def projected(encoded, changes):
    return tags.strings.project(translations(encoded, changes))


def edit_for(scene, path, root):
    d = draft_for(scene)
    if not d or (d.source, d.root) != (str(path), str(root)):
        return None
    if d.reference == d.original and not d.creating and d.changes == '[]':
        return None
    text = translations(d.snapshot, d.changes) if d.snapshot else None
    return tags.Edit(d.original, d.reference, d.creating, d.copy_from, text)


def protects(context, path, root, reload=False):
    d = draft_for(context.scene)
    return bool(d and d.source and (reload or (d.source, d.root) != (str(path), str(root)))
                and edit_for(context.scene, d.source, d.root))


def populate(d, reference, snapshot, *, creating=False, copy_from=''):
    d.reference, d.creating, d.copy_from = reference, creating, copy_from
    d.writable = bool(tags.owned(d.source, d.root, reference))
    d.snapshot, d.changes, d.error = snapshot.encode() if snapshot else '', '[]', ''
    d.entries.clear()
    if snapshot:
        for name, _ in snapshot.contents.rows:
            d.entries.add().name = name
    d.index = 0 if len(d.entries) else -1


def load(context, path, root, *, reload=False, discard=False):
    d = draft_for(context.scene)
    if not d or not reload and (d.source, d.root) == (str(path), str(root)):
        return
    if not discard and protects(context, path, root, reload):
        raise ValueError('Save mission objective text or confirm discarding the edits before reloading.')
    reference = tags.read(path, root)
    snapshot, error = None, ''
    if reference:
        try:
            snapshot = tags.contents(root, reference)[2]
        except (OSError, RuntimeError, ValueError) as exc:
            error = str(exc)
    d.source, d.root, d.original = str(path), str(root), reference
    populate(d, reference, snapshot)
    d.error = error


def accept_saved(scene, path, root, result):
    d = draft_for(scene)
    if result is None or not d or (d.source, d.root) != (str(path), str(root)):
        return lambda: None
    old = d.original, d.creating, d.copy_from, d.snapshot, d.changes
    d.original, d.creating, d.copy_from = result.reference, False, ''
    d.snapshot, d.changes = result.snapshot.encode() if result.snapshot else '', '[]'
    from .. import game_view
    view = game_view._live
    sync = getattr(view, 'sapien_sync', None)
    current_view = sync and view.scene == scene and sync.root / sync.source == path
    old_reload = getattr(view, 'mission_text_reload', False)
    if current_view:
        view.mission_text_reload = True

    def restore():
        d.original, d.creating, d.copy_from, d.snapshot, d.changes = old
        if current_view:
            view.mission_text_reload = old_reload
    return restore


def editable(context):
    d = draft_for(context.scene)
    return bool(workspaces.mode(context.workspace) == 'MISSION' and d and d.source
                and workspaces.editing_source(context.workspace, d.source))


def selection(d):
    return d.entries[d.index].name if 0 <= d.index < len(d.entries) else ''


class NWO_MissionObjectiveString(bpy.types.PropertyGroup):
    pass


class NWO_UL_MissionObjectiveText(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        layout.label(text=item.name, icon='FONT_DATA')


class NWO_MissionTextDraft(bpy.types.PropertyGroup):
    source: bpy.props.StringProperty()
    root: bpy.props.StringProperty()
    original: bpy.props.StringProperty()
    reference: bpy.props.StringProperty()
    creating: bpy.props.BoolProperty()
    writable: bpy.props.BoolProperty(options={'HIDDEN'})
    copy_from: bpy.props.StringProperty()
    snapshot: bpy.props.StringProperty()
    changes: bpy.props.StringProperty(default='[]')
    error: bpy.props.StringProperty()
    entries: bpy.props.CollectionProperty(type=NWO_MissionObjectiveString)
    index: bpy.props.IntProperty(default=-1)
    language: bpy.props.EnumProperty(name='Language', items=tuple((str(i), name, '') for i, name in enumerate(tags.strings.LANGUAGES)))
    secondary: bpy.props.BoolProperty(name='Secondary Objective', description='Use the first secondary objective slot for the preview')
    preview_surface: bpy.props.EnumProperty(name='Preview In', items=(
        ('HUD', 'Player HUD', 'Display a prompt on the player’s HUD in Sapien'),
        ('MENU', 'Pause Menu', 'Assign the text to a mission objective slot')), default='HUD')


class NWO_OT_MissionTextList(bpy.types.Operator):
    bl_idname = 'nwo.mission_objective_text_list'
    bl_label = 'Mission Objective String List'
    bl_options = {'UNDO', 'INTERNAL'}
    action: bpy.props.EnumProperty(items=(('CHOOSE', 'Choose List', 'Assign an existing multilingual string list'),
                                         ('COPY', 'Make Editable Copy', 'Keep the original list and its translations intact'),
                                         ('NEW', 'New List', 'Start an empty list beside the scenario on save'),
                                         ('CLEAR', 'Clear Reference', 'Remove the objective text reference from the draft')))
    filepath: bpy.props.StringProperty(subtype='FILE_PATH', options={'SKIP_SAVE'})
    filter_glob: bpy.props.StringProperty(default=tag_file_filter(tags.strings.EXTENSION), options={'HIDDEN'})

    @classmethod
    def poll(cls, context):
        return editable(context)

    def invoke(self, context, event):
        d = draft_for(context.scene)
        self.opened = (context.scene.session_uid, d.source, d.root, d.reference, d.snapshot, d.changes)
        if self.action != 'CHOOSE':
            return self.execute(context)
        self.filepath = str(Path(d.root) / d.reference) if d.reference else d.root + '\\'
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        d = draft_for(context.scene)
        try:
            if hasattr(self, 'opened') and self.opened != (context.scene.session_uid, d.source, d.root, d.reference, d.snapshot, d.changes):
                raise ValueError('The objective list changed. Open the picker again.')
            if self.action == 'COPY':
                if not d.reference or not d.snapshot:
                    raise ValueError('Choose a readable objective string list to copy.')
                target = tags.new_reference(d.source, d.root)
                if not d.creating:
                    d.copy_from = d.reference
                d.reference, d.creating, d.writable = target, True, True
            elif self.action == 'NEW':
                populate(d, tags.new_reference(d.source, d.root), tags.EMPTY, creating=True)
            elif self.action == 'CLEAR':
                populate(d, '', None)
            else:
                path = Path(self.filepath)
                relative = tags.strings.relative_text((path.relative_to(d.root) if path.is_absolute() else path).as_posix())
                if relative != d.reference or not d.snapshot:
                    populate(d, relative, tags.contents(d.root, relative)[2])
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_MissionTextTranslation(bpy.types.Operator):
    bl_idname = 'nwo.mission_objective_translation'
    bl_label = 'Edit Mission Objective Text'
    bl_options = {'UNDO', 'INTERNAL'}
    add: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})
    restore: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})
    string_id: bpy.props.StringProperty(name='String ID', options={'SKIP_SAVE'}, maxlen=127)
    text: bpy.props.StringProperty(name='Translation', options={'SKIP_SAVE'})
    fallback: bpy.props.BoolProperty(name='Use Language Fallback', options={'SKIP_SAVE'})
    control: bpy.props.EnumProperty(name='Append Button Icon', items=(
        ('NONE', 'Choose a Button', ''), *((key, label, '') for key, label in CONTROL_GLYPHS.items())),
        update=append_control, options={'SKIP_SAVE'})

    @classmethod
    def description(cls, context, properties):
        if properties.restore:
            return 'Restore this language’s saved translation, including an empty value or language fallback'
        return 'Add a localized mission objective string' if properties.add else 'Edit the selected language’s translation'

    @classmethod
    def poll(cls, context):
        d = draft_for(context.scene)
        return bool(editable(context) and d.snapshot and d.writable)

    def invoke(self, context, event):
        d = draft_for(context.scene)
        if self.restore:
            return self.execute(context)
        self.opened = (context.scene.session_uid, d.source, d.reference, d.snapshot, d.changes, d.language, selection(d))
        if not self.add:
            if not selection(d):
                return {'CANCELLED'}
            self.string_id = selection(d)
            data = projected(d.snapshot, d.changes)
            text = data.text(data.rows[d.index][1][int(d.language)])
            self.text, self.fallback = prompt_input(text or ''), text is None
        return context.window_manager.invoke_props_dialog(self, width=500)

    def draw(self, context):
        if self.add:
            self.layout.prop(self, 'string_id')
        else:
            self.layout.label(text=self.string_id)
            self.layout.prop(self, 'fallback')
        if self.add or not self.fallback:
            self.layout.prop(self, 'text', text=tags.strings.LANGUAGES[int(draft_for(context.scene).language)])
            self.layout.prop_menu_enum(self, 'control', text='Append Button Icon', icon='ADD')
            self.layout.label(text=r'Use \n for a new line. Game symbols appear as \uXXXX.')

    def execute(self, context):
        d = draft_for(context.scene)
        try:
            if hasattr(self, 'opened') and self.opened != (
                    context.scene.session_uid, d.source, d.reference, d.snapshot, d.changes, d.language, selection(d)):
                raise ValueError('The selected string or language changed. Open the translation again.')
            name = self.string_id if self.add else selection(d)
            if not tags.owned(d.source, d.root, d.reference):
                raise ValueError('Make an editable copy before changing translations.')
            lang = int(d.language)
            names = [row.name for row in d.entries]
            if self.add and name.casefold() in {n.casefold() for n in names}:
                raise ValueError('This String ID already exists.')
            if not self.add and (not name or names.count(name) != 1):
                raise ValueError('Select a unique String ID in this list.')
            previous = translations(d.snapshot, d.changes)
            changes = {(n, i): t for n, i, t in previous.changes}
            if self.restore:
                changes.pop((name, lang), None)
            else:
                desired = None if self.fallback and not self.add else prompt_text(self.text)
                if dict(previous.baseline.contents.for_language(lang)).get(name) == desired:
                    changes.pop((name, lang), None)
                else:
                    changes[name, lang] = desired
            encoded = json.dumps([(n, i, t) for (n, i), t in changes.items()])
            result = projected(d.snapshot, encoded)
            # A newly added ID can disappear if its only translation is reverted.
            if tuple(n for n, _ in result.rows) != tuple(names):
                d.entries.clear()
                for n, _ in result.rows:
                    d.entries.add().name = n
                index = d.entries.find(name)
                d.index = index if index >= 0 else min(max(d.index, 0), len(d.entries) - 1)
            d.changes = encoded
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


def live_view(context, d):
    from .. import game_view
    view = game_view._live
    sync = getattr(view, 'sapien_sync', None)
    if (sync and not sync.failed and not sync.closed and not view.suspended
            and view.window == context.window and view.scene == context.scene
            and (sync.root / sync.source, sync.root) == (Path(d.source), Path(d.root))):
        return view


def preview_issue(d, view):
    if getattr(view, 'mission_text_reload', False):
        return 'Reload Sapien to preview the saved objective text.'
    if d.creating or d.reference != d.original:
        return 'Save Scenario Tag and reload Sapien to preview the new list.'
    if not d.snapshot or not selection(d):
        return 'Select a mission objective string to preview.'
    name = selection(d)
    edit = translations(d.snapshot, d.changes)
    if any(key == name for key, _, _ in edit.changes):
        return 'Save Scenario Tag and reload Sapien to preview this edited string.'
    return ''


class NWO_OT_PreviewMissionText(_HaloScriptOperation, bpy.types.Operator):
    bl_idname = 'nwo.preview_mission_objective'
    bl_label = 'Show in Mission Objectives'
    target: bpy.props.EnumProperty(items=(('MENU', 'Pause Menu', ''), ('HUD', 'Player HUD', ''),
                                          ('HIDE_HUD', 'Hide HUD Prompt', '')), default='MENU',
                                    options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def description(cls, context, properties):
        if properties.target == 'HUD':
            return 'Show the selected string on the player’s HUD in Sapien’s current language'
        if properties.target == 'HIDE_HUD':
            return 'Dismiss the current HUD objective prompt in Sapien'
        return 'Show the selected text in the first primary or secondary pause-menu objective slot'

    @classmethod
    def poll(cls, context):
        d = draft_for(context.scene)
        return bool(editable(context) and live_view(context, d))

    def execute(self, context):
        d = draft_for(context.scene)
        view = live_view(context, d)
        try:
            if view is None:
                raise ValueError('Open this scenario in Sapien Live View first.')
            if getattr(view.session, 'script_compile_busy', False):
                raise ValueError('Wait for the script compiler before previewing.')
            session = view.session
            info = session.info()
            if info.state != 'connected' or info.connections != view.connections:
                raise ValueError('Wait for Sapien to reconnect before previewing.')
            if self.target == 'HIDE_HUD':
                return self._start(context, session, session.submit('(chud_show_screen_objective "")'))
            issue = preview_issue(d, view)
            if issue:
                raise ValueError(issue)
            if tags.read(d.source, d.root) != d.reference:
                raise ValueError('The objective list changed on disk. Reload Mission Editing and Sapien before previewing.')
            snapshot = translations(d.snapshot, d.changes).baseline
            if tags.contents(d.root, d.reference)[2].stamp != snapshot.stamp:
                raise ValueError('Objective text changed on disk. Reload Mission Editing and Sapien before previewing.')
            name = selection(d)
            if sum(row[0] == name for row in snapshot.contents.rows) != 1:
                raise ValueError('Select a unique String ID to preview.')
            value = quote(name)
            if self.target == 'HUD':
                command = f'(chud_show_screen_objective {value})'
                def show_hud(client, deadline):
                    if session.info().connections != info.connections:
                        raise ValueError('The Sapien connection changed. Preview the prompt again.')
                    if not client.request('(list_count (players))', deadline - time.monotonic()).value:
                        raise ValueError('Place a player in Sapien Live View to preview the HUD prompt.')
                    return client.request(command, deadline - time.monotonic())
                future = session._submit_operation(show_hud, timeout=10)
            else:
                prefix = 'objectives_secondary_' if d.secondary else 'objectives_'
                command = f'(begin ({prefix}set_string 0 {value}) ({prefix}show_string {value}))'
                future = session.submit(command)
            return self._start(context, session, future)
        except (OSError, RuntimeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


class NWO_PT_MissionObjectiveText(bpy.types.Panel):
    bl_label = 'Mission Objective Text'
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = workspaces.INSPECTOR_TAB
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        return editable(context)

    def draw(self, context):
        d = draft_for(context.scene)
        row = self.layout.row(align=True)
        row.operator('nwo.mission_objective_text_list', text=Path(d.reference).stem or 'Choose String List', icon='FILE_FOLDER').action = 'CHOOSE'
        row.operator('nwo.mission_objective_text_list', text='', icon='ADD').action = 'NEW'
        if d.writable and d.snapshot:
            row.operator('nwo.mission_objective_text_list', text='', icon='DUPLICATE').action = 'COPY'
        if d.reference:
            row.operator('nwo.mission_objective_text_list', text='', icon='X').action = 'CLEAR'
        if d.error:
            self.layout.label(text=d.error, icon='ERROR')
        if not d.snapshot:
            if live_view(context, d):
                self.layout.operator('nwo.preview_mission_objective', text='Hide HUD Prompt', icon='HIDE_ON').target = 'HIDE_HUD'
            return
        if not d.writable:
            self.layout.operator('nwo.mission_objective_text_list', text='Make Editable Copy', icon='DUPLICATE').action = 'COPY'
        self.layout.template_list('NWO_UL_MissionObjectiveText', '', d, 'entries', d, 'index', rows=5)
        self.layout.prop(d, 'language')
        if selection(d):
            data = projected(d.snapshot, d.changes)
            text = data.text(data.rows[d.index][1][int(d.language)])
            if text is None:
                self.layout.label(text='No translation for this language', icon='INFO')
            else:
                readable = PRIVATE_GLYPH.sub(lambda match: format_glyph(match, label=True), text)
                for line in readable.splitlines() or ['']:
                    for part in wrap(line, width=max(20, int(context.region.width / 8))) or ['']:
                        self.layout.label(text=part)
        if d.writable:
            row = self.layout.row(align=True)
            row.operator('nwo.mission_objective_translation', text='Add String', icon='ADD').add = True
            if selection(d):
                row.operator('nwo.mission_objective_translation', text='Edit Translation', icon='FONT_DATA')
                if any((key, lang) == (selection(d), int(d.language))
                       for key, lang, _ in translations(d.snapshot, d.changes).changes):
                    row.operator('nwo.mission_objective_translation', text='', icon='LOOP_BACK').restore = True
        if view := live_view(context, d):
            self.layout.prop(d, 'preview_surface', expand=True)
            if d.preview_surface == 'MENU':
                self.layout.prop(d, 'secondary')
            row = self.layout.row(align=True)
            show = row.row(align=True)
            issue = preview_issue(d, view)
            show.enabled = not issue
            label = 'Show HUD Prompt' if d.preview_surface == 'HUD' else 'Show in Pause Menu'
            show.operator('nwo.preview_mission_objective', text=label, icon='PLAY').target = d.preview_surface
            if d.preview_surface == 'HUD':
                row.operator('nwo.preview_mission_objective', text='Hide', icon='HIDE_ON').target = 'HIDE_HUD'
            if issue:
                self.layout.label(text=issue, icon='INFO')


classes = (NWO_MissionObjectiveString, NWO_UL_MissionObjectiveText, NWO_MissionTextDraft, NWO_OT_MissionTextList, NWO_OT_MissionTextTranslation,
           NWO_OT_PreviewMissionText, NWO_PT_MissionObjectiveText)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Scene.nwo_mission_text = bpy.props.PointerProperty(type=NWO_MissionTextDraft)


def unregister():
    del bpy.types.Scene.nwo_mission_text
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
    translations.cache_clear()
    projected.cache_clear()
