"""Align an H1 animation graph to an equivalent render skeleton without resampling."""
from itertools import accumulate

from ..exceptions import ExportCancelled
from .halo1_skeleton import Halo1Skeleton, animation_node_records, validate_animation_skeleton


CHANNELS = (
    ('node rotation flag data', 8),
    ('node transform flag data', 12),
    ('node scale flag data', 4),
)
NODE_SIZE = sum(size for _, size in CHANNELS)
WORD_MASK = 0xffffffff


def _reorder_node_data(data, node_sizes, order, frame_count):
    offsets = tuple(accumulate(node_sizes, initial=0))
    stride = offsets[-1]
    if frame_count < 0 or len(data) != stride * frame_count:
        raise ValueError('channel flags and data length disagree')
    if stride == 0:
        return data
    spans = [(offsets[index], offsets[index + 1]) for index in order if node_sizes[index]]
    return b''.join(data[start + first:start + end]
                    for start in range(0, len(data), stride) for first, end in spans)


def _reorder_animation_channels(graph, animation, order):
    if graph.required_field(animation, 'flags').get_flag('compressed data'):
        raise ValueError('the compressed tracks need to be recompiled from source')
    if len(order) > 64:
        raise ValueError('the node table exceeds the 64-node limit of the track flags')
    fields = animation.fields()
    words_by_channel = [tuple(field for field in fields if field.name == name) for name, _ in CHANNELS]
    masks = [(int(low.value) & WORD_MASK) | ((int(high.value) & WORD_MASK) << 32)
             for low, high in words_by_channel]
    frame_sizes = [sum(size for mask, (_, size) in zip(masks, CHANNELS) if mask & (1 << node))
                   for node in range(len(order))]
    if sum(frame_sizes) != graph.value(animation, 'frame size'):
        raise ValueError('channel flags and frame size disagree')

    defaults = graph.required_field(animation, 'default data')
    frames = graph.required_field(animation, 'frame data')
    default_data = _reorder_node_data(defaults.value, [NODE_SIZE - size for size in frame_sizes], order, 1)
    frame_data = _reorder_node_data(frames.value, frame_sizes, order, graph.value(animation, 'frame count'))
    defaults.set(default_data)
    frames.set(frame_data)

    for mask, words in zip(masks, words_by_channel):
        remapped = sum(((mask >> old) & 1) << new for new, old in enumerate(order))
        for shift, field in zip((0, 32), words):
            word = (remapped >> shift) & WORD_MASK
            field.set(word if word < 0x80000000 else word - 0x100000000)


def repair_animation_graph(graph, target):
    """Move node metadata, track flags and pose bytes together. Keep animation indices."""
    root = graph.tag.root()
    animations = graph.block(root, 'animations')
    nodes = animation_node_records(graph)
    if not nodes:
        return False
    if nodes == target.nodes and (not target.checksum or all(
            graph.value(clip, 'node list checksum') in (0, target.checksum) for clip in animations)):
        return False

    source = Halo1Skeleton.from_graph(graph)
    if not target.matches_parents(source.parents()):
        raise ExportCancelled(f'{graph.path} has different bones or parents from the render model. '
                              'Use the matching Original Render Model and armature.')
    validate_animation_skeleton(graph, source.nodes, source.checksum)
    names = [node[0] for node in source.nodes]
    source_indices = {name: index for index, name in enumerate(names)}
    order = [source_indices[name] for name, _, _, _ in target.nodes]
    if order != list(range(len(order))):
        for clip in animations:
            try:
                _reorder_animation_channels(graph, clip, order)
            except ValueError as exc:
                raise ExportCancelled(f"Cannot repair {graph.value(clip, 'name')!r} in {graph.path}: {exc}. "
                                      'Use a compatible graph as the animation template and run Full Export '
                                      'with all animations.') from exc

    # Swap whole elements to retain joint flags and per-node vectors.
    nodes = graph.block(root, 'nodes')
    root_parent = graph.value(nodes[0], 'parent node')
    for index, (name, parent, child, sibling) in enumerate(target.nodes):
        old = names.index(name, index)
        if old != index:
            nodes.swap(index, old)
            names[index], names[old] = names[old], names[index]
        node = nodes[index]
        node.field('parent node').set(root_parent if index == 0 else parent)
        node.field('first child node').set(child)
        node.field('next sibling node').set(sibling)
    for clip in graph.block(graph.tag.root(), 'animations'):
        clip.field('node list checksum').set(target.checksum)
    graph.tag_has_changes = True
    return True
