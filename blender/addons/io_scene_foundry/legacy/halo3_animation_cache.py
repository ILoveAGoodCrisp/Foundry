"""Force native rebuilds when JMR/JMRX source and compiled semantics disagree."""
from pathlib import Path

from .halo2_replacement import read_channels


def replacement_boundaries(flags, parents):
    """Return Tool's parent/component boundaries for local replacements.

    Each component starts a replacement branch at its first animated node.
    The immediate parent supplies that branch's object-space reference. An
    animated ancestor covers descendants even across an inactive intermediate
    node. Sibling branches may legitimately repeat a parent record.
    """
    count = len(parents)
    if len(flags) != count or any(len(mask) != 3 for mask in flags):
        raise ValueError('Replacement channel masks do not match the skeleton')
    inherited, visiting = {}, set()

    def ancestors(node):
        if node in inherited:
            return inherited[node]
        if node in visiting:
            raise ValueError('Replacement skeleton contains a parent cycle')
        visiting.add(node)
        parent = parents[node]
        if not -1 <= parent < count:
            raise ValueError('Replacement skeleton contains an invalid parent')
        active = ((False, False, False) if parent == -1 else
                  tuple(a or b for a, b in zip(ancestors(parent), flags[parent])))
        visiting.remove(node)
        inherited[node] = active
        return active

    boundaries = []
    for node, parent in enumerate(parents):
        mask = tuple(bool(active and not covered)
                     for active, covered in zip(flags[node], ancestors(node)))
        if parent != -1 and any(mask):
            boundaries.append((parent, mask))
    return boundaries


def invalidate_replacement_formats(graph, animation_directory, *, source=None):
    """Invalidate only cached entries whose correction state needs to change.

    H3 Tool's production checksum ignores JMR versus JMRX. Read the actual disk
    source, including Tags Only exports, after any template has been installed.
    No export history is needed: JMR requires no correction records; JMRX needs
    them only where its compiled channel participation starts below the root.
    If JMRX has no such boundaries, both formats already compile identically.
    Tool still owns the correction records and compressed data after rebuilding.
    """
    if graph.game not in {'halo3', 'halo3odst'}:
        return []
    directory = Path(animation_directory)
    if not directory.is_dir():
        return []
    formats = {}
    for path in (source,) if source is not None else directory.iterdir():
        suffix = path.suffix.lower()
        if not path.is_file() or suffix not in {'.jmr', '.jmrx'}:
            continue
        name = path.stem.replace(' ', ':').casefold()
        if name in formats:
            raise ValueError(f'{path.stem}: multiple replacement source files; keep only JMR or JMRX')
        formats[name] = suffix
    if not formats:
        return []
    root = graph.tag.root()
    definitions = (root.field('definitions') or root.field('resources')).as_struct()
    skeleton = definitions.field('skeleton nodes').as_block()
    parents = [int(node.field('parent node index').value) for node in skeleton]
    pending = []
    for index, row in enumerate(definitions.field('animations').as_block()):
        name = str(row.field('name').value)
        suffix = formats.get(name.replace(' ', ':').casefold())
        if suffix is None or row.field('animation type').value != 'replacement':
            continue
        has_corrections = bool(len(row.field('object-space parent nodes').as_block()))
        needs_rebuild = suffix == '.jmr' and has_corrections
        if suffix == '.jmrx' and not has_corrections:
            flags = read_channels(graph.tag, index, len(parents))
            needs_rebuild = bool(replacement_boundaries(flags, parents))
        if needs_rebuild:
            field = row.field('production checksum')
            pending.append((name, field, int(field.value)))
    # Validate all candidates before changing anything. The valid-checksum flag
    # alone does not force Tool to rebuild; change the saved checksum itself.
    # Advance rather than toggle a bit: a retry after Tool fails must not restore
    # the old matching checksum while the stale correction records still exist.
    for name, field, checksum in pending:
        field.set(checksum + 1 if checksum < 0x7fffffff else -0x80000000)
    if pending:
        graph.tag_has_changes = True
    return [name for name, _, _ in pending]
