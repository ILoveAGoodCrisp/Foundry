"""Cutscene titles in the Halo Mission Editing inspector."""
from dataclasses import replace
from functools import lru_cache
import json
from pathlib import Path
import re
import time
from uuid import uuid4

import bpy

from ...game.reach_model import quote
from ...file_browser import tag_file_filter
from ...tags import scenario_chapter_text as chapter, scenario_titles as tags
from ...tags.scenario_markers import enum_options
from ..haloscript import _HaloScriptOperation
from . import workspaces
from .script_points import unique_name


def draft_for(scene):
    return getattr(scene, 'nwo_titles_draft', None)


def controller(scene):
    from .. import game_view
    sync = getattr(game_view._live, 'sapien_sync', None)
    draft = draft_for(scene)
    if (sync and draft and sync.view.scene == scene and not sync.failed and not sync.closed
            and (draft.source, draft.root) == sync.titles.identity):
        return sync


def changed(self, context):
    if sync := controller(self.id_data):
        sync.titles.changed()


def color(rgb):
    return tuple(((rgb >> shift) & 255) / 255 for shift in (16, 8, 0))


def packed(rgb, reserved):
    return reserved | sum(round(component * 255) << shift for component, shift in zip(rgb, (16, 8, 0)))


def wanted(draft):
    return tags.Catalog(tuple(tags.Title(row.uid, row.string_id, tuple(row.x), tuple(row.y),
                              row.get('align', 2), row.get('vertical', 2), row.get('font', 4),
                              packed(row.text_color, row.text_reserved << 24), packed(row.shadow, row.shadow_reserved << 24),
                              (row.fade_in, row.hold, row.fade_out)) for row in draft.titles), draft.chapter)


@lru_cache(maxsize=8)
def chapter_snapshot(encoded):
    return chapter.Snapshot.decode(encoded)


def chapter_edit(draft):
    if draft.chapter_base:
        return chapter.Edit(chapter_snapshot(draft.chapter_base),
                            tuple(tuple(row) for row in json.loads(draft.chapter_changes)))


def edit_for(context, path, root):
    draft = draft_for(context.scene)
    if not draft or (draft.source, draft.root) != (str(path), str(root)) or not draft.source:
        return None
    before, after = tags.Catalog.decode(draft.baseline), wanted(draft)
    translations = chapter_edit(draft)
    return tags.Edit(before, after, translations) if before != after or translations and translations.changes else None


def same_translation(accepted, desired):
    if accepted == desired:
        return True
    return accepted is not None and desired is not None and chapter.project(accepted) == chapter.project(desired)


def protects(context, path, root, reload=False):
    draft = draft_for(context.scene)
    return bool(draft and draft.source and (reload or (draft.source, draft.root) != (str(path), str(root)))
                and edit_for(context, draft.source, draft.root))


def update_strings(draft, entries):
    draft.strings.clear()
    for name, text in entries:
        row = draft.strings.add()
        row.name, row.text = name, text or ''


def strings(draft, path, snapshot):
    draft.chapter = path
    draft.chapter_base = snapshot.encode() if snapshot and chapter.private_path(draft.source, draft.root, path) is not None else ''
    draft.chapter_changes = '[]'
    update_strings(draft, snapshot.contents.for_language(0) if snapshot else ())
    if sync := controller(draft.id_data):
        sync.titles.restore()


def select(draft):
    return draft.titles[draft.index] if 0 <= draft.index < len(draft.titles) else None


def add(draft, title):
    row = draft.titles.add()
    row.uid, row.string_id = title.uid, title.name
    row.x, row.y = title.x, title.y
    for name, value in zip(('align', 'vertical', 'font'), (title.align, title.vertical, title.font)):
        row[name] = value
    row.text_color, row.shadow = color(title.text_color), color(title.shadow)
    row.text_reserved, row.shadow_reserved = title.text_color >> 24, title.shadow >> 24
    row.fade_in, row.hold, row.fade_out = title.timing
    return row


def load(context, path, root, *, reload=False, discard=False):
    draft = draft_for(context.scene)
    identity = str(path), str(root)
    if (draft.source, draft.root) == identity and not reload:
        return
    if not discard and protects(context, path, root, reload):
        raise ValueError('Save cutscene titles or confirm discarding edits before reloading.')
    base = tags.read(path, root)
    try:
        text = chapter.read(root, base.text) if base.text else None
    except (OSError, ValueError, RuntimeError):
        # A broken stock dependency must not prevent opening Mission Editing.
        text = None
    if sync := controller(context.scene):
        sync.titles.changed()
    draft.source, draft.root, draft.baseline = *identity, base.encode()
    draft.titles.clear()
    for title in base.titles:
        add(draft, title)
    draft.index = min(max(0, draft.index), len(draft.titles) - 1)
    strings(draft, base.text, text)


def accept_saved(scene, path, root, result, saved_text=None):
    draft = draft_for(scene)
    if result is None or not draft or (draft.source, draft.root) != (str(path), str(root)):
        return lambda: None
    previous = draft.baseline
    previous_text = draft.chapter_base, draft.chapter_changes
    draft.baseline = result.encode()
    if saved_text is not None:
        draft.chapter_base, draft.chapter_changes = saved_text.snapshot.encode(), '[]'
    changed(draft, None)

    def restore():
        draft.baseline = previous
        draft.chapter_base, draft.chapter_changes = previous_text
        changed(draft, None)

    return restore


def enum(field):
    return tuple((str(i), name.capitalize(), '', i) for i, name in enumerate(enum_options('reach', tags.BLOCK, field)))


class NWO_CutsceneTitle(bpy.types.PropertyGroup):
    uid: bpy.props.StringProperty()
    string_id: bpy.props.StringProperty(name='String ID', maxlen=127, update=changed)
    x: bpy.props.FloatVectorProperty(name='Horizontal Bounds', size=2, soft_min=0, soft_max=1, update=changed)
    y: bpy.props.FloatVectorProperty(name='Vertical Bounds', size=2, soft_min=0, soft_max=1, update=changed)
    align: bpy.props.EnumProperty(name='Horizontal Alignment', items=enum(tags.FORMATS[0]), default='2', update=changed)
    vertical: bpy.props.EnumProperty(name='Vertical Alignment', items=enum(tags.FORMATS[1]), default='2', update=changed)
    font: bpy.props.EnumProperty(name='Font', items=enum(tags.FORMATS[2]), default='4', update=changed)
    text_color: bpy.props.FloatVectorProperty(name='Text Color', subtype='COLOR_GAMMA', size=3, min=0, max=1, update=changed)
    shadow: bpy.props.FloatVectorProperty(name='Shadow Color', subtype='COLOR_GAMMA', size=3, min=0, max=1, update=changed)
    text_reserved: bpy.props.IntProperty()
    shadow_reserved: bpy.props.IntProperty()
    fade_in: bpy.props.FloatProperty(name='Fade In', subtype='TIME_ABSOLUTE', unit='TIME', soft_min=0, update=changed)
    hold: bpy.props.FloatProperty(name='Hold', subtype='TIME_ABSOLUTE', unit='TIME', soft_min=0, update=changed)
    fade_out: bpy.props.FloatProperty(name='Fade Out', subtype='TIME_ABSOLUTE', unit='TIME', soft_min=0, update=changed)


class NWO_CutsceneTitleString(bpy.types.PropertyGroup):
    text: bpy.props.StringProperty()


class NWO_CutsceneTitlesDraft(bpy.types.PropertyGroup):
    source: bpy.props.StringProperty()
    root: bpy.props.StringProperty()
    baseline: bpy.props.StringProperty(default='[[], ""]')
    chapter: bpy.props.StringProperty()
    chapter_base: bpy.props.StringProperty()
    chapter_changes: bpy.props.StringProperty(default='[]')
    strings: bpy.props.CollectionProperty(type=NWO_CutsceneTitleString)
    titles: bpy.props.CollectionProperty(type=NWO_CutsceneTitle)
    index: bpy.props.IntProperty(default=-1)


class NWO_OT_CutsceneTitleEdit(bpy.types.Operator):
    bl_idname = 'nwo.cutscene_title_edit'
    bl_label = 'Edit Cutscene Titles'
    bl_options = {'UNDO', 'INTERNAL'}

    action: bpy.props.EnumProperty(items=tuple((value, label, '') for value, label in (
        ('ADD', 'Add'), ('DUPLICATE', 'Duplicate'), ('DELETE', 'Delete'), ('UP', 'Move Up'), ('DOWN', 'Move Down'))))

    @classmethod
    def poll(cls, context):
        draft = draft_for(context.scene)
        return workspaces.mode(context.workspace) == 'MISSION' and bool(draft and draft.source)

    def execute(self, context):
        draft = draft_for(context.scene)
        if self.action in {'ADD', 'DUPLICATE'}:
            if len(draft.titles) >= tags.LIMIT:
                self.report({'ERROR'}, 'Reach supports up to 128 cutscene titles.')
                return {'CANCELLED'}
            base = tags.Title('', 'cutscene_title')
            if self.action == 'DUPLICATE':
                if select(draft) is None:
                    return {'CANCELLED'}
                base = wanted(draft).titles[draft.index]
            name = unique_name(base.name, (item.string_id for item in draft.titles))
            add(draft, replace(base, uid=uuid4().hex, name=name))
            draft.index = len(draft.titles) - 1
        elif select(draft) is None:
            return {'CANCELLED'}
        elif self.action == 'DELETE':
            draft.titles.remove(draft.index)
            draft.index = min(draft.index, len(draft.titles) - 1)
        else:
            target = draft.index + (-1 if self.action == 'UP' else 1)
            if not 0 <= target < len(draft.titles):
                return {'CANCELLED'}
            draft.titles.move(draft.index, target)
            draft.index = target
        changed(draft, context)
        return {'FINISHED'}


class NWO_OT_ChapterTitleText(bpy.types.Operator):
    bl_idname = 'nwo.chapter_title_text'
    bl_label = 'Choose Chapter Text'
    bl_options = {'UNDO', 'INTERNAL'}

    filepath: bpy.props.StringProperty(subtype='FILE_PATH', options={'SKIP_SAVE'})
    filter_glob: bpy.props.StringProperty(default=tag_file_filter(tags.EXTENSION), options={'HIDDEN'})
    clear: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})
    make_copy: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})
    source: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    scene_uid: bpy.props.IntProperty(options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def description(cls, context, properties):
        if properties.make_copy:
            return 'Create an editable string-list tag beside this scenario and assign the copy in the draft'
        if properties.clear:
            return 'Clear the chapter text reference in the draft'
        return 'Choose the multilingual string-list tag for these titles'

    @classmethod
    def poll(cls, context):
        return NWO_OT_CutsceneTitleEdit.poll(context)

    def invoke(self, context, event):
        draft = draft_for(context.scene)
        if self.clear or self.make_copy:
            return self.execute(context)
        self.source, self.scene_uid = draft.source, context.scene.session_uid
        self.filepath = str(Path(draft.root) / draft.chapter) if draft.chapter else draft.root + '\\'
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        draft = draft_for(context.scene)
        try:
            if self.source and (self.source != draft.source or self.scene_uid != context.scene.session_uid):
                raise ValueError('The scenario changed. Open the chapter text picker again.')
            path = ''
            snapshot = None
            if self.make_copy:
                if not draft.chapter:
                    raise ValueError('Choose a chapter text tag to copy.')
                path, snapshot = chapter.copy(draft.source, draft.root, draft.chapter)
            elif not self.clear:
                root = Path(draft.root)
                path = Path(self.filepath)
                if path.is_absolute():
                    path = path.absolute().relative_to(root)
                path = tags.relative_text(str(path))
                snapshot = chapter.read(draft.root, path)
            strings(draft, path, snapshot)
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


def escape_translation(text):
    return text.replace('\\', '\\\\').replace('\r', '\\r').replace('\n', '\\n').replace('\t', '\\t')


def unescape_translation(text):
    escapes = {'n': '\n', 'r': '\r', 't': '\t', '\\': '\\'}
    return re.sub(r'\\([nrt\\])', lambda match: escapes[match[1]], text)


class NWO_OT_ChapterTranslation(bpy.types.Operator):
    bl_idname = 'nwo.chapter_translation'
    bl_label = 'Edit Chapter Translation'
    bl_options = {'UNDO', 'INTERNAL'}

    def use_language(self, context):
        draft = draft_for(context.scene)
        if draft and draft.chapter_base and self.title_uid and (row := select(draft)) is not None and row.uid == self.title_uid:
            values = dict(chapter.project(chapter_edit(draft)).for_language(int(self.language)))
            text = values.get(row.string_id)
            self.fallback, self.text = text is None, escape_translation(text or '')

    language: bpy.props.EnumProperty(name='Language', items=tuple((str(i), name, '') for i, name in enumerate(chapter.LANGUAGES)),
                                     update=use_language)
    fallback: bpy.props.BoolProperty(name='Use Language Fallback')
    text: bpy.props.StringProperty(name='Translation')
    title_uid: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    source: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    chapter_path: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    scene_uid: bpy.props.IntProperty(options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        if not NWO_OT_CutsceneTitleEdit.poll(context):
            return False
        draft = draft_for(context.scene)
        return bool(draft.chapter_base and select(draft))

    def invoke(self, context, event):
        draft = draft_for(context.scene)
        self.title_uid = select(draft).uid
        self.source, self.chapter_path, self.scene_uid = draft.source, draft.chapter, context.scene.session_uid
        self.use_language(context)
        return context.window_manager.invoke_props_dialog(self, width=460)

    def draw(self, context):
        self.layout.prop(self, 'language')
        self.layout.prop(self, 'fallback')
        if not self.fallback:
            self.layout.prop(self, 'text')
            self.layout.label(text=r'Use \n for a new line.')

    def execute(self, context):
        draft = draft_for(context.scene)
        item = select(draft)
        try:
            if self.title_uid and (self.title_uid, self.source, self.chapter_path, self.scene_uid) != (
                    item.uid, draft.source, draft.chapter, context.scene.session_uid):
                raise ValueError('The selected title changed. Open its translation again.')
            baseline = chapter_snapshot(draft.chapter_base)
            language = int(self.language)
            text = None if self.fallback else unescape_translation(self.text)
            changes = {(name, lang): value for name, lang, value in json.loads(draft.chapter_changes)}
            key = item.string_id, language
            original = dict(baseline.contents.for_language(language)).get(item.string_id)
            if original == text:
                changes.pop(key, None)
            else:
                changes[key] = text
            edits = tuple((*key, value) for key, value in sorted(changes.items()))
            desired = chapter.project(chapter.Edit(baseline, edits))
            draft.chapter_changes = json.dumps(edits)
            update_strings(draft, desired.for_language(0))
            changed(draft, context)
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_CutsceneTitlePreview(_HaloScriptOperation, bpy.types.Operator):
    bl_idname = 'nwo.cutscene_title_preview'
    bl_label = 'Preview Cutscene Title'
    bl_description = 'Preview the selected title using Sapien’s current language'

    @classmethod
    def poll(cls, context):
        return NWO_OT_CutsceneTitleEdit.poll(context) and controller(context.scene) is not None

    def execute(self, context):
        draft = draft_for(context.scene)
        sync = controller(context.scene)
        desired = wanted(draft)
        translation = chapter_edit(draft)
        writer = sync.state.get('titles')
        if (not select(draft) or not writer or sync.titles.dirty or sync.future is not None
                or getattr(sync.session, 'script_compile_busy', False) or writer.current != desired or not writer.accepted
                or not same_translation(writer.accepted.chapter, translation)):
            self.report({'ERROR'}, sync.titles.error or 'Wait for the title to finish syncing in Sapien.')
            return {'CANCELLED'}
        title = desired.titles[draft.index]
        if title.name not in draft.strings:
            self.report({'ERROR'}, 'Choose a String ID from the chapter text tag to preview this title.')
            return {'CANCELLED'}

        def preview(client, deadline):
            writer.check()
            if writer.current != desired or not same_translation(writer.accepted.chapter, translation):
                raise ValueError('The title changed before previewing. Try again.')
            client.request(f'(cinematic_set_title {quote(title.name)})', deadline - time.monotonic())
            return f'Previewed {title.name}'

        return self._start(context, sync.session, sync.session._submit_operation(preview, timeout=8.0))


class NWO_UL_CutsceneTitles(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname):
        layout.label(text=item.string_id, icon='FONT_DATA')


class NWO_PT_CutsceneTitles(bpy.types.Panel):
    bl_label = 'Cutscene Titles'
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = workspaces.INSPECTOR_TAB
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        return NWO_OT_CutsceneTitleEdit.poll(context)

    def draw(self, context):
        draft, layout = draft_for(context.scene), self.layout
        chapter = layout.row(align=True)
        chapter.operator('nwo.chapter_title_text', text=Path(draft.chapter).stem if draft.chapter else 'Choose Chapter Text', icon='FILE_FOLDER')
        if draft.chapter:
            chapter.operator('nwo.chapter_title_text', text='', icon='X').clear = True
            if not draft.chapter_base:
                layout.operator('nwo.chapter_title_text', text='Make Editable Copy', icon='DUPLICATE').make_copy = True
        row = layout.row()
        row.template_list('NWO_UL_CutsceneTitles', '', draft, 'titles', draft, 'index', rows=4)
        actions = row.column(align=True)
        for action, icon in (('ADD', 'ADD'), ('DUPLICATE', 'DUPLICATE'), ('DELETE', 'REMOVE'),
                             ('UP', 'TRIA_UP'), ('DOWN', 'TRIA_DOWN')):
            actions.operator('nwo.cutscene_title_edit', text='', icon=icon).action = action
        sync = controller(context.scene)
        if sync and sync.titles.error:
            layout.label(text=sync.titles.error, icon='ERROR')
        item = select(draft)
        if item is None:
            return
        layout.use_property_split = True
        layout.prop_search(item, 'string_id', draft, 'strings')
        if text := draft.strings.get(item.string_id):
            layout.label(text=' '.join(text.text.split())[:100], icon='FONT_DATA')
        if draft.chapter_base:
            layout.operator('nwo.chapter_translation', text='Edit Translation', icon='FONT_DATA')
        for name in ('font', 'align', 'vertical', 'x', 'y', 'text_color', 'shadow', 'fade_in', 'hold', 'fade_out'):
            layout.prop(item, name)
        if sync:
            row = layout.row()
            row.enabled = bool(not sync.titles.dirty and sync.future is None and item.string_id in draft.strings)
            row.operator('nwo.cutscene_title_preview', text='Preview Title', icon='PLAY')


classes = (NWO_CutsceneTitle, NWO_CutsceneTitleString, NWO_CutsceneTitlesDraft, NWO_OT_CutsceneTitleEdit,
           NWO_OT_ChapterTitleText, NWO_OT_ChapterTranslation, NWO_OT_CutsceneTitlePreview, NWO_UL_CutsceneTitles, NWO_PT_CutsceneTitles)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Scene.nwo_titles_draft = bpy.props.PointerProperty(type=NWO_CutsceneTitlesDraft)


def unregister():
    chapter_snapshot.cache_clear()
    del bpy.types.Scene.nwo_titles_draft
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
