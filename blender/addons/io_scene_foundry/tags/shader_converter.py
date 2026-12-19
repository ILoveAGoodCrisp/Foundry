

from enum import Enum
from math import radians
import multiprocessing
import json
from pathlib import Path
import subprocess
import time
from mathutils import Color, Vector

from .connected_material import Function, AnimatedParameterType, FunctionEditorColorGraphType, FunctionEditorMasterType, RotateNodeInputs, TilingNodeInputs, function_attributes, game_functions

from .render_method_option import OptionParameter

from ..constants import FORCED_SHADER_PERMUTATION, NormalType
from ..bitmap_color_space import DATA, bitmap_as_data, bitmap_color_space_id, set_bitmap_color_space
from .backend import TagDocument, TagReference
from .blender import BlenderTag
from .field_view import NativeTagStruct
from .shader_materials import read_shader_materials, write_shader_materials
import os
from .bitmap import BitmapTag, bitmap_to_image, matching_sequence_bitmap
from .scene_time import scene_time_node
from ..tools.export_bitmaps import export_bitmap, bitmap_export_image, bitmap_needs_rebuild, BitmapImportBatch
from .. import utils
from ..tools.node_layout import layout_nodes
from ..tools.shader_nodes import surface_links, constant_input
import bpy

from .render_method_definition import RenderMethodDefinitionTag

global_render_method_definition = None
last_group_node = None

# Opt in to applying imported H1 radiosity power/color to the node preview.
# The material's export properties are still imported when this is disabled.
H1_WRITE_RADIOSITY_TO_NODES = False


def _linked_render_function(socket):
    seen = set()
    while socket.is_linked:
        node = socket.links[0].from_node
        if node.type != 'REROUTE':
            payload = node.get('foundry_render_function')
            return payload.to_dict() if payload is not None else None
        if node in seen:
            break
        seen.add(node)
        socket = node.inputs[0]
    return None


def _converted_rotation(texture):
    """H3 and Reach store a rotating bitmap's angle in scale X and pivot in translation XY."""
    from .bitmap_sequence_preview import authored_vector

    vector = authored_vector(texture)
    if not vector.is_linked:
        return None
    node = vector.links[0].from_node
    if (node.type == 'GROUP' and node.node_tree and node.node_tree.get('foundry_address_modes')
            and node.inputs['Vector'].is_linked):
        node = node.inputs['Vector'].links[0].from_node
    if (node.type != 'GROUP' or not node.node_tree or not node.node_tree.name.startswith('Texture Rotate')
            or tuple(port.name for port in node.inputs) != ('Center X', 'Center Y', 'Angle', 'Vector')):
        return None
    values = {}
    for parameter in RotateNodeInputs:
        port = node.inputs[parameter.value]
        value = _linked_render_function(port) if port.is_linked else port.default_value
        if value is not None:
            values[AnimatedParameterType[parameter.name]] = value
    return values


def _converted_uv_transform(texture):
    from .bitmap_sequence_preview import authored_vector
    from ..tools.material_bitmap_mapping import _uv_transform
    vector = authored_vector(texture)
    if not vector.is_linked:
        return None
    direct = vector.links[0].from_node
    if utils.is_halo_mapping_node(direct):
        coordinates = direct.inputs.get('Vector')
        if coordinates and coordinates.is_linked and coordinates.links[0].from_node.type in {'UVMAP', 'TEX_COORD'}:
            # Preserve separate uniform and axis scales on ordinary Halo tiling nodes.
            return None
    try:
        _, matrix = _uv_transform(texture)
    except (ValueError, KeyError, TypeError):
        # Animated tiling and preview coordinates use the original sampler path.
        return None
    return matrix


def _write_sampler_address(element, texture):
    modes = texture.get('foundry_address_modes')
    if modes is None:
        return
    x, y = modes
    if x == y and x < 4:
        # Ordinary samplers expose their current addressing choice directly.
        x = y = {'REPEAT': 0, 'EXTEND': 1, 'MIRROR': 2, 'CLIP': 3}.get(texture.extension, x)
    horizontal = element.SelectField('bitmap address mode x')
    vertical = element.SelectField('bitmap address mode y')
    if horizontal is not None and vertical is not None:
        horizontal.Data = x
        vertical.Data = y
        element.SelectField('bitmap flags').Data |= 4 | 8


class _EmptyReference:
    Path = None

# supports_time_period = {"shader": ("self_illum_color", "self_illum_intensity"),
#                         "shader_terrain": tuple(),
#                         "shader_custom": tuple(),
#                         "shader_decal": tuple(),
#                         "shader_foliage": tuple(),
#                         "shader_glass": tuple(),
#                         "shader_halogram": tuple(),
#                         }

srgb_names = "base_map", "palette", "self_illum_map"

def build_templates(shader_paths, do_print=False, *, from_options=False, report=None, progress=None):
    new_template_count = 0
    processes = []
    max_process_count = multiprocessing.cpu_count()
    built_templates = set()
    per_template_timeout_seconds = 120

    def warn(message):
        utils.print_warning(message)
        if report is not None:
            report({'WARNING'}, message)

    def finish(job):
        process, template_path, started = job
        remaining = max(0, per_template_timeout_seconds - (time.perf_counter() - started))
        try:
            result = process.wait(timeout=remaining)
        except subprocess.CalledProcessError as exc:
            # MonitoredToolProcess raises on non-zero exits instead of returning
            # an exit code. A failed template must not abort shader creation or
            # prevent the remaining background jobs from being collected.
            warn(f"Failed to build shader template '{template_path}' (Tool exit code {exc.returncode}). See Foundry Output for compiler errors.")
            return 0
        except subprocess.TimeoutExpired:
            process.kill()
            try:
                process.wait()
            except subprocess.CalledProcessError:
                pass  # Killing a monitored process produces a non-zero exit.
            warn(f"Timed out building shader template '{template_path}'. Continuing export.")
            return 0
        if result or not template_path.is_file():
            warn(f"Failed to build shader template '{template_path}' (Tool exit code {result}). See Foundry Output for compiler errors.")
            return 0
        return 1
    
    if do_print: print("--- Validating templates for shaders")
    for index, spath in enumerate(shader_paths):
        if progress is not None:
            progress(index, len(shader_paths))
        with ShaderTag(path=spath) as shader:
            path_template = shader._template_path(from_options=from_options)
            if path_template is None:
                continue
            if not path_template.exists():
                definition = shader.definition
                definition_path = shader.get_path_str(definition.Path, True)
                if definition_path and Path(definition_path).exists():
                    template_name = path_template.with_suffix("").name
                    template_key = str(path_template).casefold()
                    if template_key in built_templates:
                        continue
                    
                    built_templates.add(template_key)
                    
                    while len(processes) >= max_process_count:
                        new_template_count += finish(processes.pop(0))
                    
                    if do_print: print(f"--- Building template {template_name} for {spath}")
                    process = utils.run_tool(["generate-specified-template", "win", definition.Path.RelativePath, template_name], in_background=True)
                    processes.append((process, path_template, time.perf_counter()))
                    
    if progress is not None:
        progress(len(shader_paths), len(shader_paths))
    if do_print and processes: print("--- Waiting for Tool processes to complete")
    for job in processes:
        new_template_count += finish(job)
                    
    return new_template_count

class ChannelType(Enum):
    DEFAULT = 0
    RGB = 1
    ALPHA = 2
    RGB_ALPHA = 3

# OPTION ENUMS
class Albedo(Enum):
    DEFAULT = 0
    DETAIL_BLEND = 1
    CONSTANT_COLOR = 2
    TWO_CHANGE_COLOR = 3
    FOUR_CHANGE_COLOR = 4
    THREE_DETAIL_BLEND = 5
    TWO_DETAIL_OVERLAY = 6
    TWO_DETAIL = 7
    COLOR_MASK = 8
    TWO_DETAIL_BLACK_POINT = 9
    FOUR_CHANGE_COLOR_APPLYING_TO_SPECULAR = 10
    SIMPLE = 11
    
class BumpMapping(Enum):
    OFF = 0
    STANDARD = 1
    DETAIL = 2
    DETAIL_BLEND = 3
    THREE_DETAIL_BLEND = 4
    STANDARD_WRINKLE = 5
    DETAIL_WRINKLE = 6
    
class AlphaTest(Enum):
    NONE = 0
    SIMPLE = 1
    
class SpecularMask(Enum):
    NO_SPECULAR_MASK = 0
    SPECULAR_MASK_FROM_DIFFUSE = 1
    SPECULAR_MASK_MULT_DIFFUSE = 2
    SPECULAR_MASK_FROM_TEXTURE = 3
    
class MaterialModel(Enum):
    DIFFUSE_ONLY = 0
    COOK_TORRANCE = 1
    TWO_LOBE_PHONG = 2
    FOLIAGE = 3
    NONE = 4
    ORGANISM = 5
    HAIR = 6

class H3MaterialModel(Enum):
    DIFFUSE_ONLY = 0
    COOK_TORRANCE = 1
    TWO_LOBE_PHONG = 2
    FOLIAGE = 3
    NONE = 4
    GLASS = 5
    ORGANISM = 6
    SINGLE_LOBE_PHONG = 7
    CAR_PAINT = 8
    COOK_TORRANCE_CUSTOM_CUBE = 9
    COOK_TORRANCE_PBR_MAPS = 10
    COOK_TORRANCE_TWO_COLOR_SPEC_TINT = 11
    TWO_LOBE_PHONG_TINT_MAP = 12
    COOK_TORRANCE_SCROLLING_CUBE_MASK = 13
    COOK_TORRANCE_RIM_FRESNEL = 14
    COOK_TORRANCE_SCROLLING_CUBE = 15
    COOK_TORRANCE_FROM_ALBEDO = 16
    
class EnvironmentMapping(Enum):
    NONE = 0
    PER_PIXEL = 1
    DYNAMIC = 2
    FROM_FLAT_TEXTURE = 3

class H3EnvironmentMapping(Enum):
    NONE = 0
    PER_PIXEL = 1
    DYNAMIC = 2
    FROM_FLAT_TEXTURE = 3
    CUSTOM_MAP = 4
    FROM_FLAT_TEXTURE_AS_CUBEMAP = 5
    
class SelfIllumination(Enum):
    OFF = 0
    SIMPLE = 1
    _3_CHANNEL_SELF_ILLUM = 2
    PLASMA = 3
    FROM_DIFFUSE = 4
    ILLUM_DETAIL = 5
    METER = 6
    SELF_ILLUM_TIMES_DIFFUSE = 7
    SIMPLE_WITH_ALPHA_MASK = 8
    MULTILAYER_ADDITIVE = 9
    PALETTIZED_PLASMA = 10
    CHANGE_COLOR = 11
    CHANGE_COLOR_DETAIL = 12
    
class BlendMode(Enum):
    OPAQUE = 0
    ADDITIVE = 1
    MULTIPLY = 2
    ALPHA_BLEND = 3
    DOUBLE_MULTIPLY = 4
    PRE_MULTIPLIED_ALPHA = 5
    
class Parallax(Enum):
    OFF = 0
    SIMPLE = 1
    INTERPOLATED = 2
    SIMPLE_DETAIL = 3
    
class Misc(Enum):
    DEFAULT = 0
    ROTATING_BITMAPS_SUPER_SLOW = 1

class H3Misc(Enum):
    FIRST_PERSON_NEVER = 0
    FIRST_PERSON_SOMETIMES = 1
    FIRST_PERSON_ALWAYS = 2
    FIRST_PERSON_NEVER_W_ROTATING_BITMAPS = 3
    
class Wetness(Enum):
    DEFAULT = 0
    FLOOD = 1
    PROOF = 2
    SIMPLE = 3
    RIPPLES = 4
    
class AlphaBlendSource(Enum):
    FROM_ALBEDO_ALPHA_WITHOUT_FRESNEL = 0
    FROM_ALBEDO_ALPHA = 1
    FROM_OPACITY_MAP_ALPHA = 2
    FROM_OPACITY_MAP_RGB = 3
    FROM_OPACITY_MAP_ALPHA_AND_ALBEDO_ALPHA = 4

class ShaderTag(BlenderTag, TagDocument):
    # tag_ext = 'shader'
    scale_u = 'scale x'
    scale_v = 'scale y'
    translation_u = 'translation x'
    translation_v = 'translation y'
    function_parameters = 'animated parameters'
    animated_function = 'animation function'
    color_parameter_type = 'argb color'
    self_illum_map_names = 'meter_map', 'self_illum_map'
    group_supported = True
    category_parameters = None
    category_parameters_path = None
    group_node_name = "foundry_reach.shader"
    h3_group_families = frozenset({
        'shader', 'shader_custom', 'shader_decal', 'shader_halogram',
        'shader_terrain', 'shader_cortana', 'shader_foliage', 'shader_skin',
        'shader_water', 'shader_black', 'shader_screen',
    })
    group_option_start_input = 8
    palette_vector_node_name = "palettized_plasma - palette_vector"
    palette_vector_parameters = frozenset({
        "noise_map_a",
        "noise_map_b",
        "alpha_mask_map",
        "alpha_modulation_factor",
        "v_coordinate",
    })
    palette_vector_self_illumination_options = frozenset({
        "palettized_plasma",
        "palettized_plasma_change_color",
        "palettized_depth_fade",
    })
    h3_self_illumination_options = {
        9: "simple_four_change_color",
        10: "illum_detail_world_space_four_cc",
        11: "illum_change_color",
    }
    # (category_name, enum_type, option_index, group_socket_index|None)
    group_option_specs = (
        ("albedo", Albedo, 0, 0),
        ("bump_mapping", BumpMapping, 1, 1),
        ("alpha_test", AlphaTest, 2, 2),
        ("specular_mask", SpecularMask, 3, 3),
        ("material_model", MaterialModel, 4, 4),
        ("environment_mapping", EnvironmentMapping, 5, 5),
        ("self_illumination", SelfIllumination, 6, 6),
        ("blend_mode", BlendMode, 7, 7),
    )

    def __init__(self, path='', *, tag_must_exist=True, always_save=False,
                 hide_prints=False, raise_on_error=True):
        self.context = bpy.context
        self.data_dir = utils.get_data_path()
        self.always_extract_bitmaps = False
        self.unit_scale = self.context.scene.unit_settings.scale_length
        super().__init__(path, tag_must_exist=tag_must_exist,
                         always_save=always_save, hide_prints=hide_prints,
                         raise_on_error=raise_on_error)
        if self.valid:
            self._native_root = NativeTagStruct(self, self.tag.root())
            self._read_fields()
            if self.tag_is_new and not self.corinth and self.game not in {'halo1', 'halo2'}:
                self._initialize_new_shader()

    def _initialize_new_shader(self):
        definition_name = self.system_path.suffix.lstrip('.').removeprefix('shader_')
        definition_path = Path('shaders', f'{definition_name}.render_method_definition')
        with RenderMethodDefinitionTag(path=definition_path) as definition:
            option_count = len(definition.block(definition.tag.root(), 'categories'))
        if not option_count:
            raise ValueError(f'{definition_path}: render method has no categories')
        self.definition.Path = self._TagPath_from_string(definition_path)
        for _ in range(option_count):
            self.block_options.AddElement().SelectField('short').SetStringData('0')

    def _template_path(self, *, from_options=False):
        """Resolve templates even before Tool has populated a new shader's postprocess block."""
        if self.game in {'halo1', 'halo2'} or self.corinth:
            return None
        if not from_options:
            template = self._native_root.SelectField(
                'Struct:render_method[0]/Block:postprocess[0]/Reference:shader template')
            if template is not None and template.Path is not None:
                return Path(template.Path.Filename)

        definition = self.definition.Path
        if definition is None or not self.path_exists(definition):
            return None
        with RenderMethodDefinitionTag(path=definition) as document:
            option_count = len(document.block(document.tag.root(), 'categories'))
        if not option_count:
            return None
        template_name = ''.join(f'_{self._option_value_from_index(index)}' for index in range(option_count))
        definition_path = Path(definition.Filename)
        return definition_path.parent / (definition_path.stem + '_templates') / (template_name + '.render_method_template')

    def _TagPath_from_string(self, path: str | Path) -> TagReference:
        return self.reference_from_path(path)

    @staticmethod
    def get_path_str(path: TagReference | None, full_path=False) -> str:
        if path is None:
            return ''
        return path.Filename if full_path else path.RelativePathWithExtension

    def _Element_from_field_value(self, block, field_name: str, value):
        for element in block.Elements:
            field = element.SelectField(field_name)
            if field is not None and field.Value == value:
                return element
        return None

    def _Element_remove_if_needed(self, block, field_name: str, value):
        # Resolve matches before mutating the native block: deletion invalidates
        # element views and shifts every subsequent element's index.
        indices = []
        for element in block.Elements:
            field = element.SelectField(field_name)
            if field is not None and field.Value == value:
                indices.append(element.ElementIndex)
        for index in reversed(indices):
            block.RemoveElement(index)

    @staticmethod
    def _EnumIntValue(block, field_name: str, value: str) -> int | None:
        element = block.Elements[0] if block.Elements.Count else None
        field = None if element is None else element.SelectField(field_name)
        if field is None:
            return None
        target = value.casefold().replace('_', ' ')
        for index, item in enumerate(field.Items):
            if item.EnumName.casefold().replace('_', ' ') == target:
                return index
        return None

    @staticmethod
    def _FunctionEditorColorGraphType(value: int) -> int:
        return value

    @staticmethod
    def _FunctionEditorMasterType(value: int) -> int:
        return value

    @staticmethod
    def _GameColor_from_RGB(red: float, green: float, blue: float,
                            alpha: float = 1.0):
        from .field_view import NativeGameColor
        return NativeGameColor(red, green, blue, alpha)
    
    def _read_fields(self):
        if self.game in {'halo1', 'halo2'}:
            self.reference = _EmptyReference()
            self.definition = _EmptyReference()
            self.block_parameters = None
            self.block_options = None
            return
        self.render_method = self._native_root.SelectField("Struct:render_method").Elements[0]
        self.block_parameters = self.render_method.SelectField("parameters")
        self.block_options = self.render_method.SelectField('options')
        self.reference = self.render_method.SelectField('reference') or _EmptyReference()
        if self.reference.Path and self.reference.Path == self.tag_path: # prevent recursion issues
            self.reference.Path = None
        self.definition = self.render_method.SelectField('definition')
        
    def get_global_material(self):
        global_material_field = self._native_root.SelectField("StringId:material name")
        if global_material_field is None:
            global_material_field = self._native_root.SelectField("StringId:material name 0")
            
        if global_material_field is None:
            return ""
            
        global_material = global_material_field.GetStringData()
        
        if not global_material and self.reference.Path is not None and self.path_exists(self.reference.Path):
            with ShaderTag(path=self.reference.Path) as ref_shader:
                return ref_shader.get_global_material()
        
        return global_material
    
    @classmethod
    def _get_info(cls, definition_path: TagReference):
        definition_key = cls.get_path_str(definition_path, True)
        if cls.category_parameters is not None and cls.category_parameters_path == definition_key:
            return
        if definition_path is None:
            cls.category_parameters = {}
        else:
            with RenderMethodDefinitionTag(path=definition_path) as render_method_definition:
                cls.category_parameters = render_method_definition.get_defaults()
        cls.category_parameters_path = definition_key
                
    def get_albedo_bitmap(self):
        for element in self.block_parameters.Elements:
            if element.Fields[0].GetStringData() == 'base_map':
                bitmap = element.SelectField("Reference:bitmap").Path
                if self.path_exists(bitmap):
                    return bitmap
                
    def is_opaque(self):
        e_alpha_test = AlphaTest(self._option_value_from_index(2))
        e_blend_mode = BlendMode(self._option_value_from_index(7))
        
        return e_alpha_test.value == 0 and e_blend_mode.value == 0
    
    def write_tag(self, blender_material, linked_to_blender, material_shader=''):
        self.blender_material = blender_material
        self.material_shader = material_shader
        if (self.game in {'halo3', 'halo3odst', 'reach'} and self.tag_is_new
                and blender_material.get('foundry_material_source_game') in {'halo3', 'halo3odst'}
                and blender_material.get('foundry_h3_render_settings')):
            from .halo3_shader_io import apply_reach_render_settings
            apply_reach_render_settings(self, blender_material)
        self._camera_node_parameters = set()
        if linked_to_blender and self.game not in {'halo1', 'halo2'}:
            from ..tools.texture_source import migrate_material
            migrate_material(blender_material)
        self.group_node = self._find_group_node(blender_material)
        if self.corinth:
            self.custom = self._group_node_is_export_candidate(self.group_node)
        else:
            self.custom = self._group_node_matches(self.group_node)
        if linked_to_blender:
            if self.game in {'halo1', 'halo2'} and getattr(self, 'bitmap_import_batch', None) is None:
                # A single shader can generate several images in one folder.
                # Prepare every reference before invoking directory import.
                batch = BitmapImportBatch(self.game)
                self.bitmap_import_batch = batch
                try:
                    self._edit_tag()
                    _, errors = batch.compile()
                    if errors:
                        raise RuntimeError('; '.join(str(error) for _, error in errors))
                finally:
                    self.bitmap_import_batch = None
            else:
                self._edit_tag()
        elif self.corinth and self.material_shader:
            self._native_root.SelectField("Reference:material shader").Path = self._TagPath_from_string(self.material_shader)
        if self.game not in {'halo1', 'halo2'}:
            from .texture_camera import write_texture_camera_source
            nwo = blender_material.nwo
            names = self._camera_node_parameters
            if nwo.use_texture_camera:
                names.update(name.strip() for name in nwo.texture_camera_parameter.split(',') if name.strip())
            if linked_to_blender or nwo.use_texture_camera:
                write_texture_camera_source(self, ', '.join(sorted(names)), bool(names))
        write_shader_materials(self, blender_material)
            
        return self.tag_path.RelativePathWithExtension
        
    def _edit_tag(self):
        if self.game == 'halo2':
            from .halo2_shader_io import write_shader
            write_shader(self)
            self.tag_has_changes = True
            return
        if self.game == 'halo1':
            from .halo1_shader_export import write_shader
            write_shader(self)
            self.tag_has_changes = True
            return
        self.alpha_type = self._alpha_type_from_blender_material()
        used_group_export = bool(self.custom and self._from_nodes_group())
        if not used_group_export:
            mapping = self._get_basic_mapping(self.blender_material)
            self.alpha_type = ('blend' if self.blender_material.surface_render_method == 'BLENDED' else 'clip') if (
                mapping.get('alpha') is not None or mapping.get('opacity', 1.0) < 1.0) else ''
            self._build_basic(mapping)
        
        self.tag_has_changes = True

    def _iter_material_output_surface_links(self, node_tree: bpy.types.NodeTree):
        yield from surface_links(node_tree)

    def _iter_upstream_nodes_from_material_outputs(self, node_tree: bpy.types.NodeTree):
        pending = [link.from_node for link in self._iter_material_output_surface_links(node_tree)]
        visited = set()
        while pending:
            node = pending.pop(0)
            if node is None or id(node) in visited:
                continue
            visited.add(id(node))
            yield node
            for input_socket in node.inputs:
                for link in input_socket.links:
                    pending.append(link.from_node)

    def _group_node_is_export_candidate(self, group_node: bpy.types.Node | None) -> bool:
        return self._group_node_matches(group_node)

    def _find_group_node(self, blender_material: bpy.types.Material) -> bpy.types.Node | None:
        tree = blender_material.node_tree
        if tree is None:
            return

        for node in self._iter_upstream_nodes_from_material_outputs(tree):
            if node.type == "GROUP" and getattr(node, "node_tree", None) and self._group_node_is_export_candidate(node):
                return node

        for link in self._iter_material_output_surface_links(tree):
            from_node = link.from_node
            if from_node.type == "GROUP" and getattr(from_node, "node_tree", None):
                return from_node

        return None

    @staticmethod
    def _normalize_group_name(name: str) -> str:
        if not name:
            return ""

        normalized = name.lower().replace(" ", "_")
        # Blender appends numeric copy suffixes like ".001" to datablock names.
        # Strip only numeric suffixes so semantic shader suffixes (e.g. ".shader")
        # are preserved for matching.
        base, sep, suffix = normalized.rpartition(".")
        if sep and suffix.isdigit():
            return base
        return normalized

    def _group_node_matches(self, group_node: bpy.types.Node | None) -> bool:
        if group_node is None or group_node.type != "GROUP":
            return False
        group_tree = getattr(group_node, "node_tree", None)
        if group_tree is None:
            return False

        group_name = self._normalize_group_name(group_tree.name)
        expected = self.group_node_name
        if self.game == 'halo1':
            return group_name == 'foundry_h1.' + self.system_path.suffix.lstrip('.').casefold()
        if self.game == 'halo2':
            return bool(group_tree.get('h2_template'))
        if self.game == 'reach' and group_tree.get('reach_source_revision'):
            return group_name == 'foundry_reach.' + self.system_path.suffix.lstrip('.').casefold()
        if self.game in {'halo3', 'halo3odst'}:
            family = self.system_path.suffix.lstrip('.').casefold()
            if family in self.h3_group_families:
                prefix = 'foundry_h3odst.' if self.game == 'halo3odst' else 'foundry_h3.'
                expected = prefix + family
                # Older ODST imports used H3 entry groups. Keep their named
                # source-option export path until the material is reimported.
                if (self.game == 'halo3odst' and group_name == 'foundry_h3.' + family
                        and group_node.get('foundry_source_game', 'halo3odst') == 'halo3odst'):
                    return True
        if isinstance(expected, str):
            return group_name == expected
        return group_name in expected

    def _group_option_member_from_socket(self, category_name: str, enum_cls: type[Enum], socket_value):
        if socket_value is None:
            return None
        if isinstance(socket_value, str):
            wanted = utils.game_str(socket_value)
            for member in enum_cls:
                if self._group_option_key(category_name, member) == wanted:
                    return member
            return None

        try:
            return enum_cls(int(socket_value))
        except Exception:
            return None

    def _group_option_member_from_tag(self, enum_cls: type[Enum], option_index: int):
        # Export-time fallback should remain local to this tag to avoid
        # reference-chain recursion loops on malformed/cyclic tag references.
        try:
            option_data = int(self.block_options.Elements[option_index].Fields[0].Data)
            if option_data >= 0:
                return enum_cls(option_data)
        except Exception:
            pass

        try:
            return next(iter(enum_cls))
        except Exception:
            return None

    def _group_option_key(self, category_name: str, enum_member: Enum) -> str:
        if self.game in {'halo3', 'halo3odst'} and category_name == 'self_illumination':
            return self.h3_self_illumination_options.get(enum_member.value, utils.game_str(enum_member.name))
        return utils.game_str(enum_member.name)

    def _self_illumination_uses_palette_vector(self, self_illumination) -> bool:
        if isinstance(self_illumination, Enum):
            self_illumination = self_illumination.name
        return utils.game_str(str(self_illumination)) in self.palette_vector_self_illumination_options

    def _find_palette_vector_node(self) -> bpy.types.Node | None:
        if self.group_node is None:
            return None

        palette_input = self.group_node.inputs.get("palette.rgb")
        if palette_input is None:
            palette_input = self.group_node.inputs.get("palette")
        if palette_input is None:
            return None

        palette_node = utils.find_linked_node(self.group_node, palette_input.name.lower(), "TEX_IMAGE")
        if palette_node is None:
            return None

        vector_input = palette_node.inputs.get("Vector")
        if vector_input is None:
            return None

        wanted_name = self._normalize_group_name(self.palette_vector_node_name)
        pending = [link.from_node for link in vector_input.links]
        visited = set()
        while pending:
            node = pending.pop(0)
            if node is None or id(node) in visited:
                continue
            visited.add(id(node))

            if node.type == "GROUP" and getattr(node, "node_tree", None):
                if self._normalize_group_name(node.node_tree.name) == wanted_name:
                    return node

            for input_socket in node.inputs:
                pending.extend(link.from_node for link in input_socket.links)

        return None

    def _apply_group_options_from_node(self) -> dict[str, str]:
        if self.game == 'reach' and self.group_node.node_tree.get('reach_source_revision'):
            from .reach_shader_io import apply_options
            return apply_options(self)
        if self.game in {'halo3', 'halo3odst'}:
            from .halo3_shader_io import apply_options
            return apply_options(self)
        selected = {}
        inputs = list(self.group_node.inputs)
        for category_name, enum_cls, option_index, socket_index in self.group_option_specs:
            if enum_cls is MaterialModel and self.game in {'halo3', 'halo3odst'}:
                enum_cls = H3MaterialModel
            enum_member = None
            if socket_index is not None and socket_index < len(inputs):
                enum_member = self._group_option_member_from_socket(
                    category_name, enum_cls, inputs[socket_index].default_value
                )
            if enum_member is None:
                enum_member = self._group_option_member_from_tag(enum_cls, option_index)
            if enum_member is None:
                return {}

            try:
                option_field = self.block_options.Elements[option_index].SelectField("short")
                option_field.SetStringData(str(int(enum_member.value)))
            except Exception:
                pass

            selected[category_name] = self._group_option_key(category_name, enum_member)

        return selected

    def _parameter_type_tokens(self, parameter: OptionParameter):
        try:
            parameter_type = ParameterType(parameter.type)
        except Exception:
            return None

        match parameter_type:
            case ParameterType.BITMAP:
                return "bitmap", "bitmap"
            case ParameterType.COLOR | ParameterType.ARGB_COLOR:
                # Reach ignores RGB parameters written as ARGB, even when the
                # colour function itself contains the correct values.
                if self.game in {'halo3', 'halo3odst', 'reach'} and parameter_type == ParameterType.COLOR:
                    return "color", "color"
                return "color", self.color_parameter_type
            case ParameterType.REAL:
                return "real", "real"
            case ParameterType.INT:
                return "int", "int"
            case ParameterType.BOOL:
                return "bool", "bool"
            case _:
                return None

    def _group_parameter_inputs(self, selected_options):
        """Prefer sockets feeding the selected option when UI names repeat."""
        group_tree = self.group_node.node_tree
        if self.game == 'reach' and group_tree.get('reach_parameter_sockets'):
            import json
            bindings=json.loads(group_tree['reach_parameter_sockets'])
            active={name for category,option in selected_options.items()
                    for name in self.category_parameters[category][option]}
            return [self.group_node.inputs[names[0]] for name,names in bindings.items()
                    if name in active and self.group_node.inputs.get(names[0]) is not None]
        active_identifiers = set()
        selected_groups = {
            f"{category} - {option}".lower()
            for category, option in selected_options.items()
        }
        for node in group_tree.nodes:
            if node.type != 'GROUP' or node.node_tree is None:
                continue
            name = node.node_tree.name.lower()
            base, separator, suffix = name.rpartition('.')
            if separator and suffix.isdigit():
                name = base
            if self.game in {'halo3', 'halo3odst'}:
                name = name.lstrip('.')
                name = name.removeprefix('odst ').removeprefix('h3 ')
            if name not in selected_groups:
                continue
            for socket in node.inputs:
                pending = list(socket.links)
                visited = set()
                while pending:
                    link = pending.pop()
                    source = link.from_node
                    if source.type == 'GROUP_INPUT':
                        active_identifiers.add(link.from_socket.identifier)
                    elif source.type == 'REROUTE' and source not in visited:
                        visited.add(source)
                        pending.extend(source.inputs[0].links)

        inputs = (list(self.group_node.inputs) if self.game in {'halo3', 'halo3odst'}
                  else list(self.group_node.inputs)[self.group_option_start_input:])
        inputs = [socket for socket in inputs if socket.type != 'MENU']
        # A sampled RGB input is the bitmap owner when both channels are active.
        # Appended interfaces can put alpha before RGB, and dependent sampling
        # can leave alpha on an earlier image node with a stale image/transform.
        return sorted(inputs, key=lambda socket: (
            socket.identifier not in active_identifiers,
            self.game in {'halo3', 'halo3odst'} and socket.name.endswith(('.a', '.a/specular_mask.a')),
        ))

    def _from_nodes_group(self) -> bool:
        if self.group_node is None or not self._group_node_matches(self.group_node):
            return False

        self._get_info(self.definition.Path)
        if not self.category_parameters:
            utils.print_warning(
                f"Could not load reach shader category defaults for '{self.tag_path.RelativePathWithExtension}'. "
                "Falling back to adaptive basic mapping"
            )
            return False

        selected_options = self._apply_group_options_from_node()
        if not selected_options:
            utils.print_warning(
                f"Could not read reach shader option selections from node group '{self.group_node.node_tree.name}'. "
                "Falling back to adaptive basic mapping"
            )
            return False

        self.shader_parameters = {}
        for category_name, option_name in selected_options.items():
            category = self.category_parameters.get(category_name)
            if not category:
                wanted_category = utils.game_str(category_name)
                for k, v in self.category_parameters.items():
                    if utils.game_str(k) == wanted_category:
                        category = v
                        break
                if not category:
                    utils.print_warning(
                        f"Missing reach shader category '{category_name}'. Falling back to adaptive basic mapping"
                    )
                    return False

            option_parameters = category.get(option_name)
            if option_parameters is None:
                wanted = utils.game_str(option_name)
                for k, v in category.items():
                    if utils.game_str(k) == wanted:
                        option_parameters = v
                        break

            if option_parameters is None:
                utils.print_warning(
                    f"Missing reach shader option '{option_name}' in category '{category_name}'. Falling back to adaptive basic mapping"
                )
                return False

            self.shader_parameters.update(option_parameters)

        if self.game in {'halo3', 'halo3odst', 'reach'} and self.system_path.suffix.casefold() == '.shader_decal':
            from .halo3_odst_io import normalise_parameters
            self.shader_parameters = normalise_parameters(self.shader_parameters, 'shader_decal')
        self.true_parameters = {option.ui_name: option for option in self.shader_parameters.values()}

        alias_map: dict[str, tuple[str, OptionParameter]] = {}
        cull_chars = " _-()'\""
        for parameter_name, parameter in self.shader_parameters.items():
            for alias in (parameter_name, parameter.ui_name):
                if not alias:
                    continue
                key = utils.remove_chars(alias.lower(), cull_chars)
                if key and key not in alias_map:
                    alias_map[key] = (parameter_name, parameter)
        if self.game == 'halo3' and self.blender_material.get('foundry_material_source_game') in {'halo2', 'halo3odst', 'reach'}:
            # The H3 group exposes "Primary Color" without ODST and Reach's separate
            # primary_change_color control. Keep literal overrides editable.
            # Linked object attributes still produce no constant override.
            for ordinal in ('primary', 'secondary', 'tertiary', 'quaternary'):
                name = ordinal + '_change_color'
                if name in self.shader_parameters:
                    alias_map.setdefault(ordinal + 'color', (name, self.shader_parameters[name]))
        if self.game == 'reach' and self.group_node.node_tree.get('reach_parameter_sockets'):
            import json
            for name,ports in json.loads(self.group_node.node_tree['reach_parameter_sockets']).items():
                if name in self.shader_parameters:
                    alias_map[utils.remove_chars(ports[0].partition('.')[0].lower(),cull_chars)] = (name,self.shader_parameters[name])
        palette_vector_node = None

        parameter_nodes = []
        if self._self_illumination_uses_palette_vector(selected_options.get("self_illumination", "")):
            palette_vector_node = self._find_palette_vector_node()
            if palette_vector_node is not None:
                parameter_nodes.append((palette_vector_node, list(palette_vector_node.inputs)))

        if self.game in {'halo3', 'halo3odst'}:
            from .halo3_shader_io import scrolling_vector_node
            scrolling_node = scrolling_vector_node(self)
            if scrolling_node is not None:
                parameter_nodes.append((scrolling_node, list(scrolling_node.inputs)))
            if self.group_node.get('foundry_h3_warp') == 'from_texture':
                from .halo3_shader_io import warp_node
                warp = warp_node(self.group_node)
                if warp is not None:
                    parameter_nodes.append((warp, list(warp.inputs)))

        converted_lighting = (
            self.game == 'reach' and self.system_path.suffix.lower() == '.shader'
            and self.group_node.get('foundry_reach_lighting')
            and selected_options.get('material_model') in {'two_lobe_phong', 'cook_torrance', 'organism', 'diffuse_only'}
        )
        lighting_defaults = {}
        if converted_lighting:
            import json
            from . import reach_shader_io
            lighting_defaults = json.loads(self.group_node.get('foundry_reach_lighting_defaults', '{}'))

        edited_parameters = None
        if self.game == 'reach' and getattr(self, 'reach_upgrade', None):
            from .reach_conversion import prepare_export
            edited_parameters, written = prepare_export(self, self.reach_upgrade)
        parameter_nodes.append((self.group_node, self._group_parameter_inputs(selected_options)))

        seen_parameters = set()
        for source_node, input_sockets in parameter_nodes:
            for input_socket in input_sockets:
                input_base_name = input_socket.name.partition(".")[0]
                if (source_node is self.group_node and palette_vector_node is not None
                        and input_base_name.lower() in self.palette_vector_parameters):
                    continue

                key = utils.remove_chars(input_base_name.lower(), cull_chars)
                match = alias_map.get(key)
                if match is None:
                    continue

                parameter_name, parameter = match
                if edited_parameters is not None and parameter_name not in edited_parameters:
                    continue
                if parameter_name in seen_parameters:
                    continue

                type_tokens = self._parameter_type_tokens(parameter)
                if type_tokens is None:
                    continue
                source_type, tag_type = type_tokens
                if converted_lighting and reach_shader_io.write_converted_lighting_parameter(
                        self, parameter_name, input_socket, lighting_defaults):
                    seen_parameters.add(parameter_name)
                    continue
                if (self.game == 'reach' and not converted_lighting and parameter_name == 'specular_color_by_angle'
                        and not input_socket.is_linked
                        and self.blender_material.get('foundry_material_source_game') in {'halo3', 'halo3odst'}
                        and self._Element_from_field_value(self.block_parameters, 'parameter name', parameter_name) is not None):
                    # A converted graph without angle authoring data cannot
                    # reproduce a saved curve from its single colour socket.
                    seen_parameters.add(parameter_name)
                    continue

                source = self._source_from_input_and_parameter_type(input_socket, source_type, source_node)
                if source is None:
                    if source_type == 'bitmap':
                        self._Element_remove_if_needed(self.block_parameters, 'parameter name', parameter_name)
                    continue

                element = self._setup_parameter(source, parameter_name, tag_type)
                if element:
                    self._setup_function_parameters(source, element, source_type)
                    if self.game in {'halo3', 'halo3odst', 'reach'} and parameter.type == 5:
                        alpha = source_node.inputs.get(parameter_name + '_alpha')
                        if self.game == 'reach' and source_node.node_tree.get('reach_parameter_sockets'):
                            import json
                            ports=json.loads(source_node.node_tree['reach_parameter_sockets']).get(parameter_name,[])
                            if len(ports)>1:alpha=source_node.inputs.get(ports[1])
                        if alpha is not None:
                            value = _linked_render_function(alpha) if alpha.is_linked else float(alpha.default_value)
                            if value is not None:
                                self._setup_function_parameters(value, element, 'alpha')
                    seen_parameters.add(parameter_name)

        if converted_lighting:
            reach_shader_io.finish_converted_lighting(self)
        if edited_parameters is not None:
            self.group_node['foundry_reach_written'] = written
        return True
    
    def _get_basic_mapping(self, blender_material, *, strict=True):
        """Map arbitrary node trees; strict requires confident texture-role matches."""
        maps = {}
        node_tree = blender_material.node_tree
        if not node_tree or not node_tree.nodes:
            albedo_tint = utils.get_material_albedo(blender_material)
            if albedo_tint:
                maps['albedo_tint'] = albedo_tint
            return maps
        
        property_keys = ('diffuse', 'specular', 'normal', 'self_illum', 'alpha')
        zero_scores = {k: 0.0 for k in property_keys}
        property_hits = {k: [] for k in property_keys}
        shader_hits = {}
        traversal_guard = set()
        node_output_visits = {}
        max_walk_depth = 128
        max_walk_visits = 12000
        max_node_output_visits = 24
        walk_aborted = False
        hit_order = 0
        
        def _norm(text) -> str:
            if not text:
                return ''
            return ''.join(c if (c.isalnum() or c.isspace()) else ' ' for c in str(text).lower()).strip()
        
        def _merge_scores(base: dict, delta: dict) -> dict:
            merged = base.copy()
            for k, v in delta.items():
                merged[k] = merged.get(k, 0.0) + v
            return merged
        
        def _scores_from_input(node: bpy.types.Node, input_socket: bpy.types.NodeSocket) -> dict:
            text = _norm(input_socket.name)
            tokens = set(text.split())
            score = {k: 0.0 for k in property_keys}
            
            if 'base color' in text or 'albedo' in text or 'diffuse' in text:
                score['diffuse'] += 10.0
            elif text == 'color' or text.endswith(' color'):
                score['diffuse'] += 3.0
            
            if 'al' in tokens:
                score['diffuse'] += 15.0
            if 'sp' in tokens:
                score['specular'] += 12.0
            if 'nm' in tokens:
                score['normal'] += 16.0
            if 'em' in tokens:
                score['self_illum'] += 16.0
            if 'pm' in tokens:
                score['diffuse'] -= 12.0
                score['specular'] += 6.0
                score['alpha'] += 3.0
            
            if 'specular' in text or 'rough' in text or 'metal' in text or 'gloss' in text or 'ior' in text or 'reflect' in text:
                score['specular'] += 8.0
            if 'normal' in text or 'bump' in text or 'height' in text or 'tangent' in text:
                score['normal'] += 11.0
            if 'emission' in text or 'emissive' in text or 'self illum' in text or 'glow' in text:
                score['self_illum'] += 11.0
            if 'alpha' in text or 'opacity' in text or 'transparen' in text or 'cutout' in text or 'mask' in text:
                score['alpha'] += 9.0
            
            match node.type:
                case 'BSDF_PRINCIPLED':
                    if 'base color' in text:
                        score['diffuse'] += 18.0
                    if 'specular' in text:
                        score['specular'] += 18.0
                    if text == 'normal':
                        score['normal'] += 20.0
                    if 'emission' in text:
                        score['self_illum'] += 20.0
                    if text == 'alpha':
                        score['alpha'] += 20.0
                case 'NORMAL_MAP' | 'BUMP':
                    score['normal'] += 12.0
                case 'EMISSION':
                    score['self_illum'] += 12.0
                case 'MIX_SHADER' | 'MIX_RGB' | 'MIX':
                    if text in {'fac', 'factor'}:
                        score['alpha'] += 5.0
            
            return score
        
        def _scores_from_node(node: bpy.types.Node) -> dict:
            score = {k: 0.0 for k in property_keys}
            match node.type:
                case 'NORMAL_MAP' | 'BUMP':
                    score['normal'] += 6.0
                case 'EMISSION':
                    score['self_illum'] += 6.0
                case 'BSDF_PRINCIPLED':
                    score['diffuse'] += 1.0
                    score['specular'] += 1.0
                    score['normal'] += 1.0
                    score['self_illum'] += 1.0
            return score
        
        def _scores_from_output(output_name: str) -> dict:
            text = _norm(output_name)
            score = {k: 0.0 for k in property_keys}
            if text == 'alpha':
                score['alpha'] += 7.0
                score['specular'] += 2.0
                score['self_illum'] += 2.0
            if text in {'color', 'rgb'}:
                score['diffuse'] += 1.0
            if 'normal' in text:
                score['normal'] += 6.0
            return score
        
        def _scores_from_texture_name(node: bpy.types.Node) -> dict:
            score = {k: 0.0 for k in property_keys}
            image = getattr(node, 'image', None)
            name_bits = [node.name, node.label]
            if image:
                name_bits.append(image.name)
                if image.filepath:
                    name_bits.append(Path(image.filepath).stem)
            text = _norm(' '.join(filter(None, name_bits)))
            tokens = set(text.split())
            compact = ''.join(tokens)
            
            if tokens.intersection({'albedo', 'diffuse', 'basecolor', 'base', 'color', 'col', 'bc', 'al'}) or 'basecolor' in compact:
                score['diffuse'] += 6.0
            if tokens.intersection({'spec', 'specular', 'rough', 'roughness', 'metal', 'metallic', 'gloss', 'orm', 'rma', 'mra', 'sp'}):
                score['specular'] += 6.0
            if tokens.intersection({'normal', 'nrm', 'norm', 'nm', 'bump', 'height'}):
                score['normal'] += 8.0
            if tokens.intersection({'emissive', 'emission', 'emit', 'glow', 'selfillum', 'illum', 'si', 'em'}):
                score['self_illum'] += 8.0
            if tokens.intersection({'alpha', 'opacity', 'mask', 'cutout', 'transparency', 'trans'}):
                score['alpha'] += 7.0
            
            # Packed maps are commonly not albedo; keep them away from diffuse unless no better candidate exists.
            if 'pm' in tokens:
                score['diffuse'] -= 10.0
                score['specular'] += 5.0
                score['alpha'] += 2.0
            
            if image and bitmap_color_space_id(image) == DATA:
                score['diffuse'] -= 1.5
                score['normal'] += 1.0
                score['specular'] += 1.0
                score['alpha'] += 0.5
            
            return score
        
        def _channel_tags(node: bpy.types.Node, output_name='') -> set[str]:
            image = getattr(node, 'image', None)
            name_bits = [node.name, node.label, output_name]
            if image:
                name_bits.append(image.name)
                if image.filepath:
                    name_bits.append(Path(image.filepath).stem)
            text = _norm(' '.join(filter(None, name_bits)))
            return set(text.split())
        
        def _register_shader(node: bpy.types.Node, path_scores: dict, distance: int, group_stack=()):
            if not node.type.startswith('BSDF') and node.type != 'EMISSION':
                return
            node_id = id(node)
            input_names = {_norm(i.name) for i in node.inputs}
            score = 0.0
            if node.type == 'BSDF_PRINCIPLED':
                score += 40.0
            else:
                score += 22.0
            if 'base color' in input_names or 'color' in input_names:
                score += 5.0
            if any('normal' in name for name in input_names):
                score += 5.0
            if any('emission' in name for name in input_names):
                score += 5.0
            score += max(0.0, 16.0 - distance)
            score += path_scores.get('diffuse', 0.0) * 0.25
            score += path_scores.get('normal', 0.0) * 0.25
            score += path_scores.get('self_illum', 0.0) * 0.25
            
            previous = shader_hits.get(node_id)
            if previous is None or score > previous['score']:
                shader_hits[node_id] = {'node': node, 'score': score, 'distance': distance, 'group_stack': group_stack}
        
        def _register_image(node: bpy.types.Node, path_scores: dict, output_name: str, distance: int):
            nonlocal hit_order
            output_name = _norm(output_name)
            score = _merge_scores(path_scores, _scores_from_texture_name(node))
            score = _merge_scores(score, _scores_from_output(output_name))
            tags = _channel_tags(node, output_name)
            distance_bias = max(0.0, 4.0 - float(min(distance, 4)))
            has_image = bool(getattr(node, 'image', None))
            for key in property_keys:
                if strict and path_scores[key] < max(path_scores.values()) * 0.5:
                    continue
                final_score = score[key] + distance_bias * (0.25 if key != 'alpha' else 0.1)
                if final_score <= 0.0:
                    continue
                property_hits[key].append(
                    {
                        'node': node,
                        'score': final_score,
                        'distance': distance,
                        'output_name': output_name,
                        'has_image': has_image,
                        'tags': tags,
                        'order': hit_order,
                    }
                )
            
            hit_order += 1
        
        def _walk(node: bpy.types.Node, output_name='', group_stack=(), path_scores=None, distance=0):
            nonlocal walk_aborted
            if node is None:
                return
            if walk_aborted:
                return
            if distance > max_walk_depth:
                return
            if path_scores is None:
                path_scores = zero_scores
            
            output_norm = _norm(output_name)

            node_output_key = (id(node), output_norm)
            visits = node_output_visits.get(node_output_key, 0)
            if visits >= max_node_output_visits:
                return
            node_output_visits[node_output_key] = visits + 1

            # Keep only immediate group context to avoid runaway state growth in cyclic
            # group-input/group-output graphs while preserving local traversal behavior.
            context_group = id(group_stack[-1]) if group_stack else 0
            guard_key = (id(node), output_norm, context_group)
            if guard_key in traversal_guard:
                return
            if len(traversal_guard) >= max_walk_visits:
                walk_aborted = True
                return
            traversal_guard.add(guard_key)
            
            current_scores = _merge_scores(path_scores, _scores_from_node(node))
            _register_shader(node, current_scores, distance, group_stack)
            
            if node.type == 'TEX_IMAGE':
                _register_image(node, current_scores, output_name, distance)
            
            if node.type == 'GROUP_INPUT':
                if group_stack:
                    parent_group = group_stack[-1]
                    parent_inputs = []
                    if output_norm:
                        for parent_input in parent_group.inputs:
                            if _norm(parent_input.name) == output_norm:
                                parent_inputs.append(parent_input)
                    if not parent_inputs and output_norm:
                        output_tokens = set(output_norm.split())
                        for parent_input in parent_group.inputs:
                            parent_tokens = set(_norm(parent_input.name).split())
                            if output_tokens and output_tokens.intersection(parent_tokens):
                                parent_inputs.append(parent_input)
                    if not parent_inputs:
                        linked_inputs = [parent_input for parent_input in parent_group.inputs if parent_input.links]
                        if not output_norm:
                            parent_inputs = linked_inputs
                        elif len(linked_inputs) == 1:
                            parent_inputs = linked_inputs
                        else:
                            return
                    
                    for parent_input in parent_inputs:
                        edge_scores = _scores_from_input(parent_group, parent_input)
                        next_scores = _merge_scores(current_scores, edge_scores)
                        for link in parent_input.links:
                            _walk(link.from_node, link.from_socket.name, group_stack[:-1], next_scores, distance + 1)
                return
            
            if node.type == 'GROUP' and node.node_tree:
                traversed_internal = False
                group_outputs = [n for n in node.node_tree.nodes if n.type == 'GROUP_OUTPUT']
                for group_output in group_outputs:
                    for group_input in group_output.inputs:
                        if output_norm and _norm(group_input.name) != output_norm:
                            continue
                        edge_scores = _scores_from_input(group_output, group_input)
                        next_scores = _merge_scores(current_scores, edge_scores)
                        for link in group_input.links:
                            traversed_internal = True
                            _walk(link.from_node, link.from_socket.name, group_stack + (node,), next_scores, distance + 1)
                if traversed_internal:
                    return
            
            for input_socket in node.inputs:
                if not input_socket.links:
                    continue
                edge_scores = _scores_from_input(node, input_socket)
                next_scores = _merge_scores(current_scores, edge_scores)
                for link in input_socket.links:
                    _walk(link.from_node, link.from_socket.name, group_stack, next_scores, distance + 1)
        
        surface_links = [(link.to_socket, link)
                         for link in self._iter_material_output_surface_links(node_tree)]
        
        for surface_input, link in surface_links:
            seed_scores = _scores_from_input(surface_input.node, surface_input)
            _walk(link.from_node, link.from_socket.name, tuple(), seed_scores, 0)

        if walk_aborted:
            utils.print_warning(
                "Adaptive shader-node mapping traversal reached safety limits and was truncated to avoid infinite recursion"
            )
        
        if not surface_links and not strict:
            for node in node_tree.nodes:
                _register_shader(node, zero_scores, 32)
                if node.type == 'TEX_IMAGE':
                    _register_image(node, zero_scores, '', 32)
        
        bsdf_node = None
        bsdf_stack = ()
        if shader_hits:
            best_shader = sorted(
                shader_hits.values(),
                key=lambda hit: (-hit['score'], hit['distance'], hit['node'].name),
            )[0]
            bsdf_node = best_shader['node']
            bsdf_stack = best_shader['group_stack']
        elif not strict:
            bsdf_node = utils.get_blender_shader(node_tree)
        
        mapping_root = bsdf_node
        if mapping_root is None and surface_links:
            mapping_root = surface_links[0][1].from_node
        if mapping_root:
            maps['mapping_root'] = mapping_root
            maps['bsdf'] = bsdf_node if bsdf_node else mapping_root
        elif bsdf_node:
            maps['bsdf'] = bsdf_node
        
        def _pick_best(prop_name: str, minimum_score: float):
            hits = property_hits[prop_name]
            if not hits:
                return None, None
            ranked = sorted(
                hits,
                key=lambda hit: (-hit['score'], -int(hit['has_image']), hit['distance'], hit['order']),
            )
            
            preferred_tags_by_property = {
                'diffuse': {'al', 'albedo', 'diffuse', 'basecolor', 'base', 'bc'},
                'specular': {'sp', 'spec', 'specular', 'rough', 'metal', 'gloss', 'orm', 'rma', 'mra', 'pm'},
                'normal': {'nm', 'normal', 'nrm', 'norm', 'bump', 'height'},
                'self_illum': {'em', 'emissive', 'emission', 'selfillum', 'illum', 'glow', 'si'},
                'alpha': {'alpha', 'opacity', 'mask', 'cutout', 'transparency', 'trans'},
            }
            avoid_tags_by_property = {
                'diffuse': {'pm', 'sp', 'nm', 'em'},
            }
            
            preferred_tags = preferred_tags_by_property.get(prop_name, set())
            avoid_tags = avoid_tags_by_property.get(prop_name, set())
            
            preferred_hits = [hit for hit in ranked if preferred_tags.intersection(hit.get('tags', set()))]
            if preferred_hits:
                ranked = preferred_hits
            
            if avoid_tags:
                non_avoided_hits = [hit for hit in ranked if not avoid_tags.intersection(hit.get('tags', set()))]
                if non_avoided_hits:
                    ranked = non_avoided_hits
            
            for hit in ranked:
                if hit['score'] >= minimum_score:
                    return hit['node'], hit
            if strict:
                return None, None
            return ranked[0]['node'], ranked[0]
        
        thresholds = {
            'diffuse': 2.0,
            'specular': 3.5,
            'normal': 4.0,
            'self_illum': 4.0,
            'alpha': 3.0,
        }
        chosen_hits = {}
        for key in property_keys:
            node, hit = _pick_best(key, thresholds[key])
            if node:
                maps[key] = node
                chosen_hits[key] = hit
        
        # Direct-input fallback when the heuristic pass couldn't resolve an expected slot.
        fallback_shader = bsdf_node if bsdf_node else maps.get('mapping_root')
        if fallback_shader:
            fallback_inputs = {
                'diffuse': 'base color',
                'specular': 'specular ior level',
                'normal': 'normal',
                'self_illum': 'emission color',
                'alpha': 'alpha',
            }
            for key, input_name in fallback_inputs.items():
                if key in maps:
                    continue
                node = utils.find_linked_node(fallback_shader, input_name, 'TEX_IMAGE')
                if node:
                    maps[key] = node
        
        diffuse_hit = chosen_hits.get('diffuse')
        spec_hit = chosen_hits.get('specular')
        if diffuse_hit and spec_hit and spec_hit['node'] == diffuse_hit['node'] and spec_hit['output_name'] == 'alpha':
            maps['specular_from_diffuse_alpha'] = True
        
        self_illum_hit = chosen_hits.get('self_illum')
        if diffuse_hit and self_illum_hit and self_illum_hit['node'] == diffuse_hit['node'] and self_illum_hit['output_name'] == 'alpha':
            maps['self_illum_from_diffuse_alpha'] = True
        
        if bsdf_node:
            emission_input = bsdf_node.inputs.get('Strength' if bsdf_node.type == 'EMISSION' else 'Emission Strength')
            if emission_input is None:
                for input_socket in bsdf_node.inputs:
                    if _norm(input_socket.name) == 'emission strength':
                        emission_input = input_socket
                        break
            if emission_input:
                try:
                    maps['emission_strength'] = float(constant_input(emission_input, 1.0, bsdf_stack))
                except (TypeError, ValueError):
                    pass
            color_socket = bsdf_node.inputs.get('Color' if bsdf_node.type == 'EMISSION' else 'Emission Color')
            emission_color = constant_input(color_socket, (0., 0., 0., 1.), bsdf_stack)
            if isinstance(emission_color, (int, float)):
                emission_color = (emission_color,) * 3
            maps['emission_color'] = tuple(emission_color[:3])
            maps['opacity'] = float(constant_input(bsdf_node.inputs.get('Alpha'), 1.0, bsdf_stack))
            if maps.get('emission_strength', 0) <= 0:
                maps.pop('self_illum', None)
                maps.pop('self_illum_from_diffuse_alpha', None)
        if chosen_hits.get('alpha'):
            maps['alpha_channel'] = chosen_hits['alpha']['output_name']
        
        if maps.get('diffuse') is None:
            if bsdf_node:
                socket = bsdf_node.inputs.get('Base Color') or bsdf_node.inputs.get('Color')
                albedo_tint = constant_input(socket, group_stack=bsdf_stack)
                if isinstance(albedo_tint, (float, int)):
                    albedo_tint = (albedo_tint,) * 3
                if albedo_tint:
                    maps['albedo_tint'] = tuple(albedo_tint[:3])
            if maps.get('albedo_tint') is None:
                albedo_tint = utils.get_material_albedo(blender_material)
                if albedo_tint:
                    maps['albedo_tint'] = albedo_tint
        
        return maps
        
    def _alpha_type_from_blender_material(self):
        if self.blender_material.surface_render_method == 'DITHERED':
                return ''
            
        return 'blend'
            
    def _build_basic(self, map: dict):
        from .shader_basic import write_shader
        write_shader(self, map)

    def _setup_parameter(self, source, parameter_name, parameter_type):
        element = self._Element_from_field_value(self.block_parameters, 'parameter name', parameter_name)
        if element is None:
            element = self.block_parameters.AddElement()
            element.SelectField('parameter name').SetStringData(parameter_name)
        element.SelectField('parameter type').SetValue(parameter_type)
        match parameter_type:
            case 'bitmap':
                from ..tools.texture_source import is_camera
                if self.game not in {'halo1', 'halo2'} and is_camera(source):
                    # A runtime feed needs no source bitmap. Keep any existing
                    # bitmap reference as a fallback without exporting previews.
                    if not hasattr(self, '_camera_node_parameters'):
                        self._camera_node_parameters = set()
                    self._camera_node_parameters.add(parameter_name)
                    return element
                if isinstance(source, bpy.types.Node) and source.get('h3_transform_only') and source.image is None:
                    # ODST window_room uses this bitmap parameter's transform,
                    # even when its bitmap reference is intentionally empty.
                    return element
                bitmap_path = str(source) if isinstance(source, (str, Path)) else self._get_bitmap_path(source)
                if bitmap_path:
                    element.SelectField('bitmap flags').Data = 1
                    if self.game in {'halo3', 'halo3odst', 'reach'} and getattr(source, 'type', '') == 'TEX_IMAGE':
                        _write_sampler_address(element, source)
                    filter_mode = source.get('foundry_bitmap_filter', 6) if isinstance(source, bpy.types.Node) else 6
                    element.SelectField('bitmap filter mode').Data = filter_mode
                    element.SelectField('bitmap').Path = self._TagPath_from_string(bitmap_path)
                else:
                    element.SelectField('bitmap').Path = None
                    return 
                    
            case 'real':
                # Render-method reals are authored by their value function.
                # A nonzero legacy scalar can trigger Reach's old roughness
                # migration as well, which asserts when that function exists.
                # H4 materials still use their scalar field as a default.
                element.SelectField('real').SetStringData(str(source if self.corinth else 0))
            case 'int' | 'bool':
                if not isinstance(source, dict):
                    element.SelectField('int\\bool').SetStringData(str(source))
                
        return element
    
    def _get_bitmap_path(self, node):
        if not hasattr(node, 'image'):
            return
        image = node.image
        if not image:
            return
        image = bitmap_export_image(image)
        if sequence := matching_sequence_bitmap(image):
            return sequence
        bitmap_cache = getattr(self, 'bitmap_cache', None)
        if bitmap_cache is not None and image in bitmap_cache:
            return bitmap_cache[image]

        update_bitmaps = getattr(self, 'update_bitmaps', None)
        existing_bitmap = None
        if update_bitmaps is not None or not bitmap_needs_rebuild(image):
            if image.nwo.filepath:
                candidate = Path(image.nwo.filepath).with_suffix('.bitmap')
                if Path(self.tags_dir, candidate).is_file():
                    existing_bitmap = str(candidate)
            if existing_bitmap is None and image.filepath:
                source = Path(image.filepath_from_user())
                if source.is_relative_to(self.data_dir) and source.is_file():
                    candidate = source.relative_to(self.data_dir).with_suffix('.bitmap')
                    if Path(self.tags_dir, candidate).is_file():
                        existing_bitmap = str(candidate)

        if existing_bitmap and (not update_bitmaps or not image.nwo.export):
            return existing_bitmap

        bitmap = export_bitmap(image, import_batch=getattr(self, 'bitmap_import_batch', None))
        if bitmap and Path(self.tags_dir, bitmap).is_file():
            if bitmap_cache is not None:
                bitmap_cache[image] = bitmap
            return bitmap
        return existing_bitmap
    
    def _function_parameters_from_node(self, source, parameter_type):
        mapping = {}
        match parameter_type:
            case 'bitmap':
                mapping = {AnimatedParameterType.SCALE_UNIFORM: 1., AnimatedParameterType.SCALE_X: 1.,
                           AnimatedParameterType.SCALE_Y: 1., AnimatedParameterType.TRANSLATION_X: 0.,
                           AnimatedParameterType.TRANSLATION_Y: 0.}
                if isinstance(source, bpy.types.Node):
                    if (self.game in {'halo3', 'halo3odst', 'reach'} and source.type == 'TEX_IMAGE'
                            and self.blender_material.get('foundry_material_target_game') == self.game):
                        rotation = _converted_rotation(source)
                        if rotation is not None:
                            mapping.update(rotation)
                            return mapping
                        matrix = _converted_uv_transform(source)
                        if matrix is not None:
                            mapping[AnimatedParameterType.SCALE_X] = float(matrix[0, 0])
                            mapping[AnimatedParameterType.SCALE_Y] = float(matrix[1, 1])
                            mapping[AnimatedParameterType.TRANSLATION_X] = float(matrix[0, 2])
                            # Halo measures V from the top of the texture.
                            mapping[AnimatedParameterType.TRANSLATION_Y] = float(1 - matrix[1, 1] - matrix[1, 2])
                            return mapping
                    if self.group_node is None:
                        return mapping
                    # Parallax offsets are evaluated by the engine. Following the shared
                    # preview group can pick up a sibling detail or height map's scale.
                    from .bitmap_sequence_preview import authored_vector
                    vector = authored_vector(source) if source.inputs.get('Vector') else None
                    if (source.type == 'TEX_ENVIRONMENT' and self.game in {'halo3', 'halo3odst', 'reach'}
                            and self.blender_material.get('foundry_material_source_game') == 'halo2'
                            and vector and vector.is_linked and vector.links[0].from_node.type == 'TEX_COORD'
                            and vector.links[0].from_socket.name == 'Reflection'):
                        # The converted cube uses the reflection vector directly.
                        # A graph-wide search can pick a sibling mask's UV scale.
                        return mapping
                    if vector and vector.is_linked and vector.links[0].from_node.get('h3_parallax_vector'):
                        return mapping
                    scale_node, is_texture_tiling = utils.find_mapping_node(source, self.group_node)
                    if source.get('h3_sampling_offset'):
                        from .halo3_sampling import authored_mapping
                        original_mapping = authored_mapping(source)
                        if original_mapping is not None:
                            scale_node, is_texture_tiling = original_mapping, True
                    if not scale_node: return mapping
                    if is_texture_tiling:
                        tiling_inputs = (
                            (AnimatedParameterType.TRANSLATION_X, 'Translate X'),
                            (AnimatedParameterType.TRANSLATION_Y, 'Translate Y'),
                            (AnimatedParameterType.SCALE_UNIFORM, 'Scale Multiplier'),
                            (AnimatedParameterType.SCALE_X, 'Scale X'),
                            (AnimatedParameterType.SCALE_Y, 'Scale Y'),
                        )
                        for animated_type, input_name in tiling_inputs:
                            input_socket = scale_node.inputs.get(input_name)
                            if input_socket is not None and not input_socket.is_linked:
                                mapping[animated_type] = input_socket.default_value
                            elif input_socket is not None:
                                function = _linked_render_function(input_socket)
                                if function is not None and self.game in {'halo3', 'halo3odst', 'reach'}:
                                    mapping[animated_type] = function
                                else:
                                    mapping.pop(animated_type, None)
                    elif scale_node.type == 'MAPPING':
                        mapping[AnimatedParameterType.SCALE_X] = scale_node.inputs['Scale'].default_value.x
                        mapping[AnimatedParameterType.SCALE_Y] = scale_node.inputs['Scale'].default_value.y
                        mapping[AnimatedParameterType.TRANSLATION_X] = scale_node.inputs['Location'].default_value.x
                        mapping[AnimatedParameterType.TRANSLATION_Y] = scale_node.inputs['Location'].default_value.y
            case 'real' | 'int' | 'bool':
                mapping[AnimatedParameterType.VALUE] = source
            case 'color':
                mapping[AnimatedParameterType.COLOR] = source
            case 'alpha':
                mapping[AnimatedParameterType.ALPHA] = source
                
        return mapping

    def _animated_parameter_enum_value(self, block, parameter_type):
        if isinstance(parameter_type, AnimatedParameterType):
            return parameter_type.value
        if isinstance(parameter_type, int):
            return parameter_type
        return self._EnumIntValue(block, 'type', parameter_type)

    def _animated_parameter_value_is_default(self, parameter_type, value) -> bool:
        if parameter_type in {AnimatedParameterType.SCALE_UNIFORM, AnimatedParameterType.SCALE_X, AnimatedParameterType.SCALE_Y, self.scale_u, self.scale_v}:
            return value == 1
        if parameter_type in {AnimatedParameterType.TRANSLATION_X, AnimatedParameterType.TRANSLATION_Y, self.translation_u, self.translation_v}:
            return value == 0
        # Only identity texture transforms can omit their functions. Scalar
        # overrides still require a value function, including constants 0 and 1.
        return False

    def _set_animated_parameter_type(self, element, parameter_type):
        type_field = element.SelectField('type')
        if isinstance(parameter_type, AnimatedParameterType):
            type_field.Value = parameter_type.value
        elif isinstance(parameter_type, int):
            type_field.Value = parameter_type
        else:
            type_field.SetValue(parameter_type)
            
    def _setup_function_parameters(self, source: tuple[float] | bpy.types.Node,
                                   element: NativeTagStruct, parameter_type: str):
        block_animated_parameters = element.SelectField(self.function_parameters)
        mapping = self._function_parameters_from_node(source, parameter_type)
        for k, v in mapping.items():
            new = False
            enum_index = self._animated_parameter_enum_value(block_animated_parameters, k)
            if enum_index is None:
                sub_element = None
            else:
                sub_element = self._Element_from_field_value(block_animated_parameters, 'type', enum_index)
                if sub_element and self._animated_parameter_value_is_default(k, v):
                    block_animated_parameters.RemoveElement(sub_element.ElementIndex)
                    continue

            if sub_element is None:
                if self._animated_parameter_value_is_default(k, v): continue
                new = True
                sub_element = block_animated_parameters.AddElement()
                self._set_animated_parameter_type(sub_element, k)

            field_animation_function = sub_element.SelectField(self.animated_function)
            value = field_animation_function.Value
            if isinstance(v, dict):
                # A newly created destination has no authored function to retain.
                # Preserve existing native tag edits on same-game round trips.
                if new or self.blender_material.get('foundry_material_target_game') == self.game:
                    sub_element.SelectField('input name').Data = v['input']
                    sub_element.SelectField('range name').Data = v['range']
                    sub_element.SelectField('time period').Data = v['period']
                    value.data_field.set(bytes.fromhex(v['mapping']))
                continue
            if k in {'color', AnimatedParameterType.COLOR}:
                if new:
                    value.ColorGraphType = self._FunctionEditorColorGraphType(2) # Sets 2-color
                new_color = self._GameColor_from_RGB(*v)
                value.SetColor(0, new_color)
                value.SetColor(1, new_color)
            else:
                value.ClampRangeMin = v
            if new:
                value.MasterType = self._FunctionEditorMasterType(0) # basic type
                
        return mapping
    
    def _source_from_input_and_parameter_type(self, input, parameter_type, source_node=None):
        if source_node is None:
            source_node = self.group_node
        input_name = input.name.lower()
        # Socket defaults are not evaluations of linked functions. Preserve the
        # authored tag animation instead of overwriting it with that default.
        if parameter_type != 'bitmap' and input.is_linked:
            if self.game in {'halo3', 'halo3odst', 'reach'}:
                function = _linked_render_function(input)
                if function is not None:
                    return function
            linked = input.links[0].from_node
            if linked.type == 'GROUP' and linked.node_tree.get('foundry_shader_function'):
                return None
        match parameter_type:
            case 'bitmap':
                from .detail_mip_fade import original_texture
                original = original_texture(input)
                if original is not None:
                    return original
                if source_node.get('h3_dependent_textures'):
                    from .halo3_odst_io import source_texture
                    original = source_texture(source_node, input)
                    if original is not None:
                        return original
                if input_name == 'detail_map.rgb' and source_node.get('h3_cortana_detail_texture'):
                    from .halo3_specialized_io import source_detail_texture
                    original = source_detail_texture(source_node)
                    if original is not None:
                        return original
                # A cubemap's vector graph can contain bump Image Textures.
                # The directly sampled image takes precedence over those UV
                # dependencies, including when connected through reroutes.
                sample = input.links[0].from_node if input.is_linked else None
                while sample is not None and sample.type == 'REROUTE':
                    sample = sample.inputs[0].links[0].from_node if sample.inputs[0].is_linked else None
                if sample is not None and sample.type in {'TEX_IMAGE', 'TEX_ENVIRONMENT'}:
                    return sample
                linked = utils.find_linked_node(source_node, input_name, 'TEX_IMAGE')
                if linked is None:
                    linked = utils.find_linked_node(source_node, input_name, 'TEX_ENVIRONMENT')
                return linked
            case 'real':
                value = constant_input(input)
                return float(value) if value is not None else None
            case 'int':
                value = constant_input(input)
                return int(value) if value is not None else None
            case 'bool':
                value = constant_input(input)
                return int(bool(value)) if value is not None else None
            case 'color':
                value = constant_input(input)
                if isinstance(value, (int, float)):
                    return (value,) * 3
                return tuple(value[:3]) if value is not None else None
            
            
    # READING
    def to_nodes(self, blender_material, always_extract_bitmaps=False, generated_uvs=False,
                 decal_bitmap_index=None, *, layout=True):
        self.always_extract_bitmaps = always_extract_bitmaps
        self.game_functions = set()
        self.object_functions = set()
        self.sequence_drivers = {}
        self.has_rotating_bitmaps = False
        self.generated_uvs = generated_uvs
        read_shader_materials(self, blender_material)
        self.decal_bitmap_index = (blender_material.get('halo1_decal_bitmap_index', 0)
                                   if decal_bitmap_index is None else decal_bitmap_index)
        if self.game == 'halo1':
            self._to_nodes_halo1(blender_material)
            self._setup_halo1_numeric_counter(blender_material)
            self._import_classic_emission(blender_material)
            utils.update_foundry_material(blender_material, self.game, arrange_nodes=False)
            if layout:
                layout_nodes(blender_material.node_tree)
            return
        if self.game == 'halo2':
            self._to_nodes_halo2(blender_material)
            self._import_classic_emission(blender_material)
            from ..rendering.halo2_preview import finish_material_import, import_resource
            utils.update_foundry_material(blender_material, self.game, arrange_nodes=False,
                                          group_override=import_resource('shared_nodes', 'Foundry Node'))
            finish_material_import(blender_material)
            if layout:
                layout_nodes(blender_material.node_tree)
            return
        from .texture_camera import texture_camera_parameters
        feed_parameters = texture_camera_parameters(self)
        self._camera_import_parameters = set(feed_parameters)
        blender_material.nwo.use_texture_camera = bool(feed_parameters)
        if feed_parameters:
            blender_material.nwo.texture_camera_parameter = ', '.join(feed_parameters)
        is_material = self.system_path.suffix.casefold() == '.material'
        definition = self.reference_material_shader if is_material else self.definition
        definition_path = definition.Path if definition is not None else None
        if definition_path and not self.path_exists(definition_path):
            utils.print_warning(
                f'{self.path}: missing shader definition {definition_path.RelativePathWithExtension}. '
                'Building a preview from the parameters stored on the tag.')
            definition_path = None
        self._get_info(definition_path)
        from .halo3_shader_io import render_method_family
        family = render_method_family(self)
        has_group = self.group_supported and definition_path is not None and (
            is_material or not self.corinth and (
                self.game not in {'halo3', 'halo3odst'} or family in self.h3_group_families
            )
        )
        if has_group:
            if self.game in {'halo3', 'halo3odst'}:
                from .halo3_shader_io import to_nodes
                to_nodes(self, blender_material)
            elif self.game == 'reach':
                from .reach_shader_io import to_nodes
                to_nodes(self, blender_material)
            else:
                self._to_nodes_group(blender_material)
        else:
            self._to_nodes_bsdf(blender_material)

        from ..tools.texture_source import migrate_material
        migrate_material(blender_material)
        
        if is_material:
            from ..tools.wrinkle_tension import setup_material_users
            setup_material_users(blender_material)

        if not is_material:
            flags = self._native_root.SelectField("Struct:render_method[0]/WordFlags:shader flags")
            if flags is not None and flags.TestBit("only render for shields"):
                utils.material_add_shield(blender_material, arrange_nodes=False)

        utils.update_foundry_material(blender_material, self.game, arrange_nodes=False)
        if layout:
            layout_nodes(blender_material.node_tree)

    def _import_classic_emission(self, blender_material: bpy.types.Material):
        """Apply tag emission after building the classic shader's surface nodes."""
        if not utils.get_prefs().import_classic_shader_emission:
            return
        from .halo1_emissive import HALO1_EMISSIVE_SHADER_EXTENSIONS, apply_material_emissive, read_material_emissive

        extensions = HALO1_EMISSIVE_SHADER_EXTENSIONS if self.game == 'halo1' else {'.shader'}
        if self.system_path.suffix.casefold() not in extensions:
            return
        power, color, half_life = read_material_emissive(self.system_path, self.tags_dir, self.game, include_half_life=True)
        if half_life:
            from .. import import_transform
            half_life = import_transform.distance(half_life)
        if apply_material_emissive(blender_material, power, color, half_life) is None:
            return
        if self.game != 'halo1' or H1_WRITE_RADIOSITY_TO_NODES:
            utils.update_classic_emissive_material(blender_material, self.game, arrange_nodes=False)

    def _setup_sequence_driver(self, tree, image_node, sequence_length, function=None):
        from .function_driver import object_function_expression, set_scalar_driver_expression
        if sequence_length <= 1 or image_node.image is None or image_node.image.source != 'SEQUENCE':
            return
        # Eevee versions with a per-image GPU cache cannot display independent
        # ImageUser frames from the same image (e.g. ammo ones and tens).
        if image_node.image.users > 1:
            image_node.image = image_node.image.copy()
        user = image_node.image_user
        user.frame_duration = sequence_length
        user.frame_start = 1
        user.use_auto_refresh = True
        user.use_cyclic = False
        curve = user.driver_add('frame_offset')
        driver = curve.driver
        driver.type = 'SCRIPTED'
        while driver.variables:
            driver.variables.remove(driver.variables[0])
        if function is None:
            if self.game == 'halo1':
                variables = {'v0': FORCED_SHADER_PERMUTATION}
                index = f'min(max(floor(v0),0),{sequence_length-1})'
            else:
                variables = {'v0': 'variant'}
                index = f'floor(min(max(v0,0),1)*{sequence_length-1}+0.500001)'
        else:
            # Authored bitmap-index functions output zero-based frame numbers,
            # e.g. the weapon digit mapping scales a 0..0.9 input by ten.
            scene = bpy.context.scene
            value, variables, _ = object_function_expression(function, scene.render.fps / scene.render.fps_base)
            index = f'floor(min(max({value},0),{sequence_length-1})+0.000001)'
        for token, name in variables.items():
            var = driver.variables.new()
            var.name = token
            var.type = 'SINGLE_PROP'
            var.targets[0].data_path = f'["{bpy.utils.escape_identifier(name)}"]'
            (self.game_functions if name in game_functions else self.object_functions).add(name)
            self.sequence_drivers.setdefault((name, tree), []).append((driver, sequence_length))
        # Blender clamps the scene frame to 0..duration BEFORE applying the
        # offset. Cancel that clamped contribution, including past the sequence.
        expression = f'{index}+1-min(max(floor(frame),0),{sequence_length})'
        set_scalar_driver_expression(tree, curve, expression)

    def _setup_halo1_numeric_counter(self, material):
        from .function_driver import Halo1NumericCounter
        if self.system_path.suffix not in {'.shader_transparent_chicago',
                '.shader_transparent_chicago_extended', '.shader_transparent_generic'}:
            return
        root = self.tag.root()
        field = root.field('properties')
        properties = field.as_struct() if field is not None else None
        if properties is None or not self.required_field(properties, 'flags').get_flag('numeric'):
            return
        limit = int(self.value(properties, 'numeric counter limit'))
        permutation = max(0, int(material.get('halo1_shader_permutation', 0)))
        function = Halo1NumericCounter(limit, permutation)
        for node in material.node_tree.nodes:
            if node.type in {'TEX_IMAGE', 'TEX_ENVIRONMENT'}:
                self._setup_sequence_driver(material.node_tree, node,
                                            node.image_user.frame_duration, function)

    def _halo2_parameter_function(self, element, kind):
        from .metadata import enum_index
        types = ('bitmap scale uniform', 'bitmap scale x', 'bitmap scale y', 'bitmap scale z',
                 'bitmap translation x', 'bitmap translation y', 'bitmap translation z', 'bitmap rotation angle',
                 'bitmap rotation axis x', 'bitmap rotation axis y', 'bitmap rotation axis z',
                 'value', 'color', 'bitmap index')
        for animation in self.block(element, 'animation properties'):
            if enum_index(self.value(animation, 'type'), types) != types.index(kind):
                continue
            function = Function()
            try:
                function._read_native_mapping(self, animation, 'function')
            except ValueError as exc:
                utils.print_warning(f'Halo 2 {self.value(element, "name")} {kind}: {exc}; using the static preview value and preserving the original function')
                return None
            function.input = self.value(animation, 'input name')
            function.uses_input = bool(function.input)
            function.input = function.input or 'one'
            function.range = self.value(animation, 'range name')
            function.time_period = float(self.value(animation, 'time period'))
            if kind == 'color':
                from .halo2_shader_io import color_animation_source
                function.h2_color_animation = color_animation_source(animation, self.value(element, 'name'))
            return function

    def _to_nodes_halo1_group(self, blender_material: bpy.types.Material, shader_type: str):
        """Populate the Halo 1 resource groups from their classic tag layouts."""
        group_tree = utils.add_node_from_resources('h1_nodes', f'foundry_h1.{shader_type}')
        if group_tree is None:
            utils.print_warning(f'Missing Halo 1 node group for {shader_type}; using basic material')
            return False

        blender_material.use_nodes = True
        tree = blender_material.node_tree
        nodes = tree.nodes
        nodes.clear()
        output = nodes.new('ShaderNodeOutputMaterial')
        output.location = (400, 0)
        group = nodes.new('ShaderNodeGroup')
        group.node_tree = group_tree
        group.location = (0, 0)
        tree.links.new(group.outputs['Shader'], output.inputs['Surface'])
        root = self.tag.root()

        def child(struct, name):
            return self.required_field(struct, name).as_struct()

        def copy_value(struct, field_name, socket_name=None):
            value = self.value(struct, field_name)
            if hasattr(value, 'red'):
                value = (value.red, value.green, value.blue, 1.0)
            group.inputs[socket_name or field_name.title()].default_value = value

        def enum_name(struct, name):
            return self.required_field(struct, name).options().current_name

        def copy_menu(struct, field_name, socket_name=None):
            # The resource menus use Guerilla's display spelling rather than
            # the normalized names in the native tag schemas.
            value = enum_name(struct, field_name)
            socket = group.inputs[socket_name or field_name.title()]
            if socket.type == 'INT':
                socket.default_value = list(self.required_field(struct, field_name).options().names).index(value)
                return
            value = value.replace('double biased', 'double/biased')
            value = value.replace('self illumination', 'self-illumination')
            value = value.replace('change color', 'change-color')
            value = value.replace('auxiliary mask', 'multipurpose map alpha')
            socket.default_value = value

        def scale(struct, name):
            return float(self.value(struct, name)) or 1.0

        texcoord = None

        def bitmap(struct, name, socket_name=None, *, non_color=False,
                   tiling=(1.0, 1.0), reflection=False):
            nonlocal texcoord
            reference = TagDocument.reference(self, struct, name)
            if reference is None or not reference.RelativePath:
                return None
            result = bitmap_to_image(reference.Filename, self.always_extract_bitmaps)
            if result.image is None:
                return None
            image_node = nodes.new('ShaderNodeTexEnvironment' if result.cubemap
                                   else 'ShaderNodeTexImage')
            image_node.location = (-400, -240 * sum(
                n.type in {'TEX_IMAGE', 'TEX_ENVIRONMENT'} for n in nodes))
            image_node.image = result.image
            self._setup_sequence_driver(tree, image_node, result.sequence_length)
            if non_color:
                image_node.image = bitmap_as_data(image_node.image)
            socket_name = socket_name or name.title()
            tree.links.new(image_node.outputs['Color'], group.inputs[socket_name])
            alpha_input = group.inputs.get(socket_name + ' Alpha')
            alpha_output = image_node.outputs.get('Alpha')
            if alpha_input is not None and alpha_output is not None:
                tree.links.new(alpha_output, alpha_input)

            if texcoord is None:
                texcoord = nodes.new('ShaderNodeTexCoord')
                texcoord.location = (-1000, 0)
            vector = texcoord.outputs['Reflection' if reflection else
                                      'Generated' if self.generated_uvs else 'UV']
            if reflection and shader_type == 'shader_environment':
                # A separate direction group avoids a shader graph cycle:
                # environment color is an input of the main surface group.
                direction_tree = (None if group.node_tree.get('h1_minimal_revision') else utils.add_node_from_resources(
                    'h1_nodes', 'foundry_h1.environment_reflection_vector'))
                if group.node_tree.get('h1_minimal_revision'):
                    # Inline direction nodes avoid adding vector outputs or
                    # generic helper sockets to the resource interface.
                    def control(name):
                        target = group.inputs[name]
                        if target.is_linked:
                            return target.links[0].from_socket
                        value = nodes.new('ShaderNodeValue')
                        value.label = 'Halo ' + name
                        value['h1_tag_control_for'] = name
                        value.outputs[0].default_value = float(target.default_value)
                        value.location = (-950, image_node.location.y + 380 - 150 * sum(
                            n.type == 'VALUE' and n.get('h1_tag_control_for') is not None for n in nodes))
                        tree.links.new(value.outputs[0], target)
                        return value.outputs[0]

                    direction_math = []
                    def math_node(label, operation, a, b):
                        node = nodes.new('ShaderNodeMath'); node.label = label; node.operation = operation
                        direction_math.append(node)
                        for index, value in enumerate((a, b)):
                            if isinstance(value, bpy.types.NodeSocket):
                                tree.links.new(value, node.inputs[index])
                            else:
                                node.inputs[index].default_value = value
                        return node.outputs[0]

                    strength = control('Bump Strength')
                    mask = control('Bump Map Is Specular Mask')
                    mode = control('Reflection Type')
                    geometry = nodes.new('ShaderNodeNewGeometry')
                    normal = nodes.new('ShaderNodeNormalMap'); normal.space = 'TANGENT'; normal.convention = 'DIRECTX'
                    normal.label = 'Halo cubemap normal (DirectX)'
                    bump_input = group.inputs['Bump Map']
                    if bump_input.is_linked:
                        tree.links.new(bump_input.links[0].from_socket, normal.inputs['Color'])
                    else:
                        normal.inputs['Color'].default_value = bump_input.default_value
                    enabled = math_node('Bump is a normal', 'SUBTRACT', 1, mask)
                    flat = math_node('Flat cubemap mode', 'COMPARE', mode, 1)
                    bumped = math_node('Bumped cubemap mode', 'SUBTRACT', 1, flat)
                    enabled = math_node('Reflection normal enabled', 'MULTIPLY', enabled, bumped)
                    amount = math_node('Reflection normal strength', 'MULTIPLY', strength, enabled)
                    tree.links.new(amount, normal.inputs['Strength'])
                    incoming = nodes.new('ShaderNodeVectorMath'); incoming.operation = 'MULTIPLY'
                    incoming.inputs[1].default_value = (-1, -1, -1)
                    tree.links.new(geometry.outputs['Incoming'], incoming.inputs[0])
                    reflect = nodes.new('ShaderNodeVectorMath'); reflect.operation = 'REFLECT'
                    reflect.label = 'Halo reflection direction'
                    tree.links.new(incoming.outputs[0], reflect.inputs[0]); tree.links.new(normal.outputs[0], reflect.inputs[1])
                    vector = reflect.outputs[0]
                    # New outer nodes occupy their own strip, leaving bitmap positions intact.
                    direction_nodes = [geometry, normal, incoming, reflect, *direction_math]
                    for index, direction_node in enumerate(dict.fromkeys(direction_nodes)):
                        direction_node.location = (-1450 + (index % 4) * 190, image_node.location.y - 350 - (index // 4) * 220)
                if direction_tree is not None:
                    direction = nodes.new('ShaderNodeGroup')
                    direction.node_tree = direction_tree
                    direction.label = 'Halo reflection direction'
                    direction.location = (-700, image_node.location.y)
                    for name in ('Bump Map', 'Bump Strength',
                                 'Bump Map Is Specular Mask', 'Reflection Type'):
                        source = group.inputs.get(name)
                        if source is None:
                            continue
                        if source.is_linked:
                            tree.links.new(source.links[0].from_socket,
                                           direction.inputs[name])
                        else:
                            direction.inputs[name].default_value = source.default_value
                    # Make this helper the common control source. Editing its
                    # normal/mode inputs updates both the lookup and surface;
                    # copying defaults alone would leave the lookup stale.
                    for name in ('Bump Map', 'Bump Strength',
                                 'Bump Map Is Specular Mask', 'Reflection Type'):
                        target = group.inputs.get(name)
                        if target is not None:
                            tree.links.new(direction.outputs[name], target)
                    vector = direction.outputs['Reflection Vector']
            if not reflection and tiling != (1.0, 1.0):
                mapping = nodes.new('ShaderNodeMapping')
                mapping.location = (-700, image_node.location.y)
                mapping.inputs['Scale'].default_value = (*tiling, 1.0)
                tree.links.new(vector, mapping.inputs['Vector'])
                vector = mapping.outputs['Vector']
            tree.links.new(vector, image_node.inputs['Vector'])
            return image_node

        properties = child(root, 'properties')
        flags = self.required_field(properties, 'flags')
        illumination = child(root, 'self-illumination')
        reflection = child(root, 'reflection')
        blender_material.surface_render_method = 'DITHERED'

        if shader_type == 'shader_model':
            def model_input(name, value):
                socket = group.inputs.get(name)
                if socket is not None:
                    socket.default_value = value

            for flag, socket in (
                    ('detail after reflection', 'Detail After Reflections'),
                    ('two sided', 'Two-Sided'),
                    ('not alpha tested', 'Not Alpha-Tested'),
                    ('alpha blended decal', 'Alpha-Blended Decal'),
                    ('use xbox multipurpose channel order',
                     'Multipurpose Map Uses OG Xbox Channel Order')):
                group.inputs[socket].default_value = flags.get_flag(flag)
            model_input('True Atmospheric Fog', flags.get_flag('true atmospheric fog'))
            model_input('Disable Two-Sided Culling', flags.get_flag('disable two sided culling'))
            if flags.get_flag('alpha blended decal'):
                blender_material.surface_render_method = 'BLENDED'

            change = child(root, 'change color')
            attribute_name = {'a': 'Primary Color', 'b': 'Secondary Color',
                              'c': 'Tertiary Color', 'd': 'Quaternary Color'}.get(
                                  enum_name(change, 'change color source'))
            if attribute_name is not None:
                attribute = nodes.new('ShaderNodeAttribute')
                attribute.attribute_type = 'INSTANCER'
                attribute.attribute_name = attribute_name
                attribute.location = (-400, 240)
                tree.links.new(attribute.outputs['Color'], group.inputs['Primary Change Color'])

            copy_value(illumination, 'animation color lower bound')
            copy_value(illumination, 'animation color upper bound')
            group.inputs['Animation Color Bound Factor'].default_value = (
                0.0 if enum_name(illumination, 'animation function') == 'zero' else 1.0)
            if group.inputs.get('Animation Function') is not None:
                copy_menu(illumination, 'animation function', 'Animation Function')
                # The animation node group applies the zero-period fallback for preview.
                copy_value(illumination, 'animation period', 'Animation Period')
                model_input('No Random Phase', self.required_field(illumination, 'flags').get_flag('no random phase'))
                model_input('Use Animation Function', True)
                if group.inputs.get('Animation Time') is not None:
                    clock = scene_time_node(tree)
                    clock.location = (-400, 480)
                    tree.links.new(clock.outputs['Seconds'], group.inputs['Animation Time'])
            illumination_source = enum_name(illumination, 'color source')
            attribute_name = {'a': 'Primary Color', 'b': 'Secondary Color',
                              'c': 'Tertiary Color', 'd': 'Quaternary Color'}.get(illumination_source)
            model_input('Use Self-Illumination Color Source', attribute_name is not None)
            source_input = group.inputs.get('Self-Illumination Color Source')
            if source_input is not None and source_input.type == 'MENU':
                source_input.default_value = illumination_source
            elif attribute_name is not None and source_input is not None:
                attribute = nodes.new('ShaderNodeAttribute')
                attribute.attribute_type = 'INSTANCER'
                attribute.attribute_name = attribute_name
                attribute.label = 'Halo self-illumination color'
                attribute.location = (-400, 720)
                tree.links.new(attribute.outputs['Color'], group.inputs['Self-Illumination Color Source'])
            maps = child(root, 'maps')
            uv_scale = (scale(maps, 'map u scale'), scale(maps, 'map v scale'))
            bitmap(maps, 'base map', tiling=uv_scale)
            bitmap(maps, 'multipurpose map', non_color=True, tiling=uv_scale)
            copy_menu(maps, 'detail function')
            copy_menu(maps, 'detail mask')
            detail_scale = scale(maps, 'detail map scale')
            detail_v_scale = float(self.value(maps, 'detail map v scale')) or detail_scale
            detail_node = bitmap(maps, 'detail map', tiling=(uv_scale[0] * detail_scale,
                                                           uv_scale[1] * detail_v_scale))
            model_input('Use Detail Map', detail_node is not None)
            if detail_node is None:
                neutral = 1.0 if enum_name(maps, 'detail function') == 'multiply' else 0.5
                if group.node_tree.get('h1_legacy_rgb_arithmetic'):
                    neutral = neutral ** 2.2
                group.inputs['Detail Map'].default_value = (neutral, neutral, neutral, 1.0)
                group.inputs['Detail Map Alpha'].default_value = 1.0
            specular = child(reflection, 'cube map properties')
            for field in ('perpendicular brightness', 'parallel brightness',
                          'perpendicular tint color', 'parallel tint color'):
                copy_value(specular, field)
            model_input('Reflection Falloff Distance', float(self.value(reflection, 'falloff distance')))
            model_input('Reflection Cutoff Distance', float(self.value(reflection, 'cutoff distance')))
            model_input('World Units Per Blender Unit', bpy.context.scene.unit_settings.scale_length / 3.048)
            bitmap(reflection, 'cube map', 'Reflection Cube Map', reflection=True)
        else:
            group.inputs['Alpha Tested'].default_value = flags.get_flag('alpha tested')
            def environment_input(name, value):
                # Existing .blend files can still contain an older appended
                # resource group. Keep their imports usable until refreshed.
                socket = group.inputs.get(name)
                if socket is not None:
                    socket.default_value = value

            environment_input('Bump Map Is Specular Mask',
                              flags.get_flag('bump map is specular mask'))
            environment_input('Use Alternate Bump Attenuation',
                              flags.get_flag('use alternate bump attenuation'))
            copy_menu(properties, 'shader environment type', 'Blend Type')
            diffuse = child(root, 'diffuse')
            base = bitmap(diffuse, 'base map')
            if base is None:
                tint = self.value(diffuse, 'material color')
                rgb = Color((tint.red, tint.green, tint.blue)).from_srgb_to_scene_linear()
                group.inputs['Base Map'].default_value = (*rgb, 1.)
            copy_menu(diffuse, 'detail map function')
            copy_menu(diffuse, 'micro detail map function')
            detail_nodes = {}
            for name in ('primary detail map', 'secondary detail map', 'micro detail map'):
                detail_scale = scale(diffuse, name + ' scale')
                detail_nodes[name] = bitmap(diffuse, name, tiling=(detail_scale, detail_scale))
                if detail_nodes[name] is None:
                    function = ('micro detail map function' if name == 'micro detail map'
                                else 'detail map function')
                    neutral = 1.0 if enum_name(diffuse, function) == 'multiply' else 0.5
                    if group.node_tree.get('h1_legacy_rgb_arithmetic'):
                        neutral = neutral ** 2.2
                    group.inputs[name.title()].default_value = (neutral, neutral, neutral, 1.0)
                    group.inputs[name.title() + ' Alpha'].default_value = 1.0
            environment_input('Use Detail Maps', any(detail_nodes[name] is not None
                              for name in ('primary detail map', 'secondary detail map')))
            environment_input('Use Micro Detail Map', detail_nodes['micro detail map'] is not None)

            bump = child(root, 'bump')
            bump_scale = scale(bump, 'bump map scale')
            bump_node = bitmap(bump, 'bump map', non_color=True,
                               tiling=(bump_scale, bump_scale))
            group.inputs['Bump Strength'].default_value = 1.0 if bump_node else 0.0
            for layer in ('primary', 'secondary', 'plasma'):
                copy_value(illumination, layer + ' on color')
                copy_value(illumination, layer + ' off color')
                group.inputs[layer.title() + ' Self-Illumination Activation Level'].default_value = (
                    0.0 if enum_name(illumination, layer + ' animation function') == 'zero' else 1.0)
                if group.inputs.get(layer.title() + ' Animation Function') is not None:
                    copy_menu(illumination, layer + ' animation function', layer.title() + ' Animation Function')
                    copy_value(illumination, layer + ' animation period', layer.title() + ' Animation Period')
                    copy_value(illumination, layer + ' animation phase', layer.title() + ' Animation Phase')
            illumination_scale = scale(illumination, 'map scale')
            illumination_node = bitmap(illumination, 'map', 'Self-Illumination Map', non_color=True,
                                       tiling=(illumination_scale, illumination_scale))
            if group.node_tree.get('h1_minimal_revision'):
                # Specialize absent maps/alpha wiring at import time rather than
                # exposing preview-only Use Map or map-alpha group sockets.
                missing_main = not any(detail_nodes[name] for name in ('primary detail map', 'secondary detail map'))
                missing_micro = detail_nodes['micro detail map'] is None
                if missing_main or missing_micro or illumination_node is not None:
                    group.node_tree = group.node_tree.copy()
                    group.node_tree.use_fake_user = False
                    resource = group.node_tree
                    ri = resource.nodes['Group Input'].outputs
                    encoded = resource.nodes.get('Encoded base map')
                    linear = resource.nodes.get('Linear albedo')
                    base_sample = encoded.outputs[0] if encoded else ri['Base Map']
                    detail = base_sample if missing_main else resource.nodes['Group'].outputs[0]
                    if missing_main:
                        resource.links.new(detail, resource.nodes['Group.001'].inputs['R'])
                    if missing_micro:
                        # Bypass just the absent stage. Keep the final RGB decode.
                        target = linear if linear else resource.nodes['Diffuse BSDF']
                        resource.links.new(detail, target.inputs['Color'])
                    resource['h1_missing_detail_maps'] = json.dumps({'main': missing_main, 'micro': missing_micro})
                    if illumination_node is not None:
                        # The existing plasma activation input carries the
                        # source waveform; RGB sockets cannot carry bitmap alpha.
                        wave = nodes.new('ShaderNodeGroup')
                        wave.node_tree = utils.add_node_from_resources('h1_nodes', 'foundry_h1.tag_animation')
                        wave.label = 'Plasma tag animation'; wave.location = (-1600, 900)
                        for suffix in ('Function', 'Period', 'Phase'):
                            wave.inputs['Animation ' + suffix].default_value = group.inputs['Plasma Animation ' + suffix].default_value
                        wave.inputs['No Random Phase'].default_value = True
                        group['h1_plasma_animation_node'] = wave.name
                        from .halo1_animation import PLASMA_GROUP, build_plasma_group
                        pulse_tree = utils.add_node_from_resources('h1_nodes', PLASMA_GROUP)
                        if pulse_tree is None:
                            pulse_tree = build_plasma_group()
                        pulse = nodes.new('ShaderNodeGroup')
                        pulse.node_tree = pulse_tree
                        pulse.label = 'Plasma bitmap alpha waveform'
                        pulse.location = (illumination_node.location.x + 240, illumination_node.location.y - 320)
                        wave.location = (illumination_node.location.x, illumination_node.location.y - 320)
                        tree.links.new(illumination_node.outputs['Alpha'], pulse.inputs['Map Alpha'])
                        tree.links.new(wave.outputs['Output'], pulse.inputs['Animation'])
                        tree.links.new(pulse.outputs['Activation'], group.inputs['Plasma Self-Illumination Activation Level'])
                        resource.nodes['Plasma activation'].inputs[0].default_value = 1.0
                        for link in list(resource.nodes['Plasma activation'].inputs[0].links):
                            resource.links.remove(link)
                    # The texture pass multiplies diffuse lighting AND glow.
                    # Keep the glow's texture identical to the diffuse texture,
                    # including the absent-detail-map bypass above.
                    tint = resource.nodes.get('Texture modulated self illumination')
                    if tint is not None:
                        resource.links.new(resource.nodes['Diffuse BSDF'].inputs['Color'].links[0].from_socket,
                                           tint.inputs[7])
            specular = child(root, 'specular')
            environment_input('Lightmap Is Specular',
                              self.required_field(specular, 'flags').get_flag('lightmap is specular'))
            for field in ('brightness', 'perpendicular color', 'parallel color'):
                copy_value(specular, field)
            if group.inputs.get('Reflection Type') is not None:
                copy_menu(reflection, 'type', 'Reflection Type')
            environment_input('Lightmap Brightness Scale',
                              float(self.value(reflection, 'lightmap brightness scale')))
            for field in ('perpendicular brightness', 'parallel brightness'):
                copy_value(reflection, field)
            bitmap(reflection, 'reflection cube map', reflection=True)
        from .detail_mip_fade import setup_detail_fade
        setup_detail_fade(self, tree, group)
        return True

    def _to_nodes_halo1_generic(self, blender_material: bpy.types.Material):
        """Import generic combiners into the resource's map and stage panels."""
        from .halo1_generic_io import menu_labels, enum_value, vector_node
        group_tree = utils.add_node_from_resources(
            'h1_nodes', 'foundry_h1.shader_transparent_generic')
        if group_tree is None:
            group_tree = utils.add_node_from_resources(
                'h1_nodes', 'foundry_h1.shader_transparent_generic (major wip)')
        if group_tree is None:
            utils.print_warning('Missing Halo 1 generic node group; using basic material')
            return False

        blender_material.use_nodes = True
        tree = blender_material.node_tree
        nodes = tree.nodes
        nodes.clear()
        output = nodes.new('ShaderNodeOutputMaterial')
        output.location = (400, 0)
        group = nodes.new('ShaderNodeGroup')
        group.node_tree = group_tree
        tree.links.new(group.outputs['Shader'], output.inputs['Surface'])

        # Socket names repeat between maps, stages, and color/alpha combiners.
        # Interface identifiers retain the panel association on the node instance.
        sockets = {s.identifier: s for s in group.inputs}
        inputs = {}
        for item in group_tree.interface.items_tree:
            if item.item_type != 'SOCKET' or item.in_out != 'INPUT':
                continue
            path = []
            parent = item.parent
            while parent is not None:
                if parent.name:
                    path.insert(0, parent.name)
                parent = parent.parent
            inputs[(*path, item.name)] = sockets[item.identifier]

        def assign(path, value):
            socket = inputs.get(path)
            if socket is None:
                return
            try:
                socket.default_value = value
            except (TypeError, ValueError):
                if socket.bl_idname != 'NodeSocketMenu':
                    raise
                # Skip unfinished menus until the resource group supports them.

        def enum(struct, name):
            return self.required_field(struct, name).options().current_name

        def menu(struct, field, path):
            labels = menu_labels(field, path)
            if labels is not None:
                assign(path, enum_value(self, struct, field, labels))
                return
            value = enum(struct, field)
            mapping_names = {
                'clamp x': 'clamp(x)', '1 clamp x': '1 - clamp(x)',
                '2': '2*clamp(x) - 1', '1 2': '1 - 2*clamp(x)',
                'clamp x 1 2': 'clamp(x) - 1/2',
                '1 2 clamp x': '1/2 - clamp(x)', 'x 1': '-x',
            }
            if 'input' in field and 'mapping' in field:
                value = mapping_names.get(value, value)
            elif field.startswith('output mapping'):
                value = value.removeprefix('color ')
                value = {'scale by 1 2': 'scale by 1/2',
                         'bias by 1 2': 'bias by -1/2'}.get(value, value)
            elif field.startswith('output') and 'function' not in field:
                # The native schema labels shared output enums as alpha even
                # for color destinations (and spells color output CD as BC).
                value = value.removeprefix('alpha ')
                if path[-2] == 'color outputs':
                    value = value.replace('alpha', 'color').replace('fog', '').strip()
                value = value.replace(' final ', ' / final ')
            else:
                value = value.replace('variable period', '(variable period)')
                for text, display in (
                        (' diffuse light', ' / diffuse light'),
                        (' fade perpendicular', ' / fade(perpendicular)'),
                        (' fade none', ' / fade(none)'),
                        (' fade parallel', ' / fade(parallel)'),
                        (' blue light', ' / blue light')):
                    value = value.replace(text, display)
            assign(path, value)

        root = self.tag.root()
        properties = self.required_field(root, 'properties').as_struct()
        flags = self.required_field(properties, 'flags')
        alpha_tested = flags.get_flag('alpha tested')
        for flag, socket in (('alpha tested', 'alpha-tested'), ('two sided', 'two-sided')):
            assign(('generic transparent shader', socket), flags.get_flag(flag))
        menu(properties, 'framebuffer blend function',
             ('generic transparent shader', 'framebuffer blend function'))
        # Destination-color blend limits are documented on the shader group.
        blender_material.surface_render_method = 'DITHERED' if alpha_tested else 'BLENDED'

        maps = self.block(root, 'maps')
        for index in range(4):
            path = ('MAPS', f'map{index}')
            assign((*path, f'map{index}'), index < len(maps))
            if index >= len(maps):
                continue
            parameters = self.required_field(maps[index], 'parameters').as_struct()
            reference = TagDocument.reference(self, parameters, 'map')
            if reference is None or not reference.RelativePath:
                continue
            result = bitmap_to_image(reference.Filename, self.always_extract_bitmaps)
            if result.image is None:
                continue
            image = nodes.new('ShaderNodeTexEnvironment' if result.cubemap else 'ShaderNodeTexImage')
            image.image = result.image
            image.label = f'map{index}'
            self._setup_sequence_driver(tree, image, result.sequence_length)
            image.location = (-400, -240 * index)
            tree.links.new(image.outputs['Color'], inputs[(*path, 'map')])
            alpha = image.outputs.get('Alpha')
            if alpha is not None:
                tree.links.new(alpha, inputs[(*path, 'map alpha')])
            map_flags = self.required_field(maps[index], 'flags')
            image.interpolation = 'Closest' if map_flags.get_flag('unfiltered') else 'Linear'
            if not result.cubemap and any(map_flags.get_flag(axis + ' clamped') for axis in ('u', 'v')):
                image.extension = 'EXTEND'
            mapping = vector_node(self, tree, group, parameters, properties, flags, index, utils.add_node_from_resources, map_flags)
            tree.links.new(mapping.outputs['Vector'], image.inputs['Vector'])
            if result.cubemap and alpha is None:
                # Blender Environment Texture exposes RGB only.
                assign((*path, 'map alpha'), 1.0)

        stages = self.block(root, 'stages')
        for index in range(7):
            path = ('STAGES', f'stage{index}')
            assign((*path, f'stage{index}'), index < len(stages))
            if index >= len(stages):
                continue
            stage = stages[index]
            stage_flags = self.required_field(stage, 'flags')
            for channel in ('color', 'alpha'):
                assign((*path, channel + ' outputs', channel + ' mux'), stage_flags.get_flag(channel + ' mux'))
            constants = (*path, 'constants and animation')
            menu(stage, 'color0 animation function', (*constants, 'color0 animation function'))
            assign((*constants, 'color0 animation period'), self.value(stage, 'color0 animation period'))
            for name in ('color0 animation lower bound', 'color0 animation upper bound', 'color1'):
                color = self.value(stage, name)
                assign((*constants, name), (color.red, color.green, color.blue, color.alpha))
                assign((*constants, name + ' alpha'), color.alpha)
            for channel in ('color', 'alpha'):
                suffix = ' alpha' if channel == 'alpha' else ''
                for letter in 'ABCD':
                    for mapping_suffix in ('', ' mapping'):
                        menu(stage, f'input {letter.lower()}{mapping_suffix}{suffix}',
                             (*path, channel + ' inputs', f'input {letter}{mapping_suffix}'))
                for destination in ('AB', 'CD', 'AB CD mux/sum', 'mapping'):
                    field = ('output mapping' + (' alpha' if suffix else ' color')
                             if destination == 'mapping' else
                             'output ' + destination.lower().replace('mux/sum', 'mux sum') + suffix)
                    if channel == 'color' and destination == 'CD':
                        field = 'output bc'
                    menu(stage, field, (*path, channel + ' outputs', 'output ' + destination))
                if channel == 'color':
                    for destination in ('AB', 'CD'):
                        menu(stage, f'output {destination.lower()} function',
                             (*path, 'color outputs', f'output {destination} function'))
        return True

    def _to_nodes_halo1(self, blender_material: bpy.types.Material):
        """Use Halo 1 resource groups, with basic materials for other families."""
        from .backend import TagDocument

        shader_type = self.system_path.suffix[1:].casefold()
        from .halo1_transparent_io import KINDS, import_shader
        if shader_type in KINDS:
            import_shader(self, blender_material, utils.add_node_from_resources,
                          bitmap_to_image, TagDocument.reference, utils.print_warning)
            return
        if shader_type == 'shader_transparent_generic':
            if self._to_nodes_halo1_generic(blender_material):
                return
        if shader_type in {'shader_model', 'shader_environment'}:
            if self._to_nodes_halo1_group(blender_material, shader_type):
                return

        blender_material.use_nodes = True
        tree = blender_material.node_tree
        nodes = tree.nodes
        nodes.clear()
        output = nodes.new(type='ShaderNodeOutputMaterial')
        output.location = (420, 0)
        bsdf = nodes.new(type='ShaderNodeBsdfPrincipled')
        bsdf.location = (120, 0)
        tree.links.new(bsdf.outputs['BSDF'], output.inputs['Surface'])

        root = self.tag.root()
        transparent = (shader_type.startswith('shader_transparent_')
                       or shader_type == 'decal')

        def child(struct, name: str):
            field = struct.field(name)
            return field.as_struct() if field is not None else None

        def enum_name(struct, name: str, default: str = '') -> str:
            field = None if struct is None else struct.field(name)
            options = None if field is None else field.options()
            if options is None or options.current_name is None:
                return default
            return options.current_name.casefold()

        alpha_tested = False
        if transparent:
            properties = child(root, 'properties')
            if shader_type == 'decal':
                alpha_tested = enum_name(properties, 'layer') == 'alpha tested'
            for field_name in ('flags', 'shader transparent glass flags'):
                flags = None if properties is None else properties.field(field_name)
                if flags is None:
                    continue
                try:
                    alpha_tested |= flags.get_flag('alpha tested')
                except KeyError:
                    pass
                break
            blender_material.surface_render_method = ('DITHERED' if alpha_tested and shader_type != 'decal'
                                                       else 'BLENDED')

        def bitmap(struct, name: str, *, non_color=False):
            if struct is None:
                return None
            reference = TagDocument.reference(self, struct, name)
            if reference is None or not reference.RelativePath:
                return None
            if shader_type == 'decal':
                result = bitmap_to_image(reference.Filename, self.always_extract_bitmaps,
                                         frame_index=getattr(self, 'decal_bitmap_index', 0))
            else:
                result = bitmap_to_image(reference.Filename, self.always_extract_bitmaps)
            node_type = ('ShaderNodeTexEnvironment' if getattr(result, 'cubemap', False)
                         else 'ShaderNodeTexImage')
            image_node = nodes.new(type=node_type)
            image_node.name = name
            image_node.label = name
            image_node.image = result.image
            if shader_type == 'decal':
                image_node.extension = 'CLIP'
            self._setup_sequence_driver(tree, image_node, result.sequence_length)
            if non_color:
                image_node.image = bitmap_as_data(image_node.image)
            return image_node

        base = bump = emission = detail = multipurpose = environment = None
        detail_layers = []
        material_color = None
        decal_blend = None
        change_color_source = ''
        self_illumination = None
        reflection_properties = None
        reflection_color_properties = None
        reflection_brightness_scale = 1.0
        reflection_mask = None
        xbox_multipurpose_order = False
        if shader_type == 'shader_model':
            maps = child(root, 'maps')
            base = bitmap(maps, 'base map')
            detail = bitmap(maps, 'detail map')
            multipurpose = bitmap(maps, 'multipurpose map', non_color=True)
            change = child(root, 'change color')
            change_color_source = str(self.value(change, 'change color source')).casefold()
            self_illumination = child(root, 'self-illumination')
            reflection = child(root, 'reflection')
            reflection_properties = child(reflection, 'cube map properties')
            reflection_color_properties = reflection_properties
            environment = bitmap(reflection, 'cube map')
            properties = child(root, 'properties')
            flags = None if properties is None else properties.field('flags')
            if flags is not None:
                try:
                    xbox_multipurpose_order = flags.get_flag('use xbox multipurpose channel order')
                except KeyError:
                    pass
        elif shader_type == 'shader_environment':
            diffuse = child(root, 'diffuse')
            base = bitmap(diffuse, 'base map')
            detail_function = enum_name(diffuse, 'detail map function', 'double biased multiply')
            micro_function = enum_name(diffuse, 'micro detail map function', detail_function)
            for map_name, scale_name, function in (
                    ('primary detail map', 'primary detail map scale', detail_function),
                    ('secondary detail map', 'secondary detail map scale', detail_function),
                    ('micro detail map', 'micro detail map scale', micro_function)):
                detail_node = bitmap(diffuse, map_name)
                if detail_node is not None:
                    detail_layers.append((
                        detail_node, float(self.value(diffuse, scale_name)) or 1.0, function))
            if diffuse is not None and diffuse.field('material color') is not None:
                value = self.value(diffuse, 'material color')
                material_color = (value.red, value.green, value.blue, 1.0)
            bump = bitmap(child(root, 'bump'), 'bump map', non_color=True)
            emission = bitmap(child(root, 'self-illumination'), 'map')
            reflection_properties = child(root, 'reflection')
            reflection_color_properties = child(root, 'specular')
            environment = bitmap(reflection_properties, 'reflection cube map')
            if (reflection_color_properties is not None and
                    reflection_color_properties.field('brightness') is not None):
                reflection_brightness_scale = float(
                    self.value(reflection_color_properties, 'brightness'))
        elif shader_type == 'shader_transparent_glass':
            diffuse = child(root, 'diffuse')
            base = bitmap(diffuse, 'diffuse map')
            glass_detail = bitmap(diffuse, 'diffuse detail map')
            if glass_detail is not None:
                detail_layers.append((
                    glass_detail,
                    float(self.value(diffuse, 'diffuse detail map scale')) or 1.0,
                    'double biased multiply'))
            reflection = child(root, 'reflection')
            bump = bitmap(reflection, 'bump map', non_color=True)
            reflection_properties = child(reflection, 'reflection map properties')
            reflection_color_properties = reflection_properties
            environment = bitmap(reflection, 'reflection map')
        elif shader_type == 'shader_transparent_meter':
            base = bitmap(child(root, 'properties'), 'map')
        elif shader_type == 'shader_transparent_plasma':
            base = bitmap(child(root, 'primary noise map'), 'noise map')
        elif shader_type == 'shader_transparent_water':
            base = bitmap(child(root, 'properties'), 'base map')
        elif shader_type in {'shader_transparent_chicago', 'shader_transparent_generic'}:
            maps = self.block(root, 'maps')
            if len(maps):
                parameters = child(maps[0], 'parameters') or maps[0]
                base = bitmap(parameters, 'map')
        elif shader_type == 'shader_transparent_chicago_extended':
            maps = self.block(root, '4 stage maps')
            if not len(maps):
                maps = self.block(root, '2 stage maps')
            if len(maps):
                base = bitmap(child(maps[0], 'parameters'), 'map')
        elif shader_type == 'decal':
            appearance = child(root, 'appearance')
            shader = child(root, 'shader')
            base = bitmap(shader, 'map')
            decal_blend = enum_name(shader, 'framebuffer blend function', 'alpha blend')
            if base is not None and decal_blend in {'multiply', 'double multiply'}:
                # The combiner operates on encoded texture values.
                base.image = bitmap_as_data(base.image)
            if base is not None and self.generated_uvs:
                coordinates = nodes.new(type='ShaderNodeTexCoord')
                coordinates.location = (-760, 160)
                tree.links.new(coordinates.outputs['Generated'], base.inputs['Vector'])
            if appearance is not None:
                value = self.value(appearance, 'color upper bound')
                material_color = (value.red, value.green, value.blue, 1.0)

        if base is not None:
            base.location = (-520, 160)
            base_color = base.outputs['Color']
            if detail is not None:
                detail.location = (-520, -40)
                detail_scale = float(self.value(maps, 'detail map scale'))
                detail_v_scale = float(self.value(maps, 'detail map v scale'))
                if detail_scale:
                    texture = nodes.new(type='ShaderNodeTexCoord')
                    texture.location = (-1050, -40)
                    mapping = nodes.new(type='ShaderNodeMapping')
                    mapping.location = (-820, -40)
                    mapping.inputs['Scale'].default_value = (
                        detail_scale, detail_v_scale or detail_scale, 1.0)
                    tree.links.new(texture.outputs['UV'], mapping.inputs['Vector'])
                    tree.links.new(mapping.outputs['Vector'], detail.inputs['Vector'])
                multiply = nodes.new(type='ShaderNodeVectorMath')
                multiply.operation = 'MULTIPLY'
                multiply.location = (-250, 100)
                double = nodes.new(type='ShaderNodeVectorMath')
                double.operation = 'SCALE'
                double.inputs['Scale'].default_value = 2.0
                double.location = (-60, 100)
                tree.links.new(base.outputs['Color'], multiply.inputs[0])
                tree.links.new(detail.outputs['Color'], multiply.inputs[1])
                tree.links.new(multiply.outputs['Vector'], double.inputs['Vector'])
                base_color = double.outputs['Vector']

            for index, (detail_node, scale, function) in enumerate(detail_layers):
                detail_node.location = (-520, -40 - index * 180)
                if scale != 1.0:
                    texture = nodes.new(type='ShaderNodeTexCoord')
                    texture.location = (-1050, detail_node.location.y)
                    mapping = nodes.new(type='ShaderNodeMapping')
                    mapping.location = (-820, detail_node.location.y)
                    mapping.inputs['Scale'].default_value = (scale, scale, 1.0)
                    tree.links.new(texture.outputs['UV'], mapping.inputs['Vector'])
                    tree.links.new(mapping.outputs['Vector'], detail_node.inputs['Vector'])

                detail_color = detail_node.outputs['Color']
                if function == 'double biased add':
                    double_detail = nodes.new(type='ShaderNodeVectorMath')
                    double_detail.operation = 'SCALE'
                    double_detail.inputs['Scale'].default_value = 2.0
                    double_detail.location = (-250 + index * 180, -40)
                    subtract_one = nodes.new(type='ShaderNodeVectorMath')
                    subtract_one.operation = 'ADD'
                    subtract_one.inputs[1].default_value = (-1.0, -1.0, -1.0)
                    subtract_one.location = (-70 + index * 180, -40)
                    tree.links.new(detail_color, double_detail.inputs['Vector'])
                    tree.links.new(double_detail.outputs['Vector'], subtract_one.inputs[0])
                    combine = nodes.new(type='ShaderNodeVectorMath')
                    combine.operation = 'ADD'
                    tree.links.new(base_color, combine.inputs[0])
                    tree.links.new(subtract_one.outputs['Vector'], combine.inputs[1])
                else:
                    combine = nodes.new(type='ShaderNodeVectorMath')
                    combine.operation = 'MULTIPLY'
                    tree.links.new(base_color, combine.inputs[0])
                    tree.links.new(detail_color, combine.inputs[1])
                    if function == 'double biased multiply':
                        double_color = nodes.new(type='ShaderNodeVectorMath')
                        double_color.operation = 'SCALE'
                        double_color.inputs['Scale'].default_value = 2.0
                        double_color.location = (110 + index * 180, -40)
                        tree.links.new(combine.outputs['Vector'], double_color.inputs['Vector'])
                        base_color = double_color.outputs['Vector']
                        continue
                combine.location = (110 + index * 180, -40)
                base_color = combine.outputs['Vector']

            if material_color is not None:
                tint = nodes.new(type='ShaderNodeRGB')
                tint.outputs['Color'].default_value = material_color
                if decal_blend in {'multiply', 'double multiply'}:
                    # decal_shader.psh branches Y and Z interpolate each
                    # channel between the neutral multiplier and the sample.
                    tint_mix = nodes.new('ShaderNodeMix')
                    tint_mix.data_type = 'VECTOR'
                    tint_mix.factor_mode = 'NON_UNIFORM'
                    tint_mix.label = 'Decal tint around neutral'
                    neutral = .5 if decal_blend == 'double multiply' else 1.
                    tint_mix.inputs[4].default_value = (neutral,) * 3
                    tree.links.new(tint.outputs['Color'], tint_mix.inputs[1])
                    tree.links.new(base_color, tint_mix.inputs[5])
                    base_color = tint_mix.outputs[1]
                else:
                    multiply_material = nodes.new(type='ShaderNodeVectorMath')
                    multiply_material.operation = 'MULTIPLY'
                    tree.links.new(base_color, multiply_material.inputs[0])
                    tree.links.new(tint.outputs['Color'], multiply_material.inputs[1])
                    base_color = multiply_material.outputs['Vector']

            if multipurpose is not None:
                multipurpose.location = (-520, -380)
                separate = nodes.new(type='ShaderNodeSeparateColor')
                separate.location = (-280, -380)
                tree.links.new(multipurpose.outputs['Color'], separate.inputs['Color'])

                attribute_names = {
                    'a': 'Primary Color',
                    'b': 'Secondary Color',
                    'c': 'Tertiary Color',
                    'd': 'Quaternary Color',
                }
                attribute_name = attribute_names.get(change_color_source)
                if attribute_name is not None:
                    attribute = nodes.new(type='ShaderNodeAttribute')
                    attribute.attribute_name = attribute_name
                    attribute.attribute_type = 'INSTANCER'
                    attribute.location = (-520, 420)
                    tinted = nodes.new(type='ShaderNodeVectorMath')
                    tinted.operation = 'MULTIPLY'
                    tinted.location = (-40, 320)
                    color_mix = nodes.new(type='ShaderNodeMixRGB')
                    color_mix.blend_type = 'MIX'
                    color_mix.location = (160, 260)
                    tree.links.new(base_color, tinted.inputs[0])
                    tree.links.new(attribute.outputs['Color'], tinted.inputs[1])
                    tree.links.new(base_color, color_mix.inputs[1])
                    tree.links.new(tinted.outputs['Vector'], color_mix.inputs[2])
                    change_mask = (separate.outputs['Blue'] if xbox_multipurpose_order
                                   else multipurpose.outputs['Alpha'])
                    tree.links.new(change_mask, color_mix.inputs[0])
                    base_color = color_mix.outputs['Color']

                specular_input = bsdf.inputs.get('Specular IOR Level')
                if specular_input is not None:
                    reflection_mask = (separate.outputs['Red'] if xbox_multipurpose_order
                                       else separate.outputs['Blue'])
                    tree.links.new(reflection_mask, specular_input)

                illumination_source = ('' if self_illumination is None else
                                       str(self.value(self_illumination, 'color source')).casefold())
                emission_input = bsdf.inputs.get('Emission Color')
                if emission_input is None:
                    emission_input = bsdf.inputs.get('Emission')
                emission_strength = bsdf.inputs.get('Emission Strength')
                if illumination_source != 'none' and emission_input is not None:
                    upper = self.value(self_illumination, 'animation color upper bound')
                    emission_color = nodes.new(type='ShaderNodeRGB')
                    emission_color.outputs['Color'].default_value = (
                        upper.red, upper.green, upper.blue, 1.0)
                    illuminated = nodes.new(type='ShaderNodeVectorMath')
                    illuminated.operation = 'MULTIPLY'
                    illuminated.location = (160, -220)
                    tree.links.new(base_color, illuminated.inputs[0])
                    tree.links.new(emission_color.outputs['Color'], illuminated.inputs[1])
                    tree.links.new(illuminated.outputs['Vector'], emission_input)
                    if emission_strength is not None:
                        tree.links.new(separate.outputs['Green'], emission_strength)

            if environment is not None:
                environment.location = (-520, 560)
                texture = nodes.new(type='ShaderNodeTexCoord')
                texture.location = (-1050, 560)
                tree.links.new(texture.outputs['Reflection'], environment.inputs['Vector'])

                perpendicular_brightness = 1.0
                parallel_brightness = 1.0
                perpendicular_tint = (1.0, 1.0, 1.0, 1.0)
                parallel_tint = perpendicular_tint
                if reflection_properties is not None:
                    if reflection_properties.field('perpendicular brightness') is not None:
                        perpendicular_brightness = float(
                            self.value(reflection_properties, 'perpendicular brightness'))
                    if reflection_properties.field('parallel brightness') is not None:
                        parallel_brightness = float(
                            self.value(reflection_properties, 'parallel brightness'))
                if reflection_color_properties is not None:
                    for field_name in ('perpendicular tint color', 'perpendicular color'):
                        if reflection_color_properties.field(field_name) is not None:
                            value = self.value(reflection_color_properties, field_name)
                            perpendicular_tint = (value.red, value.green, value.blue, 1.0)
                            break
                    for field_name in ('parallel tint color', 'parallel color'):
                        if reflection_color_properties.field(field_name) is not None:
                            value = self.value(reflection_color_properties, field_name)
                            parallel_tint = (value.red, value.green, value.blue, 1.0)
                            break
                perpendicular_brightness *= reflection_brightness_scale
                parallel_brightness *= reflection_brightness_scale

                facing = nodes.new(type='ShaderNodeLayerWeight')
                facing.location = (-280, 660)
                reflection_tint = nodes.new(type='ShaderNodeMixRGB')
                reflection_tint.blend_type = 'MIX'
                reflection_tint.location = (-40, 560)
                reflection_tint.inputs[1].default_value = tuple(
                    component * parallel_brightness for component in parallel_tint)
                reflection_tint.inputs[2].default_value = tuple(
                    component * perpendicular_brightness for component in perpendicular_tint)
                tree.links.new(facing.outputs['Facing'], reflection_tint.inputs[0])

                tinted_reflection = nodes.new(type='ShaderNodeVectorMath')
                tinted_reflection.operation = 'MULTIPLY'
                tinted_reflection.location = (170, 520)
                tree.links.new(environment.outputs['Color'], tinted_reflection.inputs[0])
                tree.links.new(reflection_tint.outputs['Color'], tinted_reflection.inputs[1])
                reflection_color = tinted_reflection.outputs['Vector']
                if reflection_mask is not None:
                    masked_reflection = nodes.new(type='ShaderNodeVectorMath')
                    masked_reflection.operation = 'SCALE'
                    masked_reflection.location = (370, 520)
                    tree.links.new(reflection_color, masked_reflection.inputs['Vector'])
                    tree.links.new(reflection_mask, masked_reflection.inputs['Scale'])
                    reflection_color = masked_reflection.outputs['Vector']

                add_reflection = nodes.new(type='ShaderNodeVectorMath')
                add_reflection.operation = 'ADD'
                add_reflection.location = (570, 360)
                tree.links.new(base_color, add_reflection.inputs[0])
                tree.links.new(reflection_color, add_reflection.inputs[1])
                base_color = add_reflection.outputs['Vector']
            tree.links.new(base_color, bsdf.inputs['Base Color'])
            if shader_type == 'decal':
                bounds = self.value(appearance, 'intensity')
                # Use the upper bound, like the preview tint. H1 treats 0..0 as 1..1.
                intensity = (1.0 if bounds.lower == bounds.upper == 0 else
                             max(0.0, min(1.0, float(bounds.upper))))
                self._halo1_decal_surface(tree, output, bsdf, base, base_color, decal_blend, intensity, alpha_tested)
                return
            elif transparent:
                alpha_output = base.outputs.get('Alpha')
                if alpha_output is not None:
                    tree.links.new(alpha_output, bsdf.inputs['Alpha'])
        if shader_type == 'shader_environment' and base is None and material_color is not None:
            rgb = Color(material_color[:3]).from_srgb_to_scene_linear()
            bsdf.inputs['Base Color'].default_value = (*rgb, 1.)
        if bump is not None:
            bump.location = (-520, -180)
            normal = nodes.new(type='ShaderNodeNormalMap')
            normal.convention = 'DIRECTX'
            normal.location = (-180, -180)
            tree.links.new(bump.outputs['Color'], normal.inputs['Color'])
            tree.links.new(normal.outputs['Normal'], bsdf.inputs['Normal'])
        emission_input = bsdf.inputs.get('Emission Color')
        if emission_input is None:
            emission_input = bsdf.inputs.get('Emission')
        if emission is not None and emission_input is not None:
            emission.location = (-520, -500)
            tree.links.new(emission.outputs['Color'], emission_input)

    @staticmethod
    def _halo1_decal_surface(tree, output, bsdf, bitmap, color, blend, intensity, alpha_tested=False):
        """Preview H1 framebuffer blends without turning neutral texels opaque.

        Coloured transparency implements destination * source in BLENDED Eevee
        materials and Cycles. Double multiply is limited by the transparent
        closure's energy range; subtract/min/max require framebuffer access.
        """
        from ..rendering.legacy_radiance import restrict_emission

        nodes, links = tree.nodes, tree.links
        coverage = None
        if alpha_tested:
            # _alpha_test.h uses clip(alpha - ref), retaining equality.
            below = nodes.new('ShaderNodeMath')
            below.operation = 'LESS_THAN'
            below.inputs[1].default_value = .5
            links.new(bitmap.outputs['Alpha'], below.inputs[0])
            coverage = nodes.new('ShaderNodeMath')
            coverage.operation = 'SUBTRACT'
            coverage.label = 'Decal alpha test'
            coverage.location = (-300, -180)
            coverage.inputs[0].default_value = 1.
            links.new(below.outputs[0], coverage.inputs[1])
        if blend in {'multiply', 'double multiply'}:
            if blend == 'double multiply':
                scale = nodes.new('ShaderNodeVectorMath')
                scale.operation = 'SCALE'
                scale.inputs['Scale'].default_value = 2.0
                scale.location = (-60, 220)
                links.new(color, scale.inputs['Vector'])
                bounded = nodes.new('ShaderNodeVectorMath')
                bounded.operation = 'MINIMUM'
                bounded.inputs[1].default_value = (1., 1., 1.)
                links.new(scale.outputs['Vector'], bounded.inputs[0])
                color = bounded.outputs['Vector']
            fade = nodes.new('ShaderNodeMixRGB')
            fade.label = 'Decal intensity (white is neutral)'
            fade.location = (140, 220)
            fade.inputs[0].default_value = intensity
            if coverage is not None or blend == 'multiply':
                factor = nodes.new('ShaderNodeMath')
                factor.operation = 'MULTIPLY'
                factor.label = 'Decal opacity * intensity'
                factor.inputs[1].default_value = intensity
                links.new(coverage.outputs[0] if coverage is not None else bitmap.outputs['Alpha'], factor.inputs[0])
                links.new(factor.outputs[0], fade.inputs[0])
            fade.inputs[1].default_value = (1.0, 1.0, 1.0, 1.0)
            links.new(color, fade.inputs[2])
            linear = nodes.new('ShaderNodeGamma')
            linear.label = 'H1 multiplier to linear'
            linear.inputs['Gamma'].default_value = 2.2
            links.new(fade.outputs['Color'], linear.inputs['Color'])
            transparent = nodes.new('ShaderNodeBsdfTransparent')
            transparent.location = (360, 220)
            links.new(linear.outputs['Color'], transparent.inputs['Color'])
            links.new(transparent.outputs[0], output.inputs['Surface'])
            nodes.remove(bsdf)
        elif blend in {'add', 'alpha multiply add'}:
            emission = nodes.new('ShaderNodeEmission')
            emission.location = (140, 220)
            links.new(color, emission.inputs['Color'])
            emission.inputs['Strength'].default_value = intensity
            if blend == 'alpha multiply add':
                alpha = nodes.new('ShaderNodeMath')
                alpha.operation = 'MULTIPLY'
                alpha.inputs[1].default_value = intensity
                links.new(bitmap.outputs['Alpha'], alpha.inputs[0])
                links.new(alpha.outputs[0], emission.inputs['Strength'])
            if coverage is not None:
                mask = nodes.new('ShaderNodeMath')
                mask.operation = 'MULTIPLY'
                mask.inputs[0].default_value = intensity
                if blend == 'alpha multiply add':
                    links.new(alpha.outputs[0], mask.inputs[0])
                links.new(coverage.outputs[0], mask.inputs[1])
                links.new(mask.outputs[0], emission.inputs['Strength'])
            restrict_emission(tree, emission)
            transparent = nodes.new('ShaderNodeBsdfTransparent')
            transparent.location = (140, -40)
            add = nodes.new('ShaderNodeAddShader')
            add.location = (360, 100)
            links.new(transparent.outputs[0], add.inputs[0])
            links.new(emission.outputs[0], add.inputs[1])
            links.new(add.outputs[0], output.inputs['Surface'])
            nodes.remove(bsdf)
        else:
            # Exact framebuffer blending is unavailable to the material group.
            alpha = nodes.new('ShaderNodeMath')
            alpha.operation = 'MULTIPLY'
            alpha.label = 'Decal alpha * intensity'
            alpha.location = (-100, -180)
            alpha.inputs[1].default_value = intensity
            links.new(coverage.outputs[0] if coverage is not None else bitmap.outputs['Alpha'], alpha.inputs[0])
            emission = nodes.new('ShaderNodeEmission')
            emission.location = (140, 220)
            links.new(color, emission.inputs['Color'])
            restrict_emission(tree, emission)
            transparent = nodes.new('ShaderNodeBsdfTransparent')
            transparent.location = (140, -40)
            mix = nodes.new('ShaderNodeMixShader')
            mix.location = (360, 100)
            links.new(alpha.outputs[0], mix.inputs[0])
            links.new(transparent.outputs[0], mix.inputs[1])
            links.new(emission.outputs[0], mix.inputs[2])
            links.new(mix.outputs[0], output.inputs['Surface'])
            nodes.remove(bsdf)
        output.location = (600, 100)

    def _to_nodes_halo2(self, blender_material: bpy.types.Material):
        """Connect tag textures directly to the Halo 2 resource shader."""
        from .backend import TagDocument

        blender_material.use_nodes = True
        tree = blender_material.node_tree
        nodes = tree.nodes
        nodes.clear()
        output = nodes.new('ShaderNodeOutputMaterial')
        output.location = (400, 0)
        root = self.tag.root()
        if self.system_path.suffix.casefold() == '.decal':
            bsdf = nodes.new('ShaderNodeBsdfPrincipled')
            bsdf.location = (120, 0)
            tree.links.new(bsdf.outputs['BSDF'], output.inputs['Surface'])
            blender_material.surface_render_method = 'BLENDED'
            reference = TagDocument.reference(self, root, 'bitmap')
            if reference is None or not reference.RelativePath:
                return
            result = bitmap_to_image(reference.Filename, self.always_extract_bitmaps)
            image_node = nodes.new(type='ShaderNodeTexImage')
            image_node.name = 'bitmap'
            image_node.label = 'bitmap'
            image_node.location = (-520, 160)
            image_node.image = result.image
            upper = self.value(root, 'color upper bounds')
            tint = nodes.new(type='ShaderNodeRGB')
            tint.outputs['Color'].default_value = (
                upper.red, upper.green, upper.blue, 1.0)
            tint.location = (-520, -40)
            multiply = nodes.new(type='ShaderNodeVectorMath')
            multiply.operation = 'MULTIPLY'
            multiply.location = (-180, 120)
            tree.links.new(image_node.outputs['Color'], multiply.inputs[0])
            tree.links.new(tint.outputs['Color'], multiply.inputs[1])
            tree.links.new(multiply.outputs['Vector'], bsdf.inputs['Base Color'])
            tree.links.new(image_node.outputs['Alpha'], bsdf.inputs['Alpha'])
            layer = str(self.value(root, 'layer'))
            if layer in {'multiply', 'double multiply'}:
                color = multiply.outputs['Vector']
                if layer == 'double multiply':
                    # H2 blends in gamma space: its neutral 0.5 texel becomes
                    # 0.5**2.2 after bitmap extraction into scene-linear RGB.
                    scale = nodes.new('ShaderNodeVectorMath')
                    scale.operation = 'SCALE'
                    scale.label = 'H2 double multiply in linear space'
                    scale.inputs['Scale'].default_value = 2.0 ** 2.2
                    tree.links.new(color, scale.inputs['Vector'])
                    color = scale.outputs['Vector']
                else:
                    fade = nodes.new('ShaderNodeMixRGB')
                    fade.label = 'Decal opacity (white is neutral)'
                    fade.inputs[1].default_value = (1., 1., 1., 1.)
                    tree.links.new(image_node.outputs['Alpha'], fade.inputs[0])
                    tree.links.new(color, fade.inputs[2])
                    color = fade.outputs['Color']
                transparent = nodes.new('ShaderNodeBsdfTransparent')
                tree.links.new(color, transparent.inputs['Color'])
                tree.links.new(transparent.outputs[0], output.inputs['Surface'])
                nodes.remove(bsdf)
            elif layer in {'add', 'max'}:
                # Maximum needs the receiving framebuffer. Additive is a
                # visible approximation with the same neutral black texels.
                if layer == 'max':
                    utils.print_warning('Halo 2 maximum decal blend uses an additive preview')
                emission = nodes.new('ShaderNodeEmission')
                tree.links.new(multiply.outputs['Vector'], emission.inputs['Color'])
                from ..rendering.legacy_radiance import restrict_emission
                restrict_emission(tree, emission)
                transparent = nodes.new('ShaderNodeBsdfTransparent')
                add = nodes.new('ShaderNodeAddShader')
                tree.links.new(transparent.outputs[0], add.inputs[0])
                tree.links.new(emission.outputs[0], add.inputs[1])
                tree.links.new(add.outputs[0], output.inputs['Surface'])
                nodes.remove(bsdf)
            return

        template_reference = TagDocument.reference(self, root, 'template')
        template_name = (template_reference.RelativePath.replace('\\', '/').rsplit('/', 1)[-1]
                         if template_reference is not None else '')
        # As with H4, prefer the named template resource. Keep the basic shader
        # available as the established fallback for templates not reviewed yet.
        from ..rendering.halo2_preview import import_resource, surface_render_method
        group_tree = (import_resource('h2_nodes', template_name)
                      if template_name else None)
        if group_tree is None and template_name == 'illum_detail':
            from .halo2_illumination import illum_detail_group
            group_tree = illum_detail_group()
        if group_tree is None:
            if template_name:
                utils.print_warning(f'Halo 2 template {template_name} has no Blender node group; using Basic H2 shader')
            group_tree = import_resource('h2_nodes', 'Basic H2 shader')
        if group_tree is None:
            utils.print_warning('Missing Basic H2 shader node group in h2_nodes.blend')
            return
        group = nodes.new('ShaderNodeGroup')
        group.node_tree = group_tree
        group.location = (0, 0)
        blender_material.surface_render_method = surface_render_method(group_tree)
        if group.inputs.get('Active Camo amount') is not None:
            group.inputs['Active Camo amount'].default_value = 0.0
        tree.links.new(group.outputs['Shader'], output.inputs['Surface'])

        parameters = {
            str(self.value(element, 'name')).casefold(): element
            for element in self.block(root, 'parameters')
        }

        # H2 material tags store only overrides. Resolve the template defaults
        # for scalars/colors (and fallback textures) rather than assuming white
        # glancing tints, brightness 1, or a missing detail texture.
        template_defaults = {}
        if template_reference is not None and Path(template_reference.Filename).is_file():
            from blam_tags import TagFile
            template_path = Path(__file__).parent / 'definitions' / 'halo2_mcc' / 'shader_template.json'
            template_tag = TagFile.read_classic(template_reference.Filename, template_path)
            for category in template_tag.root().field('categories').as_block():
                for item in category.field('parameters').as_block():
                    template_defaults[str(item.field('name').value).casefold()] = item

        def real(name, default=1.0):
            element = parameters.get(name)
            if element is not None:
                return float(self.value(element, 'const value'))
            item = template_defaults.get(name)
            return default if item is None else float(item.field('default const value').value)

        texcoord = None
        row = 0
        imported_maps = set()
        data_maps = {'change_color_map', 'multichannel_map', 'bump_map', 'active_camo_bump_map'}
        data_maps.update(json.loads(group_tree.get('h2_data_maps', '[]')))
        pass_bitmaps = json.loads(group_tree.get('h2_pass_bitmaps', '{}'))
        for socket in group.inputs:
            name, separator, channel = socket.name.rpartition('.')
            if not separator or channel not in {'rgb', 'a', 'alpha'}:
                name = socket.name
            if name == 'Active Camo amount':
                name = 'active_camo_amount'
            element = parameters.get(name)
            template_item = template_defaults.get(name)
            is_bitmap = (name.endswith('_map') or name in pass_bitmaps or
                         (template_item is not None and template_item.field('type').options().current_name == 'bitmap'))
            if is_bitmap:
                if name in imported_maps:
                    continue
                imported_maps.add(name)
                if element is None and name == 'environment_map':
                    element = parameters.get('specular_cube_map')
                reference = TagDocument.reference(self, element, 'bitmap') if element is not None else None
                if reference is None or not reference.RelativePath:
                    item = template_defaults.get(name)
                    if item is not None:
                        bitmap_default = item.field('default bitmap').value
                        if bitmap_default and bitmap_default[1]:
                            from .backend import TagReference
                            reference = TagReference(template_reference.root, bitmap_default[1], 'bitmap')
                    elif name in pass_bitmaps and template_reference is not None:
                        from .backend import TagReference
                        default = TagReference(template_reference.root, pass_bitmaps[name], 'bitmap')
                        if default.IsTagFileAccessible():
                            reference = default
                if reference is None or not reference.RelativePath:
                    continue
                result = bitmap_to_image(reference.Filename, self.always_extract_bitmaps)
                if result.image is None:
                    continue
                image = nodes.new('ShaderNodeTexEnvironment' if result.cubemap
                                  else 'ShaderNodeTexImage')
                image.name = name
                image.label = name
                image.image = result.image
                if name in data_maps:
                    # RGB channels are data masks. A separate image view avoids
                    # changing the colour space of another use of the bitmap.
                    mask_name = result.image.name + ' [H2 data]'
                    mask_image = bpy.data.images.get(mask_name)
                    if mask_image is None or mask_image.filepath != result.image.filepath:
                        mask_image = result.image.copy()
                        mask_image.name = mask_name
                    image.image = mask_image
                    image.image = bitmap_as_data(image.image)
                    image.image.alpha_mode = 'CHANNEL_PACKED'
                elif name == 'self_illum_map' and image.image.alpha_mode != 'CHANNEL_PACKED':
                    # The pass reads RGB independently. Some H2 glow maps have
                    # an all-zero alpha channel, including the Elite's arms.
                    image.image = image.image.copy()
                    image.image.alpha_mode = 'CHANNEL_PACKED'
                self._setup_sequence_driver(tree, image, result.sequence_length,
                                            self._halo2_parameter_function(element, 'bitmap index') if element is not None else None)
                image.location = (-400, -row * 280)
                row += 1
                if name in {'bump_map', 'active_camo_bump_map'}:
                    image.image = bitmap_as_data(image.image)
                for suffix, output_name in (('', 'Color'), ('.rgb', 'Color'),
                                            ('.a', 'Alpha'), ('.alpha', 'Alpha')):
                    target = group.inputs.get(name + suffix)
                    source = image.outputs.get(output_name)
                    if target is not None and source is not None:
                        tree.links.new(source, target)
                reflection = name == 'environment_map'
                prefix = name.removesuffix('_map')
                default_scale = float(template_item.field('bitmap scale').value) if template_item is not None else 1.0
                default_scale = default_scale or 1.0
                scale_x = real(f'{prefix}_scale_x', default_scale)
                scale_y = real(f'{prefix}_scale_y', scale_x)
                uniform_scale = self._halo2_parameter_function(element, 'bitmap scale uniform') if element is not None else None
                x_scale = self._halo2_parameter_function(element, 'bitmap scale x') if element is not None else None
                y_scale = self._halo2_parameter_function(element, 'bitmap scale y') if element is not None else None
                has_scale_function = uniform_scale is not None or x_scale is not None or y_scale is not None
                if reflection or scale_x != 1.0 or scale_y != 1.0 or has_scale_function:
                    if texcoord is None:
                        texcoord = nodes.new('ShaderNodeTexCoord')
                        texcoord.location = (-1000, 0)
                    vector = texcoord.outputs['Reflection' if reflection else 'Generated' if self.generated_uvs else 'UV']
                    if not reflection:
                        mapping = nodes.new('ShaderNodeMapping')
                        mapping.location = (-700, image.location.y)
                        mapping.inputs['Scale'].default_value = (scale_x, scale_y, 1.0)
                        tree.links.new(vector, mapping.inputs['Vector'])
                        if has_scale_function:
                            scale_vector = nodes.new('ShaderNodeCombineXYZ')
                            scale_vector.name = name + ' animated scale'
                            scale_vector.location = (-1000, image.location.y - 140)
                            scale_vector.inputs['Z'].default_value = 1.0
                            self._setup_input_with_function(scale_vector.inputs['X'],
                                x_scale if x_scale is not None else uniform_scale if uniform_scale is not None else scale_x, uses_time=True)
                            self._setup_input_with_function(scale_vector.inputs['Y'],
                                y_scale if y_scale is not None else uniform_scale if uniform_scale is not None else scale_y, uses_time=True)
                            tree.links.new(scale_vector.outputs[0], mapping.inputs['Scale'])
                        vector = mapping.outputs['Vector']
                    tree.links.new(vector, image.inputs['Vector'])
            elif socket.type == 'RGBA' and (element is not None or name in template_defaults):
                value = (self.value(element, 'const color') if element is not None else
                         template_defaults[name].field('default const color').value)
                socket.default_value = (value.red, value.green, value.blue, 1.0)
                if group_tree.get('h2_priority_revision') and element is not None:
                    function = self._halo2_parameter_function(element, 'color')
                    if function is not None:
                        self._setup_input_with_function(socket, function)
            elif socket.type == 'VALUE' and (element is not None or name in template_defaults):
                function = self._halo2_parameter_function(element, 'value') if element is not None else None
                self._setup_input_with_function(socket, function if function is not None else real(name))

        # A broad template with no glancing override/default can still use the
        # existing tint/brightness as its fallback, preserving a flat response.
        for name,source in [('env_glancing_tint_color','env_tint_color'),('env_glancing_brightness','env_brightness')]:
            if group.inputs.get(name) is not None and name not in parameters and name not in template_defaults:
                group.inputs[name].default_value = group.inputs[source].default_value

        # Object-imported colours are shared by materials via instance/object
        # properties. Alpha distinguishes an absent property from a valid black
        # colour, so shader-only imports keep the neutral white fallback.
        for index, name in enumerate(('Primary Color', 'Secondary Color', 'Tertiary Color', 'Quaternary Color')):
            target = group.inputs.get(name)
            if target is None:
                continue
            attribute = nodes.new('ShaderNodeAttribute')
            attribute.name = 'H2 ' + name
            attribute.attribute_name = name
            attribute.attribute_type = 'INSTANCER'
            attribute.location = (-1000, -row * 280 - index * 190)
            fallback = nodes.new('ShaderNodeMix')
            fallback.name = name + ' or neutral white'
            fallback.data_type = 'RGBA'
            fallback.clamp_factor = True
            fallback.inputs[6].default_value = (1, 1, 1, 1)
            fallback.location = (-650, attribute.location.y)
            tree.links.new(attribute.outputs['Alpha'], fallback.inputs[0])
            tree.links.new(attribute.outputs['Color'], fallback.inputs[7])
            tree.links.new(fallback.outputs[2], target)

        self._setup_h2_cubemap_reflector(tree, group)
        from .detail_mip_fade import setup_detail_fade, detail_parameters
        # Older surface/glass templates need the same authored transform
        # bindings before their detail samples acquire preview wrappers.
        if group_tree.get('h2_priority_revision') or detail_parameters(self, group):
            from .halo2_shader_io import finish_import
            finish_import(self, blender_material, group)
        from .halo2_shader_io import setup_sampler_addresses
        setup_sampler_addresses(tree, group_tree)
        setup_detail_fade(self, tree, group)

        from .bitmap_source_normals import preserve_source_normal_channels
        preserve_source_normal_channels(tree)

    def _setup_h2_cubemap_reflector(self, tree, group):
        cubemaps = [node for node in tree.nodes if node.type == 'TEX_ENVIRONMENT']
        if not cubemaps:
            return
        reflector_tree = utils.add_node_from_resources(
            'h2_nodes', 'Basic H2 environment_map reflector')
        if reflector_tree is None:
            utils.print_warning('Missing Basic H2 environment_map reflector in h2_nodes.blend')
            return
        reflector = tree.nodes.new('ShaderNodeGroup')
        reflector.node_tree = reflector_tree
        reflector.location = (cubemaps[0].location.x - 300, cubemaps[0].location.y)
        bump = group.inputs.get('bump_map')
        if bump is not None:
            reflector.inputs['bump_map'].default_value = bump.default_value
            if bump.is_linked:
                tree.links.new(bump.links[0].from_socket, reflector.inputs['bump_map'])
        for cubemap in cubemaps:
            tree.links.new(reflector.outputs['environment_map.vector'], cubemap.inputs['Vector'])

    def _option_value_from_index(self, index):
        if index >= self.block_options.Elements.Count:
            if self.reference.Path:
                with ShaderTag(path=self.reference.Path) as shader:
                    return shader._option_value_from_index(index)
            return 0
        option_enum = self.block_options.Elements[index].Fields[0].Data
        if option_enum == -1 and self.reference.Path:
            with ShaderTag(path=self.reference.Path) as shader:
                return shader._option_value_from_index(index)
        else:
            if option_enum == -1:
                return 0
            return option_enum
        
    # def _mapping_from_parameter_name(self, name, mapping={}):
    #     if type(name) == str:
    #         element = self._Element_from_field_value(self.block_parameters, 'parameter name', name)
    #     else:
    #         for n in name:
    #             element = self._Element_from_field_value(self.block_parameters, 'parameter name', n)
    #             if element: break
                
    #     if element is None:
    #         if not self.corinth and self.reference.Path:
    #             with ShaderTag(path=self.reference.Path) as shader:
    #                 shader._mapping_from_parameter_name(name, mapping)
    #         else:
    #             return
    #     else:
    #         block_animated_parameters = element.SelectField(self.function_parameters)
    #         for e in block_animated_parameters.Elements:
    #             ap_type = AnimatedParameterType(e.Fields[0].Value)
    #             ap = Function()
    #             ap.from_element(e, self.animated_function)
    #             mapping[ap_type] = ap
                    
    #         if not self.corinth and self.reference.Path:
    #             with ShaderTag(path=self.reference.Path) as shader:
    #                 shader._mapping_from_parameter_name(name, mapping)
                    
    def _image_from_parameter_name(self, name, blue_channel_fix=False):
        """Saves an image (or gets the already existing one) from a shader parameter element"""
        if type(name) == str:
            element = self._Element_from_field_value(self.block_parameters, 'parameter name', name)
        else:
            for n in name:
                 element = self._Element_from_field_value(self.block_parameters, 'parameter name', n)
                 if element: break
        if element is None:
            if not self.corinth and self.reference.Path:
                with ShaderTag(path=self.reference.Path) as shader:
                    shader.always_extract_bitmaps = self.always_extract_bitmaps
                    return shader._image_from_parameter_name(name)
            else:
                return
        bitmap_path = element.SelectField('bitmap').Path
        if not bitmap_path:
            return
        
        return bitmap_to_image(bitmap_path.Filename, self.always_extract_bitmaps).image
        
    def _mapping_from_parameter_name(self, name):
        if type(name) == str:
            element = self._Element_from_field_value(self.block_parameters, 'parameter name', name)
        else:
            for n in name:
                 element = self._Element_from_field_value(self.block_parameters, 'parameter name', n)
                 if element: break
        if element is None:
            if not self.corinth and self.reference.Path:
                with ShaderTag(path=self.reference.Path) as shader:
                    return shader._mapping_from_parameter_name(name)
            else:
                return
        
    def _color_from_parameter_name(self, name):
        color = [1, 1, 1, 1]
        if type(name) == str:
            element = self._Element_from_field_value(self.block_parameters, 'parameter name', name)
        else:
            for n in name:
                 element = self._Element_from_field_value(self.block_parameters, 'parameter name', n)
                 if element: break
        if element is None:
            if not self.corinth and self.reference.Path:
                with ShaderTag(path=self.reference.Path) as shader:
                    return shader._color_from_parameter_name(name)
            else:
                return
            
        block_animated_parameters = element.SelectField(self.function_parameters)
        color_element = self._Element_from_field_value(block_animated_parameters, 'type', 1)
        if color_element:
            game_color = color_element.SelectField(self.animated_function).Value.GetColor(0)
            if game_color.ColorMode == 1: # Is HSV
                game_color = game_color.ToRgb()
                
            color = [game_color.Red, game_color.Green, game_color.Blue, game_color.Alpha]
        
        return color
        
    def _image_from_parameter(self, parameter: OptionParameter, return_none_if_default=False, *, sampler=None):
        """Saves an image (or gets the already existing one) from a shader parameter element"""
        element = None
        bitmap_path = None
        from .shader_address import read_address_modes
        wrap_mode = read_address_modes(None, getattr(parameter, 'default_address_mode', 0))
        for element in self.block_parameters.Elements:
            if element.Fields[0].GetStringData() == parameter.name:
                break
        else:
            if not self.corinth and self.reference.Path:
                with ShaderTag(path=self.reference.Path) as shader:
                    shader.always_extract_bitmaps = self.always_extract_bitmaps
                    return shader._image_from_parameter(parameter, sampler=sampler)
            else:
                if return_none_if_default:
                    return
                else:
                    bitmap_path = parameter.default_bitmap
                    element = None
                    if bitmap_path is None:
                        return
        
        if element is not None and sampler is not None and self.game in {'halo3', 'halo3odst', 'reach'}:
            flags = element.SelectField('bitmap flags')
            mode = element.SelectField('bitmap filter mode')
            if flags is not None and mode is not None and flags.Data & 1:
                # The nearest explicit filter wins when the image comes from a parent.
                sampler.setdefault('filter', mode.Data)
        if bitmap_path is None:
            bitmap_path = element.SelectField('bitmap').Path

        if bitmap_path is None:
            if not self.corinth and self.reference.Path:
                with ShaderTag(path=self.reference.Path) as shader:
                    shader.always_extract_bitmaps = self.always_extract_bitmaps
                    result = shader._image_from_parameter(parameter, sampler=sampler)
                    if result is not None:
                        image, modes, count = result
                        return image, read_address_modes(element, modes), count
                    
            if not return_none_if_default:
                bitmap_path = parameter.default_bitmap
        if element is not None:
            wrap_mode = read_address_modes(element, getattr(parameter, 'default_address_mode', 0))
                    
                
        if bitmap_path is None:
            return
        
        if not os.path.exists(bitmap_path.Filename):
            return
        
        info = bitmap_to_image(bitmap_path.Filename, self.always_extract_bitmaps)
                
        return info.image, wrap_mode, info.sequence_length
    
    def _normal_type_from_parameter_name(self, name):
        if not self.corinth:
            return NormalType.DIRECTX # Halo CE through Reach use DirectX normals
        if type(name) == str:
            element = self._Element_from_field_value(self.block_parameters, 'parameter name', name)
        else:
            for n in name:
                 element = self._Element_from_field_value(self.block_parameters, 'parameter name', n)
                 if element: break
        if element is None:
            return NormalType.OPENGL
        bitmap_path = element.SelectField('bitmap').Path
        if bitmap_path:
            system_bitmap_path = Path(self.tags_dir, bitmap_path.RelativePathWithExtension)
            if not os.path.exists(system_bitmap_path):
                return NormalType.OPENGL
            try:
                with BitmapTag(path=bitmap_path) as bitmap:
                    return bitmap.normal_type()
            except:
                return NormalType.OPENGL
        else:
            return NormalType.OPENGL
                
    def _value_from_parameter(self, parameter: OptionParameter, value_type: AnimatedParameterType):
        default_value = parameter.default
        # A tag can retain both RGB and ARGB rows after switching options.
        # Prefer the active declaration, but keep a lone older tint usable.
        color_type = None
        if self.game in {'halo3', 'halo3odst', 'reach'}:
            color_type = {1: 'color', 5: 'argb color'}.get(parameter.type)
        element = None
        for candidate in self.block_parameters.Elements:
            if candidate.Fields[0].GetStringData() != parameter.name:
                continue
            if element is None:
                element = candidate
            if color_type is None or candidate.SelectField('parameter type').GetStringData() == color_type:
                element = candidate
                break
        if element is None:
            if not self.corinth and self.reference.Path:
                with ShaderTag(path=self.reference.Path) as shader:
                    return shader._value_from_parameter(parameter, value_type)
            return default_value

        match parameter.type:
            case 2:
                default_value = element.SelectField("real").Data
            case 3:
                default_value = element.SelectField(r"int\bool").Data
            case 4:
                default_value = bool(element.SelectField(r"int\bool").Data)

        for element in element.SelectField(self.function_parameters).Elements:
            if element.Fields[0].Value != value_type.value:
                continue
            func = Function()
            func.from_element(element, self.animated_function)
            return func

        # Integer and boolean overrides are stored directly, including zero.
        # A local entry must win over the reference even without a function.
        # Reals retain their separate legacy-field/function inheritance rules.
        if value_type == AnimatedParameterType.VALUE and parameter.type in {3, 4}:
            return default_value

        if not self.corinth and self.reference.Path:
            with ShaderTag(path=self.reference.Path) as shader:
                return shader._value_from_parameter(parameter, value_type)
        else:
            return default_value
    
    def _set_alpha(self, alpha_type, blender_material):
        if alpha_type == 'blend':
            blender_material.surface_render_method = 'BLENDED'
        else:
            blender_material.surface_render_method = 'DITHERED'
            
    def _alpha_type(self, alpha_test, blend_mode):
        if blend_mode > 0:
            return 'blend'
        elif alpha_test > 0:
            return 'clip'
        else:
            return ''
    
    def _to_nodes_bsdf(self, blender_material: bpy.types.Material):
        tree = blender_material.node_tree
        nodes = tree.nodes
        # Clear it out
        nodes.clear()
        # Make the BSDF and Output
        output = nodes.new(type='ShaderNodeOutputMaterial')
        output.location = Vector((300, 0))
        bsdf = nodes.new(type='ShaderNodeBsdfPrincipled')
        tree.links.new(input=output.inputs[0], output=bsdf.outputs[0])
        albedo_enum = self._option_value_from_index(0)
        bump_mapping_enum = self._option_value_from_index(1)
        alpha_test_enum = self._option_value_from_index(2)
        specular_mask_enum = self._option_value_from_index(3)
        self_illumination_enum = self._option_value_from_index(6)
        blend_mode_enum = self._option_value_from_index(7)
        alpha_blend_source_enum = self._option_value_from_index(11)
        alpha_type = self._alpha_type(alpha_test_enum, blend_mode_enum)
        diffuse = None
        normal = None
        specular = None
        self_illum = None
        alpha = None
        if albedo_enum == 2:
            diffuse = BSDFParameter(tree, bsdf, bsdf.inputs[0], 'ShaderNodeRGB', data=self._color_from_parameter_name('albedo_color'))
        else:
            diffuse = BSDFParameter(tree, bsdf, bsdf.inputs[0], 'ShaderNodeTexImage', data=self._image_from_parameter_name('base_map'), mapping=self._mapping_from_parameter_name('base_map'), diffalpha=bool(alpha_type))
            if not diffuse.data:
                diffuse = BSDFParameter(tree, bsdf, bsdf.inputs[0], 'ShaderNodeRGB', data=self._color_from_parameter_name('albedo_color'))

        if bump_mapping_enum > 0:
            normal = BSDFParameter(tree, bsdf, bsdf.inputs['Normal'], 'ShaderNodeTexImage', data=self._image_from_parameter_name('bump_map', True), normal_type=self._normal_type_from_parameter_name('bump_map'), mapping=self._mapping_from_parameter_name('bump_map'))
            if not normal.data:
                normal = None
                
        if specular_mask_enum == 3:
            specular = BSDFParameter(tree, bsdf, bsdf.inputs['Specular IOR Level'], 'ShaderNodeTexImage', data=self._image_from_parameter_name('specular_mask_texture'), mapping=self._mapping_from_parameter_name('specular_mask_texture'))
            if not specular.data:
                specular = None
        elif specular_mask_enum > 0 and diffuse and type(diffuse.data) == bpy.types.Image:
            diffuse.diffspec = True
            
        if self_illumination_enum > 0:
            if self_illumination_enum == 4 and diffuse and type(diffuse.data) == bpy.types.Image:
                diffuse.diffillum = True
            else:
                self_illum = BSDFParameter(tree, bsdf, bsdf.inputs['Emission Color'], 'ShaderNodeTexImage', data=self._image_from_parameter_name(self.self_illum_map_names), mapping=self._mapping_from_parameter_name(self.self_illum_map_names))
            if self_illum and self_illum.data:
                bsdf.inputs['Emission Strength'].default_value = 1
                intensity_element = self._Element_from_field_value(self.block_parameters, 'parameter name', 'self_illum_intensity')
                if intensity_element:
                    value_element = self._Element_from_field_value(intensity_element.SelectField('animated parameters'), 'type', 0)
                    if value_element:
                        bsdf.inputs['Emission Strength'].default_value = value_element.SelectField(self.animated_function).Value.ClampRangeMin
            else:
                self_illum = None
                
        if alpha_type:
            if alpha_blend_source_enum > 1:
                alpha = BSDFParameter(tree, bsdf, bsdf.inputs['Alpha'], 'ShaderNodeTexImage', data=self._image_from_parameter_name('opacity_texture'), mapping=self._mapping_from_parameter_name('opacity_texture'))
            elif diffuse and diffuse.data and type(diffuse.data) == bpy.types.Image:
                diffuse.diffalpha = True
            
        if diffuse:
            diffuse.build(Vector((-300, 400)))
        if normal:
            normal.build(Vector((-200, 100)))
        if specular:
            specular.build(Vector((-300, -200)))
        if self_illum:
            self_illum.build(Vector((-300, -500)))
        if alpha:
            alpha.build(Vector((-600, 300)))
            
        self._set_alpha(alpha_type, blender_material)
        
        
    def get_diffuse_bitmap_data_for_granny(self) -> None | tuple:
        fill_alpha = True
        calc_blue = False
        # has_normal = self.block_options.Elements[1].Fields[0].Data > 0
        for element in self.block_parameters.Elements:
            match element.Fields[0].GetStringData():
                case "base_map":
                    fill_alpha = self.block_options.Elements[7].Fields[0].Data < 1
                # case "bump_map":
                #     if has_normal:
                #         calc_blue = True
                #     else: continue
                case _:
                    continue
                    
            p = element.SelectField("bitmap").Path
            if not p:
                continue
            full_path = p.Filename
            if not os.path.exists(full_path):
                continue
            
            bitmap_path = element.SelectField("bitmap").Path.RelativePathWithExtension
            with BitmapTag(path=bitmap_path) as bitmap:
                return bitmap.get_granny_data(fill_alpha, calc_blue)
            
    def _tiling_from_animated_parameters(self, tree: bpy.types.NodeTree, parameter: OptionParameter):
        animated_parameters = {}

        if not self.corinth and self.reference.Path:
            with ShaderTag(path=self.reference.Path) as shader:
                shader._recursive_tiling_parameters_get(parameter, animated_parameters)
                
        for element in self.block_parameters.Elements:
            if element.Fields[0].GetStringData() == parameter.name:
                for element in element.SelectField(self.function_parameters).Elements:
                    value_type = AnimatedParameterType(element.Fields[0].Value)
                    if value_type in {AnimatedParameterType.SCALE_UNIFORM, AnimatedParameterType.SCALE_X, AnimatedParameterType.SCALE_Y, AnimatedParameterType.TRANSLATION_X, AnimatedParameterType.TRANSLATION_Y}:
                        func = Function()
                        func.from_element(element, self.animated_function)
                        # if value_type == AnimatedParameterType.TRANSLATION_Y and ap.clamp_min != 0:
                        #     ap.clamp_min = -3.669 * ap.clamp_min -33.125
                        animated_parameters[value_type] = func
        
        if animated_parameters:
            node = tree.nodes.new('ShaderNodeGroup')
            # The shader-wide rotation option also appears on ordinary tiled
            # textures (e.g. Reach Spartan detail maps). Only use the rotation
            # interpretation when this bitmap authors SCALE_X, its angle;
            # otherwise the rotate group silently drops uniform/Y scaling.
            if self.has_rotating_bitmaps and AnimatedParameterType.SCALE_X in animated_parameters:
                # SCALE X = the angle of rotation
                # TRANSLATION X, TRANSLATION Y = vector of the center of rotation
                node.node_tree = utils.add_node_from_resources("shared_nodes", 'Texture Rotate')
                for value_type, ap in animated_parameters.items():
                    if value_type not in {AnimatedParameterType.SCALE_X, AnimatedParameterType.TRANSLATION_X, AnimatedParameterType.TRANSLATION_Y}:
                        continue
                    self._setup_input_with_function(node.inputs[RotateNodeInputs[value_type.name].value], ap, uses_time=True)
            else:
                node.node_tree = utils.add_node_from_resources("shared_nodes", 'Texture Tiling')
                for value_type, ap in animated_parameters.items():
                    self._setup_input_with_function(node.inputs[TilingNodeInputs[value_type.name].value], ap, uses_time=True)
                    
            self.add_texcoord_node(tree, node.inputs[-1])
            return node
    
    def _recursive_tiling_parameters_get(self, parameter: OptionParameter, animated_parameters: dict):
        # Resolve ancestors first so the nearest override wins.
        if not self.corinth and self.reference.Path:
            with ShaderTag(path=self.reference.Path) as shader:
                shader._recursive_tiling_parameters_get(parameter, animated_parameters)
        for element in self.block_parameters.Elements:
            if element.Fields[0].GetStringData() == parameter.name:
                for element in element.SelectField(self.function_parameters).Elements:
                    value_type = AnimatedParameterType(element.Fields[0].Value)
                    if value_type in {AnimatedParameterType.SCALE_UNIFORM, AnimatedParameterType.SCALE_X, AnimatedParameterType.SCALE_Y, AnimatedParameterType.TRANSLATION_X, AnimatedParameterType.TRANSLATION_Y}:
                        func = Function()
                        func.from_element(element, self.animated_function)
                        animated_parameters[value_type] = func
                    
    def group_set_image(self, tree: bpy.types.NodeTree, node: bpy.types.Node, parameter: OptionParameter, channel_type=ChannelType.DEFAULT, specified_input=None):
        from ..tools.texture_source import set_source
        camera = parameter.name in getattr(self, '_camera_import_parameters', ())
        sampler = {}
        result = self._image_from_parameter(parameter, sampler=sampler)
        if result is None:
            if not camera:
                return
            result = (None, 'REPEAT', 1)
        
        data, wrap_mode, sequence_length = result
        
        if data is None and not camera:
            return
        
        is_equirectangular = data is not None and "equirectangular" in data.name
        
        if is_equirectangular:
            data_node = tree.nodes.new('ShaderNodeTexEnvironment')
        else:
            data_node = tree.nodes.new('ShaderNodeTexImage')
            if isinstance(wrap_mode, str):
                data_node.extension = wrap_mode
            else:
                data_node['foundry_address_modes'] = list(wrap_mode)
            
        data_node.image = data
        if 'filter' in sampler:
            data_node['foundry_bitmap_filter'] = sampler['filter']
        set_source(data_node, camera)
        data_node['foundry_shader_parameter'] = parameter.name
        if camera:
            data_node.label = parameter.ui_name or parameter.name
        
        if sequence_length > 1:
            value = self._value_from_parameter(parameter, AnimatedParameterType.FRAME_INDEX)
            if not isinstance(value, Function):
                constant = Function()
                constant.clamp_min = float(value) if isinstance(value, (float, int)) else 0.0
                value = constant
            self._setup_sequence_driver(tree, data_node, sequence_length, value)
        
        input_map = {i.name.lower(): i for i in node.inputs}
        
        if specified_input is None:
            match channel_type:
                case ChannelType.DEFAULT:
                    tree.links.new(input=input_map[parameter.ui_name], output=data_node.outputs[0])
                case ChannelType.RGB:
                    tree.links.new(input=input_map[f"{parameter.ui_name}.rgb"], output=data_node.outputs[0])
                case ChannelType.ALPHA:
                    tree.links.new(input=input_map[f"{parameter.ui_name}.a"], output=data_node.outputs[1])
                case ChannelType.RGB_ALPHA:
                    tree.links.new(input=input_map[f"{parameter.ui_name}.rgb"], output=data_node.outputs[0])
                    tree.links.new(input=input_map[f"{parameter.ui_name}.a"], output=data_node.outputs[1])
        else:
            match channel_type:
                case ChannelType.DEFAULT | ChannelType.RGB:
                    main_input = node.inputs[specified_input] if isinstance(specified_input, int) else input_map[specified_input]
                    tree.links.new(input=main_input, output=data_node.outputs[0])
                    alpha_input = node.inputs.get(f"{main_input.name}_alpha")
                    if alpha_input is not None:
                        if is_equirectangular:
                            data_node = tree.nodes.new('ShaderNodeTexImage')
                            data_node.image = data
                            set_source(data_node, camera)
                            data_node['foundry_shader_parameter'] = parameter.name
                            
                        tree.links.new(input=alpha_input, output=data_node.outputs[1])
                            
                case ChannelType.ALPHA:
                    tree.links.new(input=node.inputs[specified_input] if isinstance(specified_input, int) else input_map[specified_input], output=data_node.outputs[1])
        
        tiling_node = self._tiling_from_animated_parameters(tree, parameter)
        if tiling_node is None:
            if self.generated_uvs:
                self.add_texcoord_node(tree, data_node.inputs[0])
        else:
            tree.links.new(input=data_node.inputs[0], output=tiling_node.outputs[0])
        if not is_equirectangular and self.game not in {'halo3', 'halo3odst', 'reach'}:
            from .shader_address import setup_address
            setup_address(tree, data_node, wrap_mode)
            
        return data_node
    
    def _add_group_node(self, tree: bpy.types.NodeTree, nodes: bpy.types.Nodes, name: str) -> bpy.types.Node:
        node = nodes.new(type='ShaderNodeGroup')
        if self.game in {'halo3', 'halo3odst'}:
            prefix = 'foundry_h3odst.' if self.game == 'halo3odst' else 'foundry_h3.'
            name = name.replace('foundry_reach.', prefix, 1)
            resource = 'h3_nodes'
        else:
            resource = 'reach_nodes'
        node.node_tree = utils.add_node_from_resources(resource, name)
        return node

    def _setup_palette_vector_node(self, tree: bpy.types.NodeTree, group_node: bpy.types.Node) -> bpy.types.Node | None:
        palette_vector_node = self._add_group_node(tree, tree.nodes, self.palette_vector_node_name)
        if palette_vector_node.node_tree is None:
            tree.nodes.remove(palette_vector_node)
            return None

        self.populate_chiefster_node(tree, palette_vector_node)

        palette_input = group_node.inputs.get("palette.rgb")
        if palette_input is None:
            palette_input = group_node.inputs.get("palette")
        if palette_input is None:
            return palette_vector_node

        palette_node = utils.find_linked_node(group_node, palette_input.name.lower(), "TEX_IMAGE")
        if palette_node is None:
            return palette_vector_node

        vector_input = palette_node.inputs.get("Vector")
        vector_output = palette_vector_node.outputs.get("Vector")
        if vector_input is not None and vector_output is not None:
            tree.links.new(input=vector_input, output=vector_output)

        return palette_vector_node

    def _setup_h3_cubemap_reflector(self, tree, group_node):
        cubemap_input = group_node.inputs.get("environment_map.rgb")
        if cubemap_input is None or not cubemap_input.is_linked:
            return
        cubemap = cubemap_input.links[0].from_node
        if cubemap.type != 'TEX_ENVIRONMENT':
            return

        odst = getattr(self, 'game', 'halo3') == 'halo3odst'
        reflector_name = (('foundry_h3odst' if odst else 'foundry_h3') + '.shader_terrain - cubemap reflector'
                          if group_node.node_tree.name.startswith(('foundry_h3.shader_terrain', 'foundry_h3odst.shader_terrain'))
                          else 'foundry_h3.shader_water - cubemap reflector'
                          if group_node.node_tree.name.startswith(('foundry_h3.shader_water', 'foundry_h3odst.shader_water'))
                          else ('foundry_h3odst' if odst else 'foundry_h3') + ' - cubemap reflector')
        if self.game == 'reach':
            reflector_name = ('foundry_reach.shader_water - cubemap reflector'
                              if group_node.node_tree.name.startswith('foundry_reach.shader_water')
                              else 'foundry_reach.shader_terrain - cubemap reflector'
                              if group_node.node_tree.name.startswith('foundry_reach.shader_terrain')
                              else 'foundry_reach - cubemap reflector')
        reflector = self._add_group_node(tree, tree.nodes, reflector_name)
        if reflector.node_tree is None:
            tree.nodes.remove(reflector)
            return
        # Share the shader's textures, masks and selected bump mode, including
        # detail bump inputs and their animated coefficients.
        for socket in reflector.inputs:
            source = group_node.inputs.get(socket.name)
            if source is None:
                source = group_node.inputs.get(socket.name + '.rgb')
            if source is None:
                continue
            value = source.default_value
            if socket.name == 'bump_mapping' and self.game != 'reach':
                # The reflector resource uses Reach names for H3's masked
                # detail modes; their menu positions and behavior match.
                value = {'detail_blend': 'detail_masked',
                         'three_detail_blend': 'detail_plus_detail_masked'}.get(value, value)
            socket.default_value = value
            if source.is_linked:
                tree.links.new(source.links[0].from_socket, socket)
        vector = reflector.outputs['Vector']
        tree.links.new(vector, cubemap.inputs['Vector'])

        alpha_input = group_node.inputs.get('environment_map.a')
        if alpha_input is None or not alpha_input.is_linked:
            return
        alpha_texture = alpha_input.links[0].from_node
        if alpha_texture.type != 'TEX_IMAGE' or alpha_texture.image != cubemap.image:
            return
        # Environment textures expose colour only. Store alpha as linear RGB
        # so it can be sampled with exactly the same reflection vector.
        from array import array
        image = cubemap.image
        alpha_name = f'{image.name} - cubemap alpha'
        alpha_image = bpy.data.images.get(alpha_name)
        if alpha_image is None:
            pixels = array('f', [0.0]) * (image.size[0] * image.size[1] * 4)
            image.pixels.foreach_get(pixels)
            for index in range(0, len(pixels), 4):
                alpha = pixels[index + 3]
                pixels[index:index + 4] = array('f', (alpha, alpha, alpha, 1.0))
            alpha_image = bpy.data.images.new(alpha_name, width=image.size[0], height=image.size[1], float_buffer=True)
            set_bitmap_color_space(alpha_image, DATA)
            alpha_image.pixels.foreach_set(pixels)
            alpha_image.pack()
        alpha_environment = tree.nodes.new('ShaderNodeTexEnvironment')
        alpha_environment.image = alpha_image
        alpha_environment.label = 'cubemap alpha'
        alpha_environment.interpolation = cubemap.interpolation
        alpha_environment.projection = cubemap.projection
        tree.links.new(vector, alpha_environment.inputs['Vector'])
        tree.links.new(alpha_environment.outputs['Color'], alpha_input)
        if not any(output.is_linked for output in alpha_texture.outputs):
            tree.nodes.remove(alpha_texture)
    
    def get_model_material_spec(self, node_material_model, uses_spec_exponent_min_max: bool):
        for element in self.block_parameters.Elements:
            if element.Fields[0].GetStringData() == "specular_color_by_angle":
                for animated_element in element.SelectField("animated parameters").Elements:
                    value = animated_element.SelectField(self.animated_function).Value
                    normal_color = value.GetColor(0)
                    if normal_color.ColorMode == 1:
                        normal_color = normal_color.ToRgb()
                    glancing_color = value.GetColor(1)
                    if glancing_color.ColorMode == 1:
                        glancing_color = glancing_color.ToRgb()
                        
                    node_material_model.inputs["glancing_specular_color"].default_value = glancing_color.Red, glancing_color.Green, glancing_color.Blue, 1
                    node_material_model.inputs["normal_specular_color"].default_value = normal_color.Red, normal_color.Green, normal_color.Blue, 1
                    node_material_model.inputs["specular_color_exponent"].default_value = value.GetExponent(0)
                    if uses_spec_exponent_min_max:
                        node_material_model.inputs["specular_color_exponent_min"].default_value = value.GetAmplitudeMin(0)
                        node_material_model.inputs["specular_color_exponent_max"].default_value = value.GetAmplitudeMax(0)
                    break
                else:
                    if self.reference.Path:
                        with ShaderTag(path=self.reference.Path) as shader:
                            shader.get_model_material_spec(node_material_model, uses_spec_exponent_min_max)
                break
        else:
            if self.reference.Path:
                with ShaderTag(path=self.reference.Path) as shader:
                    shader.get_model_material_spec(node_material_model, uses_spec_exponent_min_max)
    
    # def _add_group_material_model(self, tree: bpy.types.NodeTree, nodes: bpy.types.Nodes, name: str, supports_glancing_spec: bool, uses_spec_exponent_min_max: bool) -> bpy.types.Node:
    #     node_material_model = nodes.new(type="ShaderNodeGroup")
    #     node_material_model.node_tree = utils.add_node_from_resources("reach_nodes", f"material_model - {name}")
            
    #     self.populate_chiefster_node(tree, node_material_model)
        
    #     # specular color has be dealt with specially
    #     if supports_glancing_spec:
    #         self.get_model_material_spec(node_material_model, uses_spec_exponent_min_max)

    #     return node_material_model
    
    def add_texcoord_node(self, tree, input):
        nodes = tree.nodes
        node = nodes.new(type="ShaderNodeTexCoord" if self.generated_uvs else "ShaderNodeUVMap")
        if self.generated_uvs:
            vec_node = nodes.new(type="ShaderNodeVectorRotate")
            vec_node.rotation_type = 'Z_AXIS'
            vec_node.inputs[1].default_value = 0.5, 0.5, 0.5
            vec_node.inputs[3].default_value = radians(90)
            tree.links.new(input=vec_node.inputs[0], output=node.outputs[0])
            tree.links.new(input=input, output=vec_node.outputs[0])
        else:
            tree.links.new(input=input, output=node.outputs[0])

    def _misc_rotates_bitmaps(self):
        option = self._option_value_from_index(9)
        if self.game in {'halo3', 'halo3odst'}:
            return option == H3Misc.FIRST_PERSON_NEVER_W_ROTATING_BITMAPS.value
        return option == Misc.ROTATING_BITMAPS_SUPER_SLOW.value
    
    def _to_nodes_group(self, blender_material: bpy.types.Material):
        # Get options
        e_albedo = Albedo(self._option_value_from_index(0))
        e_bump_mapping = BumpMapping(self._option_value_from_index(1))
        e_alpha_test = AlphaTest(self._option_value_from_index(2))
        e_specular_mask = SpecularMask(self._option_value_from_index(3))
        material_model_enum = H3MaterialModel if self.game in {'halo3', 'halo3odst'} else MaterialModel
        e_material_model = material_model_enum(self._option_value_from_index(4))
        environment_mapping_enum = H3EnvironmentMapping if self.game in {'halo3', 'halo3odst'} else EnvironmentMapping
        e_environment_mapping = environment_mapping_enum(self._option_value_from_index(5))
        e_self_illumination = SelfIllumination(self._option_value_from_index(6))
        e_blend_mode = BlendMode(self._option_value_from_index(7))
        e_alpha_blend_source = AlphaBlendSource(self._option_value_from_index(11))
        
        self.has_rotating_bitmaps = self._misc_rotates_bitmaps()

        if self.game in {'halo3', 'halo3odst'} and e_specular_mask == SpecularMask.SPECULAR_MASK_MULT_DIFFUSE:
            utils.print_warning('Unsupported H3/ODST specular mask: MULT_DIFFUSE. Using FROM_DIFFUSE instead')
            e_specular_mask = SpecularMask.SPECULAR_MASK_FROM_DIFFUSE
        
        if e_material_model.value > 4 and e_material_model not in {H3MaterialModel.GLASS, H3MaterialModel.SINGLE_LOBE_PHONG}:
            old_model = e_material_model.name
            e_material_model = material_model_enum.COOK_TORRANCE
            utils.print_warning(f"Unsupported material model : {old_model}. Using {e_material_model.name} instead")
            
        if e_bump_mapping.value > 4:
            old_bump = e_bump_mapping.name
            e_bump_mapping = BumpMapping.STANDARD
            utils.print_warning(f"Unsupported bump mapping : {old_bump}. Using {e_bump_mapping.name} instead")
            
        if e_environment_mapping.value > 2:
            old_env = e_environment_mapping.name
            e_environment_mapping = environment_mapping_enum.DYNAMIC
            utils.print_warning(f"Unsupported environment mapping : {old_env}. Using {e_environment_mapping.name} instead")
            
        # if e_blend_mode.value > BlendMode.DOUBLE_MULTIPLY.value:
        #     old_blend = e_blend_mode.name
        #     e_blend_mode = BlendMode.ALPHA_BLEND
        #     utils.print_warning(f"Unsupported blend mode : {old_blend}. Using {e_blend_mode.name} instead")
        
        self.shader_parameters = {}
        self.shader_parameters.update(self.category_parameters["albedo"][utils.game_str(e_albedo.name)])
        self.shader_parameters.update(self.category_parameters["bump_mapping"][utils.game_str(e_bump_mapping.name)])
        self.shader_parameters.update(self.category_parameters["alpha_test"][utils.game_str(e_alpha_test.name)])
        self.shader_parameters.update(self.category_parameters["specular_mask"].get(utils.game_str(e_specular_mask.name), {}))
        self.shader_parameters.update(self.category_parameters["material_model"][utils.game_str(e_material_model.name)])
        self.shader_parameters.update(self.category_parameters["environment_mapping"][utils.game_str(e_environment_mapping.name)])
        self_illumination_option = self._group_option_key('self_illumination', e_self_illumination)
        self.shader_parameters.update(self.category_parameters["self_illumination"][self_illumination_option])
        self.shader_parameters.update(self.category_parameters["blend_mode"][utils.game_str(e_blend_mode.name)])
        alpha_blend_source = self.category_parameters.get("alpha_blend_source")
        if alpha_blend_source is not None:
            self.shader_parameters.update(
                alpha_blend_source[utils.game_str(e_alpha_blend_source.name)])
        self.true_parameters = {option.ui_name: option for option in self.shader_parameters.values()}

        tree = blender_material.node_tree
        nodes = tree.nodes
        # Clear it out
        nodes.clear()
        
        illum_uses_diffuse = e_self_illumination in {SelfIllumination.FROM_DIFFUSE, SelfIllumination.SELF_ILLUM_TIMES_DIFFUSE}
        has_illum = e_self_illumination != SelfIllumination.OFF
        has_albedo = not (e_albedo == Albedo.CONSTANT_COLOR and has_illum and not illum_uses_diffuse)
        
        group_node = self._add_group_node(tree, nodes, f"foundry_reach.shader")
        
        group_node.inputs[0].default_value = e_albedo.name.lower().strip('_')
        group_node.inputs[1].default_value = e_bump_mapping.name.lower().strip('_')
        group_node.inputs[2].default_value = e_alpha_test.name.lower().strip('_')
        group_node.inputs[3].default_value = e_specular_mask.name.lower().strip('_')
        group_node.inputs[4].default_value = e_material_model.name.lower().strip('_')
        group_node.inputs[5].default_value = e_environment_mapping.name.lower().strip('_')
        group_node.inputs[6].default_value = self_illumination_option
        group_node.inputs[7].default_value = e_blend_mode.name.lower().strip('_')
        
        uses_palette_vector = (self.game not in {'halo3', 'halo3odst'}
                               and self._self_illumination_uses_palette_vector(e_self_illumination))
        excluded_parameters = self.palette_vector_parameters if uses_palette_vector else frozenset()
        self.populate_chiefster_node(tree, group_node, 8, excluded_parameters)
        if self.game in {'halo3', 'halo3odst'}:
            self._setup_h3_cubemap_reflector(tree, group_node)
        if uses_palette_vector:
            self._setup_palette_vector_node(tree, group_node)
        
        if has_albedo and e_albedo in {Albedo.FOUR_CHANGE_COLOR, Albedo.FOUR_CHANGE_COLOR_APPLYING_TO_SPECULAR, Albedo.TWO_CHANGE_COLOR}:
            node_cc_primary = nodes.new(type="ShaderNodeAttribute")
            node_cc_primary.attribute_name = "Primary Color"
            node_cc_primary.attribute_type = 'INSTANCER'
            tree.links.new(input=group_node.inputs["Primary Color"], output=node_cc_primary.outputs[0])
            node_cc_secondary = nodes.new(type="ShaderNodeAttribute")
            node_cc_secondary.attribute_name = "Secondary Color"
            node_cc_secondary.attribute_type = 'INSTANCER'
            tree.links.new(input=group_node.inputs["Secondary Color"], output=node_cc_secondary.outputs[0])
            
            if e_albedo != Albedo.TWO_CHANGE_COLOR:
                node_cc_tertiary = nodes.new(type="ShaderNodeAttribute")
                node_cc_tertiary.attribute_name = "Tertiary Color"
                node_cc_tertiary.attribute_type = 'INSTANCER'
                tree.links.new(input=group_node.inputs["Tertiary Color"], output=node_cc_tertiary.outputs[0])
                node_cc_quaternary = nodes.new(type="ShaderNodeAttribute")
                node_cc_quaternary.attribute_name = "Quaternary Color"
                node_cc_quaternary.attribute_type = 'INSTANCER'
                tree.links.new(input=group_node.inputs["Quaternary Color"], output=node_cc_quaternary.outputs[0])
            
        if e_self_illumination in {SelfIllumination.CHANGE_COLOR, SelfIllumination.CHANGE_COLOR_DETAIL}:
            node_cc_primary = nodes.new(type="ShaderNodeAttribute")
            node_cc_primary.attribute_name = "Primary Color"
            node_cc_primary.attribute_type = 'INSTANCER'
            tree.links.new(input=group_node.inputs["Primary Color"], output=node_cc_primary.outputs[0])
            
        if e_blend_mode.value > 0 or e_alpha_test.value > 0:
            blender_material.surface_render_method = 'BLENDED'
            group_node.inputs["material is two-sided"].default_value = True
            
        if (self.game not in {'halo3', 'halo3odst'} and
                e_material_model in {MaterialModel.COOK_TORRANCE, MaterialModel.TWO_LOBE_PHONG, MaterialModel.ORGANISM}):
            self.get_model_material_spec(group_node, True)
        
        # Make the Output
        node_output = nodes.new(type='ShaderNodeOutputMaterial')

        # Link to output
        tree.links.new(input=node_output.inputs[0], output=group_node.outputs[0])
        
    def _setup_input_with_function(self, end_input, data: float | tuple | Function | int | bool, for_alpha=False, uses_time=False, color_no_alpha=False):
        tree: bpy.types.NodeTree = end_input.id_data
        if not isinstance(data, Function):
            if isinstance(data, tuple):
                if color_no_alpha:
                    end_input.default_value = data
                else:
                    if for_alpha:
                        end_input.default_value = data[1]
                    else:
                        end_input.default_value = data[0]
            elif isinstance(data, float) or isinstance(data, int) or isinstance(data, bool):
                match end_input.type:
                    case 'FLOAT' | 'ROTATION' | 'VALUE':
                        end_input.default_value = float(data)
                    case 'BOOLEAN':
                        end_input.default_value = bool(data)
                    case 'INT':
                        end_input.default_value = int(data)
                        
            return
        
        if data.master_type == FunctionEditorMasterType.Basic and not data.is_ranged and not data.output_modifier:
            if data.color_type != FunctionEditorColorGraphType.Scalar and end_input.type == 'RGBA':
                end_input.default_value = data.colors[0]
            elif data.color_type == FunctionEditorColorGraphType.Scalar and end_input.type in {'VALUE', 'INT', 'BOOLEAN', 'ROTATION'}:
                if end_input.type == 'INT':
                    end_input.default_value = int(data.clamp_min)
                elif end_input.type == 'BOOLEAN':
                    end_input.default_value = bool(data.clamp_min)
                else:
                    end_input.default_value = data.clamp_min
            return
        
        # Keep material layouts readable; each tag function owns its small,
        # independent graph while common arithmetic stays in library helpers.
        group = bpy.data.node_groups.new('Shader function - ' + end_input.name, 'ShaderNodeTree')
        group['foundry_shader_function'] = True
        color = data.color_type != FunctionEditorColorGraphType.Scalar
        group.interface.new_socket('Color' if color else 'Value', in_out='OUTPUT',
                                   socket_type='NodeSocketColor' if color else 'NodeSocketFloat')
        output = group.nodes.new('NodeGroupOutput')
        group.links.new(data.to_blend_nodes(group, force_time_period=uses_time), output.inputs[0])
        from ..tools.node_layout import layout_nodes
        layout_nodes(group)
        function = tree.nodes.new('ShaderNodeGroup')
        function.node_tree = group
        function.label = end_input.name + ' function'
        if self.game in {'halo3', 'halo3odst', 'reach'} and hasattr(data.editor, 'to_bytes'):
            # The preview graph samples curves and cannot recover their original keys.
            function['foundry_render_function'] = {
                'mapping': data.editor.to_bytes().hex(),
                'input': data.input if data.uses_input else '',
                'range': data.range,
                'period': data.time_period,
            }
        if hasattr(data, 'h2_color_animation'):
            function['h2_color_animation'] = json.dumps(data.h2_color_animation)
        tree.links.new(function.outputs[0], end_input)
        for name in function_attributes(group):
            (self.game_functions if name in game_functions else self.object_functions).add(name)
    
    def populate_chiefster_node(self, tree: bpy.types.NodeTree, node: bpy.types.Node, start_input=0, excluded_parameters=frozenset()):
        last_parameter_name = None
        last_input_node = None
        
        for input in node.inputs[start_input:]:
            # H3 terrain calls both its category and bitmap "environment_map".
            # Category menus were already assigned by the H3 dispatcher; never
            # treat them as bitmap destinations during parameter population.
            if input.type == 'MENU':
                continue
            
            if not input.is_icon_visible:
                continue
            
            parameter_name_ui = input.name.lower() if "." not in input.name else input.name.partition(".")[0].lower()
            if "gamma curve" in parameter_name_ui:
                # if any(srgb_name in parameter_name_ui for srgb_name in srgb_names):
                #     input.default_value = 2.2
                # else:
                #     input.default_value = 1
                # if last_input_node.image.colorspace_settings.name == 'Non-Color':
                #     input.default_value = 1
                # else:
                #     input.default_value = 1.95
                last_parameter_name = None
                continue
            input: bpy.types.NodeGroupInput
            if parameter_name_ui in excluded_parameters:
                last_parameter_name = None
                last_input_node = None
                continue
            if parameter_name_ui == last_parameter_name and last_input_node is not None:
                # plug in alpha
                alpha_input = node.inputs.get(f"{parameter_name_ui}.a")
                if alpha_input is None:
                    alpha_input = node.inputs.get(f"{parameter_name_ui}.a/specular_mask.a")
                    
                if alpha_input is not None:
                    if last_input_node.type == 'TEX_ENVIRONMENT':
                        data_node = tree.nodes.new('ShaderNodeTexImage')
                        data_node.image = last_input_node.image
                        last_input_node = data_node
                    tree.links.new(input=alpha_input, output=last_input_node.outputs[1])
            elif parameter_name_ui == f"{last_parameter_name}_alpha":
                self._setup_input_with_function(input, self._value_from_parameter(self.true_parameters.get(last_parameter_name), AnimatedParameterType.ALPHA), True)
            else:
                # parameter_type = self._parameter_type_from_name(parameter_name)
                parameter = self.true_parameters.get(parameter_name_ui)
                if parameter is None:
                    last_parameter_name = None
                    continue
                parameter_type = ParameterType(parameter.type)
                match parameter_type:
                    case ParameterType.COLOR | ParameterType.ARGB_COLOR:
                        self._setup_input_with_function(input, self._value_from_parameter(parameter, AnimatedParameterType.COLOR), color_no_alpha=parameter_type == ParameterType.COLOR)
                    case ParameterType.REAL | ParameterType.INT | ParameterType.BOOL:
                        self._setup_input_with_function(input, self._value_from_parameter(parameter, AnimatedParameterType.VALUE))
                    case _:
                        if ".rgb" in input.name:
                            last_input_node = self.group_set_image(tree, node, parameter, ChannelType.RGB, input.name.lower())
                        elif ".a" in input.name:
                            last_input_node = self.group_set_image(tree, node, parameter, ChannelType.ALPHA, input.name.lower())
                        else:
                            last_input_node = self.group_set_image(tree, node, parameter, ChannelType.DEFAULT, input.name.lower())
                        
                last_parameter_name = parameter_name_ui
                
    def _parameter_type_from_name(self, name: str):
        for element in self.block_parameters.Elements:
            if element.Fields[0].GetStringData() == name:
                return ParameterType(element.Fields[1].Value)
                
        return ParameterType.NONE
                

class BSDFParameter:
    """Representation of a Halo Shader parameter element in Blender node form"""
    
    def __init__(self, tree, main_node, input, link_node_type, data=None, default_value=None, mapping=[], normal_type: NormalType = None, diffalpha=False, diffillum=False, diffspec=False):
        self.tree = tree
        self.main_node = main_node
        self.input = input
        self.link_node_type = link_node_type
        self.data = data
        self.default_value = default_value
        self.mapping = mapping
        self.normal_type = normal_type
        self.diffalpha = diffalpha
        self.diffillum = diffillum
        self.diffspec = diffspec
        
    
    def build(self, vector=Vector((0, 0))):
        if not (self.data or self.default_value) or self.data == self.default_value:
            return
        
        output_index = 0
        data_node = self.tree.nodes.new(self.link_node_type)
        data_node.location = vector
        if self.link_node_type == 'ShaderNodeTexImage':
            data_node.image = self.data
        elif self.link_node_type == 'ShaderNodeRGB':
            data_node.outputs[0].default_value = self.data
        
        if self.normal_type is not None:
            normal_map_node = self.tree.nodes.new('ShaderNodeNormalMap')
            normal_map_node.location = vector
            self.tree.links.new(input=self.input, output=normal_map_node.outputs[0])
            normal_map_node.convention = self.normal_type.name
            data_node.location.x = normal_map_node.location.x - 300
            data_node.location.y = normal_map_node.location.y
            self.tree.links.new(input=normal_map_node.inputs['Color'], output=data_node.outputs[0])

        elif self.link_node_type == 'ShaderNodeTexImage':
            self.tree.links.new(input=self.input, output=data_node.outputs[output_index])
            if self.diffspec:
                self.tree.links.new(input=self.main_node.inputs['Specular IOR Level'], output=data_node.outputs[1])
            if self.diffillum:
                self.tree.links.new(input=self.main_node.inputs['Emission Color'], output=data_node.outputs[1])
            if self.diffalpha:
                self.tree.links.new(input=self.main_node.inputs['Alpha'], output=data_node.outputs[1])
            
        if self.mapping:
            mapping_node = self.tree.nodes.new('ShaderNodeGroup')
            mapping_node.node_tree = utils.add_node_from_resources("shared_nodes", 'Texture Tiling')
            mapping_node.location.x = data_node.location.x - 300
            mapping_node.location.y = data_node.location.y
            try:
                scale_uni = self.mapping.get('scale_uni', 0)
                if scale_uni:
                    mapping_node.inputs[0].default_value = scale_uni
                scale_x = self.mapping.get('scale_x', 0)
                if scale_x:
                    mapping_node.inputs[1].default_value = scale_x
                scale_y = self.mapping.get('scale_y', 0)
                if scale_y:
                    mapping_node.inputs[2].default_value = scale_y
                    
                self.tree.links.new(input=data_node.inputs[0], output=mapping_node.outputs[0])
            except:
                pass
        
class ParameterType(Enum):
    NONE = -1
    BITMAP = 0
    COLOR = 1
    REAL = 2
    INT = 3
    BOOL = 4
    ARGB_COLOR = 5
        
        
