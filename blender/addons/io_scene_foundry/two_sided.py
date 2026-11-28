"""Recover compiled two-sided patch winding from its one-sided boundary."""

from collections import defaultdict


class FaceAttributeMatcher:
    """Check whether one face can represent a coincident face's exported data.

    Compare corners by position, including split vertices. Backside normals must
    be the negatives of the front normals; UVs, weights and other attributes
    must agree. Keep ambiguous/degenerate polygons instead of guessing.
    """

    def __init__(self, mesh, vertex_normals=None):
        self.mesh = mesh
        self.vertex_normals = vertex_normals
        self.attributes = defaultdict(list)
        self.saved_normals = {}
        ignored = {'position', '.corner_vert', '.corner_edge', '.edge_verts',
                   '.select_vert', '.select_edge', '.select_poly',
                   '.hide_vert', '.hide_edge', '.hide_poly'}
        if vertex_normals is not None:
            # Blender's packed corner normals use a face-dependent basis.
            ignored.add('custom_normal')
        for attribute in mesh.attributes:
            name = attribute.name
            if (name.startswith('ln') and name[2:].isdigit()
                    and attribute.domain == 'FACE' and attribute.data_type == 'FLOAT_VECTOR'):
                self.saved_normals[int(name[2:])] = attribute
            elif name not in ignored:
                self.attributes[attribute.domain].append(attribute)

    @staticmethod
    def _value(attribute, index):
        item = attribute.data[index]
        for field in ('value', 'vector', 'color', 'uv'):
            if hasattr(item, field):
                value = getattr(item, field)
                return tuple(value) if hasattr(value, '__iter__') else value
        # An unfamiliar attribute must not silently disappear in a merge.
        return object()

    def _equal(self, domain, first, second):
        return all(self._value(a, first) == self._value(a, second)
                   for a in self.attributes[domain])

    def _normal(self, face, corner):
        if self.vertex_normals is not None:
            return self.vertex_normals[face.vertices[corner]]
        saved = self.saved_normals.get(corner)
        if saved is not None:
            return saved.data[face.index].vector
        return self.mesh.corner_normals[face.loop_start + corner].vector

    def compatible(self, first, second):
        mesh = self.mesh
        a = [tuple(mesh.vertices[v].co) for v in first.vertices]
        b = [tuple(mesh.vertices[v].co) for v in second.vertices]
        count = len(a)
        if count < 3 or len(b) != count or len(set(a)) != count or set(a) != set(b):
            return False
        indices = {position: index for index, position in enumerate(b)}
        aligned = [indices[position] for position in a]
        step = (aligned[1] - aligned[0]) % count
        if step not in (1, count - 1) or any(
                (index - aligned[0]) % count != (i * step) % count
                for i, index in enumerate(aligned)):
            return False
        opposite = step == count - 1
        sign = -1 if opposite else 1
        if first.normal.dot(second.normal) * sign < 0.98:
            return False
        if first.use_smooth != second.use_smooth or not self._equal('FACE', first.index, second.index):
            return False
        for i, j in enumerate(aligned):
            va, vb = mesh.vertices[first.vertices[i]], mesh.vertices[second.vertices[j]]
            weights_a = sorted((g.group, g.weight) for g in va.groups if g.weight)
            weights_b = sorted((g.group, g.weight) for g in vb.groups if g.weight)
            if weights_a != weights_b or not self._equal('POINT', va.index, vb.index):
                return False
            la, lb = first.loop_start + i, second.loop_start + j
            if not self._equal('CORNER', la, lb):
                return False
            na, nb = self._normal(first, i), self._normal(second, j)
            if not all(abs(x - sign * y) <= 1e-5 for x, y in zip(na, nb)):
                return False
            # On opposite windings, the matching edge enters the second corner.
            edge_b = second.loop_start + ((j - 1) % count if opposite else j)
            if not self._equal('EDGE', mesh.loops[la].edge_index, mesh.loops[edge_b].edge_index):
                return False
        return True


def two_sided_faces_to_flip(
        faces: dict[int, tuple[tuple[float, float, float], ...]],
        two_sided_faces: set[int]) -> set[int]:
    """Return representatives whose opposing face should be retained instead.

    ``faces`` maps active face indices to ordered position tuples after duplicate
    backsides have been excluded. Coincident split vertices therefore still
    share edges. An orientable patch needs a one-sided boundary to establish its
    front. Ignore non-manifold edges, and preserve the caller's choice for
    unanchored patches or patches with conflicting winding constraints.
    """
    edges = defaultdict(list)
    for index, positions in faces.items():
        for a, b in zip(positions, positions[1:] + positions[:1]):
            if a == b:
                continue
            key = (a, b) if a < b else (b, a)
            edges[key].append((index, a < b))

    neighbors = defaultdict(list)
    anchors = defaultdict(list)
    for entries in edges.values():
        if len(entries) != 2:
            continue
        (a, direction_a), (b, direction_b) = entries
        if a == b:
            continue
        # Adjacent front faces traverse their shared edge in opposite directions.
        different_flips = direction_a == direction_b
        if a in two_sided_faces and b in two_sided_faces:
            neighbors[a].append((b, different_flips))
            neighbors[b].append((a, different_flips))
        elif a in two_sided_faces:
            anchors[a].append(different_flips)
        elif b in two_sided_faces:
            anchors[b].append(different_flips)

    visited = set()
    to_flip = set()
    for start in sorted(two_sided_faces):
        if start in visited:
            continue
        relative_flips = {start: False}
        pending = [start]
        root_flips = set()
        conflict = False
        while pending:
            index = pending.pop()
            visited.add(index)
            flip = relative_flips[index]
            root_flips.update(required ^ flip for required in anchors[index])
            for neighbor, different_flips in neighbors[index]:
                required = flip ^ different_flips
                if neighbor in relative_flips:
                    conflict |= relative_flips[neighbor] != required
                else:
                    relative_flips[neighbor] = required
                    pending.append(neighbor)

        if conflict or len(root_flips) != 1:
            continue
        root_flip = root_flips.pop()
        to_flip.update(index for index, flip in relative_flips.items()
                       if flip ^ root_flip)
    return to_flip
