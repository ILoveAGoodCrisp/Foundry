"""Cached GPU line batches for selected tasks and scenario navigation overlays."""
import gpu
from gpu_extras.batch import batch_for_shader


AREA_COLOUR = (0.12, 0.85, 0.78, 0.95)
POINT_COLOUR = (1.0, 0.7, 0.22, 1.0)


def selected_areas(catalog, task):
    keys = dict.fromkeys(link.key for link in task.areas)
    return tuple(catalog.areas[key] for key in keys if key in catalog.areas)


def line_vertices(areas, coordinates):
    outlines, points = [], []
    radius = coordinates.distance(0.055, world_units=True)
    for area in areas:
        corners = [coordinates.position(point, world_units=True) for point in area.outline]
        for start, end in zip(corners, corners[1:] + corners[:1]):
            outlines.extend((start, end))
        for position in area.firing_points:
            center = coordinates.position(position, world_units=True)
            for axis in range(3):
                a, b = center.copy(), center.copy()
                a[axis] -= radius
                b[axis] += radius
                points.extend((a, b))
    return outlines, points


class Overlay:
    def __init__(self):
        self.clear()

    def clear(self):
        self.key = None
        self.shader = None
        self.batches = ()

    def draw(self, catalog, task, coordinates, show_areas, show_points):
        self.draw_geometry((catalog, task, coordinates),
            lambda: line_vertices(selected_areas(catalog, task), coordinates),
            (show_areas, show_points), (AREA_COLOUR, POINT_COLOUR), (2.6, 1.8))

    def draw_geometry(self, key, vertices, visible, colours, widths, *, xray=True):
        if not any(visible):
            return
        if self.key != key:
            if self.shader is None:
                self.shader = gpu.shader.from_builtin('POLYLINE_UNIFORM_COLOR')
            self.batches = tuple(batch_for_shader(self.shader, 'LINES', {'pos': points}) if len(points) else None
                                 for points in vertices())
            self.key = key
        if not any(self.batches):
            return
        depth, mask, blend = gpu.state.depth_test_get(), gpu.state.depth_mask_get(), gpu.state.blend_get()
        try:
            # Keep the selected task legible against floors and walls.
            gpu.state.depth_test_set('NONE' if xray else 'LESS_EQUAL')
            gpu.state.depth_mask_set(False)
            gpu.state.blend_set('ALPHA')
            self.shader.bind()
            self.shader.uniform_float('viewportSize', gpu.state.viewport_get()[2:])
            for enabled, batch, colour, width in zip(visible, self.batches, colours, widths):
                if enabled and batch is not None:
                    self.shader.uniform_float('color', colour)
                    self.shader.uniform_float('lineWidth', width)
                    batch.draw(self.shader)
        finally:
            gpu.state.depth_test_set(depth)
            gpu.state.depth_mask_set(mask)
            gpu.state.blend_set(blend)
