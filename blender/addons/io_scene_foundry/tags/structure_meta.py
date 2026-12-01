

from dataclasses import dataclass
from pathlib import Path
from typing import cast
import bpy
from mathutils import Euler, Matrix, Vector

from .backend import TagDocument
from .blender import BlenderTag
from ..tags.metadata import rgba
from .. import utils
from .. import import_transform
from ..game_instance import game_instance_tag_id

@dataclass(frozen=True)
class StructureMarker:
    name: str
    position: tuple[float, float, float]
    rotation: tuple[float, float, float, float]
    reference: str


@dataclass(frozen=True)
class EffectMarker(StructureMarker):
    pass


@dataclass(frozen=True)
class LightConeMarker(StructureMarker):
    length: float
    width: float
    intensity: float
    color: tuple[float, float, float, float]
    curve: str


@dataclass(frozen=True)
class GameInstanceMarker(StructureMarker):
    scale: float
    variant: str
    scripts: bool


def _string_id(name):
    # Tool folds ASCII case and replaces spaces and hyphens.
    return name.translate(str.maketrans('ABCDEFGHIJKLMNOPQRSTUVWXYZ -', 'abcdefghijklmnopqrstuvwxyz__'))


class StructureMetaDocument(TagDocument):
    tag_ext = 'structure_meta'

    def replace_markers(self, markers):
        root = self.tag.root()
        blocks = [self.block(root, name) for name in ('Effects markers', 'Light Cones', 'Object Palette', 'Objects')]
        effects, cones, palette, objects = blocks
        changed = bool(markers) or any(len(block) for block in blocks)
        if not changed:
            return 0
        for block in blocks:
            block.clear()
        palette_indices = {}
        for marker in markers:
            name = marker.name.encode('utf-8')[:31].decode('utf-8', errors='ignore')
            if isinstance(marker, GameInstanceMarker):
                path = Path(marker.reference)
                if path not in palette_indices:
                    index = palette_indices[path] = palette.add()
                    entry = palette[index]
                    self.set_reference(entry, 'definition', path)
                    self.set_reference(entry, 'model', path.with_suffix('.render_model'))
                index = palette_indices[path]
                row = objects[objects.add()]
                self._write_transform(row, marker, 'translation')
                self.required_field(row, 'name').set(name)
                self.required_field(row, 'palette_index').set(index)
                self.required_field(row, 'scale').set(marker.scale)
                self.required_field(row, 'flags').set_flag('scripts always run', marker.scripts)
                self.required_field(row, 'unique id').set(game_instance_tag_id(marker.name))
                self.required_field(row, 'exported object type').set(self.value(palette[index], 'definition')[0])
                self.required_field(row, 'scenario object name').set(_string_id(marker.name))
                self.required_field(row, 'variant name').set(_string_id(marker.variant))
            else:
                block = cones if isinstance(marker, LightConeMarker) else effects
                row = block[block.add()]
                self._write_transform(row, marker, 'position')
                self.required_field(row, 'marker name').set(name)
                if isinstance(marker, LightConeMarker):
                    for field in ('length', 'width', 'intensity'):
                        self.required_field(row, field).set(getattr(marker, field))
                    color = self.required_field(row, 'light color')
                    color.set(type(color.value)(*marker.color))
                    self.set_reference(row, 'light cone tag', marker.reference or None)
                    self.set_reference(row, 'intensity curve', marker.curve or None)
                else:
                    self.set_reference(row, 'optional attached effect', marker.reference or None)
        self.tag_has_changes = True
        return len(markers)

    def _write_transform(self, row, marker, position_name):
        position = self.required_field(row, position_name)
        position.set(type(position.value)(*marker.position))
        rotation = self.required_field(row, 'rotation')
        rotation.set(type(rotation.value)(*marker.rotation))


class StructureMetaTag(BlenderTag, StructureMetaDocument):
    tag_ext = 'structure_meta'
    
    def __init__(self, path='', **kwargs):
        kwargs.setdefault('tag_must_exist', False)
        super().__init__(path, **kwargs)

    def _reference_path(self, element, name):
        reference = self.reference(element, name)
        return reference.RelativePathWithExtension if reference else ''

    def _rotation(self, element):
        return utils.ijkw_to_wxyz(self.value(element, 'rotation').to_array())
        
    def _import_effects(self, parent_collection: bpy.types.Collection = None):
        objects = []
        for element in self.block(self.tag.root(), 'Effects markers'):
            name = self.value(element, 'marker name')
            rotation = self._rotation(element)
            position = Vector(self.value(element, 'position').to_array()) * 100
            effect = self._reference_path(element, 'optional attached effect')
            
            if not effect:
                continue
            
            ob = bpy.data.objects.new(name, None)
            ob.empty_display_type = "ARROWS"
            ob.empty_display_size *= (1 / 0.03048) * import_transform.scale_factor()
            ob.matrix_world = import_transform.marker_matrix(Matrix.LocRotScale(position, rotation, Vector.Fill(3, 1)))
            ob.nwo.marker_type = '_connected_geometry_marker_type_envfx'
            ob.nwo.marker_looping_effect = effect
            objects.append(ob)
        
        if objects:
            collection = cast(bpy.types.Collection, bpy.data.collections.new(f"{self.tag_path.ShortName}_effects"))
            if parent_collection is None:
                bpy.context.scene.collection.children.link(collection)
            else:
                parent_collection.children.link(collection)
                
            for ob in objects:
                collection.objects.link(ob)
            
        return objects
    
    def _import_airprobes(self, parent_collection: bpy.types.Collection = None):
        objects = []
        for element in self.block(self.tag.root(), 'Airprobes'):
            position = Vector(self.value(element, 'airprobe position').to_array()) * 100
            name = self.value(element, 'airprobe name')
            
            if not name:
                continue
            
            ob = bpy.data.objects.new(name, None)
            ob.empty_display_type = "SPHERE"
            ob.empty_display_size *= (1 / 0.03048) * import_transform.scale_factor()
            ob.matrix_world = import_transform.marker_matrix(Matrix.LocRotScale(position, Euler(), Vector.Fill(3, 1)))
            ob.nwo.marker_type = '_connected_geometry_marker_type_airprobe'
            objects.append(ob)
        
        if objects:
            collection = cast(bpy.types.Collection, bpy.data.collections.new(f"{self.tag_path.ShortName}_airprobes"))
            if parent_collection is None:
                bpy.context.scene.collection.children.link(collection)
            else:
                parent_collection.children.link(collection)
                
            for ob in objects:
                collection.objects.link(ob)
            
        return objects
    
    def _import_light_cones(self, parent_collection: bpy.types.Collection = None):
        objects = []
        for element in self.block(self.tag.root(), 'Light Cones'):
            name = self.value(element, 'marker name')
            rotation = self._rotation(element)
            position = Vector(self.value(element, 'position').to_array()) * 100
            length = self.value(element, 'length')
            width = self.value(element, 'width')
            intensity = self.value(element, 'intensity')
            light_color = rgba(self.value(element, 'light color'))
            light_cone_tag = self._reference_path(element, 'light cone tag')
            intensity_curve = self._reference_path(element, 'intensity curve')
            
            if not light_cone_tag:
                continue
            
            ob = bpy.data.objects.new(name, None)
            ob.empty_display_type = "CONE"
            ob.empty_display_size *= (1 / 0.03048) * import_transform.scale_factor()
            ob.matrix_world = import_transform.marker_matrix(Matrix.LocRotScale(position, rotation, Vector.Fill(3, 1)))
            ob.nwo.marker_type = '_connected_geometry_marker_type_lightCone'
            ob.nwo.marker_light_cone_length = length
            ob.nwo.marker_light_cone_width = width
            ob.nwo.marker_light_cone_intensity = intensity
            ob.nwo.marker_light_cone_color = light_color
            ob.nwo.marker_light_cone_tag = light_cone_tag
            ob.nwo.marker_light_cone_curve = intensity_curve
            objects.append(ob)
        
        if objects:
            collection = cast(bpy.types.Collection, bpy.data.collections.new(f"{self.tag_path.ShortName}_light_cones"))
            if parent_collection is None:
                bpy.context.scene.collection.children.link(collection)
            else:
                parent_collection.children.link(collection)
                
            for ob in objects:
                collection.objects.link(ob)
            
        return objects
    
    def _import_objects(self, parent_collection: bpy.types.Collection = None):
        
        palette = [self._reference_path(element, 'definition') for element in self.block(self.tag.root(), 'Object Palette')]
        
        objects = []
        for element in self.block(self.tag.root(), 'Objects'):
            name = self.value(element, 'name')
            rotation = self._rotation(element)
            translation = Vector(self.value(element, 'translation').to_array()) * 100
            scale = self.value(element, 'scale')
            palette_index = self.value(element, 'palette_index')
            if palette_index > -1 and palette_index < len(palette):
                object_path = palette[palette_index]
                if not object_path:
                    continue
            else:
                continue
            
            run_scripts = self.required_field(element, 'flags').get_flag('scripts always run')
            variant = self.value(element, 'variant name')
            
            if not name:
                continue

            ob = bpy.data.objects.new(name, None)
            ob.empty_display_type = "ARROWS"
            ob.matrix_world = import_transform.marker_matrix(Matrix.LocRotScale(translation, rotation, Vector.Fill(3, scale)))
            
            ob.nwo.marker_type = '_connected_geometry_marker_type_game_instance'
            ob.nwo.marker_game_instance_tag_name = object_path
            ob.nwo.marker_game_instance_tag_variant_name = variant
            ob.nwo.marker_always_run_scripts = run_scripts
            objects.append(ob)
        
        if objects:
            collection = cast(bpy.types.Collection, bpy.data.collections.new(f"{self.tag_path.ShortName}_objects"))
            if parent_collection is None:
                bpy.context.scene.collection.children.link(collection)
            else:
                parent_collection.children.link(collection)
                
            for ob in objects:
                collection.objects.link(ob)
            
        return objects
        
    def to_blender(self, parent_collection: bpy.types.Collection = None, objects_only=False) -> tuple[list[bpy.types.Object], list[bpy.types.Object]]:
        objects = []
        if not objects_only:
            objects.extend(self._import_effects(parent_collection))
            objects.extend(self._import_airprobes(parent_collection))
            objects.extend(self._import_light_cones(parent_collection))
            
        return objects, self._import_objects(parent_collection)
