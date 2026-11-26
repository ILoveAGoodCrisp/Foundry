"""Preserve imported H1 skeleton identity and check compiled animation compatibility."""
from dataclasses import dataclass, replace

from ..exceptions import ExportCancelled


def node_records(document):
    return tuple(tuple(document.value(node, field) for field in (
        'name', 'parent node', 'first child node', 'next sibling node'))
        for node in document.block(document.tag.root(), 'nodes'))


@dataclass(frozen=True)
class Halo1Skeleton:
    nodes: tuple
    checksum: int

    @classmethod
    def from_document(cls, document):
        result = cls(node_records(document), int(document.value(document.tag.root(), 'node list checksum')))
        # Only trust a complete, single-root hierarchy. In particular, malformed
        # sibling cycles must not be propagated to JMS or the game.
        names = [n[0] for n in result.nodes]
        if not names or len(set(names)) != len(names):
            raise ExportCancelled('H1 source model has an empty or ambiguous skeleton')
        seen = set()

        def visit(index, parent):
            while index != -1:
                if not 0 <= index < len(result.nodes) or index in seen:
                    raise ExportCancelled('H1 source model has invalid child/sibling links')
                seen.add(index)
                _, actual_parent, child, sibling = result.nodes[index]
                if actual_parent != parent:
                    raise ExportCancelled('H1 source model has inconsistent parent links')
                visit(child, index)
                index = sibling

        visit(0, -1)
        if len(seen) != len(names) or sum(n[1] == -1 for n in result.nodes) != 1:
            raise ExportCancelled('H1 source model has disconnected skeleton nodes')
        return result

    def matches_parents(self, parents):
        return {name: self.nodes[parent][0] if parent != -1 else None
                for name, parent, _, _ in self.nodes} == parents

    def matches_nodes(self, nodes):
        return [(n.name, n.parent) for n in nodes] == [(n[0], n[1]) for n in self.nodes]

    def apply(self, nodes):
        if not self.matches_nodes(nodes):
            raise ExportCancelled('H1 source skeleton no longer matches the export skeleton')
        return [replace(node, child=record[2], sibling=record[3])
                for node, record in zip(nodes, self.nodes)]


def validate_animation_skeleton(graph, nodes, checksum):
    """Shipped graphs may have no node table; their animations still have counts/hashes."""
    graph_nodes = node_records(graph)
    # Stock H1 graphs (including the Elite) use a self-parent on node zero,
    # while the corresponding model uses -1 for the same root.
    if graph_nodes and nodes and nodes[0][1] == -1 and graph_nodes[0][1] == 0:
        root = graph_nodes[0]
        graph_nodes = ((root[0], -1, root[2], root[3]), *graph_nodes[1:])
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
