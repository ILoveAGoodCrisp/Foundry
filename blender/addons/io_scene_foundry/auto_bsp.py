from contextlib import contextmanager
from dataclasses import dataclass
from math import inf

import bpy
from mathutils import Matrix, Vector, bvhtree
import numpy as np

from .constants import VALID_MESHES
from .coordinate_system import CoordinateSystem
from . import utils

AUTO_BSP_MANUAL_MESH_TYPES = {
    "_connected_geometry_mesh_type_structure",
    "_connected_geometry_mesh_type_portal",
    "_connected_geometry_mesh_type_planar_fog_volume",
    "_connected_geometry_mesh_type_lightmap_region",
    "_connected_geometry_mesh_type_water_surface",
    "_connected_geometry_mesh_type_water_physics_volume",
    "_connected_geometry_mesh_type_boundary_surface",
    "_connected_geometry_mesh_type_seam",
    "_connected_geometry_mesh_type_weather_polyhedron",
}

AUTO_BSP_SOURCE_MESH_TYPES = {
    "_connected_geometry_mesh_type_structure",
    "_connected_geometry_mesh_type_seam",
}

_DOWN = Vector((0, 0, -1))
_IDENTITY = Matrix.Identity(4)


@dataclass(frozen=True)
class _BSPSource:
    regions: tuple[str, ...]
    tree: bvhtree.BVHTree
    lower: tuple[float, float, float]
    upper: tuple[float, float, float]


class AutoBSPAssigner:
    def __init__(
        self,
        context: bpy.types.Context,
        scene_settings,
        export_structure: bool,
        collection_map: dict | None = None,
        export_objects: list | None = None,
        depsgraph: bpy.types.Depsgraph | None = None,
        warnings: list[str] | None = None,
    ):
        self.export_structure = export_structure
        self.warnings = warnings
        self.enabled = scene_settings.asset_type == "scenario" and scene_settings.scenario_auto_bsp_by_origin
        self.structure_regions = set()
        self.sources = []
        if not self.enabled:
            return

        self.collection_map = utils.create_parent_mapping(context) if collection_map is None else collection_map
        self.depsgraph = context.evaluated_depsgraph_get() if depsgraph is None else depsgraph
        regions = [region.name for region in scene_settings.regions_table]
        self.region_order = {region: index for index, region in enumerate(regions)}
        self.default_region = regions[0] if regions else "default"
        # Keep the same 10 cm floor allowance in either authoring scale.
        self.floor_tolerance = 0.1 / CoordinateSystem.from_scene(scene_settings).meters_per_unit

        source_objects = self._iter_scene_source_objects() if export_objects is None else export_objects
        self._build_index(source_objects)

    def _mesh_type(self, ob) -> str:
        if ob.type not in VALID_MESHES or ob.data is None:
            return ""

        source = ob.ob
        data = source.data if source is not None and source.type == 'POINTCLOUD' else ob.data
        mesh_type = data.nwo.mesh_type or "_connected_geometry_mesh_type_default"
        if mesh_type == "_connected_geometry_mesh_type_structure":
            if len(ob.data.materials) == 1 and ob.data.materials.get("+seam") is not None:
                return "_connected_geometry_mesh_type_seam"

        return mesh_type

    def _iter_scene_source_objects(self):
        from .export.pointcloud import is_decorator_geometry

        preview_sources = utils.decorator_preview_sources()
        for inst in self.depsgraph.object_instances:
            obj = inst.instance_object if inst.is_instance else inst.object
            original = obj.original
            if (original.type not in VALID_MESHES or original.data is None
                    or original.data.nwo.mesh_type not in AUTO_BSP_SOURCE_MESH_TYPES):
                continue

            parent = inst.parent.original if inst.is_instance and inst.parent is not None else original
            if (is_decorator_geometry(inst, preview_sources)
                    or utils.ignore_for_export_fast(original, self.collection_map, parent)):
                continue
            if inst.is_instance:
                if parent.type == 'POINTCLOUD' and utils.ignore_for_export_fast(parent, self.collection_map, parent):
                    continue
            elif utils.uses_array_mod(obj):
                continue
            if original.type == 'POINTCLOUD' and inst.object.type != 'MESH':
                continue

            proxy = utils.ExportObject()
            proxy.name = original.name
            proxy.ob = original
            proxy.data = original.data
            proxy.type = original.type
            proxy.nwo = original.nwo
            proxy.matrix_world = inst.matrix_world.copy()
            proxy.eval_ob = obj
            if original.type == 'POINTCLOUD':
                proxy.type = 'MESH'
                proxy.data = inst.object.data
                proxy.eval_ob = inst.object
            collection = self.collection_map.get(parent.nwo.export_collection)
            if collection is not None:
                proxy.collection_region = collection.region or ""
            yield proxy

    @contextmanager
    def _evaluated_mesh(self, ob):
        eval_ob = ob.eval_ob
        if eval_ob is None and ob.ob is not None and ob.ob.type != 'POINTCLOUD':
            eval_ob = ob.ob.evaluated_get(self.depsgraph)

        if eval_ob is None:
            yield ob.data
        elif eval_ob.type == 'MESH':
            yield eval_ob.data
        else:
            mesh = eval_ob.to_mesh()
            try:
                yield mesh
            finally:
                eval_ob.to_mesh_clear()

    def _world_triangles(self, ob):
        with self._evaluated_mesh(ob) as mesh:
            if not isinstance(mesh, bpy.types.Mesh) or not mesh.polygons:
                return None, None

            mesh.calc_loop_triangles()
            if not mesh.loop_triangles:
                return None, None

            vertices = np.empty((len(mesh.vertices), 3), dtype=np.float32)
            triangles = np.empty((len(mesh.loop_triangles), 3), dtype=np.int32)
            mesh.vertices.foreach_get('co', vertices.ravel())
            mesh.loop_triangles.foreach_get('vertices', triangles.ravel())

        matrix_world = ob.matrix_world if ob.matrix_world is not None else Matrix.Identity(4)
        matrix = np.asarray(matrix_world, dtype=np.float32)
        vertices = vertices @ matrix[:3, :3].T + matrix[:3, 3]
        if matrix_world.is_negative != ob.invert_topology:
            triangles = triangles[:, (0, 2, 1)]
        return vertices, triangles

    def _source_tree(self, ob, regions: tuple[str, ...]) -> _BSPSource | None:
        evaluated = ob.eval_ob
        if (ob.ob is not None and ob.ob.type == "MESH"
                and evaluated is not None and evaluated.type == "MESH" and evaluated.data.polygons
                and ob.matrix_world == _IDENTITY and not ob.invert_topology):
            # The evaluated mesh is already in world space and can use Blender's native tree.
            bounds = evaluated.bound_box
            if any(tuple(corner) != (-1.0, -1.0, -1.0) for corner in bounds):
                axes = tuple(zip(*bounds))
                tree = bvhtree.BVHTree.FromObject(evaluated, self.depsgraph)
                return _BSPSource(regions, tree, tuple(map(min, axes)), tuple(map(max, axes)))

        vertices, triangles = self._world_triangles(ob)
        if triangles is None:
            return None

        tree = bvhtree.BVHTree.FromPolygons(vertices.tolist(), triangles.tolist(), all_triangles=True)
        lower = tuple(vertices.min(axis=0).tolist())
        upper = tuple(vertices.max(axis=0).tolist())
        return _BSPSource(regions, tree, lower, upper)

    def _build_index(self, source_objects):
        for ob in source_objects:
            mesh_type = self._mesh_type(ob)
            if mesh_type not in AUTO_BSP_SOURCE_MESH_TYPES:
                continue

            region = ob.collection_region or ob.nwo.region_name
            if region not in self.region_order:
                region = self.default_region
            if region.lower() == "shared":
                continue

            regions = [region]
            if mesh_type == "_connected_geometry_mesh_type_structure":
                self.structure_regions.add(region)
            elif not ob.nwo.seam_back_manual:
                back = ob.nwo.seam_back
                if back != region and back in self.region_order and back.lower() != "shared":
                    regions.append(back)
                    regions.sort(key=self.region_order.__getitem__)

            source = self._source_tree(ob, tuple(regions))
            if source is not None:
                self.sources.append(source)

    def uses_auto_assignment(self, ob) -> bool:
        return self.enabled and self._mesh_type(ob) not in AUTO_BSP_MANUAL_MESH_TYPES

    def _region_for_point(self, point: Vector, *, min_z: float | None = None, preferred: str = "") -> str | None:
        origin = point.copy()
        origin.z += self.floor_tolerance
        x, y, z = origin
        limit = inf if min_z is None else z - min_z + self.floor_tolerance
        nearest = limit
        preferred_distance = inf
        region = None

        for source in self.sources:
            x0, y0, z0 = source.lower
            x1, y1, z1 = source.upper
            if x < x0 or x > x1 or y < y0 or y > y1 or z < z0:
                continue
            # Bound even origin rays by the source geometry before calling Blender.
            distance_limit = min(limit, nearest + self.floor_tolerance, z - z0 + self.floor_tolerance)
            if z - z1 > distance_limit:
                continue
            hit, normal, _, distance = source.tree.ray_cast(origin, _DOWN, distance_limit)
            if hit is None or normal.z <= 0:
                continue

            candidate = source.regions[0]
            if (region is None or distance < nearest or
                    (distance == nearest and self.region_order[candidate] < self.region_order[region])):
                region = candidate
                nearest = distance
            if preferred in source.regions:
                preferred_distance = min(distance, preferred_distance)

        if region is not None and preferred_distance <= nearest + self.floor_tolerance:
            return preferred
        return region

    def _region_for_mesh(self, ob, matrix_world: Matrix, preferred: str) -> str | None:
        bounds = ob.mesh_bounds
        if bounds is None and ob.eval_ob is not None:
            bounds = ob.eval_ob.bound_box
        if bounds is None or all(tuple(corner) == (-1.0, -1.0, -1.0) for corner in bounds):
            return None

        axes = tuple(zip(*(matrix_world @ Vector(corner) for corner in bounds)))
        lower = tuple(map(min, axes))
        upper = tuple(map(max, axes))
        top_center = Vector(((lower[0] + upper[0]) * 0.5, (lower[1] + upper[1]) * 0.5, upper[2]))
        region = self._region_for_point(top_center, min_z=lower[2], preferred=preferred)
        if region is not None:
            return region

        candidates = []
        for source in self.sources:
            if all(lo <= src_hi and src_lo <= hi for lo, hi, src_lo, src_hi
                   in zip(lower, upper, source.lower, source.upper)):
                candidate = preferred if preferred in source.regions else source.regions[0]
                candidates.append((candidate, source.tree))
        if not candidates:
            return None

        vertices, triangles = self._world_triangles(ob)
        if triangles is None:
            return None
        tree = bvhtree.BVHTree.FromPolygons(vertices.tolist(), triangles.tolist(), all_triangles=True)
        candidates.sort(key=lambda pair: (pair[0] != preferred, self.region_order[pair[0]]))
        for candidate, source_tree in candidates:
            if tree.overlap(source_tree):
                return candidate
        return None

    def region_for_object(self, ob) -> str | None:
        if not self.enabled:
            return None

        matrix_world = ob.matrix_world if ob.matrix_world is not None else Matrix.Identity(4)
        preferred = ob.collection_region or ob.nwo.get("region_name", "")
        region = self._region_for_point(matrix_world.to_translation(), preferred=preferred)
        if region is not None:
            return region

        if self.sources and ob.type in VALID_MESHES:
            region = self._region_for_mesh(ob, matrix_world, preferred)
            if region is not None:
                return region

        if self.export_structure and self.default_region not in self.structure_regions:
            return self.default_region

        warning = (
            f"Object [{ob.name}] is not inside any BSP and will not be exported. "
            "Automatic BSP assignment uses the default BSP only when automatic structure is being generated"
        )
        if self.warnings is None:
            utils.print_warning(warning)
        else:
            self.warnings.append(warning)

        return None
