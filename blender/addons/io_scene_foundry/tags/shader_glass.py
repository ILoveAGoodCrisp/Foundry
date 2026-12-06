


from enum import Enum
import bpy
from .. import utils
from .shader_converter import ShaderTag

# OPTION ENUMS
class Albedo(Enum):
    MAP = 0
    
class BumpMapping(Enum):
    OFF = 0
    STANDARD = 1
    DETAIL = 2
    DETAIL_BLEND = 3
    THREE_DETAIL_BLEND = 4
    STANDARD_WRINKLE = 5
    DETAIL_WRINKLE = 6
    
class MaterialModel(Enum):
    TWO_LOBE_PHONG = 0
    
class EnvironmentMapping(Enum):
    NONE = 0
    PER_PIXEL = 1
    DYNAMIC = 2
    FROM_FLAT_TEXTURE = 3
    
class AlphaBlendSource(Enum):
    FROM_ALBEDO_ALPHA_WITHOUT_FRESNEL = 0
    FROM_ALBEDO_ALPHA = 1
    FROM_OPACITY_MAP_ALPHA = 2
    FROM_OPACITY_MAP_RGB = 3
    FROM_OPACITY_MAP_ALPHA_AND_ALBEDO_ALPHA = 4

class ShaderGlassTag(ShaderTag):
    tag_ext = 'shader_glass'
    group_supported = True
    group_node_name = "foundry_reach.shader_glass"
    group_option_start_input = 5
    group_option_specs = (
        ("albedo", Albedo, 0, 0),
        ("bump_mapping", BumpMapping, 1, 1),
        ("material_model", MaterialModel, 2, 2),
        ("environment_mapping", EnvironmentMapping, 3, 3),
        ("alpha_blend_source", AlphaBlendSource, 4, 4),
    )
    
    default_parameter_bitmaps = None
    category_parameters = None
    
    def _to_nodes_bsdf(self, blender_material):
        # The H3 kit includes legacy glass tags without a glass definition.
        # Use the Reach glass interface for the preview and retain H3 identity
        # so manual conversion still assigns a destination shader and paths.
        if self.game not in {'halo3', 'halo3odst'}:
            return super()._to_nodes_bsdf(blender_material)
        from .connected_material import AnimatedParameterType
        from .halo3_shader_io import remember_render_settings
        from .render_method_option import OptionParameter
        from .shader_address import finalize_addresses

        remember_render_settings(self, blender_material)
        prefix = 'foundry_h3.' if self.game == 'halo3' else 'foundry_h3odst.'
        group_name = prefix + 'shader_glass'
        preview = bpy.data.node_groups.get(group_name)
        if preview is None:
            resource = utils.add_node_from_resources('reach_nodes', 'foundry_reach.shader_glass')
            if resource is None:
                return super()._to_nodes_bsdf(blender_material)
            preview = resource.copy()
            preview.name = group_name
            preview['foundry_material_game'] = self.game

        blender_material.use_nodes = True
        blender_material.surface_render_method = 'BLENDED'
        tree = blender_material.node_tree
        tree.nodes.clear()
        node = tree.nodes.new('ShaderNodeGroup')
        node.node_tree = preview
        node.inputs['albedo'].default_value = 'map'
        node.inputs['material_model'].default_value = 'two_lobe_phong'
        node.inputs['alpha_blend_source'].default_value = 'from_albedo_alpha'
        node.inputs['material is two-sided'].default_value = True
        for key, socket in (('tint_texture', 'base_map.rgb'), ('bump_map', 'bump_map'),
                            ('reflection_cubemap', 'environment_map.rgb')):
            parameter = OptionParameter(name=key, ui_name=key, type=0, default_bitmap=None, default=0.)
            texture = self.group_set_image(tree, node, parameter, specified_input=socket)
            if texture is None:
                continue
            if key == 'tint_texture':
                tree.links.new(texture.outputs['Alpha'], node.inputs['base_map.a'])
            elif key == 'bump_map':
                node.inputs['bump_mapping'].default_value = 'standard'
            else:
                node.inputs['environment_mapping'].default_value = 'per_pixel'
                coord = tree.nodes.new('ShaderNodeTexCoord')
                tree.links.new(coord.outputs['Reflection'], texture.inputs['Vector'])

        tint = OptionParameter(name='tint_color', type=1, default=(1., 1., 1., 1.))
        color = self._value_from_parameter(tint, AnimatedParameterType.COLOR)
        self._setup_input_with_function(node.inputs['albedo_color'], color, color_no_alpha=True)
        finalize_addresses(tree)
        output = tree.nodes.new('ShaderNodeOutputMaterial')
        tree.links.new(node.outputs['Shader'], output.inputs['Surface'])

    def _to_nodes_group(self, blender_material: bpy.types.Material):
        e_albedo = Albedo(self._option_value_from_index(0))
        e_bump_mapping = BumpMapping(self._option_value_from_index(1))
        e_material_model = MaterialModel(self._option_value_from_index(2))
        e_environment_mapping = EnvironmentMapping(self._option_value_from_index(3))
        e_alpha_blend_source = AlphaBlendSource(self._option_value_from_index(4))
            
        if e_environment_mapping.value > 2:
            old_env = e_environment_mapping.name
            e_environment_mapping = EnvironmentMapping.DYNAMIC
            utils.print_warning(f"Unsupported environment mapping : {old_env}. Using {e_environment_mapping.name} instead")
        
        self.shader_parameters = {}
        self.shader_parameters.update(self.category_parameters["albedo"][utils.game_str(e_albedo.name)])
        self.shader_parameters.update(self.category_parameters["bump_mapping"][utils.game_str(e_bump_mapping.name)])
        self.shader_parameters.update(self.category_parameters["material_model"][utils.game_str(e_material_model.name)])
        self.shader_parameters.update(self.category_parameters["environment_mapping"][utils.game_str(e_environment_mapping.name)])
        self.shader_parameters.update(self.category_parameters["alpha_blend_source"][utils.game_str(e_alpha_blend_source.name)])
        self.true_parameters = {option.ui_name: option for option in self.shader_parameters.values()}

        tree = blender_material.node_tree
        nodes = tree.nodes
        # Clear it out
        nodes.clear()
        
        group_node = self._add_group_node(tree, nodes, f"foundry_reach.shader_glass")
        
        group_node.inputs[0].default_value = e_albedo.name.lower().strip('_')
        group_node.inputs[1].default_value = e_bump_mapping.name.lower().strip('_')
        group_node.inputs[2].default_value = e_material_model.name.lower().strip('_')
        group_node.inputs[3].default_value = e_environment_mapping.name.lower().strip('_')
        group_node.inputs[4].default_value = e_alpha_blend_source.name.lower().strip('_')

        self.populate_chiefster_node(tree, group_node, 5)

        blender_material.surface_render_method = 'BLENDED'
        group_node.inputs["material is two-sided"].default_value = True
            
        # Make the Output
        node_output = nodes.new(type='ShaderNodeOutputMaterial')
        
        # Link to output
        tree.links.new(input=node_output.inputs[0], output=group_node.outputs[0])

