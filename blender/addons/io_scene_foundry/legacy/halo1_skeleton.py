"""Preserve imported H1 skeleton identity and check compiled animation compatibility."""
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import NamedTemporaryFile

from ..exceptions import ExportCancelled


def node_records(document):
    return tuple(tuple(document.value(node, field) for field in (
        'name', 'parent node', 'first child node', 'next sibling node'))
        for node in document.block(document.tag.root(), 'nodes'))


def animation_node_records(graph):
    nodes = node_records(graph)
    # Tool can store node zero as its own parent in a graph.
    if nodes and nodes[0][1] == 0:
        root = nodes[0]
        return ((root[0], -1, root[2], root[3]), *nodes[1:])
    return nodes


@dataclass(frozen=True)
class Halo1Skeleton:
    nodes: tuple
    checksum: int

    @classmethod
    def from_document(cls, document):
        return cls._checked(node_records(document), int(document.value(document.tag.root(), 'node list checksum')))

    @classmethod
    def from_graph(cls, graph):
        nodes = animation_node_records(graph)
        if not nodes:
            return None
        checksums = {int(graph.value(animation, 'node list checksum'))
                     for animation in graph.block(graph.tag.root(), 'animations')}
        checksums.discard(0)
        if len(checksums) > 1:
            raise ExportCancelled(f'{graph.path} has conflicting node checksums. '
                                  'Set Original Render Model to the matching model tag.')
        return cls._checked(nodes, next(iter(checksums), 0))

    @classmethod
    def _checked(cls, nodes, checksum):
        # Only trust a complete, single-root hierarchy. In particular, malformed
        # sibling cycles must not be propagated to JMS or the game.
        names = [node[0] for node in nodes]
        if not names or not all(names) or len(set(names)) != len(names):
            raise ExportCancelled('H1 skeleton reference has empty or duplicate node names')
        seen = set()

        def visit(index, parent):
            while index != -1:
                if not 0 <= index < len(nodes) or index in seen:
                    raise ExportCancelled('H1 skeleton reference has invalid child/sibling links')
                seen.add(index)
                _, actual_parent, child, sibling = nodes[index]
                if actual_parent != parent:
                    raise ExportCancelled('H1 skeleton reference has inconsistent parent links')
                visit(child, index)
                index = sibling

        visit(0, -1)
        if len(seen) != len(names) or sum(n[1] == -1 for n in nodes) != 1:
            raise ExportCancelled('H1 skeleton reference has disconnected nodes')
        return cls(nodes, checksum)

    def parents(self):
        return {name: self.nodes[parent][0] if parent != -1 else None
                for name, parent, _, _ in self.nodes}

    def matches_parents(self, parents):
        return self.parents() == parents

    def matches_nodes(self, nodes):
        return [(n.name, n.parent) for n in nodes] == [(n[0], n[1]) for n in self.nodes]

    def apply(self, nodes):
        if not self.matches_nodes(nodes):
            raise ExportCancelled('H1 source skeleton no longer matches the export skeleton')
        return [replace(node, child=record[2], sibling=record[3])
                for node, record in zip(nodes, self.nodes)]


@contextmanager
def preserve_animation_graph(path):
    """Keep the previous standalone graph if Tool or validation fails."""
    previous = path.read_bytes() if path.is_file() else None
    try:
        yield
    except BaseException:
        if previous is None:
            path.unlink(missing_ok=True)
        elif not path.is_file() or path.read_bytes() != previous:
            with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
                backup = Path(stream.name)
                stream.write(previous)
            try:
                backup.replace(path)
            finally:
                backup.unlink(missing_ok=True)
        raise


def validate_animation_skeleton(graph, nodes, checksum):
    """Shipped graphs may have no node table; their animations still have counts/hashes."""
    graph_nodes = animation_node_records(graph)
    if graph_nodes and tuple(nodes) != graph_nodes:
        raise ExportCancelled(
            'H1 model and animation node order differs. Export geometry and all '
            'animations together; rebuild intermediate files before using Tags Only.')
    for animation in graph.block(graph.tag.root(), 'animations'):
        animation_checksum = graph.value(animation, 'node list checksum')
        if (graph.value(animation, 'node count') != len(nodes)
                or (checksum and animation_checksum and animation_checksum != checksum)):
            raise ExportCancelled(
                f'H1 animation {graph.value(animation, "name")!r} has an incompatible '
                'skeleton. Export all animations and geometry together.')
