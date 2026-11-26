"""Compact Polyart strips while keeping the triangle draw sequence."""
from collections import deque
from functools import lru_cache


def decode_triangle_strip(indices):
    triangles = []
    for offset in range(len(indices) - 2):
        a, b, c = indices[offset], indices[offset + 1], indices[offset + 2]
        if a == b or b == c or a == c:
            continue
        triangles.append((b, a, c) if offset % 2 else (a, b, c))
    return triangles


def _orientations(triangle):
    """Each face can start at any corner, at either strip parity."""
    orientations = []
    for offset in range(3):
        a, b, c = triangle[offset:] + triangle[:offset]
        orientations.extend((((a, b, c), False), ((b, a, c), True)))
    return orientations


@lru_cache(maxsize=128)
def _connections(next_face):
    """Shortest suffix for every pair of face orientations.

    Vertex labels describe sharing between the consecutive faces. A strip
    state is its last two indices and the parity of the next triangle.
    Search only across degenerate triangles until that state can emit the
    next real face. Shared corners can shorten or eliminate the padding.
    """
    previous_face = (0, 1, 2)
    vertices = tuple(sorted(set(previous_face + next_face)))
    connections = []
    for (_, a, b), face_odd in _orientations(previous_face):
        start = (a, b, not face_odd)
        paths = {start: ()}
        pending = deque([start])
        while pending:
            a, b, odd = pending.popleft()
            for index in vertices if a == b else (a, b):
                tail = (b, index, not odd)
                if tail not in paths:
                    paths[tail] = (*paths[a, b, odd], index)
                    pending.append(tail)
        connections.append(tuple((*paths[a, b, odd], c) for (a, b, c), odd in _orientations(next_face)))
    return connections


def encode_triangle_strip(triangles):
    """Use the smallest sequence of strips and connectors in input order."""
    triangles = [(a, b, c) for a, b, c in triangles if a != b and b != c and a != c]
    if not triangles:
        return []

    # The first triangle starts at index 0, so odd starts are unreachable.
    first = _orientations(triangles[0])
    lengths = [float('inf') if odd else 3 for _, odd in first]
    history = []
    for previous, current in zip(triangles, triangles[1:]):
        vertices = tuple(dict.fromkeys(previous + current))
        labels = {vertex: label for label, vertex in enumerate(vertices)}
        connections = _connections(tuple(labels[vertex] for vertex in current))
        new_lengths = []
        steps = []
        for target in range(len(first)):
            length, origin = min((length + len(connections[origin][target]), origin)
                                 for origin, length in enumerate(lengths))
            suffix = tuple(vertices[label] for label in connections[origin][target])
            new_lengths.append(length)
            steps.append((origin, suffix))
        lengths = new_lengths
        history.append(steps)

    orientation = min(range(len(first)), key=lengths.__getitem__)
    suffixes = []
    for steps in reversed(history):
        orientation, suffix = steps[orientation]
        suffixes.append(suffix)
    indices = list(first[orientation][0])
    for suffix in reversed(suffixes):
        indices.extend(suffix)
    return indices
