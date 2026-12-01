"""Bake Halo emissive previews to constant, two-node materials, reversibly."""
from array import array
from math import isfinite
import re
import bpy
import numpy as np
from .lighting import h2_color_curve

SOURCE = 'foundry_original_emissive_group'
SIMPLE = 'foundry_simple_emissive_group'
SOURCE_NAME = 'foundry_simple_emission_source_name'
TARGETS = {'Halo Emissive', 'Halo 1 Emissive', 'Halo 2 Emissive', 'Halo 3 Emissive', 'Halo Light Emissive'}
STATE = 'foundry_emissive_source_assignments'
SOURCE_MATERIAL = 'foundry_emissive_source_material'
SIGNATURE = 'foundry_emissive_baked_signature'
SIMPLE_MATERIAL = 'foundry_simple_emission_material'
SIMPLE_MESH = 'foundry_simple_emission_mesh'


def source_name(group):
    return group.get('foundry_h2_source_group', group.get('foundry_h2_resource_name', re.sub(r'\.\d+$', '', group.name)))


def _connected(tree, output_type):
    pending = [node for node in tree.nodes if node.type == output_type and node.is_active_output]
    visited = set()
    while pending:
        node = pending.pop()
        if node in visited:
            continue
        visited.add(node)
        yield node
        pending.extend(link.from_node for socket in node.inputs for link in socket.links)


def _restore_legacy(material):
    """Upgrade files saved with the previous group-based Simple Emission."""
    if material.node_tree is None or not material.node_tree.is_editable:
        return
    for node in _connected(material.node_tree, 'OUTPUT_MATERIAL'):
        if node.type == 'GROUP' and node.node_tree:
            original = node.node_tree.get(SOURCE)
            if isinstance(original, bpy.types.NodeTree):
                node.node_tree = original


def _value(socket, fallback, visited=None):
    """Snapshot literal/value/RGB inputs, including their current keyframe."""
    if socket is None:
        return fallback
    if socket.is_linked:
        output = socket.links[0].from_socket
        node = output.node
        visited = set() if visited is None else visited
        if node in visited:
            return fallback
        visited.add(node)
        if node.type == 'REROUTE':
            return _value(node.inputs[0], fallback, visited)
        if node.type in {'VALUE', 'RGB'}:
            value = output.default_value
            return tuple(value) if output.type in {'RGBA', 'VECTOR'} else float(value)
        # Spatial textures/functions cannot be represented by one constant.
        return fallback
    value = socket.default_value
    return tuple(value) if socket.type in {'RGBA', 'VECTOR'} else float(value)


def property_profile(prop, game):
    return dict(color=tuple(prop.material_lighting_emissive_color) if prop else (0., 0., 0.),
                power=prop.material_lighting_emissive_power if prop else 0.,
                per_unit=float(prop.material_lighting_emissive_per_unit) if prop else 1.,
                area=1., blend=prop.material_lighting_frustum_blend if prop else 0., game=game,
                invisible=False)


def _profile(material, game):
    if material is None or material.get(SIMPLE_MATERIAL):
        return None
    prop = next((p for p in material.nwo.material_props if p.type == 'emissive'), None)
    profile = property_profile(prop, game)
    if material.node_tree is None:
        return profile
    pending, visited = [(material.node_tree, 'OUTPUT_MATERIAL')], set()
    while pending:
        tree, output_type = pending.pop()
        if tree in visited:
            continue
        visited.add(tree)
        for node in _connected(tree, output_type):
            if node.type != 'GROUP' or node.node_tree is None:
                continue
            name = source_name(node.node_tree)
            if name == 'Foundry Node' or name in TARGETS:
                prefix = 'Emissive ' if name == 'Foundry Node' else ''
                profile['color'] = _value(node.inputs.get(prefix + 'Color'), profile['color'])[:3]
                profile['power'] = _value(node.inputs.get(prefix + 'Power') or node.inputs.get('Strength'), profile['power'])
                profile['per_unit'] = _value(node.inputs.get(prefix + 'Per Unit Area'), profile['per_unit'])
                profile['area'] = _value(node.inputs.get(prefix + 'Patch Area'), 1.)
                profile['blend'] = _value(node.inputs.get(prefix + 'Frustum Blend'), profile['blend'])
                profile['invisible'] = bool(_value(node.inputs.get('Force Invisible'), False))
                menu = node.inputs.get('Engine')
                if menu is not None:
                    profile['game'] = {'Halo 1': 'halo1', 'Halo 2': 'halo2', 'Halo 3 / ODST': 'halo3',
                                       'Halo 3+': 'halo3', 'Reach / Halo 4+': 'reach'}.get(menu.default_value, game)
                elif name.startswith('Halo 1'):
                    profile['game'] = 'halo1'
                elif name.startswith('Halo 2'):
                    profile['game'] = 'halo2'
                elif name.startswith('Halo 3'):
                    profile['game'] = 'halo3'
                return profile
            pending.append((node.node_tree, 'GROUP_OUTPUT'))
    return profile


def _attribute(mesh, name, width=1):
    attribute = mesh.attributes.get(name)
    count = len(mesh.polygons)
    if attribute is None or attribute.domain != 'FACE' or len(attribute.data) != count:
        return None
    if width == 1 and attribute.data_type in {'FLOAT', 'INT', 'BOOLEAN', 'INT8'}:
        values = np.empty(count, dtype=np.float32)
        attribute.data.foreach_get('value', values)
        return values
    if width == 3 and attribute.data_type == 'FLOAT_VECTOR':
        values = np.empty(count * 3, dtype=np.float32)
        attribute.data.foreach_get('vector', values)
        return values.reshape(count, 3)
    if width == 3 and attribute.data_type in {'FLOAT_COLOR', 'BYTE_COLOR'}:
        values = np.empty(count * 4, dtype=np.float32)
        attribute.data.foreach_get('color', values)
        return values.reshape(count, 4)[:, :3]
    return None


def _signature(profile, face=None, *, patch_area=None):
    if profile is None or profile['invisible']:
        return None
    color, power = profile['color'], profile['power']
    per_unit, area, blend = profile['per_unit'], profile['area'], profile['blend']
    game = profile['game']
    if face is not None and game != 'halo1':
        mask, face_color, face_power, settings, face_area = face
        if game == 'halo2':
            scale = face_power[0] if mask > 1.5 or (mask < .5 and face_power[0] > 0) else 1.
            power *= scale
        elif mask > 1.5:
            color, power = face_color, face_power[0]
            if game in {'halo3', 'halo3odst'}:
                per_unit, _, blend = settings
        elif mask < .5:
            color = tuple(max(a, b) for a, b in zip(color, face_color))
            power = max(power, face_power[0])
        if face_area > 0:
            area = face_area
    if patch_area is not None:
        area = patch_area
    if game in {'halo3', 'halo3odst'}:
        power *= (1. if per_unit else .3 / max(area, 1e-8)) * (1 - blend)
    elif game == 'halo2':
        color, power = h2_color_curve(color), power * 24.
    else:
        power *= .1524 if game == 'halo1' else .5
    if not isfinite(power) or power <= 0 or not all(isfinite(c) for c in color) or max(color) <= 0:
        return None
    return (*[round(max(0., float(c)), 6) for c in color], round(float(power), 6))


def _plain_material(source, signature, materials):
    key = (source, signature)
    if key in materials:
        return materials[key]
    material = bpy.data.materials.new(source.name + ' [Simple Emission]')
    material.use_nodes = True
    # Keep editable plain previews when saving while Halo mode is active.
    material.use_fake_user = True
    material[SIMPLE_MATERIAL] = True
    material[SOURCE_MATERIAL] = source
    material[SIGNATURE] = list(signature)
    material.diffuse_color = (*signature[:3], 1.)
    tree = material.node_tree
    tree.nodes.clear()
    emission = tree.nodes.new('ShaderNodeEmission')
    emission.inputs['Color'].default_value = (*signature[:3], 1.)
    emission.inputs['Strength'].default_value = signature[3]
    output = tree.nodes.new('ShaderNodeOutputMaterial')
    output.location = (240, 0)
    tree.links.new(emission.outputs[0], output.inputs['Surface'])
    materials[key] = material
    return material


def _backup(ob):
    slots = {}
    for index, slot in enumerate(ob.material_slots):
        entry = {'link': slot.link}
        if slot.material is not None:
            entry['material'] = slot.material
        slots[str(index)] = entry
    return {'data': ob.data, 'slots': slots, 'active': ob.active_material_index}


def scene_objects_with_instances(scene):
    """Include assets rendered through collection instances in imported levels."""
    pending, visited, collections = list(scene.objects), set(), set()
    while pending:
        ob = pending.pop()
        if ob in visited:
            continue
        visited.add(ob)
        yield ob
        collection = ob.instance_collection if ob.instance_type == 'COLLECTION' else None
        if collection is not None and collection not in collections:
            collections.add(collection)
            pending.extend(collection.all_objects)


def _restore_object(ob):
    state = ob.get(STATE)
    if state is None:
        changed = False
        for slot in ob.material_slots:
            material = slot.material
            if material is not None and material.node_tree is not None and any(
                    node.type == 'GROUP' and node.node_tree and node.node_tree.get(SOURCE) is not None
                    for node in material.node_tree.nodes):
                _restore_legacy(material)
                changed = True
        return changed, None
    previous = ob.data
    ob.data = state['data']
    for key, entry in state['slots'].items():
        slot = ob.material_slots[int(key)]
        slot.link = entry['link']
        if slot.link == 'OBJECT':
            slot.material = entry.get('material')
    ob.active_material_index = state['active']
    del ob[STATE]
    unused = previous if isinstance(previous, bpy.types.Mesh) and previous.get(SIMPLE_MESH) else None
    return True, unused


def switch_emissives(objects, halo):
    """Use Emission -> Output on emitting regions; restore original assignments."""
    from .. import utils
    objects = [ob for ob in objects if ob.data is not None and len(ob.material_slots)]
    materials = {(mat[SOURCE_MATERIAL], tuple(mat[SIGNATURE])): mat for mat in bpy.data.materials
                 if mat.get(SIMPLE_MATERIAL) and isinstance(mat.get(SOURCE_MATERIAL), bpy.types.Material)
                 and mat.get(SIGNATURE) is not None}
    profiles, meshes, unused_meshes = {}, {}, set()
    converted, skipped = 0, 0
    for ob in objects:
        if not ob.is_editable:
            skipped += 1
            continue
        if halo:
            changed, unused = _restore_object(ob)
            converted += int(changed)
            if unused is not None:
                unused_meshes.add(unused)
            continue
        if ob.get(STATE) is not None:
            continue
        source_materials = tuple(slot.material for slot in ob.material_slots)
        for material in source_materials:
            if material is not None and material not in profiles:
                _restore_legacy(material)
                profiles[material] = _profile(material, utils.get_game())
        signatures = {index: _signature(profiles.get(material)) for index, material in enumerate(source_materials)}
        face_materials = None
        mesh = ob.data
        if isinstance(mesh, bpy.types.Mesh):
            key = (mesh, source_materials)
            if key in meshes:
                native = meshes[key]
                ob[STATE] = _backup(ob)
                ob.data = native
                for slot in ob.material_slots:
                    slot.link = 'DATA'
                ob.active_material_index = next((i for i, mat in enumerate(native.materials)
                                                if mat is not None and mat.get(SIMPLE_MATERIAL)), 0)
                converted += 1
                continue
            power = _attribute(mesh, 'foundry_power', 3)
            if power is not None:
                count = len(mesh.polygons)
                mask = _attribute(mesh, 'foundry_emissive')
                color = _attribute(mesh, 'foundry_color', 3)
                settings = _attribute(mesh, 'foundry_emissive_settings', 3)
                area = _attribute(mesh, 'foundry_emissive_area')
                invisible = _attribute(mesh, 'foundry_invisible')
                mask = np.zeros(count) if mask is None else mask
                color = np.zeros((count, 3)) if color is None else color
                settings = np.zeros((count, 3)) if settings is None else settings
                area = np.zeros(count) if area is None else area
                invisible = np.zeros(count) if invisible is None else invisible
                regions, slot_signatures, face_materials = {}, {}, []
                for index, face in enumerate(mesh.polygons):
                    slot = min(face.material_index, len(source_materials) - 1)
                    raw = (slot, float(mask[index]), *color[index], *power[index], *settings[index],
                           float(area[index]), bool(invisible[index]))
                    if raw not in regions:
                        values = (mask[index], color[index], power[index], settings[index], area[index])
                        regions[raw] = None if invisible[index] else _signature(profiles.get(source_materials[slot]), values)
                    signature = regions[raw]
                    slot_signatures.setdefault(slot, set()).add(signature)
                    face_materials.append((slot, signature))
                if all(len(values) == 1 for values in slot_signatures.values()):
                    signatures.update({slot: next(iter(values)) for slot, values in slot_signatures.items()})
                    face_materials = None
        if not any(signatures.values()) and not (face_materials and any(signature for _, signature in face_materials)):
            continue
        if face_materials is None:
            ob[STATE] = _backup(ob)
            for index, signature in signatures.items():
                if signature is not None:
                    slot = ob.material_slots[index]
                    slot.link = 'OBJECT'
                    slot.material = _plain_material(source_materials[index], signature, materials)
        else:
            native = mesh.copy()
            native.name = mesh.name + ' [Simple Emission]'
            native[SIMPLE_MESH] = True
            native.materials.clear()
            indices, slots = array('i'), {}
            for index, signature in face_materials:
                source = source_materials[index]
                target = _plain_material(source, signature, materials) if signature is not None else source
                if target not in slots:
                    slots[target] = len(native.materials)
                    native.materials.append(target)
                indices.append(slots[target])
            native.polygons.foreach_set('material_index', indices)
            native.update()
            meshes[(mesh, source_materials)] = native
            ob[STATE] = _backup(ob)
            ob.data = native
            for slot in ob.material_slots:
                slot.link = 'DATA'
        ob.active_material_index = next((i for i, slot in enumerate(ob.material_slots)
                                        if slot.material is not None and slot.material.get(SIMPLE_MATERIAL)), 0)
        converted += 1
    for mesh in unused_meshes:
        if mesh.users == 0:
            bpy.data.meshes.remove(mesh)
    return converted, skipped
