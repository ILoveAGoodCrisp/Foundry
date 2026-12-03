

from functools import lru_cache
from pathlib import Path
import bpy
from .. import utils
from ..tags.scenario import ScenarioMetadataTag

def set_default_sky(context, report, sky_index):
    scene_nwo = utils.get_scene_props()
    active_bsp = scene_nwo.regions_table[scene_nwo.regions_table_active_index].name
    with ScenarioMetadataTag() as scenario:
        if scene_nwo.skies_authored_from_blender:
            scenario.set_skies(item.path for item in scene_nwo.scenario_skies)
        sky_name = scenario.set_bsp_default_sky(active_bsp, sky_index)
        if sky_name is None:
            report({'WARNING'}, f"BSP {active_bsp} not found. Could not set sky")
            return {"CANCELLED"}
        else:
            scenario.save()
        
    report({'INFO'}, f"Set sky for bsp {active_bsp} to {sky_name}")
    return {"FINISHED"}

def sky_material(sky_index):
    name = '+sky' if sky_index < 0 else f'+sky{sky_index}'
    return bpy.data.materials.get(name) or bpy.data.materials.new(name)


def write_asset_sky_paths(settings, path, tags_root, game):
    paths = tuple(item.path for item in settings.scenario_skies)
    path = Path(path).resolve()
    if game == 'reach' and path.is_file():
        from .scenario import save_history, skies
        from ..tags import scenario_edits, scenario_skies
        root = Path(tags_root).resolve()
        authored = scenario_skies.AssetPaths.from_paths(paths).paths
        draft = skies.draft_for(settings.id_data)
        identity = str(path), str(root)
        matching = draft and (draft.source, draft.root) == identity
        if matching:
            before = skies.saved_baseline(settings.id_data, draft)
            previous_paths = tuple(row.scenery for row in before.skies)
            if save_history.restore_pending(settings.id_data, path):
                if authored == previous_paths:
                    return 'Blender has undone or redone a scenario save. Use Save Scenario Tag to publish the restored state.'
                raise ValueError('Use Save Scenario Tag to publish the restored Blender state before updating the asset skies.')
            if draft.order or scenario_skies.with_saved_labels(skies.value(draft), before) != before:
                if authored == previous_paths:
                    return 'Sky edits are staged in Halo BSP & Clusters. Use Save Scenario Tag to publish them.'
                raise ValueError('Save the pending sky edits with Save Scenario Tag before updating skies from the asset.')
        current = scenario_skies.catalog(path, root)
        disk_paths = tuple(row.scenery for row in current.skies)
        paths = skies.merge_asset_paths(previous_paths, authored, disk_paths, 'the saved scenario') if matching else authored
        if paths != disk_paths:
            with save_history.record_asset_save(settings.id_data, path, editor_open=matching):
                current = scenario_edits.save(path, root, skies=scenario_skies.AssetPaths(paths, current)).skies
        if matching:
            if authored != paths:
                skies.apply_asset_paths(settings, paths)
            if current != before:
                skies.populate(draft, identity, current, selected=(draft.sky_index, draft.bsp_index))
    else:
        with ScenarioMetadataTag(path=path) as scenario:
            scenario.set_skies(paths)
    return f'Updated {len(paths)} scenario skies'


def new_sky_material(context, report, sky_index, sky_name=None):
    context.object.active_material = sky_material(sky_index)
    if sky_name is None:
        report({'INFO'}, f"Updated sky permutation index for active material")
    else:
        report({'INFO'}, f"Added new sky to scenario and updated sky permutation index for active material. Name={sky_name}, Index={str(sky_index)}")
    return {"FINISHED"}

class NWO_UL_ScenarioSkies(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        layout.label(text=Path(item.path).stem if item.path else "Select Sky Tag", icon='WORLD')


class NWO_ScenarioSkyAdd(bpy.types.Operator):
    bl_idname = 'nwo.scenario_sky_add'
    bl_label = 'Add Sky'
    bl_options = {'UNDO'}

    def execute(self, context):
        nwo = utils.get_scene_props()
        nwo.scenario_skies.add()
        nwo.skies_authored_from_blender = True
        nwo.active_scenario_sky_index = len(nwo.scenario_skies) - 1
        return {'FINISHED'}


class NWO_ScenarioSkyRemove(bpy.types.Operator):
    bl_idname = 'nwo.scenario_sky_remove'
    bl_label = 'Remove Sky'
    bl_options = {'UNDO'}

    def execute(self, context):
        nwo = utils.get_scene_props()
        if nwo.scenario_skies:
            nwo.scenario_skies.remove(nwo.active_scenario_sky_index)
            nwo.active_scenario_sky_index = max(0, min(nwo.active_scenario_sky_index, len(nwo.scenario_skies) - 1))
        return {'FINISHED'}


class NWO_ScenarioSkyMove(bpy.types.Operator):
    bl_idname = 'nwo.scenario_sky_move'
    bl_label = 'Move Sky'
    bl_options = {'UNDO'}
    direction: bpy.props.IntProperty()

    def execute(self, context):
        nwo = utils.get_scene_props()
        source = nwo.active_scenario_sky_index
        target = source + self.direction
        if 0 <= source < len(nwo.scenario_skies) and 0 <= target < len(nwo.scenario_skies):
            nwo.scenario_skies.move(source, target)
            nwo.active_scenario_sky_index = target
        return {'FINISHED'}


def active_sky():
    nwo = utils.get_scene_props()
    if nwo.asset_type == 'scenario' and nwo.scenario_skies:
        index = min(max(nwo.active_scenario_sky_index, 0), len(nwo.scenario_skies) - 1)
        return nwo.scenario_skies[index]


def legacy_sky_source(ob):
    if ob.type == 'ARMATURE':
        return ob.nwo.cinematic_object
    return ob.get('foundry_sky_light_source', '')


def imported_sky(scene, slot):
    if slot is None:
        return None
    root = scene.collection
    collection = slot.imported_collection
    if collection and (collection.name in root.children or collection in root.children_recursive):
        return collection
    if not slot.path:
        return None
    path = Path(slot.path)
    for child in root.children:
        source = child.get('foundry_scenario_sky_path')
        if source:
            if Path(source) == path:
                return child
        elif child.nwo.type == 'exclude':
            # Older scenario imports recorded the sky on their armature or sun lights.
            if any(Path(source) == path for ob in child.objects if (source := legacy_sky_source(ob))):
                return child
    return None


class NWO_ScenarioSkyImport(bpy.types.Operator):
    bl_idname = 'nwo.scenario_sky_import'
    bl_label = 'Import Sky'
    bl_description = 'Load the selected sky and its lights into the Blender scene'
    bl_options = {'UNDO'}

    @classmethod
    def poll(cls, context):
        slot = active_sky()
        if not slot or not slot.path:
            cls.poll_message_set('Choose a sky tag')
            return False
        if imported_sky(context.scene, slot):
            cls.poll_message_set('Remove the imported sky before importing again')
            return False
        return utils.poll_project(cls)

    def execute(self, context):
        from .importer import NWOImporter, remove_collection_hierarchy, setup_materials
        from ..tags.backend import read_only_tags

        slot = active_sky()
        tags_root = Path(utils.get_tags_path()).resolve()
        path = (tags_root / slot.path).resolve()
        if path.suffix.lower() not in {'.sky', '.scenery'} or not path.is_relative_to(tags_root) or not path.is_file():
            self.report({'WARNING'}, f'Choose a .sky or .scenery file from the project tags folder: {slot.path}')
            return {'CANCELLED'}

        collection = None
        starting_materials = set(bpy.data.materials)
        try:
            utils.set_object_mode(context)
            with utils.ExportManager(), read_only_tags():
                importer = NWOImporter(context)
                importer.tag_import_lights = True
                objects, collection = importer.import_scenario_sky(slot.path, context.scene.collection)
                if collection is None:
                    self.report({'WARNING'}, f'No sky objects found in {slot.path}')
                    return {'CANCELLED'}
                setup_materials(context, importer, starting_materials, objects, True,
                                emissive_meshes=importer.emissive_meshes)
        except Exception as exc:
            if collection:
                remove_collection_hierarchy(collection)
            for material in set(bpy.data.materials) - starting_materials:
                if not material.users:
                    bpy.data.materials.remove(material)
            self.report({'ERROR'}, f'Could not import {path.name}: {exc}')
            return {'CANCELLED'}
        slot.imported_collection = collection
        self.report({'INFO'}, f'Imported {path.name}')
        return {'FINISHED'}


def remove_sky_members(collection):
    from .importer import remove_orphan_object_data

    # Leave user additions in place and only unlink objects also used elsewhere.
    for child in list(collection.children):
        if not child.get('foundry_scenario_sky_member'):
            continue
        if child.users > 1:
            collection.children.unlink(child)
        else:
            remove_sky_members(child)
    for ob in list(collection.objects):
        if not ob.get('foundry_scenario_sky_member'):
            continue
        if len(ob.users_collection) > 1:
            collection.objects.unlink(ob)
        else:
            data = ob.data
            bpy.data.objects.remove(ob, do_unlink=True)
            if data:
                remove_orphan_object_data(data)
    if not collection.children and not collection.objects:
        bpy.data.collections.remove(collection)
    else:
        for key in ('foundry_scenario_sky_member', 'foundry_scenario_sky_path'):
            if key in collection:
                del collection[key]


class NWO_ScenarioSkyRemoveImported(bpy.types.Operator):
    bl_idname = 'nwo.scenario_sky_remove_imported'
    bl_label = 'Remove Imported Sky'
    bl_description = 'Remove the selected sky from the Blender scene and keep its scenario sky slot'
    bl_options = {'UNDO'}

    @classmethod
    def poll(cls, context):
        if imported_sky(context.scene, active_sky()) is None:
            cls.poll_message_set('The selected sky has no imported objects in this scene')
            return False
        return True

    def execute(self, context):
        slot = active_sky()
        collection = imported_sky(context.scene, slot)
        name = collection.name
        parents = {parent for parent in (context.scene.collection, *context.scene.collection.children_recursive)
                   if collection.name in parent.children}
        if any(parents.intersection(scene.collection.children_recursive) for scene in bpy.data.scenes
               if scene != context.scene):
            self.report({'WARNING'}, 'The sky is inside a collection shared with another scene')
            return {'CANCELLED'}
        for entry in utils.get_scene_props().scenario_skies:
            if entry.imported_collection == collection:
                entry.imported_collection = None
        if collection.users > len(parents) or 'foundry_scenario_sky_path' not in collection:
            # Other users and older, unmarked sky hierarchies keep their data blocks.
            for parent in parents:
                parent.children.unlink(collection)
        else:
            remove_sky_members(collection)
        self.report({'INFO'}, f'Removed {name} from the scene')
        return {'FINISHED'}


class NWO_ScenarioSkiesUpdate(bpy.types.Operator):
    bl_idname = 'nwo.scenario_skies_update'
    bl_label = 'Update Scenario Skies'
    bl_description = 'Write the ordered Blender skies list to the scenario tag'
    bl_options = {'UNDO'}

    @classmethod
    def poll(cls, context):
        return utils.poll_project(cls) and utils.valid_nwo_asset(context) and utils.poll_ui(('scenario',))

    def execute(self, context):
        if not utils.require_project(self):
            return {'CANCELLED'}
        try:
            settings = utils.get_scene_props()
            message = write_asset_sky_paths(settings, utils.get_asset_tag('.scenario', full=True, return_path_anyway=True),
                                            utils.get_tags_path(), utils.get_game(settings.scene_project, use_external=False))
        except Exception as exc:
            self.report({'ERROR'}, f'Could not update scenario skies: {exc}')
            return {'CANCELLED'}
        self.report({'INFO'}, message)
        return {'FINISHED'}

@lru_cache(maxsize=8)
def sky_menu_items(labels, material):
    return [('-1', 'Default' if material else 'None', '', 0),
            *((str(i), f'{name or "Unassigned"} ({i})', '', i + 1) for i, name in enumerate(labels))]


class NWO_SetSky(bpy.types.Operator):
    bl_idname = "nwo.set_sky"
    bl_label = "Set Sky"
    bl_description = "Selects the sky to use for this material"
    bl_options = {"UNDO"}
    
    def skies_items(self, context):
        from .scenario.skies import editing_palette
        if context is None:
            return ()
        material = self.type == 'material'
        if material and (draft := editing_palette(context)) is not None:
            return sky_menu_items(tuple(row.label or Path(row.scenery).stem or 'Unassigned' for row in draft.skies), True)
        scene_nwo = utils.get_scene_props()
        if scene_nwo.skies_authored_from_blender:
            skies = [Path(item.path).stem for item in scene_nwo.scenario_skies]
        else:
            with ScenarioMetadataTag() as scenario:
                skies = scenario.get_skies_mapping(keep_empty=True)
        return sky_menu_items(tuple(skies), material)
    
    scenario_skies: bpy.props.EnumProperty(
        name="Sky",
        items=skies_items,
        options={'SKIP_SAVE'}
    )
    
    type: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'}, default='material')

    @classmethod
    def poll(cls, context):
        from .scenario.skies import editing_palette
        ob = context.object
        return bool(ob and ob.active_material and ob.active_material.name.startswith('+sky') and
                    (editing_palette(context) is not None or (utils.poll_ui('scenario') and utils.valid_nwo_asset(context))))

    def execute(self, context):
        from .scenario.skies import editing_palette
        if hasattr(self, 'source_sky'):
            if self.source_sky != self.material_target(context):
                self.report({'WARNING'}, 'The source material or scenario palette changed. Choose the sky again.')
                return {'CANCELLED'}
        sky_index = int(self.scenario_skies)
        draft = editing_palette(context)
        if draft is not None and sky_index >= 0 and (sky_index >= len(draft.skies) or not draft.skies[sky_index].scenery):
            self.report({'WARNING'}, 'Choose an assigned sky slot.')
            return {'CANCELLED'}
        return new_sky_material(context, self.report, sky_index)

    def material_target(self, context):
        from .scenario.skies import editing_palette
        draft = editing_palette(context)
        ob = context.object
        return (context.scene.session_uid, ob.session_uid if ob else None, ob.active_material_index if ob else None,
                ob.active_material.session_uid if ob and ob.active_material else None,
                (draft.root, draft.source, tuple((row.as_pointer(), row.scenery, row.label) for row in draft.skies)) if draft else None)

    def invoke(self, context, _):
        if self.type == 'material':
            self.source_sky = self.material_target(context)
            current = utils.get_sky_perm(context.object.active_material)
            choices = self.skies_items(context)
            self.scenario_skies = str(current) if 0 <= current < len(choices) - 1 else '-1'
        return context.window_manager.invoke_props_dialog(self)
    
    def draw(self, context):
        layout = self.layout
        layout.prop(self, 'scenario_skies', text="Sky")
        
class NWO_SetDefaultSky(NWO_SetSky):
    bl_idname = "nwo.set_default_sky"
    bl_label = "Set BSP Sky"
    bl_description = "Sets the sky for this BSP"
    bl_options = set()
    
    type: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'}, default='bsp')

    @classmethod
    def poll(cls, context):
        return utils.poll_ui('scenario') and utils.valid_nwo_asset(context) and utils.is_corinth(context)
    
    def execute(self, context):
        if self.scenario_skies == 'none':
            sky_index = -1
        else:
            sky_index = int(self.scenario_skies)
        return set_default_sky(context, self.report, sky_index)
