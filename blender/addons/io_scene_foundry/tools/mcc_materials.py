"""Per-character MCC material substitutions. Source tags are never edited."""
import json
from pathlib import Path
from types import MethodType


OVERRIDE_PROPERTY = 'foundry_mcc_material_override'


def apply_material_overrides(objects, overrides):
    copies = {}
    for ob in objects:
        if ob.type != 'MESH':
            continue
        for slot_index, slot in enumerate(ob.material_slots):
            original = slot.material
            if original is None:
                continue
            key = original.nwo.shader_path.replace('/', '\\').casefold()
            override = overrides.get(key)
            if override is None:
                continue
            material = copies.get(original)
            if material is None:
                material = original.copy()
                material.name = f'{original.name} [MCC {override["skin"]}]'
                material[OVERRIDE_PROPERTY] = json.dumps(override, sort_keys=True)
                copies[original] = material
            # Object slots keep other imports safe even when mesh data is shared.
            slot.link = 'OBJECT'
            slot.material = material
            if any(a['kind'] == 'projected' for a in override.get('external_textures', {}).values()):
                from ..tags.halo3_projected import prepare_uv
                prepare_uv(ob, slot_index, override['shader'])


def shader_override(material):
    value = material.get(OVERRIDE_PROPERTY)
    return json.loads(value) if value else {}


def external_image(asset):
    import bpy
    import numpy as np
    from ..mcc_assets import texture_pixels
    from ..tags.bitmap import BitmapTag
    from ..bitmap_color_space import LINEAR_REC709, set_bitmap_color_space
    for image in bpy.data.images:
        if (image.get('foundry_mcc_texture_asset') == asset['texture']
                and image.get('foundry_mcc_archive_fingerprint') == asset['fingerprint']):
            return image
    pixels, width, height, slices, srgb = texture_pixels(asset)
    if slices == 6:
        cube = pixels.reshape(6, height, width, 4)
        # UE stores DirectX cube faces: +X,-X,+Y,-Y,+Z,-Z.
        faces = dict(zip(('R', 'L', 'U', 'D', 'F', 'B'), cube))
        pixels = BitmapTag._cubemap_faces_to_equirectangular(faces, height * 2, width * 4, 'bilinear')
        height, width = pixels.shape[:2]
    rgba = pixels[::-1].astype(np.float32) / 255.
    if srgb:
        rgb = rgba[:, :, :3]
        rgba[:, :, :3] = np.where(rgb <= .04045, rgb / 12.92, ((rgb + .055) / 1.055) ** 2.4)
    image = bpy.data.images.new(asset['item'] + ('_equirectangular' if slices == 6 else '_MCC'),
                                width=width, height=height, alpha=True, float_buffer=True)
    set_bitmap_color_space(image, LINEAR_REC709)
    image.pixels.foreach_set(np.ascontiguousarray(rgba).ravel())
    image['foundry_mcc_texture_asset'] = asset['texture']
    image['foundry_mcc_archive_fingerprint'] = asset['fingerprint']
    image['foundry_mcc_archive_path'] = asset['pak']
    image.pack()
    return image


def finish_material(material, override):
    """Classic shaders expose their reflection bitmap directly in the graph."""
    asset = override.get('external_textures', {}).get('Reflection Cube Map')
    if asset is None or material.node_tree is None:
        return
    for node in material.node_tree.nodes:
        if node.type != 'TEX_ENVIRONMENT':
            continue
        if any(link.to_socket.name == 'Reflection Cube Map' for link in node.outputs['Color'].links):
            node.image = external_image(asset)
            node['foundry_mcc_visor'] = asset['item']


def configure_shader(shader, override):
    """Overlay the reader on this shader instance, including missing constants.

    A skin can supply parameters absent from the shader's own parameter block.
    Applying them after node generation would miss inherited/default inputs.
    """
    if not override:
        return
    from ..tags.connected_material import AnimatedParameterType, Function, FunctionEditorColorGraphType
    from ..tags.bitmap import bitmap_to_image
    from ..tags.shader_address import read_address_modes

    read_value = shader._value_from_parameter
    read_image = shader._image_from_parameter
    parameters = override.get('parameters', {})
    bitmaps = override.get('bitmaps', {})
    external = override.get('external_textures', {})
    shader._mcc_external_textures = external

    def value(self, parameter, value_type):
        constant = parameters.get(parameter.name)
        if constant is None:
            return read_value(parameter, value_type)
        if value_type == AnimatedParameterType.ALPHA:
            return float(constant[3])
        if value_type == AnimatedParameterType.COLOR:
            function = Function()
            function.color_type = FunctionEditorColorGraphType.OneColor
            function.colors[0] = tuple(constant)
            return function
        return float(constant[0])

    def image(self, parameter, return_none_if_default=False):
        if parameter.name in external:
            return external_image(external[parameter.name]), 'REPEAT', 1
        element = next((e for e in self.block_parameters.Elements
                        if e.Fields[0].GetStringData() == parameter.name), None)
        source = element.SelectField('bitmap').Path if element is not None else parameter.default_bitmap
        replacement = bitmaps.get(source.RelativePathWithExtension.replace('/', '\\').casefold()) if source else None
        if replacement is None:
            return read_image(parameter, return_none_if_default)
        info = bitmap_to_image(Path(self.tags_dir, replacement), self.always_extract_bitmaps)
        modes = read_address_modes(element, getattr(parameter, 'default_address_mode', 0))
        return info.image, modes, info.sequence_length

    shader._value_from_parameter = MethodType(value, shader)
    shader._image_from_parameter = MethodType(image, shader)
