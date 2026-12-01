"""Replace surface illumination with a compact, reversible area-light rig."""
from dataclasses import dataclass
from math import cos, sin, pi, radians, isfinite

import bpy
import numpy as np
from mathutils import Vector, Matrix
from mathutils.geometry import box_fit_2d

from .. import face_attributes
from . import emissive_conversion as emission
from .lighting_preview import patch_areas

STATE = 'foundry_area_light_source_slots'
SOURCE = 'foundry_area_light_source_object'
MATERIAL_SOURCE = 'foundry_area_light_source_material'
GROUP = 'foundry_area_light_private_group'


@dataclass
class Face:
    index: int
    vertices: tuple
    points: tuple
    normal: Vector
    area: float
    signature: tuple


@dataclass
class Patch:
    faces: list
    center: Vector
    normal: Vector
    x: Vector
    y: Vector
    width: float
    height: float
    area: float
    half_depth: float

    @property
    def coverage(self):
        return self.area / max(self.width * self.height, 1e-12)


def fit_patch(faces):
    """Minimum-area projected rectangle; flux uses actual emitting area."""
    normal = faces[0].normal
    origin = faces[0].points[0]
    x = normal.orthogonal().normalized()
    y = normal.cross(x).normalized()
    points = [point for face in faces for point in face.points]
    projected = [Vector(((point - origin).dot(x), (point - origin).dot(y))) for point in points]
    angle = box_fit_2d(projected)
    # box_fit_2d returns the rotation of the points into the fitted box.
    u, v = x * cos(angle) - y * sin(angle), x * sin(angle) + y * cos(angle)
    coords = [((point - origin).dot(u), (point - origin).dot(v)) for point in points]
    low = [min(p[i] for p in coords) for i in (0, 1)]
    high = [max(p[i] for p in coords) for i in (0, 1)]
    center = origin + u * ((low[0] + high[0]) * .5) + v * ((low[1] + high[1]) * .5)
    heights = [(point - origin).dot(normal) for point in points]
    center += normal * ((min(heights) + max(heights)) * .5)
    return Patch(faces, center, normal, u, v, max(high[0] - low[0], 1e-6),
                 max(high[1] - low[1], 1e-6), sum(face.area for face in faces),
                 (max(heights) - min(heights)) * .5)


def _split_patch(faces, coverage):
    patch = fit_patch(faces)
    if patch.coverage >= coverage or len(faces) == 1:
        return [patch]
    axis = patch.x if patch.width >= patch.height else patch.y
    ordered = sorted(faces, key=lambda f: sum(p.dot(axis) for p in f.points) / len(f.points))
    middle = len(ordered) // 2
    return _split_patch(ordered[:middle], coverage) + _split_patch(ordered[middle:], coverage)


def cluster_faces(faces, *, coverage=.65, angle=radians(5), plane_distance=.01, merge_gap=.1):
    """Join connected coplanar faces, then greedily merge compact nearby islands.

    Different colours, powers and facing directions always remain separate.
    This is a practical rectangle cover, not an exact global set-cover solver.
    """
    edges = {}
    for index, face in enumerate(faces):
        for a, b in zip(face.vertices, (*face.vertices[1:], face.vertices[0])):
            edges.setdefault(tuple(sorted((a, b))), []).append(index)
    neighbours = [set() for _ in faces]
    for shared in edges.values():
        for index in shared:
            neighbours[index].update(shared)
    unseen = set(range(len(faces)))
    patches = []
    cosine = cos(angle)
    while unseen:
        root_index = min(unseen)
        root = faces[root_index]
        unseen.remove(root_index)
        pending, component = [root_index], [root]
        while pending:
            current = pending.pop()
            for other in sorted(neighbours[current] & unseen):
                face = faces[other]
                if (face.signature == root.signature and face.normal.dot(root.normal) >= cosine
                        and max(abs((p - root.points[0]).dot(root.normal)) for p in face.points) <= plane_distance):
                    unseen.remove(other)
                    pending.append(other)
                    component.append(face)
        patches.extend(_split_patch(component, coverage))
    # Largest patches absorb small neighbouring islands first. A distance and
    # coverage bound prevent one giant rectangle spanning unrelated fixtures.
    patches.sort(key=lambda patch: -patch.area)
    for index, patch in enumerate(patches):
        if patch is None:
            continue
        for other_index in range(index + 1, len(patches)):
            other = patches[other_index]
            if (other is None or patch.faces[0].signature != other.faces[0].signature
                    or patch.normal.dot(other.normal) < cosine
                    or max(abs((p - patch.center).dot(patch.normal)) for f in other.faces for p in f.points) > plane_distance):
                continue
            coords = [((p - patch.center).dot(patch.x), (p - patch.center).dot(patch.y))
                      for face in other.faces for p in face.points]
            gap_x = max(0., min(p[0] for p in coords) - patch.width / 2, -patch.width / 2 - max(p[0] for p in coords))
            gap_y = max(0., min(p[1] for p in coords) - patch.height / 2, -patch.height / 2 - max(p[1] for p in coords))
            if gap_x * gap_x + gap_y * gap_y > (merge_gap + 1e-6) ** 2:
                continue
            merged = fit_patch(patch.faces + other.faces)
            if merged.coverage >= coverage:
                patches[index] = patch = merged
                patches[other_index] = None
    return [patch for patch in patches if patch is not None]


def _native_emission(tree, target):
    """Return the constant emission and its strength input on the active surface."""
    output = tree.get_output_node(target) if tree is not None else None
    if output is None:
        return None
    surface = output.inputs['Surface']
    while surface.is_linked:
        link = surface.links[0]
        if not link.is_valid or link.is_muted:
            return None
        node = link.from_node
        if node.type != 'REROUTE':
            break
        surface = node.inputs[0]
    else:
        return None
    if node.mute:
        return None
    if node.type == 'EMISSION':
        color_input, strength = node.inputs['Color'], node.inputs['Strength']
    elif node.type == 'BSDF_PRINCIPLED':
        color_input, strength = node.inputs['Emission Color'], node.inputs['Emission Strength']
    else:
        return None
    color = emission._value(color_input, None)
    power = emission._value(strength, None)
    if not isinstance(color, tuple) or not isinstance(power, float):
        return None
    color = color[:3]
    if power <= 0 or max(color) <= 0 or not all(isfinite(v) for v in (*color, power)):
        return None
    return (*color, power), strength


def _material_profile(material, game):
    legacy = emission._profile(material, game)
    if material is None:
        return legacy, False
    # Editing a Foundry property need not invalidate Blender's evaluated material.
    original = material.original
    source = original.get(emission.SOURCE_MATERIAL) or original
    prop = next((p for p in reversed(source.nwo.material_props) if p.type == 'emissive'), None)
    if prop is None:
        return legacy, False
    profile = emission.property_profile(prop, game)
    if legacy is not None:
        profile['invisible'] = legacy['invisible']
    return profile, True


def _face_signatures(source, mesh, materials, game, target, wu_per_scene_unit):
    profiles = [_material_profile(mat, game) for mat in materials]
    native_signatures = []
    for material in materials:
        native = _native_emission(material.node_tree, target) if material is not None else None
        native_signatures.append(native[0] if native is not None else None)

    # Read the source records against the evaluated mesh's assignment channels.
    # This also supports legacy masks and modifiers that duplicate faces.
    face_props = [prop for prop in source.nwo.face_props if prop.type == 'emissive']
    face_profiles = [emission.property_profile(prop, game) for prop in face_props]
    assignments = None
    if face_props:
        assignments = np.zeros(len(mesh.polygons), dtype=np.int32)
        for index, prop in enumerate(face_props, 1):
            if prop.attribute_name in mesh.attributes:
                assignments[face_attributes.mask(mesh, prop)] = index

    # Older files may carry the preview attributes without face records.
    attributes = {} if face_props else {name: emission._attribute(mesh, name, width) for name, width in (
        ('foundry_emissive', 1), ('foundry_color', 3), ('foundry_power', 3),
        ('foundry_emissive_settings', 3), ('foundry_emissive_area', 1))}
    invisible = emission._attribute(mesh, 'foundry_invisible')

    def attr(name, index, default):
        values = attributes.get(name)
        return values[index] if values is not None else default

    legacy_power = attributes.get('foundry_power')
    areas = None
    if game in {'halo3', 'halo3odst'} and (legacy_power is None or attributes.get('foundry_emissive_area') is None):
        if (any(not p['per_unit'] for p in face_profiles)
                or any(authored and not p['per_unit'] for p, authored in profiles)):
            values = {'foundry_emissive': assignments} if assignments is not None else {}
            areas = patch_areas(mesh, values, wu_per_scene_unit)

    for face in mesh.polygons:
        index, slot = face.index, face.material_index
        profile, authored = profiles[slot] if slot < len(profiles) else (None, False)
        if (invisible is not None and invisible[index]) or (profile is not None and profile['invisible']):
            continue
        assignment = assignments[index] if assignments is not None else 0
        values = None
        if assignment:
            authored = True
            if game == 'halo2':
                if profile is None:
                    continue
                scale = face_props[assignment - 1].material_lighting_emissive_power_scale
                profile = {**profile, 'power': profile['power'] * scale}
            else:
                profile = face_profiles[assignment - 1]
        elif legacy_power is not None:
            values = (attr('foundry_emissive', index, 0), attr('foundry_color', index, (0, 0, 0)),
                      legacy_power[index], attr('foundry_emissive_settings', index, (0, 0, 0)),
                      attr('foundry_emissive_area', index, 0))

        area = areas[index] if areas is not None and areas[index] > 0 else None
        signature = emission._signature(profile, values, patch_area=area)
        if signature is None and not authored and slot < len(native_signatures):
            signature = native_signatures[slot]
        if signature is not None and signature[3] > 0:
            yield face, signature


def emitting_faces(ob, depsgraph, game, target, wu_per_scene_unit):
    evaluated = ob.evaluated_get(depsgraph)
    mesh = evaluated.to_mesh(preserve_all_data_layers=True, depsgraph=depsgraph)
    if mesh is None:
        return [], set(), False
    try:
        materials = [slot.material for slot in evaluated.material_slots]
        matrix = evaluated.matrix_world
        if abs(matrix.determinant()) < 1e-12:
            return [], set(), False
        normal_matrix = matrix.to_3x3().inverted().transposed()
        points = [matrix @ vertex.co for vertex in mesh.vertices]
        mesh.calc_loop_triangles()
        areas = [0.] * len(mesh.polygons)
        for triangle in mesh.loop_triangles:
            a, b, c = (points[index] for index in triangle.vertices)
            areas[triangle.polygon_index] += (b - a).cross(c - a).length * .5
        faces, slots = [], set()
        for face, signature in _face_signatures(ob.data, mesh, materials, game, target, wu_per_scene_unit):
            index, slot = face.index, face.material_index
            if areas[index] <= 1e-12:
                continue
            faces.append(Face(index, tuple(face.vertices), tuple(points[i] for i in face.vertices),
                              (normal_matrix @ face.normal).normalized(), areas[index], signature))
            if slot < len(materials) and materials[slot] is not None:
                slots.add(slot)
        unsupported_slots = any(index >= len(ob.material_slots) or ob.material_slots[index].material != materials[index].original
                                for index in slots)
        return faces, slots, unsupported_slots
    finally:
        evaluated.to_mesh_clear()


def _camera_only(strength):
    """Gate emission only; preserve the underlying surface and visible glow."""
    tree = strength.id_data
    path = tree.nodes.new('ShaderNodeLightPath')
    multiply = tree.nodes.new('ShaderNodeMath')
    multiply.operation = 'MULTIPLY'
    multiply.label = 'Area lights supply illumination'
    if strength.is_linked:
        tree.links.new(strength.links[0].from_socket, multiply.inputs[0])
    else:
        multiply.inputs[0].default_value = strength.default_value
    tree.links.new(path.outputs['Is Camera Ray'], multiply.inputs[1])
    tree.links.new(multiply.outputs[0], strength)


def _appearance(source, cache, target):
    if source in cache:
        return cache[source]
    result = source.copy()
    result.use_fake_user = False
    result.node_tree.animation_data_clear()
    result.name = source.name + ' [Area Light Glow]'
    result[MATERIAL_SOURCE] = source
    result.cycles.emission_sampling = 'NONE'
    groups = {}
    def copy_group(group):
        if group in groups:
            return groups[group]
        clone = group.copy()
        clone.use_fake_user = False
        clone.animation_data_clear()
        clone[GROUP] = True
        groups[group] = clone
        for node in clone.nodes:
            if node.type == 'GROUP' and node.node_tree:
                node.node_tree = copy_group(node.node_tree)
        for node in list(clone.nodes):
            if node.type == 'EMISSION':
                _camera_only(node.inputs['Strength'])
        return clone
    native = _native_emission(result.node_tree, target)
    if native is not None:
        _camera_only(native[1])
    else:
        # Foundry emission lives in these wrappers; the imported surface shader
        # feeding their Shader input stays intact.
        def visit(tree):
            for node in list(emission._connected(tree, 'OUTPUT_MATERIAL' if tree == result.node_tree else 'GROUP_OUTPUT')):
                if node.type != 'GROUP' or node.node_tree is None:
                    continue
                if emission.source_name(node.node_tree) in emission.TARGETS | {'Foundry Node'}:
                    node.node_tree = copy_group(node.node_tree)
                else:
                    # Only copy a wrapper when it actually contains Foundry emission.
                    if _contains_foundry(node.node_tree):
                        node.node_tree = node.node_tree.copy()
                        node.node_tree.use_fake_user = False
                        node.node_tree.animation_data_clear()
                        node.node_tree[GROUP] = True
                        visit(node.node_tree)
        visit(result.node_tree)
    cache[source] = result
    return result


def _contains_foundry(tree, seen=None):
    seen = set() if seen is None else seen
    if tree in seen:
        return False
    seen.add(tree)
    return any(emission.source_name(n.node_tree) in emission.TARGETS | {'Foundry Node'} or
               _contains_foundry(n.node_tree, seen) for n in tree.nodes if n.type == 'GROUP' and n.node_tree)


def restore_area_lights(objects):
    objects = {ob for ob in objects if ob.is_editable and ob.type == 'MESH'}
    restored = 0
    for light in list(bpy.data.objects):
        if light.get(SOURCE) in objects and light.is_editable:
            data = light.data
            bpy.data.objects.remove(light, do_unlink=True)
            if data and data.users == 0:
                bpy.data.lights.remove(data)
    for ob in objects:
        state = ob.get(STATE)
        if state is None or not ob.is_editable:
            continue
        for key, entry in state['slots'].items():
            if int(key) >= len(ob.material_slots):
                continue
            slot = ob.material_slots[int(key)]
            # DATA slots can retain a dormant object override. Clear that
            # reference before returning to DATA, so generated materials free.
            slot.link = 'OBJECT'
            slot.material = entry.get('material') if entry['link'] == 'OBJECT' else None
            slot.link = entry['link']
        del ob[STATE]
        restored += 1
    for material in list(bpy.data.materials):
        if material.get(MATERIAL_SOURCE) and material.users == 0:
            bpy.data.materials.remove(material)
    # Nested private groups become unused in successive passes.
    while unused := [group for group in bpy.data.node_groups if group.get(GROUP) and group.users == 0]:
        for group in unused:
            bpy.data.node_groups.remove(group)
    return restored


def convert_to_area_lights(context, objects, *, coverage=.65, merge_gap=.1, plane_distance=.01,
                           angle=radians(5), offset=.001, both_sides=False, power_scale=1.):
    from .. import utils
    objects = [ob for ob in dict.fromkeys(objects) if ob.type == 'MESH']
    restore_area_lights(objects)
    context.view_layer.update()
    depsgraph = context.evaluated_depsgraph_get()
    game = utils.get_game()
    wu_per_scene_unit = utils.WU_SCALAR * utils.get_unit_conversion_factor(context)
    target = 'CYCLES' if context.scene.render.engine == 'CYCLES' else 'EEVEE'
    cache, created, converted, skipped = {}, 0, 0, 0
    for ob in objects:
        if not ob.is_editable or ob.hide_render:
            skipped += int(not ob.is_editable)
            continue
        if not ob.material_slots and not any(prop.type == 'emissive' for prop in ob.data.nwo.face_props):
            continue
        faces, slots, unsupported_slots = emitting_faces(ob, depsgraph, game, target, wu_per_scene_unit)
        if not faces:
            continue
        # Modifier-created material slots cannot be overridden on the source.
        if unsupported_slots:
            skipped += 1
            continue
        patches = cluster_faces(faces, coverage=coverage, angle=angle,
                                plane_distance=plane_distance, merge_gap=merge_gap)
        ob[STATE] = {'slots': {str(i): {'link': slot.link, **({'material': slot.material} if slot.material else {})}
                               for i, slot in enumerate(ob.material_slots)}}
        try:
            for slot_index in slots:
                slot = ob.material_slots[slot_index]
                original = slot.material
                slot.link = 'OBJECT'
                slot.material = _appearance(original, cache, target)
            for patch_index, patch in enumerate(patches):
                color, strength = patch.faces[0].signature[:3], patch.faces[0].signature[3]
                peak = max(color)
                for side in ((1, -1) if both_sides else (1,)):
                    normal = patch.normal * side
                    data = bpy.data.lights.new(f'{ob.name} emission {patch_index + 1}', 'AREA')
                    data.shape, data.size, data.size_y = 'RECTANGLE', patch.width, patch.height
                    data.normalize = False
                    data.color = tuple(c / peak for c in color)
                    # Cycles converts area-light exitance to radiance by /pi.
                    # Coverage preserves total flux when the fitted box has gaps.
                    data.energy = pi * strength * peak * patch.coverage * power_scale
                    data.use_nodes = False
                    light = bpy.data.objects.new(data.name, data)
                    light[SOURCE] = ob
                    light.nwo.export_this = False
                    for collection in ob.users_collection:
                        collection.objects.link(light)
                    light.parent = ob
                    light.matrix_parent_inverse = ob.matrix_world.inverted()
                    # Blender area lights emit along local -Z.
                    rotation = Matrix((patch.x, normal.cross(patch.x) * -1, -normal)).transposed().to_4x4()
                    rotation.translation = patch.center + normal * (offset + patch.half_depth)
                    light.matrix_world = rotation
                    created += 1
            converted += 1
        except Exception:
            restore_area_lights(objects)
            raise
    return created, converted, skipped
