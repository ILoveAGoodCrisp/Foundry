"""Compatibility for author geometry in older self-describing tags."""
from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import blam_tags


def with_legacy_index_topology(tag: blam_tags.TagFile) -> blam_tags.TagFile:
    """Make the implicit legacy strip encoding explicit on a detached tag.

    Older H3 meshes predate the runtime ``index buffer type`` field. With no
    author topology bits set, their raw indices use the same strip encoding
    as modern meshes with type DEFAULT. The native decoder requires either
    that enum or an explicit author flag. Never override an existing type or
    author flag, including conflicting/unsupported flags it must reject.
    """
    field = tag.root().field('render geometry')
    if field is None:
        return tag
    geometry = field.as_struct()
    meshes = geometry.field('meshes')
    temporary = geometry.field('per mesh temporary')
    if meshes is None or temporary is None:
        return tag

    implicit_strips = []
    for index, (mesh, author) in enumerate(zip(meshes.as_block(), temporary.as_block())):
        if mesh.field('index buffer type') is not None:
            continue
        flags = author.field('flags')
        indices = author.field('raw indices')
        if flags is None or indices is None or not len(indices.as_block()):
            continue
        options = flags.options()
        if options is None or 'indices are triangle strips' not in options.names:
            continue
        if any(enabled and name.startswith('indices are ') for _, name, enabled in options.flags):
            continue
        implicit_strips.append(index)

    if not implicit_strips:
        return tag
    detached = type(tag).read_from_bytes(tag.write_to_bytes())
    authors = detached.root().field('render geometry').as_struct().field('per mesh temporary').as_block()
    for index in implicit_strips:
        authors[index].field('flags').set_flag('indices are triangle strips', True)
    return detached
