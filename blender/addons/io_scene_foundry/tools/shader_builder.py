
from collections import ChainMap
from pathlib import Path
import bpy
import os

from ..tags.shader import EmptyShaderTag
from ..tags.shader_materials import write_shader_materials
from ..tags.shader_converter import ShaderTag, build_templates
from ..tags.shader_custom import ShaderCustomTag
from ..tags.shader_decal import ShaderDecalTag
from ..tags.shader_foliage import ShaderFoliageTag
from ..tags.shader_glass import ShaderGlassTag
from ..tags.shader_halogram import ShaderHalogramTag
from ..tags.shader_terrain import ShaderTerrainTag
from ..tags.shader_specialized import (ShaderBlackTag, ShaderCortanaTag, ShaderSkinTag, ShaderWaterTag,
    ShaderFurTag, ShaderFurStencilTag, ShaderMuxTag, ShaderMuxMaterialTag, ShaderScreenTag)
from ..tags.material import MaterialTag
from .. import utils
from .material_conversion import ERROR_KEY, detect_game
from .shader_nodes import connected_nodes

global_material_shaders = []
material_shader_path = ""

REACH_GROUP_TO_CLASS = {
    "foundry_reach.shader": (ShaderTag, ".shader"),
    "foundry_reach.shader_custom": (ShaderCustomTag, ".shader_custom"),
    "foundry_reach.shader_decal": (ShaderDecalTag, ".shader_decal"),
    "foundry_reach.shader_foliage": (ShaderFoliageTag, ".shader_foliage"),
    "foundry_reach.shader_glass": (ShaderGlassTag, ".shader_glass"),
    "foundry_reach.shader_halogram": (ShaderHalogramTag, ".shader_halogram"),
    "foundry_reach.shader_terrain": (ShaderTerrainTag, ".shader_terrain"),
}

REACH_SUFFIX_TO_CLASS = {
    ".shader_cortana": (ShaderCortanaTag, ".shader_cortana"),
    ".shader_skin": (ShaderSkinTag, ".shader_skin"),
    ".shader_water": (ShaderWaterTag, ".shader_water"),
    ".shader": (ShaderTag, ".shader"),
    ".shader_custom": (ShaderCustomTag, ".shader_custom"),
    ".shader_decal": (ShaderDecalTag, ".shader_decal"),
    ".shader_foliage": (ShaderFoliageTag, ".shader_foliage"),
    ".shader_glass": (ShaderGlassTag, ".shader_glass"),
    ".shader_halogram": (ShaderHalogramTag, ".shader_halogram"),
    ".shader_terrain": (ShaderTerrainTag, ".shader_terrain"),
}

# H3 groups must determine the specialized tag type even for a new path.
REACH_GROUP_TO_CLASS.update({
    prefix + suffix: value for prefix in ('foundry_h3', 'foundry_h3odst')
    for suffix, value in REACH_SUFFIX_TO_CLASS.items()
    if suffix != '.shader_glass'
})

# The original Halo 3 game has none of these families. ODST adds screen effects.
REACH_SUFFIX_TO_CLASS.update({
    '.'+cls.tag_ext:(cls,'.'+cls.tag_ext)
    for cls in (ShaderFurTag,ShaderFurStencilTag,ShaderMuxTag,ShaderMuxMaterialTag,ShaderScreenTag)
})
REACH_GROUP_TO_CLASS.update({'foundry_reach'+suffix:value for suffix,value in REACH_SUFFIX_TO_CLASS.items()})

# ODST shares h3_nodes.blend, but black is not an H3 or Reach shader family.
REACH_SUFFIX_TO_CLASS['.shader_black'] = (ShaderBlackTag, '.shader_black')
REACH_GROUP_TO_CLASS['foundry_h3odst.shader_black'] = REACH_SUFFIX_TO_CLASS['.shader_black']
REACH_GROUP_TO_CLASS['foundry_h3odst.shader_screen'] = REACH_SUFFIX_TO_CLASS['.shader_screen']


def _normalize_group_name(name: str) -> str:
    if not name:
        return ""

    normalized = name.lower().replace(" ", "_")
    # Blender appends numeric copy suffixes like ".001" to datablock names.
    # Strip only numeric suffixes so semantic shader suffixes (e.g. ".shader")
    # remain available for class routing.
    base, sep, suffix = normalized.rpartition(".")
    if sep and suffix.isdigit():
        return base
    return normalized


def _material_output_group(material: bpy.types.Material):
    node_tree = getattr(material, "node_tree", None)
    if node_tree is None:
        return None
    for node in connected_nodes(node_tree):
        if node.type == 'GROUP' and node.node_tree is not None:
            name = _normalize_group_name(node.node_tree.name)
            if name in REACH_GROUP_TO_CLASS or name.startswith('foundry_h1.shader_'):
                return node
    return None


def _resolve_reach_shader_class(material: bpy.types.Material, shader_path: Path, shader_type: str):
    group_node = _material_output_group(material)
    if group_node is not None:
        group_name = _normalize_group_name(group_node.node_tree.name)
        match = REACH_GROUP_TO_CLASS.get(group_name)
        if match is not None:
            return match

    suffix = shader_path.suffix.lower()
    if suffix in REACH_SUFFIX_TO_CLASS:
        return REACH_SUFFIX_TO_CLASS[suffix]

    if shader_type:
        explicit = shader_type.lower()
        if not explicit.startswith("."):
            explicit = "." + explicit
        if explicit in REACH_SUFFIX_TO_CLASS:
            return REACH_SUFFIX_TO_CLASS[explicit]

    return REACH_SUFFIX_TO_CLASS[".shader"]

def shader_build_target(material, corinth, game, folder, linked_to_blender, *, preserve_tag_type=False):
    """Resolve the destination and writer before any tag is opened."""
    nwo = material.nwo
    assigned_path = nwo.shader_path.strip()
    shader_path = Path(assigned_path) if assigned_path else Path(folder, utils.get_shader_name(material))
    path_suffix = shader_path.suffix.lower() if assigned_path else ''
    shader_type = nwo.get_shader_type(game)

    if game == 'halo1':
        from ..tags.halo1_shader_conversion import SHARED_SHADER_TYPES
        supported = SHARED_SHADER_TYPES | {'.shader_model', '.shader_environment'}
        if path_suffix in supported and (preserve_tag_type or shader_type == 'auto'):
            suffix = path_suffix
        elif shader_type == 'auto':
            suffix = '.shader_environment' if utils.get_scene_props().asset_type == 'scenario' else '.shader_model'
            group = _material_output_group(material) if linked_to_blender else None
            if group is not None:
                group_name = _normalize_group_name(group.node_tree.name)
                if group_name.startswith('foundry_h1.shader_') and not group_name.endswith('_vector'):
                    suffix = '.' + group_name.partition('.')[2]
        else:
            suffix = shader_type
        tag_class = ShaderTag if linked_to_blender else EmptyShaderTag
    elif game == 'halo2':
        suffix = '.shader'
        tag_class = ShaderTag if linked_to_blender else EmptyShaderTag
    elif corinth:
        suffix = '.material'
        tag_class = MaterialTag
    elif linked_to_blender:
        if preserve_tag_type and path_suffix in REACH_SUFFIX_TO_CLASS:
            tag_class, suffix = REACH_SUFFIX_TO_CLASS[path_suffix]
        else:
            path_for_type = shader_path if assigned_path else Path()
            tag_class, suffix = _resolve_reach_shader_class(material, path_for_type, shader_type)
    else:
        suffix = shader_type
        tag_class = REACH_SUFFIX_TO_CLASS.get(suffix, (EmptyShaderTag,))[0]

    if assigned_path:
        return shader_path.with_suffix(suffix), tag_class
    # A Blender name ending in .001 is distinct from the unsuffixed name.
    return shader_path.with_name(shader_path.name + suffix), tag_class


def validate_material_for_shader_build(material, game):
    # An incomplete conversion can still point at a foreign tag. Never
    # rewrite the graph or resolve that path against the destination kit.
    if material.get(ERROR_KEY) and detect_game(material) != game:
        raise ValueError('Convert the material to the current project before building its shader')


def build_shader(material, corinth, folder="", report=None, *, bitmap_import_batch=None,
                 linked_to_blender=None, target=None, update_bitmaps=None, bitmap_cache=None):
    if not utils.get_shader_name(material):
        return {"FINISHED"}
    if material.name != material.name_full:
        utils.print_tool_message(f"{material.name} is linked, skipping")
        return {"FINISHED"}

    nwo = material.nwo
    project = utils.get_project(utils.get_scene_props().scene_project)
    game = project.game if project else 'reach'
    asset_export = target is not None
    try:
        validate_material_for_shader_build(material, game)
    except ValueError as error:
        if report is None:
            raise
        report({'ERROR'}, str(error))
        return {'CANCELLED'}
    if linked_to_blender is None:
        linked_to_blender = nwo.uses_blender_nodes
    if target is None:
        folder = folder or Path(utils.get_asset_path(), "materials" if corinth else "shaders")
        target = shader_build_target(material, corinth, game, folder, linked_to_blender)
    shader_path, tag_class = target

    try:
        with tag_class(path=shader_path, tag_must_exist=False) as tag:
            from ..tags.imported_templates import initialize_document
            initialize_document(material, tag, "material")
            tag.update_bitmaps = update_bitmaps
            if bitmap_cache is not None:
                # Keep pending bitmap paths local until the writer and any classic Tool imports succeed.
                tag.bitmap_cache = ChainMap({}, bitmap_cache)
            if game in {'halo1', 'halo2'}:
                tag.bitmap_import_batch = bitmap_import_batch
                if game == 'halo2' and tag.tag_is_new and not linked_to_blender:
                    from ..tags.halo2_shader_io import DEFAULT_TEMPLATE
                    tag.set_reference(tag.tag.root(), 'template', DEFAULT_TEMPLATE)
            if corinth:
                path = tag.write_tag(material, linked_to_blender, material_shader=nwo.material_shader)
            elif linked_to_blender:
                path = tag.write_tag(material, True)
            else:
                if game not in {'halo1', 'halo2'} and nwo.use_texture_camera:
                    from ..tags.texture_camera import write_texture_camera_source
                    write_texture_camera_source(tag, nwo.texture_camera_parameter, True)
                write_shader_materials(tag, material)
                path = tag.tag_path.RelativePathWithExtension
    except ValueError as exc:
        if game not in {'halo1', 'halo2'} or report is None:
            raise
        report({'ERROR'}, str(exc))
        return {'CANCELLED'}

    if bitmap_cache is not None:
        bitmap_cache.update(tag.bitmap_cache.maps[0])
    if asset_export:
        # Linking the saved tag should retain the Blender nodes that built it.
        nwo.prev_shader_path = utils.clean_tag_path(path)
    nwo.shader_path = path
    if not corinth and game not in {'halo1', 'halo2'} and nwo.shader_path:
        build_templates([nwo.shader_path], from_options=True, report=report)
    if not corinth and report is not None:
        report({'INFO'}, f"Created Shader Tag for {material.name}")
    return {"FINISHED"}

class NWO_ListMaterialShaders(bpy.types.Operator):
    bl_idname = "nwo.get_material_shaders"
    bl_label = "Get Material Shaders"
    bl_options = {"UNDO"}
    bl_property = "shader_info"
    batch_instance = None

    batch_panel : bpy.props.BoolProperty(options={'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        if not utils.poll_project(cls):
            return False
        return context.object and context.object.active_material and utils.is_corinth(context)
    
    def shader_info_items(self, context):
        if not utils.current_project_valid():
            return []
        global global_material_shaders
        if global_material_shaders:
            return global_material_shaders
        items = []
        tags_dir = utils.get_tags_path()
        shaders_dir = str(Path(tags_dir, "shaders", "material_shaders"))
        material_shaders = []
        # walk shaders dir and collect
        for root, _, files in os.walk(shaders_dir):
            for file in files:
                if file.endswith(".material_shader"):
                    material_shaders.append(os.path.join(root, file).replace(tags_dir + os.sep, ""))
        
        # Order so we get shaders in the materials folder first
        ordered_shaders = sorted(material_shaders, key=lambda s: (0, s) if s.startswith(r"shaders\material_shaders\materials") else (1, s))

        for ms in ordered_shaders:
            items.append((ms, utils.dot_partition(utils.os_sep_partition(ms, True)), ""))

        return items
    
    shader_info : bpy.props.EnumProperty(
        name="Type",
        items=shader_info_items,
    )

    def execute(self, context: bpy.types.Context):
        if not utils.require_project(self):
            return {'CANCELLED'}
        if self.batch_panel:
            global material_shader_path
            material_shader_path = self.shader_info
        else:
            context.object.active_material.nwo.material_shader = self.shader_info
        return {"FINISHED"}

    def invoke(self, context, event):
        if not utils.require_project(self):
            return {'CANCELLED'}
        wm = context.window_manager
        wm.invoke_search_popup(self)
        return {"FINISHED"}

class NWO_Shader_BuildSingle(bpy.types.Operator):
    bl_idname = "nwo.build_shader_single"
    bl_label = ""
    bl_options = {"UNDO"}
    bl_description = ""

    linked_to_blender : bpy.props.BoolProperty()

    @classmethod
    def poll(cls, context):
        return utils.current_project_valid() and context.object and context.object.active_material and utils.has_shader_path(context.object.active_material)
    
    def execute(self, context):
        with utils.ExportManager():
            nwo = context.object.active_material.nwo
            nwo.uses_blender_nodes = self.linked_to_blender
            return build_shader(
                context.object.active_material,
                utils.is_corinth(context),
                report=self.report,
                linked_to_blender=self.linked_to_blender,
            )
    
    @classmethod
    def description(cls, context, properties) -> str:
        h4 = utils.is_corinth(context)
        tag_type = 'material' if h4 else 'shader'
        project = utils.get_project(utils.get_scene_props().scene_project)
        added_bit = ("" if h4 or (project and project.game == 'halo1') else
                     ". Ignores the set shader type, instead using blender shader nodes to determine the type")
        if properties.linked_to_blender:
            return f"Creates a linked {tag_type} tag for this material. The tag will populate using Blender Material Nodes{added_bit}"
        else:
            return f"Creates an empty {tag_type} tag for this material"


class NWO_ShaderPropertiesGroup(bpy.types.PropertyGroup):
    update: bpy.props.BoolProperty(
        name="Update",
        description="Enable to overwrite already existing asset shaders",
        options=set(),
    )
    material_selection: bpy.props.EnumProperty(
        name="Selection",
        default="active",
        description="Choose whether to build a shader for the active material, or build shaders for all appropriate materials",
        options=set(),
        items=[
            (
                "active",
                "Active",
                "Build a shader for the active material only",
            ),
            ("all", "All", "Builds shaders for all appropriate materials"),
        ],
    )      
