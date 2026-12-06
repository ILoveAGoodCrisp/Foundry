"""Read Reach's named interpolator channels and preserve their HaloScript users."""
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from .scenario_ai import block, value
from .scenario_player_representations import reference_path
from .scenario_save_history import current, read_bytes


POSITIONS = {name: {1: (0,)} for name in ('interpolator_start', 'interpolator_stop', 'interpolator_dump')}
GROUP = {'.scenario_interpolator': 'sirp'}


@dataclass(frozen=True)
class Channel:
    slot: int
    name: str
    duration: float
    flags: tuple[str, ...]


def channels(root, path):
    if not path:
        return ()
    import blam_tags
    file = Path(root) / reference_path(path, GROUP)
    try:
        tag = blam_tags.TagFile.read_from_bytes(read_bytes(file))
    except (OSError, RuntimeError, ValueError, blam_tags.BlamTagsError) as exc:
        raise ValueError(f'Cannot read the interpolator tag {path}.') from exc
    group = tag.group_tag
    if (group if isinstance(group, str) else blam_tags.format_group_tag(group)) != 'sirp':
        raise ValueError(f'{path} has the wrong tag type for scenario interpolators.')
    return tag_channels(tag)


def tag_channels(tag):
    return tuple(Channel(i, value(row, 'name'), value(row, 'duration'), tuple(value(row, 'flags')))
                 for i, row in enumerate(block(tag.root(), 'interpolators')))


def mapping(row):
    return row.field('function').as_struct().field('function').as_struct().field('data')


def file_stamp(root, path):
    if not path:
        return None
    try:
        stat = (Path(root) / reference_path(path, GROUP)).stat()
    except (OSError, ValueError):
        return None
    return stat.st_mtime_ns, stat.st_size, stat.st_ino


def check_replacement(document, before, after, *, projected=None):
    from . import scenario_script_point_sources as sources
    def names(rows):
        return Counter(row.name.casefold() for row in rows if row.name and row.name != '<empty>')

    source = (Path(document.tags_root) / (before or '')).resolve()
    historical = current()
    exists = (historical.reads[source] is not None if historical and source in historical.reads else source.is_file())
    old = names(channels(document.tags_root, before)) if not before or exists else None
    new = names(tag_channels(projected) if projected is not None else channels(document.tags_root, after))
    sources.check_named_calls(document, old, new, positions=POSITIONS, label='interpolator',
                             reference_type='scenario_interpolator')
