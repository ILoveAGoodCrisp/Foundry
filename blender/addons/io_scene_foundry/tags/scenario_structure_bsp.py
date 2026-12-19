

from collections import defaultdict
from itertools import accumulate
from pathlib import Path
from uuid import uuid4
import bmesh
import bpy
from mathutils import Matrix, Quaternion, Vector
from mathutils.bvhtree import BVHTree
import numpy as np

from .structure_meta import StructureMetaTag

from .structure_lighting import ScenarioStructureLightingInfoTag
from .shader import EmptyShaderTag

from .connected_geometry import BSP, BSPCollisionMaterial, Cluster, Emissive, EnvironmentObject, HavokCollision, Instance, InstanceDefinition, Material, Mesh, ModelCollision, Portal, StructureCollision, StructureMarker, SurfaceMapping
from .. import import_transform
from ..utils import jstr
from .. import face_attributes
from .. import utils
from .prefab import ScenarioStructureBspMetadataTag, StructureBspHavokGeometry
from .prefab_sync import PREFAB_GAMES
from .classic_geometry import merge_classic_surfaces, weld_classic_vertices
from .halo2_geometry import (bsp_mappings as halo2_bsp_mappings,
                            instance_placements as halo2_instance_placements)

class ScenarioStructureBspTag(ScenarioStructureBspMetadataTag):
    tag_ext = 'scenario_structure_bsp'

    @staticmethod
    def _bake_classic_objects(objects: list[bpy.types.Object]) -> None:
        """Make classic BSP instances unique and move them into a common space."""
        source_meshes = {ob.data for ob in objects}
        for ob in objects:
            mesh = ob.data.copy()
            mesh.transform(ob.matrix_world)
            ob.data = mesh
            ob.matrix_world = Matrix.Identity(4)
        for mesh in source_meshes:
            if mesh.users == 0:
                bpy.data.meshes.remove(mesh)

    def _merge_classic_structure_geometry(
        self, objects: list[bpy.types.Object], skip_structure_merge: bool,
        *, merge_render_collision: bool = True,
    ) -> list[bpy.types.Object]:
        """Reconstruct shared surfaces independently of joining render clusters."""
        render_objects = [
            ob for ob in objects
            if ob.type == 'MESH'
            and ob.data.nwo.mesh_type == '_connected_geometry_mesh_type_structure'
        ]
        collision_objects = [
            ob for ob in objects
            if ob.type == 'MESH'
            and ob.data.nwo.mesh_type == '_connected_geometry_mesh_type_collision'
        ]
        if not render_objects:
            return objects
        if self.game == 'halo1' and not merge_render_collision and collision_objects:
            # The separate collision mesh already defines the physics shell.
            # Feeding the render triangles into collision as well duplicates
            # coplanar surfaces and prevents Tool from rebuilding the BSP.
            for mesh in {ob.data for ob in render_objects}:
                utils.add_face_prop(mesh, 'face_mode').face_mode = 'render_only'
        if not merge_render_collision or not collision_objects:
            if skip_structure_merge or len(render_objects) == 1:
                return objects
            remaining = [ob for ob in objects if ob not in render_objects]
            self._bake_classic_objects(render_objects)
            render_object = utils.join_objects(render_objects, cleanup_geometry=False)
            render_object.name = f"{self.tag_path.ShortName}_structure"
            return remaining + [render_object]
        unmerged_objects = [
            ob for ob in objects
            if ob not in render_objects and ob not in collision_objects
        ]

        # Classic BSP geometry can be emitted as several transformed instances.
        # Bake those transforms before comparing or joining their polygons.
        self._bake_classic_objects(render_objects + collision_objects)
        cluster_objects = render_objects
        cluster_attribute = None
        if skip_structure_merge:
            # Match the complete BSP: collision polygons can span clusters.
            # Track ownership through clipping so each cluster can be restored
            # afterwards, including its original object properties/collections.
            cluster_attribute = f"classic_cluster_{uuid4().hex}"
            render_objects = []
            for index, ob in enumerate(cluster_objects):
                temporary = ob.copy()
                temporary.data = ob.data.copy()
                attribute = temporary.data.attributes.new(cluster_attribute, 'INT', 'FACE')
                attribute.data.foreach_set('value', np.full(len(attribute.data), index, dtype=np.int32))
                render_objects.append(temporary)
        source_meshes = {ob.data for ob in render_objects + collision_objects}
        # The generic join welds within a fixed distance. That can move thin
        # surfaces and destroy the correspondence, especially at Blender scale.
        render_object = utils.join_objects(render_objects, cleanup_geometry=False)
        collision_object = utils.join_objects(collision_objects, cleanup_geometry=False)
        render_object.name = f"{self.tag_path.ShortName}_structure"

        collision_mesh = collision_object.data
        merge_classic_surfaces(
            render_object.data, collision_mesh,
            # Classic compilers perturb shared vertices/planes slightly. This
            # is 0.00025 tag world units, independent of Blender scene scale.
            tolerance=0.025 * import_transform.scale_factor())

        collision_only_count = len(collision_mesh.polygons)
        if skip_structure_merge:
            self._restore_classic_clusters(render_object.data, cluster_objects, cluster_attribute)
            temporary_mesh = render_object.data
            bpy.data.objects.remove(render_object)
            source_meshes.discard(temporary_mesh)
            bpy.data.meshes.remove(temporary_mesh)
            result = cluster_objects
        else:
            result = [render_object]
        if collision_only_count and skip_structure_merge:
            result.append(collision_object)
        elif collision_only_count:
            utils.join_objects([render_object, collision_object], cleanup_geometry=False)
        else:
            bpy.data.objects.remove(collision_object)

        for mesh in source_meshes:
            if mesh.users == 0:
                bpy.data.meshes.remove(mesh)
        for ob in result:
            ob.data.nwo.mesh_type = '_connected_geometry_mesh_type_structure'
            utils.consolidate_face_attributes(ob.data)
            utils.consolidate_materials(ob.data)
            utils.calc_face_prop_counts(ob.data)
        utils.print_step(
            f"Merged structure geometry"
        )

        return unmerged_objects + result

    @staticmethod
    def _restore_classic_clusters(mesh, objects, attribute_name):
        for index, ob in enumerate(objects):
            cluster_mesh = mesh.copy()
            bm = bmesh.new()
            try:
                bm.from_mesh(cluster_mesh)
                if bm.faces:
                    utils.save_loop_normals(bm, cluster_mesh)
                layer = bm.faces.layers.int[attribute_name]
                bmesh.ops.delete(bm, geom=[f for f in bm.faces if f[layer] != index], context='FACES')
                bm.faces.layers.int.remove(layer)
                bm.to_mesh(cluster_mesh)
            finally:
                bm.free()
            utils.apply_loop_normals(cluster_mesh)
            old_mesh = ob.data
            ob.data = cluster_mesh
            if old_mesh.users == 0:
                bpy.data.meshes.remove(old_mesh)

    def _classic_render_objects(
        self, collection: bpy.types.Collection, skip_structure_merge=False,
        *, merge_render_collision=True, import_collision=True, instances_only=False,
    ) -> tuple[list[bpy.types.Object], list[bpy.types.Object]]:
        material_names, material_paths, mesh_records, instances = self.classic_render_scene(
            import_collision=import_collision)
        materials = {}
        emissives = {}
        for index, (name, shader_path) in enumerate(zip(material_names, material_paths, strict=True)):
            shader_key = shader_path.replace('/', '\\').casefold()
            material = next((mat for mat in bpy.data.materials
                             if mat.nwo.shader_path.replace('/', '\\').casefold() == shader_key
                             and mat.get('foundry_source_game') == self.game
                             and (shader_key or mat.name == name)), None)
            if material is None:
                material = bpy.data.materials.new(name)
            material['foundry_source_game'] = self.game
            if shader_path:
                material.nwo.shader_path = shader_path
                emissive = self._classic_shader_emissive(shader_path)
                if emissive is not None:
                    if self.game in {'halo1', 'halo2'}:
                        prop = next((item for item in material.nwo.material_props
                                     if item.type == 'emissive'), None)
                        if prop is None:
                            prop = material.nwo.material_props.add()
                            prop.type = 'emissive'
                        prop.material_lighting_emissive_power = emissive[0]
                        prop.material_lighting_emissive_color = emissive[1]
                        if self.game == 'halo2' and len(emissive) > 2:
                            prop.material_lighting_emissive_half_life = import_transform.distance(emissive[2])
                    elif self.game != 'halo1':
                        emissives[index] = emissive
            materials[index] = material

        halo2_mappings, halo2_collision, structure_collision = {}, {}, []
        halo2_instances = {}
        if self.game == 'halo2':
            records = self.instances()
            halo2_instances = {id(native): records[index] for index, (native, _) in
                               enumerate(halo2_instance_placements(self, instances, mesh_records))}
            halo2_mappings, halo2_collision, structure_collision = self._halo2_surface_data(
                mesh_records, instances, materials, instances_only=instances_only)
        instance_sources = {instance['object_index'] for instance in instances if id(instance) in halo2_instances}
        native_collision_indices = {i['object_index'] for i in instances if i['mesh_type'] == 'collision'}
        source_objects: dict[int, list[bpy.types.Object]] = {}
        for index, record in enumerate(mesh_records):
            if instances_only and index not in instance_sources:
                continue
            if record is None or not record.parts or not record.positions:
                if index in halo2_collision:
                    source_objects[index] = [halo2_collision[index]]
                continue
            if self.game == 'halo2' and index in native_collision_indices:
                continue  # Rebuilt from unmapped collision surfaces below.
            section, mappings = halo2_mappings.get(index, (0, []))
            source_objects[index] = Mesh.from_native(
                record, materials, False,
                reverse_winding=self.game == 'halo1' and index not in native_collision_indices,
                preserve_source=self.game == 'halo1' and not merge_render_collision,
            ).create(
                None, None, name=f'classic_bsp_mesh:{index}',
                surface_triangle_mapping=mappings, section_index=section)
            for source in source_objects[index]:
                if index in halo2_mappings and not mappings:
                    utils.add_face_prop(source.data, 'face_mode').face_mode = 'render_only'
                self._apply_classic_emissives(source.data, emissives)
                if self.game == 'halo2':
                    utils.consolidate_face_attributes(source.data)
                    utils.calc_face_prop_counts(source.data)
            if index in halo2_collision:
                source_objects[index].append(halo2_collision[index])
            if index in instance_sources:
                # Keep render and collision-only faces in one local definition.
                # Every placement copies this object and shares its mesh data.
                if len(source_objects[index]) > 1:
                    source_objects[index] = [utils.join_objects(source_objects[index], cleanup_geometry=False)]
                source_objects[index][0].data.nwo.mesh_type = '_connected_geometry_mesh_type_poop'

        objects: list[bpy.types.Object] = structure_collision
        for ob in structure_collision:
            collection.objects.link(ob)
        game_objects: list[bpy.types.Object] = []
        for instance in instances:
            halo2_instance = halo2_instances.get(id(instance))
            if instances_only and halo2_instance is None:
                continue
            name = instance['name']
            mesh_type = instance['mesh_type']
            is_weather = (mesh_type == 'helper'
                          and name.casefold().startswith('+weather'))
            if self.game == 'halo1' and (mesh_type == 'marker' or is_weather):
                continue  # Read the original H1 blocks explicitly below.
            if (instance['object_index'] < 0 or name == 'Scene Root'
                    or mesh_type == 'portal'
                    or (mesh_type == 'helper' and not is_weather)):
                continue
            sources = source_objects.get(instance['object_index'], ())
            x, y, z, w = instance['rotation']
            transform = Matrix.LocRotScale(
                Vector(instance['translation']) * 100,
                Quaternion((w, x, y, z)),
                Vector.Fill(3, instance['scale']),
            )
            if halo2_instance is not None:
                # Use the tag basis directly, including reflected placements;
                # the decoder's quaternion alone cannot represent a reflection.
                record = halo2_instance
                transform = Matrix((
                    (record.forward[0] * record.scale, record.left[0] * record.scale, record.up[0] * record.scale, record.position[0] * 100),
                    (record.forward[1] * record.scale, record.left[1] * record.scale, record.up[1] * record.scale, record.position[1] * 100),
                    (record.forward[2] * record.scale, record.left[2] * record.scale, record.up[2] * record.scale, record.position[2] * 100),
                    (0, 0, 0, 1),
                ))
            if mesh_type in {'marker', 'environment'}:
                ob = bpy.data.objects.new(name=name, object_data=None)
                ob.empty_display_type = 'ARROWS'
                ob.matrix_world = import_transform.marker_matrix(transform)
                if mesh_type == 'marker':
                    ob.empty_display_size *= (1 / 0.03048) * import_transform.scale_factor()
                else:
                    ob.nwo.marker_type = '_connected_geometry_marker_type_game_instance'
                    ob.nwo.marker_game_instance_tag_name = instance['reference']
                    game_objects.append(ob)
                collection.objects.link(ob)
                objects.append(ob)
                continue
            for source in sources:
                ob = source.copy()
                ob.data = source.data
                ob.name = name
                ob.matrix_world = import_transform.object_matrix(transform)
                if is_weather:
                    ob.display_type = 'WIRE'
                    ob.show_in_front = True
                ob.data.nwo.mesh_type = (
                    '_connected_geometry_mesh_type_poop'
                    if halo2_instance is not None
                    else '_connected_geometry_mesh_type_collision'
                    if mesh_type == 'collision'
                    else '_connected_geometry_mesh_type_portal'
                    if mesh_type == 'portal'
                    else '_connected_geometry_mesh_type_weather_polyhedron'
                    if is_weather
                    else '_connected_geometry_mesh_type_structure'
                )
                if halo2_instance is not None:
                    ob.nwo.poop_pathfinding = ('cutout', 'static', 'none')[halo2_instance.pathfinding]
                    ob.nwo.poop_lighting = ('per_pixel', 'per_vertex')[halo2_instance.lightmapping]
                    ob.nwo.poop_excluded_from_lightprobe = halo2_instance.not_in_lightprobes
                collection.objects.link(ob)
                objects.append(ob)

        for sources in source_objects.values():
            for source in sources:
                bpy.data.objects.remove(source)
        objects = self._merge_classic_structure_geometry(
            objects, skip_structure_merge,
            # H2 has already used the same explicit surface mapping path as H3.
            # Joining clusters must not reclassify these faces geometrically.
            merge_render_collision=merge_render_collision and self.game != 'halo2')
        return objects, game_objects

    def _halo2_surface_data(self, mesh_records, instances, materials, *, instances_only=False):
        by_path = {mat.nwo.shader_path.replace('/', '\\').casefold(): mat for mat in materials.values()}
        collision_materials = []
        for index, element in enumerate(self.block(self.tag.root(), 'collision materials')):
            shader = self.reference(element, 'new shader') or self.reference(element, 'old shader')
            material = BSPCollisionMaterial.__new__(BSPCollisionMaterial)
            material.index = index
            material.name = shader.ShortName if shader else '+sky'
            material.blender_material = by_path.get(shader.RelativePathWithExtension.replace('/', '\\').casefold()) if shader else None
            if material.blender_material is None:
                material.blender_material = bpy.data.materials.get(material.name) or bpy.data.materials.new(material.name)
                if shader:
                    material.blender_material.nwo.shader_path = shader.RelativePathWithExtension
            material.global_material_override = ''
            material.is_seam = False
            collision_materials.append(material)

        source_mappings, source_collision, structure_collision = {}, {}, []
        for record, native_mappings, sources, is_structure in halo2_bsp_mappings(self, mesh_records, instances):
            if instances_only and is_structure:
                continue
            collision = StructureCollision.from_native(record, collision_materials, -1)
            mappings = [SurfaceMapping.from_native(m, collision.surfaces[m.surface_index]) for m in native_mappings]
            for section, source in sources.items():
                source_mappings[source] = (section, mappings)
            remaining = [m.surface_index for m in native_mappings if m.collision_only and not record.surfaces[m.surface_index].invalid]
            if not remaining:
                continue
            ob = collision.to_object(surface_indices=remaining)
            if not ob.data.polygons:
                mesh = ob.data
                bpy.data.objects.remove(ob)
                bpy.data.meshes.remove(mesh)
                continue
            # Keep sphere-only flags from the collision importer; other leftover
            # surfaces use the same Collision Only attribute as H3.
            mask = np.ones(len(ob.data.polygons), dtype=np.int8)
            for prop in ob.data.nwo.face_props:
                if prop.type == 'face_mode' and prop.face_mode == 'sphere_collision_only':
                    mask &= ~face_attributes.mask(ob.data, prop)
            if mask.any():
                utils.add_face_prop(ob.data, 'face_mode', mask).face_mode = 'collision_only'
            ob.data.nwo.mesh_type = '_connected_geometry_mesh_type_structure'
            ob.data.uv_layers.new(name='UVMap0')
            utils.consolidate_face_attributes(ob.data)
            utils.calc_face_prop_counts(ob.data)
            if is_structure:
                structure_collision.append(ob)
            else:
                source_collision[next(iter(sources.values()))] = ob
        return source_mappings, source_collision, structure_collision

    def _classic_shader_emissive(self, shader_path: str):
        """Read the lightmap emission stored directly in an H1/H2 shader."""
        if self.game == 'halo2':
            from .halo1_emissive import read_material_emissive
            try:
                power, color, half_life = read_material_emissive(shader_path, self.tags_dir, 'halo2', include_half_life=True)
            except FileNotFoundError:
                return None
            return (power, color, half_life) if power > 0 else None
        path = Path(shader_path)
        if not path.is_absolute():
            path = Path(self.tags_dir) / path
        if not path.is_file():
            return None

        with EmptyShaderTag(path=path) as shader:
            root = shader.tag.root()
            if shader.game == 'halo1':
                field = root.field('radiosity')
                radiosity = None if field is None else field.as_struct()
                if radiosity is None:
                    return None
                power = float(shader.value(radiosity, 'power'))
                color = shader.value(radiosity, 'color of emitted light')
            else:
                field = root.field('runtime properties')
                properties = None if field is None else field.as_block()
                if properties is not None and len(properties):
                    power = float(shader.value(
                        properties[0], 'lightmap emissive power'))
                    color = shader.value(
                        properties[0], 'lightmap emissive color')
                else:
                    parameters = {
                        str(shader.value(parameter, 'name')): parameter
                        for parameter in shader.block(root, 'parameters')
                    }
                    power_parameter = parameters.get('lightmap_emissive_power')
                    color_parameter = parameters.get('lightmap_emissive_color')
                    if power_parameter is None or color_parameter is None:
                        return None
                    power = float(shader.value(power_parameter, 'const value'))
                    color = shader.value(color_parameter, 'const color')

        if power <= 0:
            return None
        values = (color.red, color.green, color.blue)
        return power, tuple(utils.srgb_to_linear(float(value)) for value in values[:3])

    def _apply_classic_emissives(self, mesh: bpy.types.Mesh, emissives: dict[int, tuple[float, tuple[float, float, float]]]) -> None:
        """Apply shader emission to every face using that material slot."""
        if not emissives or not mesh.polygons:
            return
        material_indices = np.empty(len(mesh.polygons), dtype=np.int32)
        mesh.polygons.foreach_get('material_index', material_indices)
        for material_index, (power, color) in emissives.items():
            mask = material_indices == material_index
            if not mask.any():
                continue
            prop = utils.add_face_prop(
                mesh, 'emissive', None if mask.all() else mask.astype(np.int8))
            prop.material_lighting_emissive_power = power
            prop.material_lighting_emissive_color = color
            # Classic shader emission has no custom attenuation distances.
            prop.material_lighting_attenuation_falloff = 0.0
            prop.material_lighting_attenuation_cutoff = 0.0

    def _has_original_structure_open_edges(self):
        errors = self.tag.root().field('errors')
        if errors is None:
            return False
        return any(self.value(report, 'source') == 'structure'
                   for category in errors.as_block()
                   if 'open edge' in self.value(category, 'name').casefold()
                   for report in self.block(category, 'reports'))

    def _create_tag_portals(self, collection: bpy.types.Collection, records=None, *,
                            collision_tree=None, preserve_indices=None, structure_objects=()) -> list[bpy.types.Object]:
        """Recover editable cutting surfaces for portals imported from tags."""
        records = self.portals() if records is None else records
        if not records:
            return []
        if self.game == 'halo2':
            # H2's compiled outlines are already the intended openings. Volume
            # recovery and coplanar merging can fill gaps or move the cutting
            # plane across nearby structure. Keep each record independently
            # editable and let the normal ASS exporter allocate its own group.
            layer = utils.add_permutation('portals', utils.SetType.SCENARIO)
            portals_collection = bpy.data.collections.new(f'{self.tag_path.ShortName}_portals')
            portals_collection.hide_render = True
            portals_collection.nwo.type = 'permutation'
            portals_collection.nwo.permutation = layer
            collection.children.link(portals_collection)
            objects = []
            for record in records:
                ob = Portal(record, preserve_coordinates=True).create()
                ob.nwo.portal_group_index = -1
                portals_collection.objects.link(ob)
                objects.append(ob)
            return objects
        from .portal_reconstruction import (
            prepare_portal_import, dissolve_portal_seams, rectangularize_portal,
            stabilize_portal_tessellation, structure_aligned_portal_indices, snap_portal_vertices,
            recover_solid_portal_outline, restore_halo1_portal_junctions,
            recover_halo1_portal_collar,
            unstable_portal_outline,
            parallel_portal_recovery_indices,
            conform_halo1_portal_boundaries,
        )
        if collision_tree is None:
            collision_tree = self.portal_collision_tree()
        if preserve_indices is None:
            if collision_tree:
                vertices = collision_tree.get('vertices', ())
            else:
                structure = self.structure_collision()
                vertices = structure.vertices if structure else ()
            preserved = structure_aligned_portal_indices(records, vertices)
        else:
            preserved = set(preserve_indices)
        stock_records = records
        if self.game != 'halo1':
            from .reach_portals import reconstruct_portal_volumes
            try:
                records = reconstruct_portal_volumes(records, collision_tree, preserve_indices=preserved)
            except (ValueError, RecursionError) as error:
                from .portal_reconstruction import reconstruct_portals
                utils.print_warning(f'Could not recover BSP portal volumes: {error}')
                records, _ = reconstruct_portals(records, preserve_indices=preserved)
        if self.game == 'halo1':
            from .halo1_bsp_blender import collision_point_is_solid
            is_solid = collision_point_is_solid(self)
        else:
            from .collision_solid import collision_query_from_tree
            try:
                is_solid = collision_query_from_tree(
                    collision_tree, allow_cluster_regions=self.game == 'reach')
            except (ValueError, TypeError, RecursionError) as error:
                utils.print_warning(f'Could not certify portal wall volumes: {error}')
                is_solid = None
        recovered_contacts = set()
        native_portal_indices = set()
        ceiling_levels = {}
        if self.game == 'reach' and collision_tree:
            from .reach_portals import (
                align_portal_ceiling, keep_supported_portal_volumes, portal_ceiling_levels,
                recover_bevelled_portal_junctions,
                recover_clipped_portal_corners, recover_coplanar_portal_slivers,
                recover_folded_portal_apertures, recover_opposing_portal_sides, recover_portal_overlays,
                stabilize_recovered_portal,
            )
            ceiling_levels = portal_ceiling_levels(stock_records, collision_tree['planes'])
            records = keep_supported_portal_volumes(
                stock_records, records, collision_tree['planes'], is_solid, ceiling_indices=ceiling_levels)
            try:
                apertures = recover_folded_portal_apertures(stock_records, records, collision_tree, preserved)
            except (ValueError, RecursionError) as error:
                utils.print_warning(f'Could not recover folded portal apertures: {error}')
            else:
                if apertures:
                    records = [apertures.get(r.index, r) for r in records]
                    preserved.update(apertures)
                    utils.print_step(f'Recovered {len(apertures)} folded portal aperture(s)')
            bevelled_junctions = recover_bevelled_portal_junctions(
                stock_records, records, collision_tree['planes'], is_solid, preserved)
            if bevelled_junctions:
                records = [bevelled_junctions.get(r.index, r) for r in records]
                recovered_contacts.update(bevelled_junctions)
                preserved.update(bevelled_junctions)
                utils.print_step(f'Recovered {len(bevelled_junctions)} bevelled portal cuts')
            coplanar_slivers = recover_coplanar_portal_slivers(
                stock_records, records, collision_tree['planes'], is_solid, preserved)
            if coplanar_slivers:
                replacements = [r for r in coplanar_slivers.values() if r is not None]
                records = sorted([r for r in records if r.index not in coplanar_slivers] + replacements,
                                 key=lambda r: r.index)
                recovered_contacts.update(r.index for r in replacements)
                preserved.update(recovered_contacts)
                utils.print_step(f'Rejoined {len(replacements)} coplanar portal cuts')
            try:
                corners = recover_clipped_portal_corners(stock_records, records, collision_tree, is_solid, preserved)
            except (ValueError, RecursionError) as error:
                utils.print_warning(f'Could not recover clipped portal corners: {error}')
            else:
                if corners:
                    records = [corners.get(r.index, r) for r in records]
                    recovered_contacts.update(corners)
                    preserved.update(corners)
                    utils.print_step(f'Recovered clipped corners on {len(corners)} portal cuts')
            try:
                opposing = recover_opposing_portal_sides(stock_records, records, collision_tree, preserved)
            except (ValueError, RecursionError) as error:
                utils.print_warning(f'Could not recover opposing portal sides: {error}')
            else:
                if opposing:
                    records = [opposing.get(r.index, r) for r in records]
                    recovered_contacts.update(opposing)
                    preserved.update(opposing)
                    utils.print_step(f'Recovered {len(opposing)} opposing portal sides')
            overlay_cuts = recover_portal_overlays(
                stock_records, collision_tree['planes'], import_transform.distance(1))
            if overlay_cuts:
                native_portal_indices.update(overlay_cuts)
                records = sorted([r for r in records if r.index not in native_portal_indices]
                                 + list(overlay_cuts.values()), key=lambda r: r.index)
                preserved.update(native_portal_indices)
        shared_boundaries = set()
        shallow_boundaries = set()
        if self.game == 'halo1' and collision_tree:
            from .portal_boundaries import (
                shallow_portal_network, enclosed_portal_network, repair_shared_portal_boundaries,
            )
            from .portal_reconstruction import simplify_portals
            shallow_boundaries = shallow_portal_network(records, collision_tree['planes'])
            shared_boundaries = shallow_boundaries | enclosed_portal_network(
                records, collision_tree['planes'], is_solid, excluded=shallow_boundaries)
            records = repair_shared_portal_boundaries(
                records, collision_tree['planes'], shared_boundaries,
                structure_vertices=collision_tree.get('vertices', ()), is_solid=is_solid)
            cleaned = {r.index: r for r in simplify_portals(records)}
            records = [cleaned[r.index] if r.index in shared_boundaries else r for r in records]
            preserved.update(shared_boundaries)
        parallel_recovery = (parallel_portal_recovery_indices(records, collision_tree['planes'])
                             if self.game == 'halo1' and collision_tree else set())
        groups, source_records = prepare_portal_import(
            records, self.game, is_solid, preserve_indices=preserved)
        utils.print_step('Imported portals')
        # utils.print_step("Creating Portals")
        layer = utils.add_permutation("portals", utils.SetType.SCENARIO)
        portals_collection = bpy.data.collections.new(
            name=f"{self.tag_path.ShortName}_portals")
        portals_collection.hide_render = True
        portals_collection.nwo.type = "permutation"
        portals_collection.nwo.permutation = layer
        collection.children.link(portals_collection)
        objects = []
        contact_portals = []
        contact_stock = {}
        stock_by_index = {r.index: r for r in stock_records} if self.game == 'reach' else {}
        preserved_portals = []
        network_portals = []
        recovered_outline_count = 0
        for group in groups:
            record = group[0]
            ob = Portal(record, group[1:], preserve_coordinates=record.index in preserved).create()
            if record.index in preserved and record.index not in shared_boundaries:
                preserved_portals.append((ob, group))
            scale = 100 * import_transform.scale_factor()
            if record.index not in preserved:
                dissolve_portal_seams(ob.data, group, source_records, is_solid, scale)
                # Normally retain H1's clipped perimeter. When both ordinary
                # triangulations have unstable float32 planes, allow a simpler
                # outline only through the existing solid/junction proofs.
                if self.game == 'halo1':
                    plane_indices = {r.plane_index for r in group}
                    planes = collision_tree.get('planes', ()) if collision_tree else ()
                    plane_index = next(iter(plane_indices))
                    source_plane = (planes[plane_index] if len(plane_indices) == 1
                                    and 0 <= plane_index < len(planes) else None)
                    recovered = (source_plane is not None
                        and all(r.index in parallel_recovery for r in group)
                        and unstable_portal_outline(ob.data, scale)
                        and rectangularize_portal(ob.data, group, source_records, is_solid, scale,
                                                  require_solid_border=True, source_plane=source_plane))
                else:
                    recovered = (rectangularize_portal(ob.data, group, source_records, is_solid, scale)
                        or recover_solid_portal_outline(ob.data, group, source_records, is_solid, scale))
                if recovered:
                    recovered_outline_count += 1
                if (self.game == 'reach' and collision_tree and any(r.polygons for r in group)
                        and all(r.plane_index == record.plane_index for r in group)
                        and 0 <= record.plane_index < len(collision_tree['planes'])):
                    stabilize_recovered_portal(ob.data, collision_tree['planes'][record.plane_index], scale)
                stabilize_portal_tessellation(ob, scale)
            # The compiled tag does not retain the authored exact flag.
            # Import ordinary portals rather than inventing that setting.
            portals_collection.objects.link(ob)
            objects.append(ob)
            if record.index in shallow_boundaries:
                network_portals.append(ob)
            if record.index in recovered_contacts or record.index in native_portal_indices:
                stabilize_portal_tessellation(ob, scale, sliver_only=True)
            elif record.index not in shared_boundaries:
                contact_portals.append(ob)
                stock = stock_by_index.get(record.index)
                if (len(group) == 1 and stock and record.plane_index == stock.plane_index
                        and {record.back_cluster, record.front_cluster} == {stock.back_cluster, stock.front_cluster}):
                    contact_stock[ob] = stock
        # if recovered_outline_count:
        #     utils.print_step(f'Recovered {recovered_outline_count} portal outlines through solid structure')
        # Align the recovered portal outlines to the imported physical shell.
        # Keep portal edges already enclosed by the stock collision walls.
        contact_guard = (
            dict(is_solid=is_solid, scale=100 * import_transform.scale_factor(),
                 rotation=import_transform.rotation_matrix())
            if self.game in {'halo1', 'reach'} else {}
        )
        if contact_stock and collision_tree and collision_tree.get('clusters'):
            from .reach_portals import portal_snap_aperture_guard
            contact_guard['loses_aperture'] = portal_snap_aperture_guard(contact_stock, collision_tree)
        snapped = snap_portal_vertices(contact_portals, structure_objects,
                                      0.01 * 100 * import_transform.scale_factor(), **contact_guard)
        if ceiling_levels:
            aligned = 0
            for ob, group in zip(objects, groups):
                if group[0].index in native_portal_indices:
                    continue
                targets = {ceiling_levels.get(record.index) for record in group}
                if len(targets) == 1 and None not in targets:
                    height, whole_cut = targets.pop()
                    align_portal_ceiling(ob.data, height, whole_cut, import_transform.distance(1))
                    aligned += 1
            if aligned:
                utils.print_step(f'Aligned {aligned} portal cuts to shared ceilings')
        if self.game == 'halo1':
            restore_halo1_portal_junctions(
                contact_portals, source_records, 100 * import_transform.scale_factor(),
                import_transform.rotation_matrix(), is_solid=is_solid)
            for ob, group in preserved_portals:
                recover_halo1_portal_collar(
                    ob.data, group, source_records, is_solid,
                    100 * import_transform.scale_factor())
            # Preserved wall/junction coordinates can still produce tiny
            # corner triangles. Change only evaluated triangulation after
            # contact recovery; keep their editable perimeters intact.
            for ob in objects:
                stabilize_portal_tessellation(
                    ob, 100 * import_transform.scale_factor(), sliver_only=True)
            conform_halo1_portal_boundaries(
                objects, network_portals, 100 * import_transform.scale_factor())
        # if snapped:
        #     utils.print_step(f'Aligned {snapped} portal vertices to structure')
        return objects

    _create_classic_portals = _create_tag_portals
    
    def scenario_import_bvh(self, sky_index=-1):
        """Read placement filtering collision independently of displayed geometry."""
        if self.game in {'halo1', 'halo2'}:
            vertices, polygons = [], []
            for index, element in enumerate(self.block(self.tag.root(), 'collision bsp')):
                collision = self._collision_bsp(
                    element, large=False, label=f'structure collision {index}')
                offset = len(vertices)
                vertices.extend(Vector(vertex) * 100 for vertex in collision.vertices)
                polygons.extend(tuple(offset + vertex for vertex in polygon)
                                for polygon in collision.polygons)
            return BVHTree.FromPolygons(vertices, polygons) if polygons else None

        collision = self.structure_collision()
        if collision is not None:
            return StructureCollision.from_native(collision, [], sky_index).to_bvh()
        materials = [BSPCollisionMaterial(record) for record in self.collision_materials()]
        havok = self._read_havok_collisions(materials, self.havok_geometry())
        return havok[0].to_bvh() if havok else None

    def to_blend_objects(self, collection: bpy.types.Collection, for_cinematic: bool, lighting_info_path: Path = None, import_geometry=True, import_lights=True, always_get_structure_collision=False, sky_index=-1, import_havok=None, skip_structure_merge=False, merge_render_collision=True, *, for_prefab=False):
        
        objects = []
        game_objects = []
        bvh = None
        if import_havok is None:
            import_havok = self.game in {'halo4', 'halo2a'}
        import_havok = import_havok and not for_cinematic
        
        if not import_geometry and not import_lights and not import_havok:
            if always_get_structure_collision:
                bvh = self.scenario_import_bvh(sky_index)
            return objects, game_objects, bvh
        
        self.collection = collection
        instances_only = for_prefab and self.game in PREFAB_GAMES

        if self.game in {'halo1', 'halo2'}:
            # The importer also uses for_cinematic for Render Geometry Only.
            import_collision = self.game != 'halo1' or not for_cinematic
            if not import_collision:
                merge_render_collision = False
            if import_geometry:
                classic_objects, classic_game_objects = self._classic_render_objects(
                    collection, skip_structure_merge,
                    instances_only=instances_only,
                    import_collision=import_collision,
                    merge_render_collision=merge_render_collision if self.game == 'halo1' else True)
                objects.extend(classic_objects)
                game_objects.extend(classic_game_objects)
                if self.game == 'halo1':
                    from .halo1_bsp_blender import replace_collision_only, apply_collision_surface_flags, apply_shader_transparency, create_helpers
                    if import_collision:
                        apply_collision_surface_flags(self, classic_objects)
                        replace_collision_only(classic_objects, self)
                    for ob in classic_objects:
                        if ob.type == 'MESH':
                            if merge_render_collision:
                                utils.set_two_sided(ob.data, match_collision_patches=True)
                                weld_classic_vertices(ob.data)
                            utils.calc_face_prop_counts(ob.data)
                    apply_shader_transparency(self, classic_objects)
                    if not for_cinematic:
                        objects.extend(create_helpers(self, collection))
                if self.game == 'halo2':
                    from .bsp_import_geometry import recover_folded_patch_boundaries, repair_collision_triangulation
                    from .geometry_precision import mark_local_mesh_precise

                    meshes = {ob.data for ob in classic_objects if ob.type == 'MESH'}
                    units_per_world = import_transform.distance(1)
                    for mesh in meshes:
                        mesh['foundry_halo2_bsp_import'] = True
                        weld_classic_vertices(mesh)
                        recover_folded_patch_boundaries(mesh, 0.025 * import_transform.scale_factor())
                        repair_collision_triangulation(mesh, 0.025 * import_transform.scale_factor())
                        utils.calc_face_prop_counts(mesh)
                        if mesh.nwo.mesh_type == '_connected_geometry_mesh_type_poop':
                            # Check the shared definition in local space once for all placements.
                            mark_local_mesh_precise(mesh, units_per_world)
                if not for_cinematic and not instances_only:
                    objects.extend(self._create_tag_portals(collection, structure_objects=classic_objects))
                if self.game == 'halo2':
                    from .bsp_precise import mark_compiled_world_precise
                    mark_compiled_world_precise(objects, self.game, units_per_world)
            if always_get_structure_collision:
                bvh = self.scenario_import_bvh(sky_index)
            from .bsp_import_geometry import discard_import_working_data
            for mesh in {ob.data for ob in objects if ob.type == 'MESH'}:
                discard_import_working_data(mesh)
            return objects, game_objects, bvh

        def new_structure_collection():
            layer = utils.add_permutation("structure", utils.SetType.SCENARIO)
            structure_collection = bpy.data.collections.new(name=f"{self.tag_path.ShortName}_structure")
            structure_collection.nwo.type = "permutation"
            structure_collection.nwo.permutation = layer
            self.collection.children.link(structure_collection)
            return structure_collection

        def add_havok_collision_objects(havok_collisions: list[HavokCollision], structure_collection: bpy.types.Collection, face_indices_by_collision: dict[HavokCollision, list[int]] | None = None):
            if not havok_collisions:
                return

            collision_objects = []
            for havok_collision in havok_collisions:
                face_indices = None if face_indices_by_collision is None else face_indices_by_collision.get(havok_collision, [])
                if face_indices is not None and not face_indices:
                    continue
                ob = havok_collision.to_object(face_indices=face_indices)
                collision_objects.append(ob)

            if collision_objects:
                utils.print_step(f"Creating Havok Collision ({len(collision_objects)})")
            for ob in collision_objects:
                objects.append(ob)
                structure_collection.objects.link(ob)

        collision_materials = (
            [BSPCollisionMaterial(record) for record in self.collision_materials()]
            if import_geometry or import_havok else []
        )
        structure_lighting_info = self.structure_lighting_info()
        native_emissives = self.emissive_materials() if import_geometry else []
        native_render_materials = self.render_materials() if import_geometry else []
        import_structure = import_geometry and not instances_only
        native_portals = self.portals() if import_structure and not for_cinematic else []
        native_markers = self.markers() if import_structure and not for_cinematic else []
        native_environment_objects = (
            self.environment_objects()
            if import_structure and not for_cinematic and not self.corinth else []
        )
        native_cookie_cutters = (
            self.cookie_cutters() if import_structure and not for_cinematic else []
        )
        native_havok_geometry = (
            self.havok_geometry() if import_havok and not for_cinematic else []
        )
        native_structure_collision = (
            self.structure_collision()
            if always_get_structure_collision or (import_structure and not for_cinematic) else None
        )
        native_surface_mappings = (
            self.surface_triangle_mappings()
            if import_structure and not for_cinematic else []
        )
        native_cluster_mesh_indices = self.cluster_mesh_indices() if import_structure else []
        native_instances = self.instances() if import_geometry else []
        native_instance_definitions = (
            self.instance_definitions() if import_geometry else []
        )
        native_render_meshes = (
            self.render_meshes(native_instance_definitions) if import_geometry else []
        )
        # Keep source vertex IDs distinct when render sections are joined.
        halo2a_prefab = for_prefab and self.game == 'halo2a'
        normal_offsets = (tuple(accumulate((len(mesh.positions) for mesh in native_render_meshes), initial=1))
                          if halo2a_prefab else None)
        source_shape_names = next((record.source_shape_names for record in native_render_meshes
                                   if record.source_shape_names), ())
        structure_meta_data = self.structure_meta_data()
            
        # Get all emissive data
        emissives = [Emissive.from_native(record) for record in native_emissives]
                
        if not lighting_info_path:
            if self.corinth:
                if structure_lighting_info is not None:
                    lighting_info_path = Path(structure_lighting_info.Filename)
            else:
                lighting_info_path = Path(self.tag_path.Filename).with_suffix(".scenario_structure_lighting_info")
        
        if not instances_only and lighting_info_path is not None and lighting_info_path.exists():
            with ScenarioStructureLightingInfoTag(path=str(lighting_info_path)) as info:
                if not self.corinth:
                    emissives.extend(
                        Emissive.from_native(record)
                        for record in info.material_emissives()
                    )
                    
                    if import_geometry:
                        if not for_cinematic:
                            lightmap_regions = info.lightmap_regions_to_blender()
                            if lightmap_regions:
                                utils.print_step(f"Imported {len(lightmap_regions)} lightmap regions from {info.tag_path.RelativePathWithExtension}")
                                objects.extend(lightmap_regions)
                
                if import_lights:
                    light_objects = info.to_blender(collection)
                    if light_objects:
                        utils.print_step(f"Imported {len(light_objects)} lights from {info.tag_path.RelativePathWithExtension}")
                        objects.extend(light_objects)
                            
        if not import_geometry:
            if import_havok and not for_cinematic:
                havok_collisions = self._read_havok_collisions(
                    collision_materials, native_havok_geometry)
                if havok_collisions:
                    add_havok_collision_objects(havok_collisions, new_structure_collection())
            if always_get_structure_collision:
                bvh = self.scenario_import_bvh(sky_index)
            return objects, game_objects, bvh
                    
        # Get all render materials
        render_materials = [
            Material.from_native(record, emissives, True)
            for record in native_render_materials
        ]
            
        havok_collisions = []
        havok_standalone_face_indices = None
        if import_havok and not for_cinematic:
            havok_collisions = self._read_havok_collisions(
                collision_materials, native_havok_geometry)

        # Get all instance definitions
        instance_definitions = []
        instances = []
        ig_collection = None
        permitted_collections = set()
        num_defs = len(native_instance_definitions)
        if num_defs > 0:
            instance_definitions = [
                InstanceDefinition.from_native(
                    record, native_render_meshes, render_materials,
                    collision_materials, self.corinth, for_cinematic)
                for record in native_instance_definitions
            ]
            instances = [
                Instance.from_native(record, instance_definitions)
                for record in native_instances
            ]
            if havok_collisions:
                havok_standalone_face_indices = self._map_havok_instance_collision(
                    havok_collisions,
                    instances,
                    None,
                    None,
                    separate_materials=halo2a_prefab,
                )

            process = "  - Creating Instance Definitions"
            with utils.Spinner():
                utils.update_job_count(process, "", 0, num_defs)
                for definition in instance_definitions:
                    if normal_offsets is not None:
                        definition.mesh.prefab_normal_source_base = normal_offsets[definition.mesh_index]
                    objects.extend(definition.create(None, None))
                    utils.update_job_count(process, "", definition.index, num_defs)
                utils.update_job_count(process, "", num_defs, num_defs)
            if havok_collisions:
                proxy_objects, havok_standalone_face_indices = self._create_havok_instance_proxies(
                    havok_collisions, instances, havok_standalone_face_indices)
                objects.extend(proxy_objects)
            
            # Create instanced geometries
        
            # poops = []
            utils.print_step("Creating Instanced Objects")
            ig_collection = bpy.data.collections.new(name=f"{self.tag_path.ShortName}_instances")
            self.collection.children.link(ig_collection)
            # Keeping track of the collections we add in this bsp import
            # This avoids putting objects in collections that already existed prior to export
            # and therefore prevents incorrect bsp assignment
            for io in instances:
                if io.definition.blender_render or io.definition.blender_collision:
                    io_collection = io.get_collection(ig_collection, permitted_collections, self.tag_path.ShortName)
                    permitted_collections.add(io_collection)
                    ob = io.create()
                    objects.append(ob)
                    io_collection.objects.link(ob)
        
        # if poops:
        #     with bpy.context.temp_override(selected_editable_objects=poops, object=poops[0]):
        #         bpy.ops.object.origin_set(type='ORIGIN_GEOMETRY')
        
        def get_collision():
            if native_structure_collision is None:
                return None
            return StructureCollision.from_native(
                native_structure_collision, collision_materials, sky_index)
            
        # Create structure
        structure_objects = []
        collision = None
        merged_collision_geometry = False
        
        structure_collection = self.collection if instances_only else new_structure_collection()
        structure_surface_triangle_mapping = []
        clusters = [
            Cluster.from_native(
                index, mesh_index, native_render_meshes,
                render_materials, self.corinth)
            for index, mesh_index in enumerate(native_cluster_mesh_indices)
        ]
        if normal_offsets is not None:
            for cluster in clusters:
                cluster.mesh.prefab_normal_source_base = normal_offsets[cluster.mesh_index]
        if not for_cinematic:
            collision = get_collision()
            if collision is not None:
                # The compiler mapping restores the original shared render
                # triangles. Recover missing collision coverage separately;
                # never overlay a complete native shell on those triangles.
                if len(native_surface_mappings) > len(collision.surfaces):
                    raise ValueError('Structure surface mapping count exceeds collision surfaces')
                structure_surface_triangle_mapping = [
                    SurfaceMapping.from_native(record, collision.surfaces[record.surface_index])
                    for record in native_surface_mappings
                ]

        num_clusters = len(clusters)
        if num_clusters > 0:
            instance_definitions = []
            process = "  - Creating Clusters"
            with utils.Spinner():
                utils.update_job_count(process, "", 0, num_clusters)
                for structure in clusters:
                    structure_obs = structure.create(None, None, structure_surface_triangle_mapping, structure.index, collision)
                    for ob in structure_obs:
                        if ob is not None and ob.data and ob.data.polygons:
                            # structure_collection.objects.link(ob)

                            if ob.data.nwo.mesh_type == '_connected_geometry_mesh_type_water_surface':
                                objects.append(ob)
                                structure_collection.objects.link(ob)
                            else:
                                structure_objects.append(ob)
                    utils.update_job_count(process, "", structure.index, num_clusters)
                utils.update_job_count(process, "", num_clusters, num_clusters)
            
        # Create Structure Collision
        # self.structure_collision = None
        if collision is not None:
            if self.corinth:
                utils.print_step("Creating Structure Sky")
            else:
                utils.print_step("Creating Structure Collision")
            
            collision_only_indices = [idx for idx, mapping in enumerate(structure_surface_triangle_mapping) if mapping.collision_only]
            remainder = None
            if structure_objects:
                from .bsp_import_geometry import recover_mapped_collision
                mapped_indices = [idx for idx, mapping in enumerate(structure_surface_triangle_mapping)
                                  if not mapping.collision_only]
                if mapped_indices:
                    remainder = collision.to_object(surface_indices=mapped_indices)
                    recover_mapped_collision(remainder.data, [o.data for o in structure_objects],
                                             0.025 * import_transform.scale_factor())
                    if not remainder.data.polygons:
                        empty_mesh = remainder.data
                        bpy.data.objects.remove(remainder)
                        bpy.data.meshes.remove(empty_mesh)
                        remainder = None
            if collision_only_indices or remainder is not None:
                ob = collision.to_object(surface_indices=collision_only_indices) if collision_only_indices else remainder
                if remainder is not None and remainder != ob:
                    utils.join_objects([ob, remainder], cleanup_geometry=False, preserve_special_faces=True)
                collision_mesh = ob.data
                if structure_objects:
                    from .classic_geometry import align_collision_boundary
                    align_collision_boundary(
                        structure_objects[0].data, collision_mesh,
                        0.0025 * import_transform.scale_factor(),
                        other_render_meshes=[o.data for o in structure_objects[1:]])
                if clusters:
                    matcher = clusters[0].mesh
                    for structure_ob in structure_objects:
                        matcher.remove_render_duplicate_faces(collision_mesh, structure_ob.data)
                        if len(collision_mesh.polygons) == 0:
                            break
                if collision.some_sphere_collision:
                    sphere_coll_face_props = [prop for prop in collision_mesh.nwo.face_props if prop.name == "Sphere Collision Only"]
                    if sphere_coll_face_props:
                        sphere_coll_face_prop = sphere_coll_face_props[0]
                        coll_only_array = ~face_attributes.mask(collision_mesh, sphere_coll_face_prop)
                        utils.add_face_prop(collision_mesh, "face_mode", coll_only_array).face_mode = 'collision_only'
                    else:
                        utils.add_face_prop(collision_mesh, "face_mode").face_mode = 'sphere_collision_only'
                    
                elif not collision.sphere_collision_only:
                    utils.add_face_prop(collision_mesh, "face_mode").face_mode = 'collision_only'
                if len(collision_mesh.polygons) > 0:
                    merged_collision_geometry = True
                    structure_objects.append(ob)
                else:
                    bpy.data.objects.remove(ob)
                    bpy.data.meshes.remove(collision_mesh)
                
        if havok_collisions:
            add_havok_collision_objects(havok_collisions, structure_collection, havok_standalone_face_indices)

        if always_get_structure_collision:
            if collision is None:
                collision = get_collision()
                        
            if collision is not None:
                bvh = collision.to_bvh()
            elif havok_collisions:
                bvh = havok_collisions[0].to_bvh()
                        
        seam_collection = None

        def get_seam_collection():
            nonlocal seam_collection
            if seam_collection is None:
                seam_collection = bpy.data.collections.new(name=f"{self.tag_path.ShortName}_seams")
                seam_collection.hide_render = True
                structure_collection.children.link(seam_collection)
            return seam_collection

        from .source_shapes_blender import has_source_shapes, reconstruct_objects, weld_source_vertices

        def add_structure_object(ob: bpy.types.Object, seam_name: str | None = None, connect_edges=False):
            for piece in reconstruct_objects([ob], source_shape_names):
                add_structure_piece(piece, seam_name, connect_edges)

        def repair_structure_piece(ob, connect_edges=False):
            source_shape = has_source_shapes(ob.data)
            if source_shape:
                weld_source_vertices(ob.data)
            if not for_cinematic and not source_shape:
                # Reconnect exact splits before stitching collision edges.
                weld_classic_vertices(ob.data)
            if not for_cinematic and not source_shape:
                from .bsp_import_geometry import recover_folded_patch_boundaries
                repaired = recover_folded_patch_boundaries(ob.data, 0.025 * import_transform.scale_factor())
                if repaired:
                    utils.print_step(f"Recovered {repaired} folded source boundaries")
            if connect_edges and not for_cinematic and not source_shape:
                utils.connect_verts_on_edge(ob.data, spatial_search=True,
                                            distance_tolerance=import_transform.distance(0.005, unit_scale=1))
            if not for_cinematic and not source_shape:
                from .bsp_import_geometry import repair_collision_triangulation
                repair_collision_triangulation(ob.data, 0.025 * import_transform.scale_factor())
                if self.game in {'halo3', 'halo3odst', 'reach'}:
                    # Classify on the common repaired mesh before separate
                    # clusters are restored; only standard face choices survive.
                    from .bsp_precise import guard_compiled_thin_strips
                    guard_compiled_thin_strips(ob.data, 100 * import_transform.scale_factor())

        def add_structure_piece(ob: bpy.types.Object, seam_name: str | None = None, connect_edges=False, *, repaired=False):
            if not repaired:
                repair_structure_piece(ob, connect_edges)
            objects.append(ob)
            # utils.unlink(ob)
            structure_collection.objects.link(ob)
            ob.nwo.proxy_instance = not self.corinth
            ob.data.nwo.mesh_type = '_connected_geometry_mesh_type_structure'
            
            # separate out the seams
            seam_material_indices = {idx for idx, m in enumerate(ob.data.materials) if m is not None and m.name == "+seam"}
            if seam_material_indices:
                seam_ob = ob.copy()
                seam_ob.data = ob.data.copy()
                
                bm = bmesh.new()
                bm.from_mesh(ob.data)
                preserve_normals = ob.data.has_custom_normals
                if preserve_normals and bm.faces:
                    utils.save_loop_normals(bm, ob.data)
                bmesh.ops.delete(bm, geom=[f for f in bm.faces if f.material_index in seam_material_indices], context='FACES')
                bm.to_mesh(ob.data)
                bm.free()
                if preserve_normals:
                    utils.apply_loop_normals(ob.data)
                
                bm = bmesh.new()
                bm.from_mesh(seam_ob.data)
                preserve_normals = seam_ob.data.has_custom_normals
                if preserve_normals and bm.faces:
                    utils.save_loop_normals(bm, seam_ob.data)
                bmesh.ops.delete(bm, geom=[f for f in bm.faces if f.material_index not in seam_material_indices], context='FACES')
                bm.to_mesh(seam_ob.data)
                bm.free()
                if preserve_normals:
                    utils.apply_loop_normals(seam_ob.data)
                
                seam_ob.data.nwo.mesh_type = '_connected_geometry_mesh_type_seam'
                # Collision-only overrides belong to surviving physical
                # patches. Seam helpers need their original normal seam mode.
                for index in range(len(seam_ob.data.nwo.face_props)-1, -1, -1):
                    prop = seam_ob.data.nwo.face_props[index]
                    if prop.type == 'face_mode' and prop.face_mode == 'collision_only':
                        face_attributes.delete(seam_ob.data, index)
                seam_ob.nwo.seam_back_manual = True
                seam_ob.name = seam_name or f"{ob.name}_seams"
                objects.append(seam_ob)
                get_seam_collection().objects.link(seam_ob)

        # Merge all structure objects
        if skip_structure_merge:
            if structure_objects:
                utils.print_step("Adding Unmerged Structure")
                repaired = (self.game in {'halo3', 'halo3odst', 'reach'} and not for_cinematic
                            and not any(has_source_shapes(ob.data) for ob in structure_objects))
                if repaired:
                    from .bsp_boundaries import repair_separate_clusters
                    repair_separate_clusters(structure_objects, lambda ob:
                                             repair_structure_piece(ob, merged_collision_geometry))
                for ob in structure_objects:
                    if repaired:
                        add_structure_piece(ob, repaired=True)
                    else:
                        add_structure_object(ob)
        else:
            main_structure_ob = None
            utils.print_step("Merging Clusters")
            if len(structure_objects) > 1:
                main_structure_ob, remaining_structure_obs = structure_objects[0], structure_objects[1:]
                main_structure_ob.name = f"{self.tag_path.ShortName}_structure"
                # A distance weld can collapse thin compiled triangles, especially
                # at Blender scale. Reconnect exact vertices below instead.
                utils.join_objects([main_structure_ob] + remaining_structure_obs,
                                   cleanup_geometry=False, preserve_special_faces=True)

            elif structure_objects:
                main_structure_ob = structure_objects[0]

            if main_structure_ob is not None:
                add_structure_object(main_structure_ob, f"{self.tag_path.ShortName}_seams", merged_collision_geometry)
        
            if native_portals:
                # Water is stored per cluster. Rejoin pieces that portals split
                # apart; the exact weld below reconnects their shared edges.
                from .bsp_portal_cuts import rejoin_portal_split_water
                objects, joined = rejoin_portal_split_water(
                    objects, native_portals, import_transform.distance(1),
                    import_transform.rotation_matrix().to_3x3())
                if joined:
                    utils.print_step(f'Rejoined {joined} portal-split water piece(s)')

        utils.print_step("Removing Duplicate Material Slots")
        if collision is not None and any(material.is_seam for material in collision_materials):
            from .collision_outline import reconstruct_collision_outline
            for ob in objects:
                if (ob.type == 'MESH' and ob.data.nwo.mesh_type in
                        {'_connected_geometry_mesh_type_structure', '_connected_geometry_mesh_type_seam'}
                        and ob.data.attributes.get('.foundry_collision_plane') is not None):
                    reconstruct_collision_outline(ob.data)
        # Reach Tool can open a seam when a repair changes the diagonal that
        # survived the original compile. Keep already matched triangle pairs.
        from .collision_outline import compiled_seam_triangle_matcher, stabilize_seam_boundaries
        repair_native_world = (self.game == 'reach' and not for_cinematic and not for_prefab
                               and native_structure_collision is not None and not source_shape_names)
        compiled_triangle = None
        if repair_native_world:
            compiled_triangle = compiled_seam_triangle_matcher(
                native_structure_collision, collision_materials, import_transform.distance(1),
                import_transform.rotation_matrix().to_3x3())
        stabilize_seam_boundaries(objects, compiled_triangle=compiled_triangle)
        objects = reconstruct_objects(objects, source_shape_names)
        ob_meshes = {o.data for o in objects if o.type == 'MESH'}
        for me in ob_meshes:
            # Reconnect UV/normal splits in merged or separate clusters,
            # shared instance definitions, collision proxies and water.
            # Process shared meshes once rather than once per placement.
            if has_source_shapes(me):
                weld_source_vertices(me)
            else:
                weld_classic_vertices(me)
            utils.consolidate_face_attributes(me, preserve_special_faces=True)
            utils.consolidate_materials(me)

        compiled_shell = None
        if repair_native_world:
            from .bsp_collision_recovery import (
                compiled_open_edges, has_dangling_collision_chains, has_duplicate_structure_slivers,
                has_overlapping_collision_faces, is_closed_structure, matches_stock_boundaries,
                orient_compiled_collision_triangles, orient_structure_quad_triangles,
                recover_structure_triangles, repair_structure_junctions, retain_structure_render,
            )
            from .connected_geometry import get_blender_material

            world = [ob for ob in objects if ob.type == 'MESH' and ob.data.nwo.mesh_type in {
                '_connected_geometry_mesh_type_structure', '_connected_geometry_mesh_type_seam'}]
            scale = import_transform.distance(1)
            rotation = import_transform.rotation_matrix().to_3x3()
            repaired = repair_structure_junctions(world, native_structure_collision, scale, rotation)
            if repaired:
                utils.print_step(f'Conformed {repaired} structure boundary junction(s)')
            from .bsp_import_geometry import retriangulate_render_slivers
            stock_has_boundaries = bool(compiled_open_edges(native_structure_collision))
            stock_is_closed = not stock_has_boundaries and not self._has_original_structure_open_edges()
            structure_meshes = {ob.data for ob in world
                                if ob.data.nwo.mesh_type == '_connected_geometry_mesh_type_structure'}
            tolerance = 0.00025 * scale
            retriangulated = sum(retriangulate_render_slivers(
                mesh, tolerance, relative_tolerance=0.0002, allow_small_normal_differences=stock_is_closed)
                for mesh in structure_meshes)
            if retriangulated:
                utils.print_step(f'Repaired {retriangulated} narrow structure triangulation(s)')
            patches = defaultdict(list)
            replaced_faces = defaultdict(list)
            for triangles, surface, donor in recover_structure_triangles(
                    world, native_structure_collision, scale, rotation):
                if not 0 <= surface.material_index < len(collision_materials):
                    continue
                material = collision_materials[surface.material_index]
                if donor is not None:
                    mesh, index = donor
                    face = mesh.polygons[index]
                    if (material.is_seam or material.blender_material is None or not mesh.materials
                            or mesh.materials[face.material_index] != material.blender_material):
                        continue
                    replaced_faces[mesh].append(index)
                patches[surface.material_index].extend(triangles)
            for mesh, indices in replaced_faces.items():
                render_only = np.zeros(len(mesh.polygons), dtype=bool)
                render_only[indices] = True
                utils.add_face_prop(mesh, 'face_mode', render_only).face_mode = 'render_only'

            for index, triangles in patches.items():
                material = collision_materials[index]
                role = 'seam' if material.is_seam else 'structure'
                blender_material = (get_blender_material('+seam') if material.is_seam
                                    else material.blender_material)
                if blender_material is None:
                    continue
                name = f'{self.tag_path.ShortName}_recovered_{role}_{index}'
                vertices = {}
                faces = [tuple(vertices.setdefault(tuple(corner), len(vertices)) for corner in triangle)
                         for triangle in triangles]
                mesh = bpy.data.meshes.new(name)
                mesh.from_pydata(list(vertices), [], faces)
                mesh.materials.append(blender_material)
                mesh.nwo.mesh_type = f'_connected_geometry_mesh_type_{role}'
                ob = bpy.data.objects.new(name, mesh)
                ob.nwo.proxy_instance = True
                if material.is_seam:
                    ob.nwo.seam_back_manual = True
                    get_seam_collection().objects.link(ob)
                else:
                    utils.add_face_prop(mesh, 'face_mode').face_mode = 'collision_only'
                    if material.global_material_override:
                        utils.add_face_prop(mesh, 'global_material').global_material = material.global_material_override
                    structure_collection.objects.link(ob)
                objects.append(ob)
                world.append(ob)
                utils.print_step(f'Restored {len(triangles)} compiled {role} collision triangle(s)')

            # Overlapping collision can open during Tool's plane building.
            # Keep the original collision when the merged mesh changes its
            # inherited boundary, or when a closed original has unstable faces.
            replace_collision = False
            if collision is not None and stock_is_closed:
                replace_collision = (has_dangling_collision_chains(world) or has_overlapping_collision_faces(world)
                                     or any(has_duplicate_structure_slivers(mesh, tolerance) for mesh in structure_meshes))
            elif collision is not None and stock_has_boundaries and has_overlapping_collision_faces(world):
                replace_collision = not matches_stock_boundaries(world, native_structure_collision, scale, rotation)
            if replace_collision:
                shell = collision.to_object()
                matches_stock = (matches_stock_boundaries([shell], native_structure_collision, scale, rotation)
                                 if stock_has_boundaries else is_closed_structure(shell))
                if matches_stock:
                    for ob in world:
                        mesh = ob.data
                        if mesh.nwo.mesh_type == '_connected_geometry_mesh_type_structure':
                            retain_structure_render(mesh)
                            if mesh.polygons:
                                continue
                        objects.remove(ob)
                        bpy.data.objects.remove(ob, do_unlink=True)
                        if not mesh.users:
                            bpy.data.meshes.remove(mesh)
                    solid = np.ones(len(shell.data.polygons), dtype=bool)
                    for prop in shell.data.nwo.face_props:
                        if prop.type == 'face_mode':
                            solid &= ~face_attributes.mask(shell.data, prop)
                    if solid.any():
                        utils.add_face_prop(shell.data, 'face_mode', solid).face_mode = 'collision_only'
                    shell.name = f'{self.tag_path.ShortName}_compiled_collision'
                    add_structure_piece(shell, repaired=True)
                    if stock_has_boundaries:
                        # Use ordinary processing for the already-clipped
                        # collision shell, independently of its render mesh.
                        utils.add_face_prop(shell.data, 'precise_position').precise_position = False
                        oriented = orient_compiled_collision_triangles(shell.data, scale)
                        if oriented:
                            utils.print_step(f'Stabilized {oriented} narrow compiled collision triangle(s)')
                    compiled_shell = shell
                    utils.print_step('Kept compiled structure collision separate from render')
                else:
                    mesh = shell.data
                    bpy.data.objects.remove(shell)
                    bpy.data.meshes.remove(mesh)
            if stock_is_closed and compiled_shell is None:
                oriented = sum(orient_structure_quad_triangles(ob, native_structure_collision, scale, rotation)
                               for ob in world if ob.data in structure_meshes)
                if oriented:
                    utils.print_step(f'Stabilized the starting corner of {oriented} narrow structure quad(s)')

        # Create Portals
        if not for_cinematic:
            if native_portals:
                collision_tree = self.portal_collision_tree()
                from .portal_reconstruction import structure_aligned_portal_indices
                portal_vertices = native_structure_collision.vertices if native_structure_collision else ()
                if not portal_vertices and collision_tree:
                    portal_vertices = collision_tree.get('vertices', ())
                preserved = structure_aligned_portal_indices(native_portals, portal_vertices)
                objects.extend(self._create_tag_portals(
                    self.collection, native_portals, collision_tree=collision_tree,
                    preserve_indices=preserved, structure_objects=objects))
            
            if native_cookie_cutters:
                utils.print_step("Creating Cookie Cutters")
                layer = utils.add_permutation("cookie_cutters", utils.SetType.SCENARIO)
                cookies_collection = bpy.data.collections.new(name=f"{self.tag_path.ShortName}_cookie_cutters")
                cookies_collection.hide_render = True
                cookies_collection.nwo.type = "permutation"
                cookies_collection.nwo.permutation = layer
                self.collection.children.link(cookies_collection)
                for record in native_cookie_cutters:
                    cookie = ModelCollision.from_native(record)
                    ob = cookie.to_object(cookie_cutter=True)
                    objects.append(ob)
                    cookies_collection.objects.link(ob)
        
            # Create markers
            if native_markers:
                utils.print_step("Creating Structure Markers")
                layer = utils.add_permutation("markers", utils.SetType.SCENARIO)
                markers_collection = bpy.data.collections.new(name=f"{self.tag_path.ShortName}_markers")
                markers_collection.nwo.type = "permutation"
                markers_collection.nwo.permutation = layer
                self.collection.children.link(markers_collection)
            
                for record in native_markers:
                    marker = StructureMarker(record)
                    ob = marker.to_object()
                    objects.append(ob)
                    markers_collection.objects.link(ob)
            
        # Now do environment objects
        if self.corinth:
            if structure_meta_data is not None:
                structure_meta_path = Path(structure_meta_data.Filename)
                if structure_meta_path.exists():
                    utils.print_step("Importing Structure Meta")
                    layer = utils.add_permutation("meta", utils.SetType.SCENARIO)
                    meta_collection = bpy.data.collections.new(name=f"{self.tag_path.ShortName}_meta")
                    meta_collection.nwo.type = "permutation"
                    meta_collection.nwo.permutation = layer
                    self.collection.children.link(meta_collection)
                    with StructureMetaTag(path=structure_meta_path) as meta:
                        meta_objects, meta_game_objects = meta.to_blender(meta_collection, for_cinematic)
                        objects.extend(meta_objects)
                        objects.extend(meta_game_objects)
                        game_objects.extend(meta_game_objects)
            
            # Prefabs
            prefabs = self._import_prefabs(self.collection)
            objects.extend(prefabs)
            game_objects.extend(prefabs)
                
        else:
            if native_environment_objects:
                utils.print_step("Creating Game Object Markers")
                layer = utils.add_permutation("objects", utils.SetType.SCENARIO)
                env_objects_collection = bpy.data.collections.new(name=f"{self.tag_path.ShortName}_objects")
                env_objects_collection.nwo.type = "permutation"
                env_objects_collection.nwo.permutation = layer
                self.collection.children.link(env_objects_collection)
                for record in native_environment_objects:
                    env_object = EnvironmentObject(record)
                    ob = env_object.to_object()
                    if ob is not None:
                        env_objects_collection.objects.link(ob)
                        objects.append(ob)
                        game_objects.append(ob)
            
        adjust_reach_structure = (repair_native_world and compiled_shell is None
                                  and not self._has_original_structure_open_edges())
        if adjust_reach_structure:
            structure = [ob for ob in world if ob.data.nwo.mesh_type == '_connected_geometry_mesh_type_structure']
            seams = [ob for ob in world if ob.data.nwo.mesh_type == '_connected_geometry_mesh_type_seam']
            if seams and stock_is_closed:
                from .bsp_precise import guard_narrow_seam_contacts
                guarded = guard_narrow_seam_contacts(structure, seams, scale)
                if guarded:
                    utils.print_step(f'Matched structure precision to {guarded} narrow seam contact face(s)')
        if repair_native_world and stock_is_closed and any(material.is_seam for material in collision_materials):
            from .bsp_seam_contacts import guard_compiled_seam_contacts, orient_compiled_seam_corners

            native_world = [ob for ob in objects if ob.type == 'MESH' and ob.data.nwo.mesh_type in {
                '_connected_geometry_mesh_type_structure', '_connected_geometry_mesh_type_seam'}]
            moved, guarded = guard_compiled_seam_contacts(
                native_world, native_structure_collision, collision_materials, scale, rotation,
                separated_collision=compiled_shell is not None)
            if moved:
                utils.print_step(f'Stabilized {moved} narrow stock seam contact(s)')
            if guarded:
                utils.print_step(f'Matched compiled collision precision at {guarded} seam contact face(s)')
            oriented = orient_compiled_seam_corners(
                native_world, native_structure_collision, collision_materials, scale, rotation)
            if oriented:
                utils.print_step(f'Stabilized the starting corner of {oriented} narrow seam triangle(s)')
        if native_portals:
            # Classify the retained corners after removing vertices that Tool
            # introduced when it clipped structure and water to portal planes.
            from .bsp_portal_cuts import dissolve_portal_cuts
            count = dissolve_portal_cuts(objects, native_portals, import_transform.distance(1),
                                         import_transform.rotation_matrix().to_3x3())
            if count:
                utils.print_step(f'Removed {count} portal cut vertex(es) from structure and water')
        if self.game in {'halo3', 'halo3odst', 'reach'} and not for_cinematic:
            from .bsp_precise import mark_compiled_world_precise
            world_objects = [ob for ob in objects if ob.type == 'MESH' and ob.data.nwo.mesh_type in {
                '_connected_geometry_mesh_type_structure', '_connected_geometry_mesh_type_portal'}]
            mark_compiled_world_precise(world_objects, self.game, units_per_world=import_transform.distance(1))
        if adjust_reach_structure:
            from .bsp_collision_recovery import repair_structure_slivers
            from .reach_geometry import preserve_two_sided_sealers
            count = repair_structure_slivers(structure, native_structure_collision, scale, rotation)
            if count:
                utils.print_step(f'Reconnected {count} narrow structure sliver(s)')
            sealers = sum(preserve_two_sided_sealers(mesh) for mesh in {ob.data for ob in structure})
            if sealers:
                utils.print_step(f'Preserved {sealers} two-sided structure collision face(s)')
        # Plane and triangle identities are import working data. The finished
        # scene uses ordinary geometry, materials and editable face properties.
        # Export must need no tag-derived reconstruction recipes or attributes.
        from .bsp_import_geometry import discard_import_working_data
        for mesh in {ob.data for ob in objects if ob.type == 'MESH'}:
            discard_import_working_data(mesh)
        if compiled_shell is not None:
            # This closed shell bypasses the merged structure's triangulation
            # pass. Repair its internal diagonals after seam and portal setup.
            from .bsp_import_geometry import repair_collision_triangulation
            count = repair_collision_triangulation(compiled_shell.data, 0.025 * import_transform.scale_factor())
            if count:
                utils.print_step(f'Repaired {count} narrow compiled collision triangulation(s)')
        return objects, game_objects, bvh
    
    def use_prefab_baseline(self, original):
        """Import the original clusters and native instances, omitting the baked copies."""
        from .prefab_sync import _load
        self.read_only = True
        self._tag = _load(original, self.game)

    def _import_prefabs(self, parent_collection):
        with ScenarioStructureBspMetadataTag(
                path=self.tag_path.RelativePathWithExtension) as native_bsp:
            prefabs = native_bsp.prefabs()
        return self.create_prefab_markers(parent_collection, self.tag_path.ShortName, prefabs)

    @staticmethod
    def create_prefab_markers(parent_collection, bsp_name, prefabs):
        objects = []
        if not prefabs:
            return objects
        
        utils.print_step("Importing Prefabs")
        layer = utils.add_permutation("prefabs", utils.SetType.SCENARIO)
        prefabs_collection = bpy.data.collections.new(name=f"{bsp_name}_prefabs")
        prefabs_collection.nwo.type = "permutation"
        prefabs_collection.nwo.permutation = layer
        parent_collection.children.link(prefabs_collection)
        
        for prefab in prefabs:
            ref = (Path(utils.get_tags_path(), prefab.reference) if isinstance(prefab.reference, str)
                   else prefab.reference.Filename)
            if not Path(ref).exists():
                continue

            ob = bpy.data.objects.new(name=prefab.name, object_data=None)
            ob.empty_display_type = "ARROWS"
            ob.empty_display_size *= import_transform.scale_factor()
            
            ob.nwo.marker_type = '_connected_geometry_marker_type_game_instance'
            ob.nwo.marker_game_instance_tag_name = utils.relative_path(ref)
            if hasattr(prefab, 'identity'):
                ob.nwo['prefab_id'] = prefab.identity
                ob.nwo.region_name = bsp_name
            
            matrix = Matrix((
                (prefab.forward[0], prefab.left[0], prefab.up[0], prefab.position[0] * 100),
                (prefab.forward[1], prefab.left[1], prefab.up[1], prefab.position[1] * 100),
                (prefab.forward[2], prefab.left[2], prefab.up[2], prefab.position[2] * 100),
                (0, 0, 0, 1),
            ))
            ob.matrix_world = import_transform.marker_matrix(matrix)
            if prefab.scale != 0:
                ob.scale = Vector.Fill(3, prefab.scale)

            prefabs_collection.objects.link(ob)
            objects.append(ob)
            
        return objects
    
    @staticmethod
    def _cluster_triangle_ranges(clusters: list[Cluster], temp_meshes) -> list[tuple[int, int, int]]:
        section_triangle_ranges = []
        first_triangle_index = 0
        for cluster in clusters:
            try:
                cluster.mesh.temp_meshes = temp_meshes
                cluster.mesh.real_mesh_index = None
                cluster.mesh._get_raw_mesh_data()
            except Exception:
                continue

            triangle_count = len(cluster.mesh.tris)
            if triangle_count:
                section_triangle_ranges.append((cluster.index, first_triangle_index, triangle_count))
                first_triangle_index += triangle_count

        return section_triangle_ranges

    @staticmethod
    def _havok_surface_triangle_mapping(havok_collisions: list[HavokCollision], section_triangle_ranges: list[tuple[int, int, int]]) -> tuple[list[SurfaceMapping], dict[HavokCollision, list[int]]]:
        surface_triangle_mapping = []
        standalone_face_indices = {}
        claimed_render_triangles = {}
        for havok_collision in havok_collisions:
            rejected_face_indices = set()
            surface_triangle_mapping.extend(havok_collision.to_surface_triangle_mappings(section_triangle_ranges, claimed_render_triangles, rejected_face_indices))
            if rejected_face_indices:
                standalone_face_indices[havok_collision] = sorted(rejected_face_indices)

        return surface_triangle_mapping, standalone_face_indices

    @staticmethod
    def _shared_havok_instance_groups(havok_collisions, instances):
        """Only put equivalent placed collision back onto a shared definition."""
        instances_by_index = {instance.index: instance for instance in instances}
        groups = {collision: collision.source_instance_face_indices() for collision in havok_collisions}
        by_definition = {}
        for collision, source_groups in groups.items():
            for index, faces in source_groups.items():
                instance = instances_by_index.get(index)
                if instance is not None:
                    key = (instance.definition, collision.collision_type)
                    by_definition.setdefault(key, {}).setdefault(index, []).append((collision, faces))
        for placements in by_definition.values():
            if len(placements) < 2:
                continue
            expected = None
            equivalent = True
            for parts in placements.values():
                triangles = []
                for collision, faces in parts:
                    signature = collision.local_geometry_signature(faces)
                    if signature is None:
                        equivalent = False
                        break
                    triangles.extend(signature)
                signature = tuple(sorted(triangles))
                if expected is None:
                    expected = signature
                elif signature != expected:
                    equivalent = False
                if not equivalent:
                    break
            if not equivalent:
                for index, parts in placements.items():
                    for collision, _ in parts:
                        groups[collision].pop(index, None)
        return groups

    @staticmethod
    def _havok_faces_with_separate_materials(groups, render_materials):
        """Keep a whole linked patch when its render and collision materials differ."""
        faces_by_triangle = defaultdict(list)
        separate = set()
        for collision, face_indices in groups:
            for face_index in face_indices:
                face = collision, face_index
                triangles = collision.render_triangle_mappings[face_index]
                for triangle in triangles:
                    faces_by_triangle[triangle].append(face)
                if face_index >= len(collision.material_indices):
                    continue
                material_index = collision.material_indices[face_index]
                if 0 <= material_index < len(collision.collision_materials):
                    shader = collision.collision_materials[material_index].render_method.casefold()
                    if shader and any(render_materials[triangle] != shader for triangle in triangles):
                        separate.add(face)

        # An overlapping mapping would otherwise regenerate collision on a
        # visible triangle also covered by the retained explicit Havok faces.
        pending = list(separate)
        visited_triangles = set()
        while pending:
            collision, face_index = pending.pop()
            for triangle in collision.render_triangle_mappings[face_index]:
                if triangle in visited_triangles:
                    continue
                visited_triangles.add(triangle)
                for face in faces_by_triangle[triangle]:
                    if face not in separate:
                        separate.add(face)
                        pending.append(face)
        return separate

    @staticmethod
    def _map_havok_instance_collision(
        havok_collisions: list[HavokCollision],
        instances: list[Instance],
        render_model,
        temp_meshes,
        *, separate_materials=False,
    ) -> dict[HavokCollision, list[int]]:
        """Map definition-local Havok faces back to their original render triangles."""
        mapped_face_indices = {collision: set() for collision in havok_collisions}
        fallback_face_indices = {collision: list(range(len(collision.faces))) for collision in havok_collisions}
        if not havok_collisions or not instances:
            return fallback_face_indices

        triangle_counts = {}
        triangle_indices = {}
        render_materials = {}
        for instance in instances:
            definition = instance.definition
            if definition in triangle_counts:
                continue

            mesh = definition.mesh
            if not mesh.valid:
                triangle_counts[definition] = 0
                continue

            mesh.render_model = render_model
            mesh.temp_meshes = temp_meshes
            mesh.instances = []
            mesh.real_mesh_index = None
            try:
                mesh._get_raw_mesh_data()
            except (IndexError, ValueError):
                triangle_counts[definition] = 0
                continue
            triangle_indices[definition] = {face.index for face in mesh.tris}
            triangle_counts[definition] = max(triangle_indices[definition], default=-1) + 1
            if separate_materials:
                render_materials[definition] = {
                    face.index: getattr(face.subpart.part.material, 'shader_path', '').casefold() if face.subpart else ''
                    for face in mesh.tris
                }

        instances_by_index = {instance.index: instance for instance in instances}
        candidates = defaultdict(list)
        shared_groups = ScenarioStructureBspTag._shared_havok_instance_groups(havok_collisions, instances)
        for collision in havok_collisions:
            if not collision.has_render_triangle_mappings:
                continue
            for source_instance_index, face_indices in shared_groups[collision].items():
                instance = instances_by_index.get(source_instance_index)
                if instance is None:
                    continue

                definition = instance.definition
                triangle_count = triangle_counts.get(definition, 0)
                if triangle_count < 1:
                    continue
                # Degenerate render triangles leave holes in the source IDs.
                # A numeric range alone would claim faces no Blender polygon has.
                face_indices = [index for index in face_indices if all(
                    triangle in triangle_indices[definition]
                    for triangle in collision.render_triangle_mappings[index])]
                if face_indices:
                    candidates[definition].append((collision, face_indices))

        mapped_definitions = set()
        for definition, groups in candidates.items():
            triangle_count = triangle_counts[definition]
            separate = (ScenarioStructureBspTag._havok_faces_with_separate_materials(groups, render_materials[definition])
                        if separate_materials else frozenset())
            definition_claims = {}
            for collision, face_indices in groups:
                # Collision type is object-wide in Foundry. Leave conflicting
                # faces for the standalone fallback instead of mixing a mesh.
                if definition.havok_collision_type_name not in {None, collision.collision_type_name}:
                    continue
                if separate:
                    face_indices = [index for index in face_indices if (collision, index) not in separate]
                definition_mapped_faces = set()
                mappings = collision.to_surface_triangle_mappings(
                    [(0, 0, triangle_count)],
                    definition_claims,
                    face_indices=face_indices,
                    mapped_face_indices=definition_mapped_faces,
                )
                if not definition_mapped_faces:
                    continue

                mapped_face_indices[collision].update(definition_mapped_faces)
                if mappings:
                    definition.surface_triangle_mapping.extend(mappings)
                definition.havok_collision_type_name = collision.collision_type_name
                definition.has_collision = True
                definition.collision_is_proxy = False
                mapped_definitions.add(definition)

        mapped_count = sum(len(indices) for indices in mapped_face_indices.values())
        if mapped_count:
            utils.print_step(f"Mapped {mapped_count} Havok faces to {len(mapped_definitions)} original instance definitions")

        for collision, mapped_indices in mapped_face_indices.items():
            fallback_face_indices[collision] = [
                face_index for face_index in range(len(collision.faces))
                if face_index not in mapped_indices
            ]
        return fallback_face_indices

    @staticmethod
    def _create_havok_instance_proxies(
        havok_collisions: list[HavokCollision],
        instances: list[Instance],
        face_indices_by_collision: dict[HavokCollision, list[int]] | None = None,
    ) -> tuple[list[bpy.types.Object], dict[HavokCollision, list[int]]]:
        """Recover definition-local collision from static-compound instance children."""
        allowed_face_indices = {
            collision: set(range(len(collision.faces))) if face_indices_by_collision is None else set(face_indices_by_collision.get(collision, []))
            for collision in havok_collisions
        }
        claimed_face_indices = {collision: set() for collision in havok_collisions}
        standalone_face_indices = {collision: sorted(indices) for collision, indices in allowed_face_indices.items()}
        if not havok_collisions or not instances:
            return [], standalone_face_indices

        instances_by_index = {instance.index: instance for instance in instances}
        parts_by_definition = {}
        shared_groups = ScenarioStructureBspTag._shared_havok_instance_groups(havok_collisions, instances)
        for collision in havok_collisions:
            for source_instance_index, face_indices in shared_groups[collision].items():
                face_indices = [face_index for face_index in face_indices if face_index in allowed_face_indices[collision]]
                if not face_indices:
                    continue
                instance = instances_by_index.get(source_instance_index)
                if instance is None or abs(instance.scale) < 1.0e-8:
                    continue

                definition = instance.definition
                render_object = definition.blender_render
                has_render_mesh = render_object is not None and render_object.type == 'MESH'
                collision_type_name = collision.collision_type_name
                # Check type before claiming a face covered by an existing proxy.
                # A play-collision proxy cannot replace a bullet/invisible layer.
                if definition.havok_collision_type_name not in {None, collision_type_name}:
                    continue
                if has_render_mesh and render_object.data.nwo.proxy_collision is not None:
                    continue
                if not has_render_mesh and definition.blender_collision is not None:
                    continue

                # Tool cannot safely partition shared proxy vertices by
                # collision type, so recover at most one type per definition.
                if definition.havok_collision_type_name not in {None, collision_type_name}:
                    continue

                part = parts_by_definition.get(definition)
                if part is not None and part["collision_type_name"] != collision_type_name:
                    continue
                if part is not None and part["source_instance_index"] != source_instance_index:
                    claimed_face_indices[collision].update(face_indices)
                    continue

                if part is None:
                    part = {
                        "source_instance_index": source_instance_index,
                        "collision_type": collision.collision_type,
                        "collision_type_name": collision_type_name,
                        "vertices": [],
                        "faces": [],
                        "material_indices": [],
                        "collision_materials": collision.collision_materials,
                    }
                    parts_by_definition[definition] = part
                    definition.havok_collision_type_name = collision_type_name

                used_vertex_indices = sorted({vertex_index for face_index in face_indices for vertex_index in collision.faces[face_index]})
                vertex_remap = {vertex_index: remapped_index for remapped_index, vertex_index in enumerate(used_vertex_indices)}
                first_vertex = len(part["vertices"])
                if collision.has_source_local_vertices:
                    part["vertices"].extend(collision.source_local_vertices[index] for index in used_vertex_indices)
                else:
                    world_from_definition = instance.matrix @ Matrix.Diagonal((instance.scale, instance.scale, instance.scale, 1.0))
                    definition_from_world = world_from_definition.inverted_safe()
                    part["vertices"].extend((definition_from_world @ Vector(collision.vertices[index])).to_tuple() for index in used_vertex_indices)
                part["faces"].extend(
                    tuple(first_vertex + vertex_remap[vertex_index] for vertex_index in collision.faces[face_index])
                    for face_index in face_indices
                )
                part["material_indices"].extend(
                    collision.material_indices[face_index] if face_index < len(collision.material_indices) else -1
                    for face_index in face_indices
                )
                claimed_face_indices[collision].update(face_indices)

        definition_collision_objects = []
        proxy_count = 0
        collision_only_count = 0
        for definition, part in parts_by_definition.items():
            if not part["faces"]:
                continue

            render_object = definition.blender_render
            has_render_mesh = render_object is not None and render_object.type == 'MESH'
            name = f"{render_object.name}_proxy_collision" if has_render_mesh else f"instance_definition:{definition.index}"
            collision_object = HavokCollision(
                name,
                part["vertices"],
                part["faces"],
                part["material_indices"],
                part["collision_materials"],
                collision_type=part["collision_type"],
            ).to_object()
            definition.blender_collision = collision_object
            definition.has_collision = True
            if has_render_mesh:
                collision_object.nwo.proxy_type = "collision"
                if definition.surface_triangle_mapping:
                    # A proxy replaces the render object's collision on export.
                    # Keep mapped render faces and remaining collision together.
                    utils.add_face_prop(collision_object.data, 'face_mode').face_mode = 'collision_only'
                    utils.join_objects([render_object, collision_object], cleanup_geometry=False,
                                       preserve_special_faces=True)
                    definition.blender_collision = None
                    definition.collision_is_proxy = False
                    continue
                render_object.data.nwo.proxy_collision = collision_object
                definition.collision_is_proxy = True
                proxy_count += 1
            else:
                definition.collision_is_proxy = False
                collision_only_count += 1
            definition_collision_objects.append(collision_object)

        for collision, claimed_indices in claimed_face_indices.items():
            standalone_face_indices[collision] = [
                face_index for face_index in sorted(allowed_face_indices[collision])
                if face_index not in claimed_indices
            ]

        if definition_collision_objects:
            utils.print_step(f"Creating Havok Instance Collision ({proxy_count} proxies, {collision_only_count} collision-only definitions)")
        return definition_collision_objects, standalone_face_indices

    def _read_havok_collisions(self, collision_materials: list[BSPCollisionMaterial],
                               records: list[StructureBspHavokGeometry]) -> list[HavokCollision]:
        havok_collisions = []
        for record in records:
            name = f"{self.tag_path.ShortName}_{record.kind}_{record.collision_type}"
            collision = HavokCollision.from_serialized_shape(
                record.data, name, collision_materials, record.bounds_min,
                record.bounds_max, record.collision_type)
            if collision is not None:
                havok_collisions.append(collision)
            else:
                utils.print_warning(f'{name}: Havok payload contains no supported collision triangles')

        return sorted(havok_collisions, key=lambda collision: collision.collision_type)
    
def are_faces_overlapping(face1, face2):
    if not face1.normal.dot(face2.normal) > 0.999:
        return False
    
    verts1 = {vert.co.to_tuple() for vert in face1.verts}
    verts2 = {vert.co.to_tuple() for vert in face2.verts}
    
    return verts1 == verts2

def auto_merge_and_split():
    ts = bpy.context.scene.tool_settings
    ts.use_mesh_automerge         = True
    ts.use_mesh_automerge_and_split = True
    for obj in bpy.context.selected_objects:
        if obj.type == 'MESH':
            bpy.context.view_layer.objects.active = obj

            bpy.ops.object.mode_set(mode='EDIT')
            bpy.ops.mesh.select_all(action='SELECT')

            bpy.ops.transform.rotate(
                value=0.0,
                orient_axis='X',
                orient_type='GLOBAL'
            )

            # Back to Object Mode
            bpy.ops.object.mode_set(mode='OBJECT')
