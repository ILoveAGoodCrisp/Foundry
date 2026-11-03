"""Conservative screen-space coverage by retained, opaque mesh triangles.

The grid only accelerates triangle lookup: it is not a sampled depth buffer.
Every part of an expanded target rectangle must be covered, at a depth strictly
in front of the target's entire world bound. Uncertain or over-budget queries
stay visible. No ray samples, render handlers or external dependencies.
"""
from math import floor, isfinite
from fractions import Fraction

from mathutils import Vector
from .render_opacity import FACE_ATTRIBUTES, opaque_material


GRID_SIZE = 32
MAX_REFERENCES = 1000000
MAX_QUERY_TRIANGLES = 4096
MAX_QUERY_REFERENCES = 20000
MAX_FRAGMENTS = 128
MAX_CLIPS = 20000
SCREEN_PAD = 1e-5


def occluder_objects(context):
    """Layer holdouts/indirect-only paths must never hide camera-visible meshes."""
    allowed, blocked = set(), set()
    def visit(layer, unavailable=False):
        unavailable = (unavailable or layer.exclude or layer.holdout or layer.indirect_only or
                       layer.collection.hide_render)
        (blocked if unavailable else allowed).update(layer.collection.objects)
        for child in layer.children:
            visit(child, unavailable)
    visit(context.view_layer.layer_collection)
    return allowed - blocked


def _cross(a, b, p):
    return (b[0] - a[0]) * (p[1] - a[1]) - (b[1] - a[1]) * (p[0] - a[0])


def _has_area(polygon):
    # No area threshold: even very narrow openings must retain the target.
    return len(polygon) >= 3 and any(_cross(polygon[0], polygon[i], polygon[i + 1]) != 0
                                   for i in range(1, len(polygon) - 1))


def _split(polygon, a, b):
    inside, outside = [], []
    previous = polygon[-1]
    previous_side = _cross(a, b, previous)
    for point in polygon:
        side = _cross(a, b, point)
        if (side < 0 < previous_side) or (previous_side < 0 < side):
            t = previous_side / (previous_side - side)
            intersection = (previous[0] + t * (point[0] - previous[0]),
                            previous[1] + t * (point[1] - previous[1]))
            inside.append(intersection)
            outside.append(intersection)
        if side >= 0:
            inside.append(point)
        if side <= 0:
            outside.append(point)
        previous, previous_side = point, side
    return inside, outside


def _subtract(polygon, triangle):
    """Partition a convex polygon minus a CCW triangle into convex fragments."""
    fragments, remaining = [], polygon
    for index in range(3):
        remaining, outside = _split(remaining, triangle[index - 1], triangle[index])
        if _has_area(outside):
            fragments.append(outside)
        if not _has_area(remaining):
            break
    return fragments


def _rectangle(points):
    return (min(p[0] for p in points), min(p[1] for p in points),
            max(p[0] for p in points), max(p[1] for p in points))


def _overlaps(a, b):
    return a[0] <= b[2] and b[0] <= a[2] and a[1] <= b[3] and b[1] <= a[3]


def _rectangle_polygon(rectangle):
    return [(rectangle[0], rectangle[1]), (rectangle[2], rectangle[1]),
            (rectangle[2], rectangle[3]), (rectangle[0], rectangle[3])]


def _exact_coverage(rectangle, triangles):
    """Resolve floating-point seams without ever discarding a small real gap.

    Only small queries with an almost-zero remainder use rational arithmetic.
    Adjacent wall triangles otherwise leave spurious rounding slivers, making
    a fully covered box look visible. The exact recheck must cover everything.
    """
    remaining = [[tuple(Fraction(v) for v in point) for point in _rectangle_polygon(rectangle)]]
    clips = 0
    for triangle in triangles:
        triangle = [tuple(Fraction(v) for v in point) for point in triangle]
        clips += len(remaining)
        if clips > MAX_CLIPS:
            return False
        remaining = [part for polygon in remaining for part in _subtract(polygon, triangle)]
        if not remaining:
            return True
        if len(remaining) > MAX_FRAGMENTS:
            return False
    return False


class OcclusionIndex:
    def __init__(self, camera, scene, depsgraph, triangle_budget, margin=0):
        self.view = camera.matrix_world.normalized().inverted()
        render = scene.render
        self.projection = camera.calc_matrix_camera(depsgraph, x=render.resolution_x, y=render.resolution_y,
            scale_x=render.pixel_aspect_x, scale_y=render.pixel_aspect_y)
        self.near, self.far = camera.data.clip_start, camera.data.clip_end
        self.extent = 1 + 2 * margin / 100
        self.triangle_budget = triangle_budget
        self.triangles, self.grid = [], {}
        self.sources = set()
        self.scanned = self.references = self.limited_queries = 0
        self.limited_geometry = False
        self.material_cache, self.tessellated = {}, set()
        self.engine = scene.render.engine

    def camera_bound(self, bounds):
        low, high = bounds
        points = [self.view @ Vector((x, y, z)) for x in (low.x, high.x)
                  for y in (low.y, high.y) for z in (low.z, high.z)]
        return points, min(-p.z for p in points)

    def _project(self, point):
        clip = self.projection @ point.to_4d()
        if clip.w <= 0 or not all(isfinite(v) for v in clip):
            return None
        return clip.x / clip.w, clip.y / clip.w

    def _cells(self, rectangle):
        def coordinate(value):
            return max(0, min(GRID_SIZE - 1, floor((value / self.extent + 1) * GRID_SIZE / 2)))
        return [(x, y) for x in range(coordinate(rectangle[0]), coordinate(rectangle[2]) + 1)
                for y in range(coordinate(rectangle[1]), coordinate(rectangle[3]) + 1)]

    def add(self, ob, material_override=None):
        """Add only geometry which the caller has already decided to retain."""
        if (not ob.visible_camera or ob.is_holdout or ob.is_shadow_catcher or
                not ob.show_instancer_for_render or
                getattr(ob.cycles, 'use_camera_cull', False) or getattr(ob.cycles, 'use_distance_cull', False)):
            return
        if self.scanned >= self.triangle_budget or self.references >= MAX_REFERENCES:
            self.limited_geometry = True
            return
        materials = [material_override] if material_override else [slot.material for slot in ob.material_slots]
        materials = materials or [None]
        mesh = ob.data
        attributes = [mesh.attributes.get(name) for name in FACE_ATTRIBUTES]
        if mesh.as_pointer() not in self.tessellated:
            mesh.calc_loop_triangles()
            self.tessellated.add(mesh.as_pointer())
        transform = self.view @ ob.matrix_world
        determinant = transform.to_3x3().determinant()
        if abs(determinant) < 1e-12:
            return  # Collapsed transforms have no reliable face orientation.
        mirrored = determinant < 0
        vertices = {}
        for triangle in mesh.loop_triangles:
            if self.scanned >= self.triangle_budget or self.references >= MAX_REFERENCES:
                self.limited_geometry = True
                break
            self.scanned += 1
            if not material_override and triangle.material_index >= len(materials):
                continue
            material = materials[0] if material_override else materials[triangle.material_index]
            for vertex in triangle.vertices:
                if vertex not in vertices:
                    point = transform @ mesh.vertices[vertex].co
                    vertices[vertex] = (point, self._project(point))
            points, projected = zip(*(vertices[v] for v in triangle.vertices))
            depths = [-p.z for p in points]
            # Crossing clipping planes cannot safely prove coverage. Skipping
            # such triangles loses opportunities, never visible geometry.
            if min(depths) <= self.near + 1e-5 or max(depths) >= self.far - 1e-5 or any(p is None for p in projected):
                continue
            area = _cross(*projected)
            if not isfinite(area) or area == 0:
                continue
            backfacing = (area < 0) != mirrored
            if material and material.use_backface_culling and backfacing:
                continue
            values = tuple(0. if attr is None else
                attr.data[triangle.polygon_index].value if attr.domain == 'FACE' and attr.data_type in {'FLOAT', 'INT', 'BOOLEAN'} else
                None for attr in attributes)
            # Foundry writes boolean flags. Unusual values remain unknown and
            # cannot create an unbounded number of expensive material profiles.
            values = tuple(value if value in (0, 1) else None for value in values)
            key = material, backfacing, values
            if key not in self.material_cache:
                self.material_cache[key] = opaque_material(material, self.engine,
                    backfacing=backfacing, attributes=dict(zip(FACE_ATTRIBUTES, values)))
            if not self.material_cache[key]:
                continue
            if area < 0:
                projected = tuple(reversed(projected))
            rectangle = _rectangle(projected)
            if not _overlaps(rectangle, (-self.extent, -self.extent, self.extent, self.extent)):
                continue
            cells = self._cells(rectangle)
            if self.references + len(cells) > MAX_REFERENCES:
                self.limited_geometry = True
                break
            index = len(self.triangles)
            self.triangles.append((projected, max(depths), rectangle, abs(area)))
            for cell in cells:
                self.grid.setdefault(cell, []).append(index)
            self.references += len(cells)
            self.sources.add(ob.original)

    def occluded(self, camera_bound):
        points, nearest = camera_bound
        if nearest <= self.near + 1e-5:
            return False
        projected = [self._project(p) for p in points]
        if any(p is None for p in projected):
            return False
        x0, y0, x1, y1 = _rectangle(projected)
        rectangle = (x0 - SCREEN_PAD, y0 - SCREEN_PAD, x1 + SCREEN_PAD, y1 + SCREEN_PAD)
        if any(abs(v) > self.extent for v in rectangle):
            return False
        indices = set()
        references = 0
        depth_limit = nearest - max(1e-4, abs(nearest) * 1e-5)
        for cell in self._cells(rectangle):
            for index in self.grid.get(cell, ()):
                references += 1
                if references > MAX_QUERY_REFERENCES:
                    self.limited_queries += 1
                    return False
                _, depth, bounds, _ = self.triangles[index]
                if depth < depth_limit and _overlaps(bounds, rectangle):
                    indices.add(index)
            if len(indices) > MAX_QUERY_TRIANGLES:
                self.limited_queries += 1
                return False
        remaining = [_rectangle_polygon(rectangle)]
        ordered = sorted(indices, key=lambda i: self.triangles[i][3], reverse=True)
        clips = 0
        for index in ordered:
            triangle = self.triangles[index][0]
            clips += len(remaining)
            if clips > MAX_CLIPS:
                self.limited_queries += 1
                return False
            remaining = [part for polygon in remaining for part in _subtract(polygon, triangle)]
            if not remaining:
                return True
            if len(remaining) > MAX_FRAGMENTS:
                self.limited_queries += 1
                return False
        remainder_area = sum(abs(_cross(p[0], p[i], p[i + 1])) for p in remaining for i in range(1, len(p) - 1))
        rectangle_area = (rectangle[2] - rectangle[0]) * (rectangle[3] - rectangle[1])
        if len(ordered) <= 32 and remainder_area < rectangle_area * 1e-12:
            return _exact_coverage(rectangle, [self.triangles[i][0] for i in ordered])
        return False
