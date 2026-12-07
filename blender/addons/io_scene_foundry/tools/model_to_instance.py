from collections import defaultdict
from pathlib import Path
import bpy
import bmesh
from mathutils import Matrix
import numpy as np

from ..game_capabilities import CORINTH_GAMES, instance_proxy_types

from ..tags.physics_blender import PhysicsTag

from .. import import_transform
from ..tags.model_blender import ModelTag
from ..tags.object_blender import ObjectTag
from ..tags.shader import MaterialMetadataTag, ShaderMetadataTag

from .. import face_attributes
from .. import utils

class ModelInstance:
    def __init__(self, object_tag: str, variant: str, game: str):
        self.object_tag = utils.relative_path(object_tag)
        self.name = Path(object_tag).with_suffix("").name
        if variant:
            self.name += f" [{variant}]"
        self.variant = variant
        self.render_objects = []
        self.collision_objects = []
        self.cookie_cutter_objects = []
        self.physics_objects = []
        self.other_objects = []
        self.instance = None
        self.proxy_types = instance_proxy_types(game)
        self.corinth = game in CORINTH_GAMES
        
    def _collect_objects(self, objects: list[bpy.types.Object]):
        for ob in objects:
            if ob.type != 'MESH':
                self.other_objects.append(ob)
                continue
            
            mesh_type = ob.nwo.mesh_type
            
            match mesh_type:
                case '_connected_geometry_mesh_type_default':
                    self.render_objects.append(ob)
                case '_connected_geometry_mesh_type_collision':
                    self.collision_objects.append(ob)
                case '_connected_geometry_mesh_type_cookie_cutter':
                    self.cookie_cutter_objects.append(ob)
                case '_connected_geometry_mesh_type_physics':
                    self.physics_objects.append(ob)
                case _:
                    self.other_objects.append(ob)
        
    def from_objects(self, objects: list[bpy.types.Object]):
        self._collect_objects(objects)

    def _instance_space_matrix(self, ob: bpy.types.Object) -> Matrix:
        return import_transform.rotation_matrix().inverted_safe() @ ob.matrix_world

    def _append_mesh(self, bm, ob: bpy.types.Object, transform: Matrix, material_offset=0):
        vert_start = len(bm.verts)
        face_start = len(bm.faces)
        bm.from_mesh(ob.data)

        bm.verts.ensure_lookup_table()
        new_verts = [bm.verts[i] for i in range(vert_start, len(bm.verts))]
        if new_verts:
            bmesh.ops.transform(bm, matrix=transform, verts=new_verts)

        if material_offset:
            bm.faces.ensure_lookup_table()
            for i in range(face_start, len(bm.faces)):
                bm.faces[i].material_index += material_offset
                    
    def _map_materials_to_shaders(self):
        model_materials_map = {}
        materials_shader_map = {}
        phantom_materials = set()
        
        with ObjectTag(path=self.object_tag) as obj:
            # Halo 1 stores render geometry directly in the object's model tag.
            if obj.game == 'halo1' or not obj.path_exists(obj.reference_model.Path):
                return materials_shader_map, phantom_materials
            with ModelTag(path=obj.reference_model.Path) as model:
                
                if not model.path_exists(model.reference_render_model.Path):
                    return materials_shader_map, phantom_materials
                
                model_materials_map.update(model.model_materials())
                        
                if 'physics' in self.proxy_types and model.path_exists(model.reference_physics_model.Path):
                    with PhysicsTag(path=model.reference_physics_model.Path) as physics:
                        for material in physics.materials():
                            if not material.name:
                                continue
                            if material.phantom:
                                phantom_materials.add(material.name)
                                continue
                            if material.global_material:
                                model_materials_map[material.name] = material.global_material
                            else:
                                model_materials_map[material.name] = material.name
                
                materials_model_map = defaultdict(list)
                for name, global_material in model_materials_map.items():
                    materials_model_map[global_material].append(name)
                
                blender_materials = sorted(
                    {mat for ob in self.render_objects for mat in ob.data.materials if mat is not None},
                    key=lambda mat: mat.name,
                )
                shader_type = MaterialMetadataTag if obj.game in CORINTH_GAMES else ShaderMetadataTag
                for mat in blender_materials:
                    shader_path = utils.relative_path(mat.nwo.shader_path)
                    if not mat.nwo.shader_path or not Path(utils.get_tags_path(), shader_path).exists():
                        continue
                    
                    with shader_type(path=shader_path) as shader:
                        shader_material = shader.global_material()
                        if not shader_material:
                            continue
                            
                    name_list = materials_model_map.get(shader_material)
                    if name_list is None:
                        continue
                    
                    for name in name_list:
                        materials_shader_map[name] = mat
                    
        return materials_shader_map, phantom_materials
    
    def _merge_objects(self, name, source_objects, *, copy_materials=False):
        mesh = bpy.data.meshes.new(name)
        merged = bpy.data.objects.new(name, mesh)

        # prepare_join gives the sources shared channels with distinct assignment IDs.
        for ob in source_objects:
            if ob.data.users > 1:
                ob.data = ob.data.copy()
        face_attributes.prepare_join([ob.data for ob in source_objects])

        bm = bmesh.new()
        try:
            for ob in source_objects:
                for key, value in ob.items():
                    if type(value).__name__ != 'IDPropertyGroup':
                        merged[key] = value
                        merged.id_properties_ui(key).update(**ob.id_properties_ui(key).as_dict())

                material_offset = len(mesh.materials) if copy_materials and ob.data.materials else 0
                if copy_materials:
                    for material in ob.data.materials:
                        mesh.materials.append(material)

                self._append_mesh(bm, ob, self._instance_space_matrix(ob), material_offset)

            bm.to_mesh(mesh)
        finally:
            bm.free()

        # The first source holds the records for all channels after prepare_join.
        for prop in source_objects[0].data.nwo.face_props:
            copy_prop = mesh.nwo.face_props.add()
            for key, value in prop.id_properties_ensure().to_dict().items():
                copy_prop[key] = value

        utils.add_face_prop(mesh, 'precise_position')
        utils.consolidate_face_attributes(mesh)
        return merged
                
    def _global_materials_to_shaders_mesh(self, materials_shaders: dict, mesh: bpy.types.Mesh):
        attributes = []
        to_remove_props = []
        for idx, prop in enumerate(mesh.nwo.face_props):
            if prop.type != 'global_material':
                continue
            
            blender_material = materials_shaders.get(prop.global_material)
            if blender_material is None:
                if not self.corinth:
                    shader_name = f"bsp_{prop.global_material}.shader"
                    expected_shader_path = Path(utils.get_tags_path(), r"levels\reference\sound\shaders", shader_name)
                    if expected_shader_path.exists():
                        mat = bpy.data.materials.get(shader_name)
                        if mat is None:
                            mat = bpy.data.materials.new(shader_name)
                            mat.nwo.shader_path = utils.relative_path(expected_shader_path)
                        blender_material = mat
                        
            if blender_material is None:
                continue
            
            attributes.append((face_attributes.mask(mesh, prop), len(mesh.materials)))
            to_remove_props.append(idx)
            mesh.materials.append(blender_material)
                
        material_indices = np.empty(len(mesh.polygons), dtype=np.int32)
        mesh.polygons.foreach_get('material_index', material_indices)
        for selection, slot in attributes:
            material_indices[selection] = slot
            
        mesh.polygons.foreach_set("material_index", material_indices)
        
        for i in reversed(to_remove_props):
            utils.delete_face_prop(mesh, i)
        
    def _global_materials_to_shaders_object(self, materials_shaders: dict, ob: bpy.types.Object, global_material: str):
        blender_material = materials_shaders.get(global_material)
        if blender_material is None:
            if self.corinth:
                prop = utils.add_face_prop(ob.data, "global_material")
                prop.global_material = global_material
            else:
                shader_name = f"bsp_{global_material}.shader"
                expected_shader_path = Path(utils.get_tags_path(), r"levels\reference\sound\shaders", shader_name)
                if expected_shader_path.exists():
                    mat = bpy.data.materials.get(shader_name)
                    if mat is None:
                        mat = bpy.data.materials.new(shader_name)
                        mat.nwo.shader_path = utils.relative_path(expected_shader_path)
                        
                    blender_material = mat
                    
        if blender_material is not None:
            ob.data.materials.append(blender_material)
    
    def to_instance(self, collection: bpy.types.Collection):
        objects = []
        
        if not self.render_objects:
            utils.print_warning("No render objects")
            return objects
        
        materials_shaders, phantom_materials = self._map_materials_to_shaders()
        
        render_ob = self._merge_objects(self.name, self.render_objects, copy_materials=True)
        render_mesh = render_ob.data
        collection.objects.link(render_ob)
        
        objects.append(render_ob)
        
        # if self.collision_objects or self.physics_objects:
        #     proxy_scene = utils.get_foundry_storage_scene()
        
        collision_ob = None
        if self.collision_objects and 'collision' in self.proxy_types:
            collision_ob = self._merge_objects(f"{self.name}_collision", self.collision_objects)
            
            # collision_ob.nwo.proxy_parent = render_ob.data
            collision_ob.nwo.proxy_type = 'collision'
            # proxy_scene = utils.get_foundry_storage_scene()
            # proxy_scene.collection.objects.link(collision_ob)
            
            render_mesh.nwo.proxy_collision = collision_ob
            objects.append(collision_ob)
            self._global_materials_to_shaders_mesh(materials_shaders, collision_ob.data)
            
        else:
            render_ob.nwo.poop_render_only = True

        if self.cookie_cutter_objects and 'cookie_cutter' in self.proxy_types:
            cookie_ob = self._merge_objects(f"{self.name}_cookie_cutter", self.cookie_cutter_objects, copy_materials=True)
            cookie_ob.nwo.proxy_type = 'cookie_cutter'
            render_mesh.nwo.proxy_cookie_cutter = cookie_ob
            objects.append(cookie_ob)

        if 'physics' in self.proxy_types:
            physical_objects = (ob for ob in self.physics_objects if ob.nwo.global_material not in phantom_materials)
            for idx, ob in enumerate(physical_objects):
                if idx == 200:
                    utils.print_warning(f"{self.name}: only the first 200 physics proxies were created")
                    break

                physics_name = f"{self.name}_physics{idx}"
                physics_mesh = bpy.data.meshes.new(physics_name)
                physics_ob = bpy.data.objects.new(physics_name, physics_mesh)
                bm = bmesh.new()
                try:
                    self._append_mesh(bm, ob, self._instance_space_matrix(ob))
                    bm.to_mesh(physics_mesh)
                finally:
                    bm.free()

                physics_ob.nwo.proxy_type = 'physics'
                setattr(render_mesh.nwo, f"proxy_physics{idx}", physics_ob)
                objects.append(physics_ob)
                self._global_materials_to_shaders_object(materials_shaders, physics_ob, ob.nwo.global_material)
        
        self.instance = render_ob
        
        return objects
    
    def clean_up(self):
        to_remove = self.render_objects + self.collision_objects + self.cookie_cutter_objects + self.physics_objects + self.other_objects
        redundant_collections = {coll for ob in to_remove for coll in ob.users_collection if coll}
        bpy.data.batch_remove(to_remove)
        redundant_collections = {coll for coll in redundant_collections if not coll.all_objects}
        bpy.data.batch_remove(redundant_collections)
