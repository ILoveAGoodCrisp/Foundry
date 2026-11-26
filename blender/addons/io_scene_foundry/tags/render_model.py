"""Native render-model metadata and renderer-ready geometry."""

from dataclasses import dataclass, replace
from typing import cast

from .. import utils
from .backend import TagDocument
from .blender import BlenderTag
from .render_geometry import with_legacy_index_topology
from .prefab import (ScenarioStructureBspMetadataTag, StructureBspCompressionBounds,
                     StructureBspRenderMaterial, StructureBspRenderMesh,
                     StructureBspRenderPart, StructureBspRenderWater)


@dataclass(frozen=True)
class RenderModelNode:
    index: int
    name: str
    parent_index: int
    translation: tuple[float, float, float]
    rotation: tuple[float, float, float, float]
    inverse_forward: tuple[float, float, float]
    inverse_left: tuple[float, float, float]
    inverse_up: tuple[float, float, float]
    inverse_position: tuple[float, float, float]
    inverse_scale: float


@dataclass(frozen=True)
class RenderModelPermutation:
    index: int
    name: str
    mesh_index: int
    mesh_count: int
    clone_name: str
    instance_indices: tuple[int, ...]
    lod_mesh_indices: tuple[tuple[str, int], ...] = ()


@dataclass(frozen=True)
class RenderModelRegion:
    index: int
    name: str
    permutations: tuple[RenderModelPermutation, ...]


@dataclass(frozen=True)
class RenderModelInstancePlacement:
    index: int
    name: str
    node_index: int
    scale: float
    forward: tuple[float, float, float]
    left: tuple[float, float, float]
    up: tuple[float, float, float]
    position: tuple[float, float, float]


@dataclass(frozen=True)
class RenderModelMarker:
    region_index: int
    permutation_index: int
    node_index: int
    translation: tuple[float, float, float]
    rotation: tuple[float, float, float, float]
    scale: float
    direction: tuple[float, float, float]


@dataclass(frozen=True)
class RenderModelMarkerGroup:
    index: int
    name: str
    markers: tuple[RenderModelMarker, ...]


@dataclass(frozen=True)
class RenderModelSkyLight:
    direction: tuple[float, float, float]
    intensity: tuple[float, float, float]
    solid_angle: float


@dataclass(frozen=True)
class RenderModelSkyData:
    is_sky: bool
    sun_as_vmf_light: bool
    lights: tuple[RenderModelSkyLight, ...]
    sun: tuple[float, ...]
    sun_bounce_scale: float
    skylight_bounce_scale: float


class RenderModelMetadataTag(BlenderTag, TagDocument):
    tag_ext = 'render_model'

    def get_nodes(self):
        return [self.value(element, 'name')
                for element in self.block(self.tag.root(), 'nodes')]

    def get_regions(self):
        return [self.value(element, 'name')
                for element in self.block(self.tag.root(), 'regions')]

    def get_permutations(self, region=''):
        regions = self.block(self.tag.root(), 'regions')
        names = []
        for element in regions:
            if region and self.value(element, 'name') != region:
                continue
            names.extend(self.value(permutation, 'name')
                         for permutation in self.block(element, 'permutations'))
            if region:
                break
        return list(dict.fromkeys(names))

    def get_markers(self):
        return [self.value(element, 'name')
                for element in self.block(self.tag.root(), 'marker groups')]

    def set_structure_meta_ref(self, meta_path):
        if not self.corinth:
            raise ValueError(
                'Structure metadata references only exist in H4/H2AMP render models')
        if not self.path_exists(self.reference_from_path(meta_path)):
            raise FileNotFoundError(meta_path)
        self.set_reference(self.tag.root(), 'structure meta data', meta_path)

    def first_render_method(self):
        materials = self.block(self.tag.root(), 'materials')
        if not len(materials):
            return None
        return self.reference(materials[0], 'render method')

    @staticmethod
    def _vector(value) -> tuple[float, ...]:
        return tuple(float(component) for component in value.to_array())

    def nodes(self) -> list[RenderModelNode]:
        elements = list(self.block(self.tag.root(), 'nodes'))
        def vector_or(element, name: str, default: tuple[float, ...]) -> tuple[float, ...]:
            field = element.field(name)
            return default if field is None or field.value is None else self._vector(field.value)

        def float_or(element, name: str, default: float) -> float:
            field = element.field(name)
            return default if field is None or field.value is None else float(field.value)

        return [RenderModelNode(
            index=index,
            name=str(self.value(element, 'name')),
            parent_index=int(self.value(element, 'parent node')),
            translation=cast(tuple[float, float, float], self._vector(
                self.value(element, 'default translation'))),
            rotation=cast(tuple[float, float, float, float], self._vector(
                self.value(element, 'default rotation'))),
            inverse_forward=cast(tuple[float, float, float], vector_or(
                element, 'inverse forward', (1.0, 0.0, 0.0))),
            inverse_left=cast(tuple[float, float, float], vector_or(
                element, 'inverse left', (0.0, 1.0, 0.0))),
            inverse_up=cast(tuple[float, float, float], vector_or(
                element, 'inverse up', (0.0, 0.0, 1.0))),
            inverse_position=cast(tuple[float, float, float], vector_or(
                element, 'inverse position', (0.0, 0.0, 0.0))),
            inverse_scale=float_or(element, 'inverse scale', 1.0),
        ) for index, element in enumerate(elements)]

    def regions(self) -> list[RenderModelRegion]:
        if self.game in {'halo1', 'halo2'}:
            records = []
            for region_index, element in enumerate(self.block(self.tag.root(), 'regions')):
                permutations = []
                for permutation_index, permutation in enumerate(self.block(element, 'permutations')):
                    if self.game == 'halo1':
                        lod_indices = [int(self.value(permutation, name)) for name in
                                       ('super high', 'high', 'medium', 'low', 'super low')]
                        lod_mesh_indices = tuple(
                            (f'L{5 - index}', mesh_index)
                            for index, mesh_index in enumerate(lod_indices)
                            if mesh_index >= 0
                        )
                        mesh_index = next((index for index in lod_indices if index >= 0), -1)
                    else:
                        lod_indices = [int(self.value(permutation, f'L{lod} section index'))
                                       for lod in range(1, 7)]
                        lod_mesh_indices = tuple(
                            (f'L{lod}', mesh_index)
                            for lod, mesh_index in enumerate(lod_indices, start=1)
                            if mesh_index >= 0
                        )
                        mesh_index = next(
                            (index for lod, index in lod_mesh_indices if lod == 'L5'),
                            lod_mesh_indices[0][1] if lod_mesh_indices else -1,
                        )
                    permutations.append(RenderModelPermutation(
                        index=permutation_index,
                        name=str(self.value(permutation, 'name')),
                        mesh_index=mesh_index,
                        mesh_count=1 if mesh_index >= 0 else 0,
                        clone_name='',
                        instance_indices=(),
                        lod_mesh_indices=lod_mesh_indices,
                    ))
                records.append(RenderModelRegion(
                    index=region_index,
                    name=str(self.value(element, 'name')),
                    permutations=tuple(permutations),
                ))
            return records

        records = []
        for region_index, element in enumerate(self.block(self.tag.root(), 'regions')):
            permutations = []
            for permutation_index, permutation in enumerate(
                    self.block(element, 'permutations')):
                instance_indices = []
                for word, field_name in enumerate((
                        'instance mask 0-31', 'instance mask 32-63',
                        'instance mask 64-95', 'instance mask 96-127')):
                    field = permutation.field(field_name)
                    if field is None:
                        continue
                    options = field.options()
                    if options is None:
                        raise TypeError(f'{self.path}: {field_name} is not flags')
                    instance_indices.extend(
                        word * 32 + bit for bit, _name, enabled in options.flags
                        if enabled)
                clone = permutation.field('clone name')
                permutations.append(RenderModelPermutation(
                    index=permutation_index,
                    name=str(self.value(permutation, 'name')),
                    mesh_index=int(self.value(permutation, 'mesh index')),
                    mesh_count=int(self.value(permutation, 'mesh count')),
                    clone_name='' if clone is None else str(clone.value),
                    instance_indices=tuple(instance_indices),
                ))
            records.append(RenderModelRegion(
                index=region_index,
                name=str(self.value(element, 'name')),
                permutations=tuple(permutations),
            ))
        return records

    def instance_placements(self) -> list[RenderModelInstancePlacement]:
        field = self.tag.root().field('instance placements')
        if field is None:
            return []
        block = field.as_block()
        if block is None:
            raise TypeError(f'{self.path}: instance placements is not a block')
        return [RenderModelInstancePlacement(
            index=index,
            name=str(self.value(element, 'name')),
            node_index=int(self.value(element, 'node_index')),
            scale=float(self.value(element, 'scale')),
            forward=cast(tuple[float, float, float], self._vector(
                self.value(element, 'forward'))),
            left=cast(tuple[float, float, float], self._vector(
                self.value(element, 'left'))),
            up=cast(tuple[float, float, float], self._vector(
                self.value(element, 'up'))),
            position=cast(tuple[float, float, float], self._vector(
                self.value(element, 'position'))),
        ) for index, element in enumerate(block)]

    def marker_groups(self) -> list[RenderModelMarkerGroup]:
        if self.game == 'halo1':
            grouped: dict[str, list[RenderModelMarker]] = {}
            for region_index, region in enumerate(self.block(self.tag.root(), 'regions')):
                for permutation_index, permutation in enumerate(self.block(region, 'permutations')):
                    for marker in self.block(permutation, 'markers'):
                        grouped.setdefault(str(self.value(marker, 'name')), []).append(
                            RenderModelMarker(
                                region_index=region_index,
                                permutation_index=permutation_index,
                                node_index=int(self.value(marker, 'node index')),
                                translation=cast(tuple[float, float, float], self._vector(
                                    self.value(marker, 'translation'))),
                                rotation=cast(tuple[float, float, float, float], self._vector(
                                    self.value(marker, 'rotation'))),
                                scale=1.0,
                                direction=(0.0, 0.0, 0.0),
                            ))
            return [RenderModelMarkerGroup(index=index, name=name, markers=tuple(markers))
                    for index, (name, markers) in enumerate(grouped.items())]

        records = []
        for group_index, element in enumerate(self.block(self.tag.root(), 'marker groups')):
            markers = []
            for marker in self.block(element, 'markers'):
                direction = marker.field('direction')
                markers.append(RenderModelMarker(
                    region_index=int(self.value(marker, 'region index')),
                    permutation_index=int(self.value(marker, 'permutation index')),
                    node_index=int(self.value(marker, 'node index')),
                    translation=cast(tuple[float, float, float], self._vector(
                        self.value(marker, 'translation'))),
                    rotation=cast(tuple[float, float, float, float], self._vector(
                        self.value(marker, 'rotation'))),
                    scale=float(self.value(marker, 'scale')),
                    direction=((0.0, 0.0, 0.0) if direction is None else
                               cast(tuple[float, float, float], self._vector(
                                   direction.value))),
                ))
            records.append(RenderModelMarkerGroup(
                index=group_index,
                name=str(self.value(element, 'name')),
                markers=tuple(markers),
            ))
        return records

    def instance_mesh_index(self) -> int:
        field = self.tag.root().field('instance mesh index')
        return -1 if field is None else int(field.value)

    def compression_bounds(self) -> list[StructureBspCompressionBounds]:
        if self.game == 'halo1':
            return [StructureBspCompressionBounds(
                position_0=(0.0, 1.0, 0.0),
                position_1=(1.0, 0.0, 1.0),
                texcoord_0=(0.0, 1.0),
                texcoord_1=(0.0, 1.0),
            )]
        if self.game == 'halo2':
            records = []
            for element in self.block(self.tag.root(), 'compression info'):
                x = self.value(element, 'position bounds x')
                y = self.value(element, 'position bounds y')
                z = self.value(element, 'position bounds z')
                u = self.value(element, 'texcoord bounds x')
                v = self.value(element, 'texcoord bounds y')
                records.append(StructureBspCompressionBounds(
                    position_0=(float(x.lower), float(x.upper), float(y.lower)),
                    position_1=(float(y.upper), float(z.lower), float(z.upper)),
                    texcoord_0=(float(u.lower), float(u.upper)),
                    texcoord_1=(float(v.lower), float(v.upper)),
                ))
            return records
        return ScenarioStructureBspMetadataTag.compression_bounds(self)

    def render_materials(self) -> list[StructureBspRenderMaterial]:
        if self.game in {'halo1', 'halo2'}:
            records = []
            block_name = 'shaders' if self.game == 'halo1' else 'materials'
            for index, element in enumerate(self.block(self.tag.root(), block_name)):
                reference = self.reference(element, 'shader')
                if reference is None or not reference.RelativePath:
                    continue
                records.append(StructureBspRenderMaterial(
                    index=index,
                    render_method=reference,
                    emissive_index=-1,
                    lightmap_resolution=1.0,
                    additive_transparency=0,
                    translucency_tint=0,
                    lighting_from_both_sides=False,
                    transparency_override=False,
                    ignore_default_resolution=False,
                    chart_group_index=-1,
                    breakable_surface_index=-1,
                    analytical_absorb=0.0,
                    normal_absorb=0.0,
                    shader_permutation=int(self.value(element, 'permutation')) if self.game == 'halo1' else None,
                ))
            return records
        return ScenarioStructureBspMetadataTag.render_materials(self, include_lightmap=False)

    def sky_data(self) -> RenderModelSkyData:
        root = self.tag.root()
        light_field = root.field('sky lights')
        lights = []
        if light_field is not None:
            block = light_field.as_block()
            if block is None:
                raise TypeError(f'{self.path}: sky lights is not a block')
            lights = [RenderModelSkyLight(
                direction=cast(tuple[float, float, float], self._vector(
                    self.value(element, 'direction'))),
                intensity=cast(tuple[float, float, float], self._vector(
                    self.value(element, 'intensity'))),
                solid_angle=float(self.value(element, 'solid angle')),
            ) for element in block]

        sun = ()
        sun_field = root.field('sun')
        if sun_field is not None:
            array = sun_field.as_array()
            if array is None:
                raise TypeError(f'{self.path}: sun is not an array')
            sun = tuple(float(element.fields()[0].value) for element in array)

        def optional_real(name: str, default: float) -> float:
            field = root.field(name)
            return default if field is None else float(field.value)

        return RenderModelSkyData(
            # H3/ODST identify skies by their light block and store every
            # light there; the sky flags and separate sun array are Reach-only.
            is_sky=(bool(lights) if self.game in {'halo3', 'halo3odst'} else
                    self.optional_flag(root, 'flags', 'this is supposed to be a sky')),
            sun_as_vmf_light=(self.game in {'halo3', 'halo3odst'} or
                              self.optional_flag(root, 'flags', 'sun as vmf light')),
            lights=tuple(lights),
            sun=sun,
            sun_bounce_scale=optional_real('sun 1st bounce scaler', 1.0),
            skylight_bounce_scale=optional_real('sky light 1st bounce scaler', 1.0),
        )

    def render_meshes(self) -> list[StructureBspRenderMesh]:
        """Decode every model mesh through blam-tags' cross-game decoder."""
        decode_tag = with_legacy_index_topology(self.tag)
        instance_mesh_index = self.instance_mesh_index()
        if instance_mesh_index >= 0:
            # The decoder emits triangle ranges per part, whereas placements
            # (and permutation mask bits) index subparts. Decode each instance
            # as its own part so material batching cannot merge placements.
            # Use a detached tag: the source's parts and strip offsets must not
            # be changed, and the decoder must convert each strip separately.
            if decode_tag is self.tag:
                decode_tag = self.api.TagFile.read_from_bytes(self.tag.write_to_bytes())
            geometry = self.required_field(decode_tag.root(), 'render geometry').as_struct()
            mesh = self.block(geometry, 'meshes')[instance_mesh_index]
            parts = self.block(mesh, 'parts')
            original_count = len(parts)
            for index, subpart in enumerate(self.block(mesh, 'subparts')):
                parent_index = int(self.value(subpart, 'part index'))
                part = parts[parts.add()]
                for field in parts[parent_index].fields():
                    self.required_field(part, field.name).copy_value_from(field)
                for name in ('index start', 'index count'):
                    self.required_field(part, name).set(self.value(subpart, name))
                self.required_field(part, 'subpart start').set(index)
                self.required_field(part, 'subpart count').set(1)
            for index in reversed(range(original_count)):
                parts.delete(index)
        decoded = decode_tag.render_model_meshes()
        node_count = len(self.block(self.tag.root(), 'nodes'))
        records = []
        for index, mesh in enumerate(decoded):
            node_indices = tuple(tuple(map(int, value)) for value in mesh['node_indices'])
            node_weights = tuple(tuple(map(float, value)) for value in mesh['node_weights'])
            rigid_node_index = (-1 if mesh['rigid_node_index'] is None
                                else int(mesh['rigid_node_index']))
            if rigid_node_index >= node_count:
                # Stock H2 redalder saplings specify rigid node 1 with only
                # node 0 present. Their decoded vertex bindings still identify
                # the correct bone. Recover it without changing the source tag.
                node_weights = tuple(tuple(weight if 0 <= node < node_count else 0.0
                                           for node, weight in zip(indices, weights))
                                     for indices, weights in zip(node_indices, node_weights))
                weighted_nodes = {node for indices, weights in zip(node_indices, node_weights)
                                  for node, weight in zip(indices, weights) if weight > 0}
                fully_weighted = (len(node_weights) == len(mesh['positions'])
                                  and all(any(weight > 0 for weight in weights)
                                          for weights in node_weights))
                fallback = next(iter(weighted_nodes)) if len(weighted_nodes) == 1 and fully_weighted else -1
                utils.print_warning(
                    f'{self.path}: mesh {index} has invalid rigid node {rigid_node_index} '
                    f'({node_count} nodes); using '
                    + (f'vertex-bound node {fallback}' if fallback >= 0 else 'vertex weights'))
                rigid_node_index = fallback
            parts = tuple(StructureBspRenderPart(
                material_index=int(part['material_index']),
                index_start=int(part['index_start']),
                index_count=int(part['index_count']),
                part_type=int(part['part_type']),
            ) for part in cast(list[dict[str, object]], mesh['parts']))
            water_value = mesh['water_data']
            water = None
            if water_value is not None:
                water_data = cast(dict[str, object], water_value)
                water = StructureBspRenderWater(
                    triangles=tuple(tuple((int(point[0]), int(point[1]))
                                          for point in triangle)
                                    for triangle in cast(list, water_data['triangles'])),
                    base_texcoords=tuple(tuple(float(value) for value in vertex[2])
                                         for vertex in cast(list, water_data['vertices'])),
                    part_indices=tuple(int(part[0])
                                       for part in cast(list, water_data['parts'])),
                )
            records.append(StructureBspRenderMesh(
                index=index,
                positions=tuple(tuple(map(float, value)) for value in mesh['positions']),
                texcoords=tuple(tuple(map(float, value)) for value in mesh['texcoords']),
                normals=tuple(tuple(map(float, value)) for value in mesh['normals']),
                node_indices=node_indices,
                node_weights=node_weights,
                lightmap_texcoords=tuple(tuple(map(float, value))
                                         for value in mesh['lightmap_texcoords']),
                vertex_colors=tuple(tuple(map(float, value))
                                    for value in mesh['vertex_colors']),
                indices=tuple(map(int, mesh['indices'])),
                rigid_node_index=rigid_node_index,
                parts=parts,
                water=water,
            ))
        if self.game in {'halo4', 'halo2a'}:
            # The native decoder omits bufferless clone meshes, including their
            # parts. Reuse the source's decoded triangle ranges, but preserve
            # the clone's material overrides from the tag.
            geometry = self.required_field(self.tag.root(), 'render geometry').as_struct()
            raw_meshes = self.block(geometry, 'meshes')
            # Blender stores converted regions on the instance after its
            # skeleton pass, so read metadata through the class for fallbacks.
            for region in RenderModelMetadataTag.regions(self):
                permutations = {p.name: p for p in region.permutations}
                for permutation in region.permutations:
                    if not permutation.clone_name or permutation.mesh_index < 0:
                        continue
                    source = permutations[permutation.clone_name]
                    for offset in range(permutation.mesh_count):
                        index = permutation.mesh_index + offset
                        clone_mesh = records[index]
                        if clone_mesh.parts:
                            continue
                        source_mesh = records[source.mesh_index + offset]
                        raw_parts = self.block(raw_meshes[index], 'parts')
                        if not raw_parts and not clone_mesh.positions and not clone_mesh.indices:
                            # A bufferless clone with no local parts inherits the source materials.
                            records[index] = replace(source_mesh, index=index)
                            continue
                        if (not source_mesh.parts and source_mesh.indices
                                and self.value(raw_meshes[source.mesh_index + offset], 'index buffer type') == 'triangle list'):
                            # H4's male MP techsuit owns the buffers but leaves
                            # its material table to the clone. Its triangle-list
                            # ranges are already in the decoded index space.
                            parts = tuple(StructureBspRenderPart(
                                material_index=int(self.value(part, 'render method index')),
                                index_start=int(self.value(part, 'index start')),
                                index_count=int(self.value(part, 'index count')),
                                part_type=int(self.value(part, 'part type')),
                            ) for part in raw_parts)
                            if parts and all(p.index_start >= 0 and p.index_count >= 0
                                    and p.index_start + p.index_count <= len(source_mesh.indices) for p in parts):
                                records[index] = replace(source_mesh, index=index, parts=parts)
                                continue
                        if len(raw_parts) != len(source_mesh.parts):
                            raise ValueError(f'{self.path}: clone mesh {index} has a different part count from its source')
                        parts = tuple(replace(part,
                            material_index=int(self.value(raw_part, 'render method index')),
                            part_type=int(self.value(raw_part, 'part type')),
                        ) for part, raw_part in zip(source_mesh.parts, raw_parts))
                        records[index] = replace(source_mesh, index=index, parts=parts)
        if self.game == 'halo4' or (self.game == 'halo2a' and self.scene_nwo.asset_type == 'cinematic'):
            from .source_shapes import attach_source_shapes
            geometry = self.required_field(self.tag.root(), 'render geometry').as_struct()
            records = attach_source_shapes(records, geometry, self.game)
        return records

    def insert_empty_region_perms(self, empty_region_perms: dict[str, set]):
        print("\nAdding Empty Region Permutations")
        regions = self.block(self.tag.root(), 'regions')
        for region_element in regions:
            region = self.value(region_element, 'name')
            permutations = empty_region_perms.get(region)
            if permutations is None:
                continue
            block = self.block(region_element, 'permutations')
            existing = {self.value(element, 'name') for element in block}
            print(f"\n--- Adding empty permutations to existing region {region}")
            for permutation in sorted(permutations.difference(existing)):
                element = block[block.add()]
                self.required_field(element, 'name').set(permutation)
                self.required_field(element, 'mesh index').set(-1)
                print(f"\tAdded permutation {permutation}")
                self.tag_has_changes = True
            empty_region_perms.pop(region)

        for region, permutations in empty_region_perms.items():
            region_element = regions[regions.add()]
            self.required_field(region_element, 'name').set(region)
            print(f"\n--- Created new empty region {region}")
            block = self.block(region_element, 'permutations')
            for permutation in sorted(permutations):
                element = block[block.add()]
                self.required_field(element, 'name').set(permutation)
                self.required_field(element, 'mesh index').set(-1)
                print(f"\tAdded permutation {permutation}")
            self.tag_has_changes = True
