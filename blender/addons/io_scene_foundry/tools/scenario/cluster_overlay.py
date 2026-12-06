"""Cached compiled cluster highlights, portal outlines and surface picking."""
import gpu
import numpy as np
from gpu_extras.batch import batch_for_shader
from mathutils.bvhtree import BVHTree

from ...coordinate_system import axis_rotation
from .navigation import box_lines
from .objective_overlay import Overlay


def surface_shader(*, wetness=False):
    info = gpu.types.GPUShaderCreateInfo()
    info.vertex_in(0, 'VEC3', 'pos')
    info.push_constant('MAT4', 'viewProjection')
    info.push_constant('VEC3', 'eye')
    info.push_constant('FLOAT', 'bias')
    if wetness:
        info.vertex_in(1, 'FLOAT', 'exposure')
        interface = gpu.types.GPUStageInterfaceInfo('wetness_interpolation')
        interface.smooth('FLOAT', 'vertexExposure')
        info.vertex_out(interface)
    else:
        info.push_constant('VEC4', 'color')
    info.fragment_out(0, 'VEC4', 'fragColor')
    info.depth_write('ANY')
    info.vertex_source('''void main() {
        ''' + ('vertexExposure = exposure;' if wetness else '') + '''
        vec3 towardEye = eye - pos;
        float distance = length(towardEye);
        // Keep the overlay just in front of the same compiled surface.
        // The small world-space offset retains occlusion by nearby walls.
        float offset = min(max(bias, distance * 0.00002), distance * 0.01);
        vec3 point = pos + towardEye * offset / max(distance, 0.000001);
        gl_Position = viewProjection * vec4(point, 1.0);
    }''')
    info.fragment_source('''void main() {
        // Captured depth is resampled to the Blender viewport. Cover its
        // pixel footprint on sloped surfaces while retaining wall occlusion.
        float tolerance = min(fwidth(gl_FragCoord.z) * 1.5, 0.0001);
        gl_FragDepth = clamp(gl_FragCoord.z - tolerance, 0.0, 1.0);
        ''' + ('''fragColor = mix(vec4(0.95, 0.57, 0.14, 0.52),
                                  vec4(0.16, 0.66, 1.0, 0.52), vertexExposure);''' if wetness else 'fragColor = color;') + '''
    }''')
    return gpu.shader.create_from_info(info)


class ClusterOverlay:
    def __init__(self):
        self.lines = Overlay()
        self.clear()

    def clear(self):
        self.lines.clear()
        self.key = self.shader = self.batch = None
        self.pick_geometry = self.tree = self.owners = None
        self.wetness_geometry = self.wetness_exposed = None
        self.wetness_vertices = self.wetness_indices = None

    def draw(self, geometry, cluster_index, portals, portal_index, coordinates, *, surface, bounds, xray):
        cluster = geometry.clusters[cluster_index] if 0 <= cluster_index < len(geometry.clusters) else None
        if surface and cluster is not None and cluster.triangles is not None:
            self.draw_surface(geometry, cluster_index, cluster, coordinates, xray)

        def lines():
            outline, selected = [], []
            for portal in portals:
                points = [coordinates.position(p, world_units=True) for p in portal.vertices]
                edges = selected if portal.index == portal_index else outline
                for a, b in zip(points, points[1:] + points[:1]):
                    edges.extend((a, b))
            return box_lines(cluster.bounds, coordinates) if cluster is not None else (), outline, selected

        key = (id(geometry), cluster_index, tuple(p.index for p in portals), portal_index, coordinates)
        self.lines.draw_geometry(key, lines, (bounds, bool(portals), portal_index >= 0),
                                 ((.38, .76, 1, .85), (.96, .62, .23, .86), (1, .85, .38, 1)),
                                 (1.5, 1.8, 3), xray=xray)

    def draw_surface(self, geometry, index, cluster, coordinates, xray):
        key = id(geometry), index, coordinates
        if key != self.key:
            rotation = np.asarray(axis_rotation(coordinates.from_halo_rotation).to_3x3(), dtype=np.float32)
            points = (cluster.positions @ rotation.T) * coordinates.distance(1, world_units=True)
            if self.shader is None:
                self.shader = surface_shader()
            self.batch = batch_for_shader(self.shader, 'TRIS', {'pos': points}, indices=cluster.triangles)
            self.key = key
        self.draw_batch(coordinates, xray, color=(.16, .64, 1, .32))

    def draw_wetness(self, surface, coordinates, *, xray=False):
        geometry = self.wetness_geometry
        if (geometry is None or geometry[0] is not surface.positions
                or geometry[1] is not surface.triangles or geometry[2] != coordinates):
            rotation = np.asarray(axis_rotation(coordinates.from_halo_rotation).to_3x3(), dtype=np.float32)
            points = (surface.positions @ rotation.T) * coordinates.distance(1, world_units=True)
            if self.shader is None:
                self.shader = surface_shader(wetness=True)
            vertex_format = gpu.types.GPUVertFormat()
            vertex_format.attr_add(id='pos', comp_type='F32', len=3, fetch_mode='FLOAT')
            self.wetness_vertices = gpu.types.GPUVertBuf(vertex_format, len(points))
            self.wetness_vertices.attr_fill(id='pos', data=points)
            self.wetness_indices = gpu.types.GPUIndexBuf(type='TRIS', seq=surface.triangles)
            self.wetness_geometry = surface.positions, surface.triangles, coordinates
            self.wetness_exposed = None
        if self.wetness_exposed is not surface.exposed:
            # Reuse positions and triangles as the brush updates exposure.
            exposure_format = gpu.types.GPUVertFormat()
            exposure_format.attr_add(id='exposure', comp_type='F32', len=1, fetch_mode='FLOAT')
            exposure = gpu.types.GPUVertBuf(exposure_format, len(surface.exposed))
            exposure.attr_fill(id='exposure', data=surface.exposed.astype(np.float32))
            self.batch = gpu.types.GPUBatch(type='TRIS', buf=self.wetness_vertices, elem=self.wetness_indices)
            self.batch.vertbuf_add(exposure)
            self.wetness_exposed = surface.exposed
        self.draw_batch(coordinates, xray)

    def draw_batch(self, coordinates, xray, *, color=None):
        depth, mask, blend = gpu.state.depth_test_get(), gpu.state.depth_mask_get(), gpu.state.blend_get()
        try:
            gpu.state.depth_test_set('NONE' if xray else 'LESS_EQUAL')
            gpu.state.depth_mask_set(False)
            gpu.state.blend_set('ALPHA')
            self.shader.bind()
            view = gpu.matrix.get_model_view_matrix()
            self.shader.uniform_float('viewProjection', gpu.matrix.get_projection_matrix() @ view)
            self.shader.uniform_float('eye', view.inverted_safe().translation)
            self.shader.uniform_float('bias', coordinates.distance(.0005, world_units=True))
            if color is not None:
                self.shader.uniform_float('color', color)
            self.batch.draw(self.shader)
        finally:
            gpu.state.depth_test_set(depth)
            gpu.state.depth_mask_set(mask)
            gpu.state.blend_set(blend)

    def surface_tree(self, geometry):
        if self.pick_geometry is not geometry:
            positions, triangles, owners = [], [], []
            offset = 0
            for index, cluster in enumerate(geometry.clusters):
                if cluster.triangles is None:
                    continue
                positions.append(cluster.positions)
                triangles.append(cluster.triangles + offset)
                owners.extend([index] * len(cluster.triangles))
                offset += len(cluster.positions)
            self.tree = BVHTree.FromPolygons(np.concatenate(positions), np.concatenate(triangles),
                                             all_triangles=True) if owners else None
            self.owners = owners
            self.pick_geometry = geometry
        return self.tree

    def pick(self, geometry, origin, direction):
        tree = self.surface_tree(geometry)
        if tree is None:
            return None
        _, _, hit, _ = tree.ray_cast(origin, direction)
        return self.owners[hit] if hit is not None else None

    def pick_portal(self, geometry, portals, origin, direction, *, xray):
        # This runs on click. Use the visible polygons so filtered portals can
        # never mask a portal that the user can select from the current list.
        vertices, polygons, owners = [], [], []
        for portal in portals:
            if len(portal.vertices) < 3:
                continue
            start = len(vertices)
            vertices.extend(portal.vertices)
            polygons.append(tuple(range(start, len(vertices))))
            owners.append(portal.index)
        if not polygons:
            return None
        tree = BVHTree.FromPolygons(vertices, polygons)
        _, _, hit, distance = tree.ray_cast(origin, direction)
        if hit is None:
            return None
        if not xray and (surfaces := self.surface_tree(geometry)) is not None:
            # A portal sharing a wall plane should remain pickable.
            limit = distance - max(.0005, distance * .00002)
            if limit > 0 and surfaces.ray_cast(origin, direction, limit)[2] is not None:
                return None
        return owners[hit]
