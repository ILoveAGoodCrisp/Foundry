"""Reach sound effect collections referenced by a scenario or its project."""
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath

from .scenario_player_representations import reference_path


GROUP = {'.sound_effect_collection': 'sfx+'}


@dataclass(frozen=True)
class Effect:
    name: str
    flags: tuple
    radio: str
    lowpass: tuple
    components: tuple


def path_in(document, row, field):
    ref = document.reference(row, field)
    return PureWindowsPath(ref.RelativePathWithExtension).as_posix() if ref else ''


def project_default(document):
    try:
        tag = document.api.TagFile.read(document.tags_root / 'globals/globals.globals')
        if tag.group_tag != 'matg':
            raise ValueError('The project globals tag has the wrong type.')
        field = tag.root().field('sound globals')
        if field is None:
            return ''
        rows = field.as_block()
        return reference_path(path_in(document, rows[0], 'sound effects'), GROUP) if len(rows) else ''
    except (OSError, RuntimeError, document.api.BlamTagsError) as exc:
        raise ValueError('Cannot read the sound effect collection assigned in project globals.') from exc


def stamp(root, path):
    if not path:
        return None
    try:
        info = (Path(root) / reference_path(path, GROUP)).stat()
    except (OSError, ValueError):
        return None
    return info.st_mtime_ns, info.st_size, info.st_ino


def effects(document, path):
    try:
        tag = document.api.TagFile.read(document.tags_root / reference_path(path, GROUP))
    except (OSError, RuntimeError, document.api.BlamTagsError) as exc:
        raise ValueError(f'Cannot read the sound effect collection {path}.') from exc
    if tag.group_tag != 'sfx+':
        raise ValueError(f'{path} contains the wrong type of tag for sound effects.')
    result = []
    for row in tag.root().field('sound effects').as_block():
        playback = row.field('playback').as_struct()
        lowpass = []
        for entry in playback.field('lowpass effect').as_block():
            settings = entry.field('settings').as_struct()
            lowpass.append((entry.field('attack').value, entry.field('release').value,
                            settings.field('cutoff frequency').value, settings.field('output gain').value))
        components = tuple((path_in(document, component, 'sound'), component.field('gain').value,
                            tuple(component.field('flags').value)) for component in playback.field('sound components').as_block())
        result.append(Effect(row.field('name').value, tuple(playback.field('flags').value),
                             path_in(document, playback, 'radio effect'), tuple(lowpass), components))
    return tuple(result)
