"""Reach scenario overrides for the three positional player representations."""
from dataclasses import dataclass, replace
from pathlib import Path, PureWindowsPath

from .backend import TagDocument, read_only_tags


BLOCK = 'override player representations'
GLOBAL_BLOCK = '@player representation'
GLOBAL_INFO = '@player information'
GLOBALS = 'globals/globals.globals'
FLAG = 'override globals'
ROLES = ('Spartan', 'Elite', 'Monitor')
REFERENCES = (
    ('chud reference', 'HUD', {'.chud_definition': 'chdt'}),
    ('first person hands', 'First-person Hands', {'.render_model': 'mode'}),
    ('first person body', 'First-person Body', {'.render_model': 'mode'}),
    ('third person unit', 'Third-person Unit', {'.biped': 'bipd', '.vehicle': 'vehi', '.giant': 'gint'}),
    ('binoculars zoom in sound', 'Zoom In Sound', {'.sound': 'snd!', '.sound_looping': 'lsnd'}),
    ('binoculars zoom out sounds', 'Zoom Out Sound', {'.sound': 'snd!', '.sound_looping': 'lsnd'}),
)


@dataclass(frozen=True)
class Representation:
    health_packs: bool
    references: tuple[str, ...]
    variant: str
    player_info: int


@dataclass(frozen=True)
class Settings:
    enabled: bool
    rows: tuple[Representation, ...]

    def encode(self):
        return self.enabled, [(row.health_packs, row.references, row.variant, row.player_info) for row in self.rows]

    @classmethod
    def decode(cls, data):
        flag, entries = data
        return cls(flag, tuple(Representation(health, tuple(paths), variant, info)
                               for health, paths, variant, info in entries))


def flag_name(field):
    return next(name for name in field.options().names if name.rstrip('!') == FLAG)


def rows(document, name):
    result = []
    for row in document.block(document.tag.root(), name):
        paths = []
        for field, _, _ in REFERENCES:
            reference = document.reference(row, field)
            paths.append(PureWindowsPath(reference.RelativePathWithExtension).as_posix().casefold() if reference else '')
        result.append(Representation(row.field('flags').get_flag('can use health packs'), tuple(paths),
                                     row.field('third person variant').value or '', row.field('player information').value))
    return tuple(result)


def read(document):
    flags = document.tag.root().field('flags')
    return Settings(flags.get_flag(flag_name(flags)), rows(document, BLOCK))


def defaults(tags_root):
    # HREK projects can link their globals directory to a shared, read-only kit.
    path = (Path(tags_root) / GLOBALS).resolve()
    with read_only_tags(), TagDocument(path, tags_root=path.parent, game='reach', must_exist=True) as globals_doc:
        n = len(globals_doc.block(globals_doc.tag.root(), GLOBAL_INFO))
        return rows(globals_doc, GLOBAL_BLOCK), n


def reference_path(value, groups):
    if not value:
        return ''
    path = PureWindowsPath(value)
    if (path.anchor or '..' in path.parts or path.suffix.casefold() not in groups
            or not value.isascii() or len(str(path.with_suffix(''))) >= 256 or
            any(c in value for c in '\0\r\n<>:"|?*')):
        options = ' or '.join(groups)
        raise ValueError(f'Choose a {options} tag inside the project tags folder.')
    return path.as_posix().casefold()


def validate(desired):
    count = len(ROLES)
    if len(desired.rows) > count or desired.enabled and len(desired.rows) != count:
        raise ValueError('An enabled player override needs the Spartan, Elite and Monitor slots.')
    result = []
    for index, row in enumerate(desired.rows):
        if len(row.references) != len(REFERENCES):
            raise ValueError('Invalid player representation layout.')
        paths = tuple(reference_path(path, groups) for path, (_, _, groups) in zip(row.references, REFERENCES, strict=True))
        if desired.enabled and not paths[3]:
            raise ValueError(f'Choose a third-person unit for the {ROLES[index]} slot.')
        if len(row.variant) > 127 or not row.variant.isascii() or any(ord(c) < 32 for c in row.variant):
            raise ValueError('Use a player variant name of at most 127 printable ASCII characters.')
        result.append(replace(row, references=paths))
    return Settings(desired.enabled, tuple(result))


def check_tags(document, before, after, info_count):
    previous = {path for row in before.rows for path in row.references if path}
    checked = set()
    for row in after.rows:
        if not -1 <= row.player_info < info_count or after.enabled and row.player_info < 0:
            raise ValueError('Choose a player information slot from the project globals.')
        for path, (_, _, groups) in zip(row.references, REFERENCES, strict=True):
            if not path or path in previous or path in checked:
                continue
            source = document.tags_root / path
            if not source.is_file():
                raise ValueError(f'Missing player representation tag {path}.')
            tag = document.api.TagFile.read(source)
            group = tag.group_tag
            group = group if isinstance(group, str) else document.api.format_group_tag(group)
            if group != groups[source.suffix.casefold()]:
                raise ValueError(f'{path} contains a different tag group.')
            checked.add(path)


def stage(document, previous, desired):
    if desired is None or desired == previous:
        return
    if read(document) != previous:
        raise ValueError('Player representations changed on disk. Reload Halo Mission Editing.')
    _, info_count = defaults(document.tags_root)
    check_tags(document, previous, desired, info_count)
    root = document.tag.root()
    flags = root.field('flags')
    if previous.enabled != desired.enabled:
        flags.set_flag(flag_name(flags), desired.enabled)
    entries = document.block(root, BLOCK)
    for index in reversed(range(len(desired.rows), len(entries))):
        entries.delete(index)
    for index, data in enumerate(desired.rows):
        if index < len(previous.rows) and data == previous.rows[index]:
            continue
        row = entries[index if index < len(entries) else entries.add()]
        row.field('flags').set_flag('can use health packs', data.health_packs)
        row.field('third person variant').set(data.variant)
        row.field('player information').set(data.player_info)
        for path, (field, _, groups) in zip(data.references, REFERENCES, strict=True):
            raw = row.field(field)
            if not path:
                if raw.value:
                    raw.set(None)
                continue
            relative = PureWindowsPath(path)
            group = document.api.parse_group_tag(groups[relative.suffix])
            raw.set((group, str(relative.with_suffix(''))))
