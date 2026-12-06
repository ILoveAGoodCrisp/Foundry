"""Reach sound effect collections referenced by a scenario or its project."""
from collections import Counter
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath

from . import scenario_tag_references as refs
from .scenario_player_representations import reference_path
from .scenario_save_history import current, read_bytes


GROUP = {'.sound_effect_collection': 'sfx+'}
RADIO = {'.sound_radio_settings': 'srad'}
COMPONENT = {'.sound': 'snd!', '.sound_looping': 'lsnd'}
POSITIONS = {'sound_start_global_effect': {2: (0,)}, 'sound_start_timed_global_effect': {3: (0,)},
             'sound_stop_global_effect': {1: (0,)}}
MAX_EFFECTS = 128
MAX_COMPONENTS = 16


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
        tag = document.api.TagFile.read_from_bytes(read_bytes(document.tags_root / 'globals/globals.globals'))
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


def read_tag(document, path):
    try:
        tag = document.api.TagFile.read_from_bytes(read_bytes(document.tags_root / reference_path(path, GROUP)))
    except (OSError, RuntimeError, document.api.BlamTagsError) as exc:
        raise ValueError(f'Cannot read the sound effect collection {path}.') from exc
    if tag.group_tag != 'sfx+':
        raise ValueError(f'{path} contains the wrong type of tag for sound effects.')
    return tag


def rows(tag):
    return tag.root().field('sound effects').as_block()


def effects(document, path):
    return tag_effects(document, read_tag(document, path))


def tag_effects(document, tag):
    result = []
    for row in rows(tag):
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


def set_flags(row, selected, exposed):
    field = row.field('flags')
    names = set(field.options().names)
    for flag in exposed:
        if flag in names and field.get_flag(flag) != (flag in selected):
            field.set_flag(flag, flag in selected)


def set_reference(document, row, field, path, groups):
    path = reference_path(path, groups)
    if path:
        extension = PureWindowsPath(path).suffix.lower()
        relative = str(PureWindowsPath(path).with_suffix(''))
        row.field(field).set((document.api.parse_group_tag(groups[extension]), relative))
    else:
        row.field(field).set(None)


def references(effects):
    for effect in effects:
        if effect.radio:
            yield reference_path(effect.radio, RADIO)
        for path, _, _ in effect.components:
            if path:
                yield reference_path(path, COMPONENT)


def validate_draft(document, original, authored):
    if authored.group_tag != 'sfx+':
        raise ValueError('The edited file is not a Reach sound effect collection.')
    before, after = (tag_effects(document, tag) for tag in (original, authored))
    if len(after) > MAX_EFFECTS or any(len(effect.components) > MAX_COMPONENTS or len(effect.lowpass) > 1 for effect in after):
        raise ValueError('Reach supports 128 effects per bank, one low-pass filter and 16 components per effect.')
    names = [effect.name.casefold() for effect in after if effect.name and effect.name != '<empty>']
    if len(names) != len(set(names)):
        raise ValueError('Sound effect names must be unique.')
    # A shipped bank can already reference a missing tag. Check added uses
    # without dropping untouched source rows from the scenario's copy.
    old = Counter(references(before))
    new = Counter(references(after))
    for path in new - old:
        extension = PureWindowsPath(path).suffix.lower()
        code = (RADIO | COMPONENT)[extension]
        tag = refs.read_tag(document, path, extension, code, 'sound effect dependency')
        refs.check_dependencies(document, tag, path)


def check_replacement(document, before, after, *, projected=None):
    from .scenario_script_point_sources import check_named_calls

    def names(effects):
        return Counter(row.name.casefold() for row in effects if row.name and row.name != '<empty>')

    before = before or project_default(document)
    after = after or project_default(document)
    if projected is None and before == after:
        return
    source = (document.tags_root / before).resolve()
    history = current()
    exists = (history.reads[source] is not None if history and source in history.reads else source.is_file())
    old = names(effects(document, before)) if before and exists else (Counter() if not before else None)
    new = names(tag_effects(document, projected) if projected is not None else effects(document, after) if after else ())
    check_named_calls(document, old, new, positions=POSITIONS, label='sound effect', reference_type='sound_effect')
