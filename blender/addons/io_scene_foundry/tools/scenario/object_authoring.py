"""Undoable scenario placement actions for the Sapien authoring session."""
import bpy
from pathlib import Path
from bpy_extras.io_utils import ImportHelper
from ...file_browser import tag_file_filter

from . import objects, object_edits, trigger_anchors


def controller(context):
    from .. import game_view
    c = getattr(game_view._live, 'sapien_sync', None)
    return c if c and not c.failed and c.view.scene == context.scene and 'placements' in c.state else None


def validate_save(context, changes):
    c = controller(context)
    if c is None: return
    source = (c.root/c.source).resolve()
    for path, edit in changes:
        if path.resolve() == source:
            c.state['placements'].palette_loader.validate_save(edit)


_items = ()
_numbers = {}


def loaded_tags(self, context):
    global _items
    c = controller(context)
    # Blender stores the integer enum value in operator redo history. New
    # scenery entries must not shift an existing vehicle/weapon selection.
    _items = tuple((p.definition, p.definition.replace('\\', '/'), p.block,
                    _numbers.setdefault(p.definition, len(_numbers)))
                   for p in c.state['placements'].catalog) if c else ()
    return _items


class NWO_OT_AddScenarioPlacement(bpy.types.Operator):
    bl_idname = 'nwo.add_scenario_placement'
    bl_label = 'Add Loaded Object'
    bl_description = 'Add a scenario placement from a loaded palette at the 3D cursor; Save Scenario Tag writes it to disk'
    bl_options = {'REGISTER', 'UNDO'}
    bl_property = 'tag'
    tag: bpy.props.EnumProperty(name='Loaded Object Tag', items=loaded_tags)

    @classmethod
    def poll(cls, context): return controller(context) is not None and context.mode == 'OBJECT'

    def invoke(self, context, event):
        context.window_manager.invoke_search_popup(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        c = controller(context)
        point = next((p for p in c.state['placements'].catalog if p.definition == self.tag), None)
        if point is None: return {'CANCELLED'}
        create(context, c, point)
        return {'FINISHED'}


def create(context, c, point):
    from .object_collections import ObjectCollections
    ob = bpy.data.objects.new(point.name, None)
    ob.empty_display_type = 'ARROWS'
    objects.apply_object_properties(ob.nwo, point, 'reach')
    object_edits.new_identity(context, ob, c.source)
    ObjectCollections(context.scene, source=c.source, tags_root=c.root).place(ob, point.block, '')
    ob.location = context.scene.cursor.location
    for selected in context.selected_objects: selected.select_set(False)
    ob.select_set(True); context.view_layer.objects.active = ob
    c.placements.dirty = True
    return ob


class NWO_OT_BrowseScenarioPlacement(bpy.types.Operator, ImportHelper):
    bl_idname = 'nwo.browse_scenario_placement'
    bl_label = 'Choose Scenario Object Tag'
    bl_description = 'Load an object tag into Sapien and place its marker at the 3D cursor, without importing geometry'
    bl_options = {'REGISTER', 'UNDO'}
    filename_ext = ''
    filter_glob: bpy.props.StringProperty(default=tag_file_filter(
        'scenery', 'biped', 'vehicle', 'weapon', 'equipment', 'crate', 'device_machine',
        'device_control', 'device_terminal', 'device_light_fixture', 'sound_scenery',
        'effect_scenery', 'creature', 'giant'), options={'HIDDEN', 'SKIP_SAVE'})
    replace_selected: bpy.props.BoolProperty(default=False, options={'HIDDEN', 'SKIP_SAVE'})
    target: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def poll(cls, context): return controller(context) is not None and context.mode == 'OBJECT'

    @classmethod
    def description(cls, context, properties):
        if properties.replace_selected:
            return 'Replace the selected placement with a tag of the same type, preserving its transform, identity and placement settings'
        return cls.bl_description

    def invoke(self, context, event):
        c = controller(context)
        if self.replace_selected:
            ob = context.object
            if ob is None or ob.nwo.marker_type != objects.SCENARIO_OBJECT: return {'CANCELLED'}
            self.target = ob.name
            self.filepath = str(c.root/ob.nwo.marker_game_instance_tag_name)
            self.filter_glob = tag_file_filter(Path(self.filepath).suffix)
        else: self.filepath = str(c.root)+'\\'
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        c = controller(context)
        from ...tags.scenario_objects import object_types, ObjectExport, object_fields, authored_default
        from ...game.sapien_palettes import tag_path
        try:
            path = Path(self.filepath).absolute()
            relative = tag_path(str(path.relative_to(c.root.absolute())))
            block = next((b for b, _, ext, *_ in object_types('reach') if path.suffix.lower() == '.'+ext), None)
            if block is None: raise ValueError('Choose a supported scenario object tag')
            if not path.is_file(): raise ValueError('The selected object tag does not exist')
            if self.replace_selected:
                ob = context.scene.objects.get(self.target) if self.target else context.object
                if ob is None or not object_edits.markers(context.scene, c.root, candidates=(ob,)):
                    raise ValueError('Select an authored scenario placement to replace')
                if ob.nwo.scenario_object_type != block: raise ValueError('Choose a tag with the same object type as this placement')
                if ob.nwo.scenario_object_source_scenario.replace('\\','/').casefold() != c.source.casefold():
                    raise ValueError('This placement belongs to a different scenario')
                from ...game.object_transform import key
                preview = ob.instance_collection
                replacing = key(relative) != key(ob.nwo.marker_game_instance_tag_name)
                bindings = trigger_anchors.node_previews(context, (c.root/c.source).resolve(), ob, relative) if replacing else ()
                if replacing and preview is not None and key(preview.nwo.game_object_path) == key(ob.nwo.marker_game_instance_tag_name):
                    # Detach only Foundry's old preview; retain its shared data
                    # and other instances. Undo restores the collection link.
                    ob.instance_collection = None; ob.instance_type = 'NONE'
                    ob.nwo.marker_instance = False
                ob.nwo.marker_game_instance_tag_name = relative
                for binding in bindings:
                    trigger_anchors.set_binding(*binding, preserve_basis=True)
            else:
                point = ObjectExport(block, path.stem, relative, (0.,0.,0.), (0.,0.,0.), 1., False,
                    {f.path: authored_default(f) for f in object_fields('reach', block)}, source_scenario=c.source)
                create(context, c, point)
            from ..game_view_sapien_objects import changed
            changed()
        except (ValueError, OSError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc)); return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_RetryScenarioPlacements(bpy.types.Operator):
    bl_idname = 'nwo.retry_scenario_placements'
    bl_label = 'Retry Pending Changes'
    bl_description = 'Check repaired tag dependencies and retry the Blender placement draft'

    @classmethod
    def poll(cls, context): return controller(context) is not None

    def execute(self, context):
        c = controller(context)
        c.placements.sent = None; c.placements.dirty = True; c.placements.due = 0.
        return {'FINISHED'}


class NWO_OT_DuplicateScenarioPlacement(bpy.types.Operator):
    bl_idname = 'nwo.duplicate_scenario_placement'
    bl_label = 'Duplicate Placement'
    bl_description = 'Duplicate selected scenario markers with independent persistent object identities'
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return controller(context) is not None and context.mode == 'OBJECT' and any(
            ob.type == 'EMPTY' and ob.nwo.marker_type == objects.SCENARIO_OBJECT and not ob.nwo.get('runtime_read_only')
            for ob in context.selected_objects)

    def execute(self, context):
        c = controller(context); copies = []
        copied_ids = {}
        from ..game_view_sapien_objects import changed
        for ob in object_edits.markers(context.scene, c.root, candidates=context.selected_objects):
            if ob.nwo.scenario_object_source_scenario.replace('\\', '/').casefold() != c.source.casefold(): continue
            duplicate = ob.copy()
            for collection in ob.users_collection: collection.objects.link(duplicate)
            identity = object_edits.new_identity(context, duplicate, c.source)
            copied_ids[ob.nwo.scenario_object_identifier] = identity.encode()
            ob.select_set(False); duplicate.select_set(True); copies.append(duplicate)
        if not copies: return {'CANCELLED'}
        for duplicate in copies:
            parent = duplicate.nwo.scenario_map_variant_parent
            if parent and parent in copied_ids:
                duplicate.nwo.scenario_map_variant_parent = copied_ids[parent]
        context.view_layer.objects.active = copies[-1]
        changed()
        return {'FINISHED'}


def draw(layout, context):
    from ... import utils
    from ...game.object_transform import key
    from . import frame_uses, node_poses
    node_poses.draw(layout, context)
    c = controller(context)
    selected = frame_uses.selected_anchor(context) if utils.get_game() == 'reach' else None
    if selected:
        source, identifier, _ = selected
        row = layout.row(align=True)
        inspect = row.operator('nwo.inspect_reference_frame_uses', icon='LINKED')
        inspect.scenario, inspect.anchor = source, identifier
        matching = c and key(str(c.root / source)) == key(str(c.root / c.source))
        if matching:
            saved = row.operator('nwo.inspect_reference_frame_uses', text='', icon='FILE_BLEND')
            saved.scenario, saved.anchor, saved.saved_only = source, identifier, True
    if c is None: return
    row = layout.row(align=True)
    row.operator('nwo.browse_scenario_placement', text='Add Object Tag', icon='ADD')
    row.operator('nwo.add_scenario_placement', text='', icon='VIEWZOOM')
    row.operator('nwo.duplicate_scenario_placement', text='', icon='DUPLICATE')
    ob = context.object
    if ob and ob.type == 'EMPTY' and ob.nwo.marker_type == objects.SCENARIO_OBJECT and not ob.nwo.get('runtime_read_only'):
        layout.operator('nwo.browse_scenario_placement', text='Replace Object Tag', icon='FILE_REFRESH').replace_selected = True
        row = layout.row(align=True)
        row.operator('nwo.attach_scenario_objects', text='Attach to Active', icon='LINKED')
        row.operator('nwo.attach_scenario_objects', text='Detach', icon='UNLINKED').detach = True
        from . import attachments
        attachments.draw(layout, context, ob)
    if c.placements.error:
        layout.operator('nwo.retry_scenario_placements', icon='FILE_REFRESH')
        anchor = getattr(c.placements.error, 'reference_anchor', '')
        if anchor and (not selected or anchor != selected[1]):
            inspect = layout.operator('nwo.inspect_reference_frame_uses', text='Inspect Blocking Frame Uses', icon='LINKED')
            inspect.scenario, inspect.anchor = c.source, anchor


class NWO_OT_AttachScenarioObjects(bpy.types.Operator):
    bl_idname = 'nwo.attach_scenario_objects'
    bl_label = 'Attach Scenario Objects'
    bl_description = 'Snap selected scenario objects to the active named placement origin; detach to move them independently'
    bl_options = {'REGISTER', 'UNDO'}
    detach: bpy.props.BoolProperty(default=False)

    @classmethod
    def poll(cls, context): return controller(context) is not None and context.mode == 'OBJECT'

    def execute(self, context):
        from ...game.object_transform import key
        from . import attachments
        parent = context.object
        c = controller(context)
        selected = object_edits.markers(context.scene, candidates=context.selected_objects)
        if not selected or len(object_edits.markers(context.scene, c.root, candidates=selected)) != len(selected):
            self.report({'ERROR'}, 'Choose placements from the project open in Sapien.')
            return {'CANCELLED'}
        if not self.detach:
            if parent not in selected or len(selected) < 2:
                self.report({'ERROR'}, 'Select child placements, then select their parent last'); return {'CANCELLED'}
            selected.remove(parent)
            if any(parent in ob.children_recursive for ob in selected):
                self.report({'ERROR'}, 'Scenario object parents cannot form a cycle'); return {'CANCELLED'}
            if any(key(ob.nwo.scenario_object_source_scenario) != key(parent.nwo.scenario_object_source_scenario) for ob in selected):
                self.report({'ERROR'}, 'Attachments must belong to the same scenario'); return {'CANCELLED'}
        if any(ob.library or ob.override_library for ob in [*selected, *([] if self.detach else [parent])]):
            self.report({'ERROR'}, 'Make these scenario placements local before attaching them'); return {'CANCELLED'}
        if not self.detach: parent.nwo.scenario_object_unique_name = True
        for ob in selected:
            world = ob.matrix_world.copy()
            ob.parent = None if self.detach else parent
            if self.detach:
                ob.matrix_world = world
                attachments.release(ob)
            else:
                from mathutils import Matrix
                if 'sapien_attachment_locks' not in ob:
                    ob['sapien_attachment_locks'] = tuple(ob.lock_location) + tuple(ob.lock_rotation) + tuple(ob.lock_scale)
                ob.matrix_parent_inverse = Matrix.Identity(4)
                ob.matrix_basis = Matrix.Identity(4)
                ob.lock_location = ob.lock_rotation = ob.lock_scale = (True, True, True)
            from ...tags.scenario_objects import object_fields
            for field in object_fields('reach', ob.nwo.scenario_object_type):
                if field.path[-1] in {'parent marker','connection marker'}: setattr(ob.nwo, field.property_name(), '')
            if not self.detach: attachments.manage(ob, Matrix.Identity(4))
        from ..game_view_sapien_objects import changed
        changed()
        return {'FINISHED'}


from .attachments import NWO_OT_PickAttachmentMarker
from .frame_uses import classes as frame_use_classes
from .placement_tools import classes as placement_classes

classes = (NWO_OT_AddScenarioPlacement, NWO_OT_BrowseScenarioPlacement, NWO_OT_RetryScenarioPlacements,
           NWO_OT_DuplicateScenarioPlacement, NWO_OT_AttachScenarioObjects, NWO_OT_PickAttachmentMarker,
           *placement_classes, *frame_use_classes)
