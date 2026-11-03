"""Reversible Principled previews, with optional lightweight terrain colours."""
from math import isfinite

import bpy


STATE = 'foundry_bsdf_source_assignments'
PREVIEW = 'foundry_simple_bsdf_material'
SIGNATURE = 'foundry_simple_bsdf_signature'
TERRAIN_SOURCE = 'foundry_simple_bsdf_terrain_source'
TERRAIN_ERROR = 'foundry_simple_bsdf_terrain_error'


def _simple_emission(material):
    source = material.get('foundry_area_light_source_material')
    if source is not None and source.get('foundry_simple_emission_material'):
        return True
    tree = material.node_tree
    if tree is None or len(tree.nodes) != 2:
        return False
    emission = next((node for node in tree.nodes if node.type == 'EMISSION'), None)
    output = next((node for node in tree.nodes if node.type == 'OUTPUT_MATERIAL' and node.is_active_output), None)
    return bool(emission and output and output.inputs['Surface'].is_linked
                and output.inputs['Surface'].links[0].from_node == emission
                and not emission.inputs['Color'].is_linked and not emission.inputs['Strength'].is_linked)


def _parameters(material, material_colors):
    if not material_colors:
        return (.8, .8, .8, .5, 0.)
    color, roughness, metallic = tuple(material.diffuse_color[:3]), material.roughness, material.metallic
    tree = material.node_tree
    if tree is not None:
        output = next((node for node in tree.nodes if node.type == 'OUTPUT_MATERIAL' and node.is_active_output), None)
        surface = output.inputs['Surface'] if output else None
        shader = surface.links[0].from_node if surface and surface.is_linked else None
        if shader is not None and shader.type == 'BSDF_PRINCIPLED':
            for name in ('Base Color', 'Roughness', 'Metallic'):
                socket = shader.inputs[name]
                if not socket.is_linked:
                    if name == 'Base Color':
                        color = tuple(socket.default_value[:3])
                    elif name == 'Roughness':
                        roughness = socket.default_value
                    else:
                        metallic = socket.default_value
    return tuple(round(min(1., max(0., float(value))), 6) if isfinite(value) else .5
                 for value in (*color, roughness, metallic))


def _preview_material(signature, cache):
    if signature in cache:
        return cache[signature]
    material = bpy.data.materials.new('Foundry Simple BSDF')
    material.use_nodes = True
    material.use_fake_user = True
    material[PREVIEW] = True
    material[SIGNATURE] = list(signature)
    material.diffuse_color = (*signature[:3], 1.)
    material.roughness, material.metallic = signature[3:]
    tree = material.node_tree
    tree.nodes.clear()
    bsdf = tree.nodes.new('ShaderNodeBsdfPrincipled')
    bsdf.inputs['Base Color'].default_value = (*signature[:3], 1.)
    bsdf.inputs['Roughness'].default_value = signature[3]
    bsdf.inputs['Metallic'].default_value = signature[4]
    output = tree.nodes.new('ShaderNodeOutputMaterial')
    output.location = (300, 0)
    tree.links.new(bsdf.outputs['BSDF'], output.inputs['Surface'])
    cache[signature] = material
    return material


def _terrain_material(source, terrain, signature, cache):
    key = (source, signature)
    if key in cache:
        return cache[key]
    from .terrain_preview import connect_terrain
    # Terrain keeps a separate preview per source, since its blend and UV maps
    # differ even when the constant BSDF parameters are identical.
    material = _preview_material(signature, {})
    material.name = f'{source.name} [Simple Terrain]'
    material[TERRAIN_SOURCE] = source
    bsdf = next(n for n in material.node_tree.nodes if n.type == 'BSDF_PRINCIPLED')
    error = connect_terrain(material, terrain, bsdf)
    if error:
        material[TERRAIN_ERROR] = error
    cache[key] = material
    return material


def _restore(ob):
    state = ob.get(STATE)
    if state is None:
        return False
    for key, original in state['slots'].items():
        index = int(key)
        if index >= len(ob.material_slots):
            # Do not recreate slots explicitly deleted while previewing.
            continue
        slot = ob.material_slots[index]
        slot.link = original['link']
        if slot.link == 'OBJECT':
            slot.material = original.get('material')
    ob.active_material_index = min(state['active'], max(0, len(ob.material_slots) - 1))
    del ob[STATE]
    return True


def switch_materials(objects, restore=False, *, keep_emission=True, material_colors=False, terrain_blending=True):
    """Override object slots, leaving mesh data and all source shaders untouched."""
    cache = {tuple(mat[SIGNATURE]): mat for mat in bpy.data.materials
             if mat.get(PREVIEW) and not mat.get(TERRAIN_SOURCE) and mat.get(SIGNATURE) is not None}
    terrain_cache = {(mat[TERRAIN_SOURCE], tuple(mat[SIGNATURE])): mat for mat in bpy.data.materials
                     if mat.get(PREVIEW) and mat.get(TERRAIN_SOURCE) and mat.get(SIGNATURE) is not None}
    from .terrain_preview import terrain_source
    terrain_sources = {}
    converted, skipped = 0, 0
    for ob in objects:
        if ob.data is None or not len(ob.material_slots):
            continue
        if not ob.is_editable:
            skipped += 1
            continue
        state = ob.get(STATE)
        if restore:
            converted += int(_restore(ob))
            continue
        if state is not None:
            if (bool(state['keep_emission']) == keep_emission and bool(state['material_colors']) == material_colors
                    and bool(state.get('terrain_blending', False)) == terrain_blending):
                continue
            _restore(ob)
        slots = {}
        targets = {}
        for index, slot in enumerate(ob.material_slots):
            original = {'link': slot.link}
            material = slot.material
            if material is not None:
                original['material'] = material
                if not (keep_emission and _simple_emission(material)):
                    if material not in terrain_sources:
                        terrain_sources[material] = terrain_source(material) if terrain_blending else None
                    terrain = terrain_sources[material]
                    signature = _parameters(material, material_colors)
                    targets[index] = (_terrain_material(material, terrain, signature, terrain_cache) if terrain else
                                      _preview_material(signature, cache))
            slots[str(index)] = original
        # Track even objects with only simple emission, so changing emissive
        # modes can suspend/reapply the BSDF preview consistently.
        if not any(slot.material is not None for slot in ob.material_slots):
            continue
        ob[STATE] = {'slots': slots, 'active': ob.active_material_index,
                     'keep_emission': keep_emission, 'material_colors': material_colors,
                     'terrain_blending': terrain_blending}
        for index, material in targets.items():
            slot = ob.material_slots[index]
            slot.link = 'OBJECT'
            slot.material = material
        converted += int(bool(targets))
    return converted, skipped


def suspend_previews(objects):
    """Unstack slot previews before an emissive operation changes mesh slots."""
    groups = {}
    for ob in objects:
        state = ob.get(STATE)
        if state is not None and ob.is_editable:
            options = (bool(state['keep_emission']), bool(state['material_colors']),
                       bool(state.get('terrain_blending', False)))
            groups.setdefault(options, []).append(ob)
    for group in groups.values():
        switch_materials(group, restore=True)
    return groups


def resume_previews(groups):
    for (keep_emission, material_colors, terrain_blending), objects in groups.items():
        switch_materials(objects, keep_emission=keep_emission, material_colors=material_colors,
                         terrain_blending=terrain_blending)
