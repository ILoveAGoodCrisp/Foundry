"""Read Reach's named interpolator channels and preserve their HaloScript users."""
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from .scenario_ai import block, value
from .scenario_player_representations import reference_path


COMMANDS = ('interpolator_start', 'interpolator_stop', 'interpolator_dump')
GROUP = {'.scenario_interpolator': 'sirp'}
FUNCTION_NAME = 2
STRING_ID = 11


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
        tag = blam_tags.TagFile.read(file)
    except (OSError, RuntimeError, ValueError, blam_tags.BlamTagsError) as exc:
        raise ValueError(f'Cannot read the interpolator tag {path}.') from exc
    group = tag.group_tag
    if (group if isinstance(group, str) else blam_tags.format_group_tag(group)) != 'sirp':
        raise ValueError(f'{path} has the wrong tag type for scenario interpolators.')
    return tuple(Channel(i, value(row, 'name'), value(row, 'duration'), tuple(value(row, 'flags')))
                 for i, row in enumerate(block(tag.root(), 'interpolators')))


def file_stamp(root, path):
    if not path:
        return None
    try:
        stat = (Path(root) / reference_path(path, GROUP)).stat()
    except (OSError, ValueError):
        return None
    return stat.st_mtime_ns, stat.st_size, stat.st_ino


def check_replacement(document, before, after):
    from . import scenario_script_point_sources as sources
    def names(path):
        return Counter(row.name.casefold() for row in channels(document.tags_root, path) if row.name and row.name != '<empty>')

    old = names(before) if not before or (Path(document.tags_root) / before).is_file() else None
    new = names(after)
    removed = {name for name in old or () if not new[name] or (new[name] > 1 and new[name] != old[name])}
    if old is not None and not removed:
        return
    root = document.tag.root()
    rows = block(root, 'hs syntax datums')
    strings = value(root, 'script string data')
    def token(row):
        offset = value(row, 'source_offset')
        if 0 <= offset < len(strings):
            return strings[offset:offset+256].split(b'\0', 1)[0].decode('ascii', errors='replace').strip('"').casefold()
        return ''
    for row in rows:
        # A function-name primitive links to its first argument using a salted datum index.
        if value(row, 'type') != FUNCTION_NAME or not value(row, 'flags') & 1 or token(row) not in COMMANDS:
            continue
        link = value(row, 'next node index') & 0xffffffff
        index = link & 0xffff
        if index < len(rows):
            arg = rows[index]
            if (value(arg, 'datum header') & 0xffff == link >> 16 and value(arg, 'type') == STRING_ID
                    and value(arg, 'flags') & 1 and not value(arg, 'flags') & 20):
                name = token(arg)
                if name:
                    if name in removed or (old is None and new[name] != 1):
                        raise ValueError(f'Compiled HaloScript still uses interpolator "{name}". Keep a uniquely named channel or update and compile its script.')
                    continue
        raise ValueError('Compiled HaloScript chooses an interpolator at runtime. Keep the existing channel names when replacing this tag.')
    sources.stage_renames(document, dict.fromkeys(removed), reference_type='scenario_interpolator',
                          positions={fn: {1: (0,)} for fn in COMMANDS}, validate_only=True)
