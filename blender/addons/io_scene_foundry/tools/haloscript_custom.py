"""Custom command sources and explicit script import/export controls."""
from pathlib import Path
import os

import bpy
from bpy_extras.io_utils import ExportHelper, ImportHelper

from ..game import haloscript_library as library, remote_custom

_object_cache = {}
_object_items = {}
_object_ids = {}
_empty_objects = [('NONE', 'Select a scenario object', '', 0, 0)]


def object_source(context, *, force=False):
    from . import haloscript
    session = haloscript._selected(context)
    if session.info().state != 'connected':
        raise ValueError('Connect to a tool to list its scenario objects')
    root = Path(haloscript.utils.get_tags_path()).resolve()
    map_context = session.process.model_context()
    binding = (session, session.info().connections, str(root), session.protocol.game, map_context)
    catalog = _object_cache.get(binding)
    if force or catalog is None or not catalog.current():
        catalog = remote_custom.read_object_names(root, map_context[0], session.protocol.game)
        if session.process.model_context() != map_context or session.info().connections != binding[1]:
            raise ValueError('The loaded scenario changed; refresh its object list')
        _object_cache[binding] = catalog
    return binding, catalog


def object_items(self, context):
    try:
        binding, catalog = object_source(context or bpy.context)
        key = binding + (catalog.names,)
        items = _object_items.setdefault(key, _empty_objects + [
            ('OBJECT:' + name, name, 'Object in ' + binding[-1][0], 0,
             _object_ids.setdefault(binding + (name,), len(_object_ids) + 1)) for name in catalog.names])
        self.percent_error = '' if catalog.names else 'The loaded scenario has no named objects'
        return items
    except (OSError, ValueError, RuntimeError, AttributeError) as exc:
        self.percent_error = str(exc)
        return _empty_objects


def get_object(self):
    value = self.get('_percent_object', 0)
    return value if any(item[4] == value for item in object_items(self, bpy.context)) else 0


def set_object(self, value):
    self['_percent_object'] = value


def start(context, session, *, loop=False):
    props = context.window_manager.nwo_haloscript
    text = source(props)
    name, catalog, map_context = '', None, None
    target = None
    if props.percent_target == 'SELECTED' and remote_custom.has_placeholder(text):
        from . import haloscript_target
        target = haloscript_target.selected(context, session)
    if props.percent_target == 'NAMED' and remote_custom.has_placeholder(text):
        selected = props.percent_object
        binding, catalog = object_source(context)
        if selected == 'NONE' or binding[0] is not session:
            raise ValueError('Select an object from the currently loaded scenario')
        name, map_context = selected.removeprefix('OBJECT:'), binding[-1]
        if props.get('_percent_object', 0) != _object_ids.get(binding + (name,)):
            raise ValueError('The loaded scenario changed; select its object again')
    return remote_custom.submit(session, text, mode=props.percent_target, custom=props.percent_expression,
        name=name, catalog=catalog, map_context=map_context,
        loop=loop, loop_time=props.loop_time, from_text=props.expression_use_text, object_target=target)


class NWO_OT_HaloScriptRefreshObjects(bpy.types.Operator):
    bl_idname = 'nwo.haloscript_refresh_objects'
    bl_label = 'Refresh Scenario Objects'
    bl_description = 'Read object names from the selected tool’s loaded scenario and its child scenarios'
    bl_options = {'INTERNAL'}

    def execute(self, context):
        try:
            object_source(context, force=True)
            object_items(context.window_manager.nwo_haloscript, context)
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


def clear():
    _object_cache.clear()
    _object_items.clear()
    _object_ids.clear()


def source(props):
    if props.expression_use_text:
        if props.expression_text is None:
            raise ValueError('Choose or create a Blender text for HaloScript')
        return props.expression_text.as_string()
    return props.expression


def has_source(context):
    try:
        return bool(source(context.window_manager.nwo_haloscript).strip())
    except ValueError:
        return False


def project_directory():
    from . import haloscript
    return library.directory(haloscript._project_path())


def _text(context, name, content, path=None):
    # A fresh datablock preserves any unsaved edits to an earlier import.
    text = bpy.data.texts.new(name)
    text.write(content.replace('\r\n', '\n').replace('\r', '\n'))
    text.use_fake_user = True
    if path is not None:
        text.filepath = str(path)
    props = context.window_manager.nwo_haloscript
    props.expression_text, props.expression_use_text = text, True
    for area in context.screen.areas if context.screen else ():
        if area.type == 'TEXT_EDITOR':
            area.spaces.active.text = text
    return text


class NWO_OT_HaloScriptNewText(bpy.types.Operator):
    bl_idname = 'nwo.haloscript_new_text'
    bl_label = 'New HaloScript Text'
    bl_description = 'Copy the inline command into a new Blender text for editing in the Text Editor'
    bl_options = {'INTERNAL', 'UNDO'}

    def execute(self, context):
        _text(context, 'HaloScript.hsc', context.window_manager.nwo_haloscript.expression)
        return {'FINISHED'}


class NWO_OT_HaloScriptLoad(bpy.types.Operator, ImportHelper):
    bl_idname = 'nwo.haloscript_load'
    bl_label = 'Load / Import HaloScript'
    bl_description = 'Load an .hsc or .txt file into a Blender text; starts in the project bin/haloscript folder'
    bl_options = {'INTERNAL', 'UNDO'}
    filter_glob: bpy.props.StringProperty(default='*.hsc;*.txt', options={'HIDDEN'})
    project_folder: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    def invoke(self, context, event):
        try:
            folder = project_directory()
            folder.mkdir(parents=True, exist_ok=True)
            self.project_folder = str(folder)
            self.filepath = str(folder) + os.sep
        except (OSError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return ImportHelper.invoke(self, context, event)

    def execute(self, context):
        try:
            if self.project_folder and self.project_folder != str(project_directory()):
                raise ValueError('Project changed; choose Load / Import again')
            path = Path(bpy.path.abspath(self.filepath))
            content = library.read(path)
            _text(context, path.name, content, path)
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        self.report({'INFO'}, f'Loaded {path.name}; edit it in Blender\'s Text Editor')
        return {'FINISHED'}


class NWO_OT_HaloScriptSave(bpy.types.Operator, ExportHelper):
    bl_idname = 'nwo.haloscript_save'
    bl_label = 'Save / Export HaloScript'
    bl_description = 'Save the active inline command or Blender text as .hsc; starts in the project bin/haloscript folder'
    bl_options = {'INTERNAL'}
    filename_ext = '.hsc'
    filter_glob: bpy.props.StringProperty(default='*.hsc', options={'HIDDEN'})
    project_folder: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        return has_source(context)

    def invoke(self, context, event):
        try:
            folder = project_directory()
            folder.mkdir(parents=True, exist_ok=True)
            self.project_folder = str(folder)
            props = context.window_manager.nwo_haloscript
            name = props.expression_text.name if props.expression_use_text else 'HaloScript.hsc'
            name = bpy.path.clean_name(Path(name).stem)
            self.filepath = str(folder / (name + '.hsc'))
        except (OSError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return ExportHelper.invoke(self, context, event)

    def execute(self, context):
        try:
            if self.project_folder and self.project_folder != str(project_directory()):
                raise ValueError('Project changed; choose Save / Export again')
            if not self.filepath.strip():
                raise ValueError('Choose a file to save')
            props = context.window_manager.nwo_haloscript
            path = library.save(bpy.path.abspath(self.filepath), source(props))
            if props.expression_use_text:
                props.expression_text.filepath = str(path)
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        self.report({'INFO'}, f'Saved {path.name}')
        return {'FINISHED'}


class NWO_MT_HaloScriptFiles(bpy.types.Menu):
    bl_label = 'Script Files'
    bl_description = 'Save or load HaloScript files in the project bin folder'

    def draw(self, context):
        self.layout.operator_context = 'INVOKE_DEFAULT'
        self.layout.operator('nwo.haloscript_save', text='Save / Export', icon='FILE_TICK')
        self.layout.operator('nwo.haloscript_load', text='Load / Import', icon='FILE_FOLDER')


def draw(layout, context):
    props = context.window_manager.nwo_haloscript
    field = layout.row(align=True)
    if props.expression_use_text:
        field.template_ID(props, 'expression_text', new='nwo.haloscript_new_text')
    else:
        field.context_pointer_set('haloscript_input', props)
        field.prop(props, 'expression', text='')
    field.prop(props, 'expression_use_text', text='', icon='TEXT', toggle=True)
    field.menu('NWO_MT_HaloScriptFiles', text='', icon='FILE_FOLDER')
    # Keep the target available before typing a command or choosing a Text.
    # Substitution still only applies to standalone $ tokens in script code.
    layout.prop(props, 'percent_target', text='Target')
    if props.percent_target == 'NAMED':
        row = layout.row(align=True)
        row.prop(props, 'percent_object')
        row.operator('nwo.haloscript_refresh_objects', text='', icon='FILE_REFRESH')
        if props.percent_error: layout.label(text=props.percent_error)
    elif props.percent_target == 'CUSTOM':
        layout.prop(props, 'percent_expression')
    elif props.percent_target == 'SELECTED':
        from . import haloscript, haloscript_target
        try:
            target = haloscript_target.selected(context, haloscript._selected(context))
            layout.label(text=target.label, icon='OBJECT_DATA')
        except (OSError, ValueError, RuntimeError) as exc:
            layout.label(text=str(exc), icon='INFO')
    elif props.percent_target == 'DROPPED':
        from . import haloscript
        try:
            session = haloscript._selected(context)
            target = getattr(session, 'model_target', None)
            layout.label(text='Target: ' + Path(target.tag).name if target else 'Drop an object in the selected tool first')
            if props.loop and session.protocol.game in remote_custom.reach_model.BOUND_OBJECT_GAMES:
                layout.label(text='Turn Loop off for this game’s last dropped object')
        except (OSError, ValueError):
            layout.label(text='Connect to a tool and drop an object first')


operator_classes = (NWO_OT_HaloScriptNewText, NWO_OT_HaloScriptLoad, NWO_OT_HaloScriptSave, NWO_OT_HaloScriptRefreshObjects)
menu_classes = (NWO_MT_HaloScriptFiles,)
