"""Sample the camera's near/far planes against evaluated cinematic actor meshes."""
from mathutils import Vector
import numpy as np

from .. import utils
from ..exceptions import ExportCancelled


def _actor_meshes(objects, actors):
    names = {actor.ob: actor.name for actor in actors}
    meshes = {name: [] for name in names.values()}
    for obj in objects:
        if obj.type != 'MESH':
            continue
        parent = utils.ultimate_armature_parent(obj)
        name = names.get(parent)
        if name is None:
            name = next((names[mod.object] for mod in obj.modifiers
                         if mod.type == 'ARMATURE' and mod.object in names), None)
        if name is not None:
            meshes[name].append(obj)
    return {name: rows for name, rows in meshes.items() if rows}


def _intersects_clip_volume(mesh, points, normals, constants):
    distances = points @ normals.T + constants
    mesh.calc_loop_triangles()
    triangles = np.empty((len(mesh.loop_triangles), 3), dtype=np.int32)
    mesh.loop_triangles.foreach_get('vertices', triangles.ravel())
    if np.any(np.all(distances >= 0, axis=1)[triangles]):
        return True

    # Large triangles can cover the view without a vertex inside it.
    values = distances[triangles]
    candidates = np.all(np.any(values >= 0, axis=1), axis=1)
    for polygon in values[candidates]:
        for side in range(len(normals)):
            result = []
            for first, second in zip(polygon, np.roll(polygon, -1, axis=0)):
                a, b = first[side], second[side]
                if a >= 0:
                    result.append(first)
                if (a < 0) != (b < 0):
                    result.append(first + (second - first) * (a / (a - b)))
            if not result:
                break
            polygon = np.asarray(result)
        else:
            return True
    return False


class CinematicCameraClips:
    def __init__(self, objects, actors):
        self.meshes = _actor_meshes(objects, actors)
        self.rows = []
        self._last = {}

    def sample(self, camera, frame, offset, scale, scene, depsgraph, *, anchor=None):
        near, far = camera.data.clip_start, camera.data.clip_end
        if near >= far:
            raise ExportCancelled(f'{camera.name}: the camera far clip must be greater than its near clip')
        if not self.meshes:
            return

        view = camera.matrix_world.to_quaternion().inverted().to_matrix()
        eye = camera.matrix_world.translation
        slopes = [(corner.x / -corner.z, corner.y / -corner.z) for corner in camera.data.view_frame(scene=scene)]
        left, bottom = map(min, zip(*slopes))
        right, top = map(max, zip(*slopes))
        sides = [(1, 0, left), (-1, 0, -right), (0, 1, bottom), (0, -1, -top)]
        near_normals = np.asarray([*sides, (0, 0, -1), (0, 0, 1)])
        near_constants = np.asarray([0, 0, 0, 0, 0, near - 1e-7])
        far_normals = near_normals[:5]
        far_constants = np.asarray([0, 0, 0, 0, -far - 1e-7])
        subjects = [[], []]
        for name, meshes in self.meshes.items():
            near_hit = far_hit = False
            for mesh in meshes:
                mesh = mesh.evaluated_get(depsgraph)
                if mesh.hide_render or not len(mesh.data.polygons):
                    continue
                matrix = mesh.matrix_world
                oriented = view @ matrix.to_3x3()
                origin = view @ (matrix.translation - eye)
                corners = [oriented @ Vector(point) + origin for point in mesh.bound_box]
                depths = [-point.z for point in corners]
                if (max(depths) <= 0 or
                        all(point.x < left * depth for point, depth in zip(corners, depths)) or
                        all(point.x > right * depth for point, depth in zip(corners, depths)) or
                        all(point.y < bottom * depth for point, depth in zip(corners, depths)) or
                        all(point.y > top * depth for point, depth in zip(corners, depths))):
                    continue
                test_near = not near_hit and min(depths) < near
                test_far = not far_hit and max(depths) > far
                if not (test_near or test_far):
                    continue
                # An oriented box can cross a plane even when its mesh does not.
                vertices = np.empty((len(mesh.data.vertices), 3), dtype=np.float32)
                mesh.data.vertices.foreach_get('co', vertices.ravel())
                points = vertices @ np.asarray(oriented).T + origin
                near_hit |= test_near and _intersects_clip_volume(mesh.data, points, near_normals, near_constants)
                far_hit |= test_far and _intersects_clip_volume(mesh.data, points, far_normals, far_constants)
                if near_hit and far_hit:
                    break
            if near_hit:
                subjects[0].append(name)
            if far_hit:
                subjects[1].append(name)

        position, forward = Vector(frame.position), Vector(frame.forward)
        # Camera frame data is anchor-local. Clip planes are scene-world planes.
        if anchor is not None:
            position = anchor @ position
            forward = anchor.to_3x3() @ forward
        for index, (distance, names) in enumerate(zip((near, far), subjects, strict=True)):
            if not names:
                self._last.pop(index, None)
                continue
            center = position + forward * (distance * scale)
            direction = forward if index == 0 else -forward
            # Translation along the plane does not change the clipping volume.
            equation = (*direction, center.dot(direction))
            previous = self._last.get(index)
            if previous is not None:
                last_equation, last_row = previous
                if last_row[8:] == names and all(abs(a - b) < 1e-6 for a, b in zip(equation, last_equation)):
                    last_row[7] = offset + 1
                    continue
            row = [*center, *direction, offset, offset + 1, *names]
            self.rows.append(row)
            self._last[index] = equation, row
