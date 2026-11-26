"""Reach's named cinematic lighting palette and its script references."""
from dataclasses import dataclass
from pathlib import PureWindowsPath
import re

from . import scenario_mission, scenario_script_point_sources
from .backend import read_only_tags
from .scenario import ScenarioDocument
from .scenario_airprobes import LIGHTING, LIGHTING_GROUP


BLOCK = 'cinematic lighting palette'
REFERENCE = 'cinematic_lighting_tag'
LIMIT = 128
HS_TYPE = 'cinematic_lightprobe'
TYPE_ID = 85
OPERANDS = {'cinematic_light_object': {4: (2,)}}


@dataclass(frozen=True)
class Light:
    name: str
    path: str


@dataclass(frozen=True)
class Edit:
    before: tuple[Light, ...]
    after: tuple[Light, ...]


def read(document):
    return tuple(Light(str(row.field('name').value or ''),
                       PureWindowsPath(ref.RelativePathWithExtension).as_posix().casefold() if ref else '')
                 for row in document.block(document.tag.root(), BLOCK)
                 for ref in (document.reference(row, REFERENCE),))


def catalog(path, root):
    with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as document:
        return read(document)


def tag_path(value):
    path = PureWindowsPath(value)
    stem = str(path.with_suffix('')) if path.suffix else ''
    if (path.anchor or '..' in path.parts or path.suffix.casefold() != LIGHTING
            or not stem.isascii() or len(stem) >= 256 or any(c in value for c in '\0\r\n<>:"|?*')):
        raise ValueError(f'Choose a {LIGHTING} tag inside the project tags folder.')
    return path.as_posix().casefold()


def validate(edit):
    if edit.before == edit.after:
        return edit.after
    if len(edit.after) > LIMIT:
        raise ValueError(f'Reach supports at most {LIMIT} cinematic lighting entries.')
    names = set()
    for light in edit.after:
        key = light.name.casefold()
        if not re.fullmatch(r'[A-Za-z0-9_!.:+-]{1,127}', light.name):
            raise ValueError('Enter a HaloScript name for each cinematic lighting entry.')
        if key in names:
            raise ValueError(f'Cinematic lighting name {light.name!r} is already in use.')
        names.add(key)
    before_names = {row.name.casefold() for row in edit.before}
    if len(before_names) != len(edit.before):
        raise ValueError('The saved cinematic lighting list contains duplicate names. Resolve them before changing the list.')
    existing = set(edit.before)
    return tuple(light if light in existing else Light(light.name, tag_path(light.path)) for light in edit.after)


def slot_mapping(before, after):
    by_name = {row.name.casefold(): i for i, row in enumerate(after)}
    return {i: by_name.get(row.name.casefold()) for i, row in enumerate(before)}


def check_tags(document, before, after):
    paths = {row.path for row in after} - {row.path for row in before}
    for name in sorted(paths):
        path = document.tags_root / tag_path(name)
        if not path.is_file():
            raise ValueError(f'Missing cinematic lighting tag {name}.')
        tag = document.api.TagFile.read(path)
        group = tag.group_tag
        if (group if isinstance(group, str) else document.api.format_group_tag(group)) != 'nclt':
            raise ValueError(f'{name} is not a Reach cinematic lighting tag.')


def check_sources(document, before, after):
    new = {row.name.casefold(): row.name for row in after}
    renames = {row.name.casefold(): new.get(row.name.casefold()) for row in before
               if new.get(row.name.casefold()) != row.name}
    scenario_script_point_sources.stage_renames(document, renames, reference_type=HS_TYPE, positions=OPERANDS)


def stage(document, edit):
    if edit is None or edit.before == edit.after:
        return None
    if read(document) != edit.before:
        raise ValueError('Cinematic lighting changed on disk. Reload Halo Mission Editing before saving.')
    desired = validate(edit)
    check_tags(document, edit.before, desired)
    slots = slot_mapping(edit.before, desired)
    updates = scenario_mission.script_index_updates(document, {HS_TYPE: slots},
        {HS_TYPE: tuple(row.name for row in edit.before)}, types={HS_TYPE: TYPE_ID}, hs_types={HS_TYPE: HS_TYPE})
    check_sources(document, edit.before, desired)
    rows = document.block(document.tag.root(), BLOCK)
    rows.clear()
    group = document.api.parse_group_tag('nclt')
    for light in desired:
        row = rows[rows.add()]
        row.field('name').set(light.name)
        if light.path:
            row.field(REFERENCE).set((group, str(PureWindowsPath(light.path).with_suffix(''))))
    for field, operand in updates:
        field.set(operand)
    return read(document)
