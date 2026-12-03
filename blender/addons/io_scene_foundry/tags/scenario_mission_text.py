"""Reach campaign objective strings used by the player's mission objectives display."""
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path, PureWindowsPath
from uuid import uuid4

from . import scenario_chapter_text as strings
from .backend import read_only_tags
from .scenario import ScenarioDocument
from .scenario_save_history import read_bytes


EMPTY = strings.Snapshot('', strings.Contents((), b''))


@dataclass(frozen=True)
class Edit:
    original: str
    reference: str
    creating: bool
    copy_from: str
    translations: strings.Edit | None


@dataclass(frozen=True)
class Saved:
    reference: str
    snapshot: strings.Snapshot | None
    file: tuple | None = None


def reference(document):
    ref = document.reference(document.tag.root(), 'objectives')
    return strings.relative_text(ref.RelativePathWithExtension) if ref else ''


def read(scenario, root):
    with read_only_tags(), ScenarioDocument(scenario, tags_root=root, game='reach', must_exist=True) as doc:
        return reference(doc)


def owned(scenario, root, relative):
    return strings.private_path(scenario, root, relative, purpose='objectives')


def new_reference(scenario, root):
    scenario, root = Path(scenario).resolve(), Path(root).resolve()
    path = scenario.with_name(f'{scenario.stem}_objectives_{uuid4().hex[:8]}{strings.EXTENSION}')
    relative = strings.relative_text(path.relative_to(root).as_posix())
    stem = PureWindowsPath(relative).with_suffix('').as_posix()
    if not stem.isascii() or len(stem) >= 256 or owned(scenario, root, relative) != path:
        raise ValueError('Choose a local scenario with a tag path shorter than 256 ASCII characters.')
    return relative


def contents(root, relative):
    from blam_tags import BlamTagsError, TagFile
    path = Path(root) / strings.relative_text(relative)
    try:
        data = read_bytes(path)
        tag = TagFile.read_from_bytes(data)
        if tag.group_tag != 'unic':
            raise ValueError('Choose a multilingual Unicode string list for the mission objectives.')
        return tag, data, strings.Snapshot(sha256(data).hexdigest(), strings.parsed(tag))
    except (BlamTagsError, OSError) as exc:
        raise ValueError(f'Cannot read the mission objective text tag {relative}.') from exc


def stage(document, edit):
    if edit is None:
        return None
    root = document.tags_root
    if reference(document) != edit.original:
        raise ValueError('The scenario’s mission objective text reference changed. Reload Mission Editing.')
    target = strings.relative_text(edit.reference)
    destination = owned(document.system_path, root, target)
    writing = edit.creating or edit.translations is not None and bool(edit.translations.changes)
    if writing and destination is None:
        raise ValueError('Make a scenario-owned copy before saving objective translations.')
    if writing and edit.translations is None:
        raise ValueError('Reload the mission objective text before saving this list.')
    record = None
    snapshot = None
    if target:
        if edit.creating and not edit.copy_from:
            tag = document.api.TagFile.new(document.definitions / document.definitions_profile / (strings.EXTENSION[1:] + '.json'))
            raw, snapshot = None, EMPTY
        else:
            tag, raw, snapshot = contents(root, edit.copy_from if edit.creating else target)
        if edit.translations and snapshot != edit.translations.baseline:
            raise ValueError('The objective string list changed on disk. Reload Mission Editing before saving.')
        if writing:
            # A title or another scenario field can be reassigned to a previously private list.
            for name in ('chapter title text', 'custom object names', 'subtitles'):
                other = document.reference(document.tag.root(), name)
                if other and strings.relative_text(other.RelativePathWithExtension) == target:
                    raise ValueError(f'The {name} field also uses this list. Make another copy for mission objectives.')
            if edit.creating:
                try:
                    read_bytes(destination)
                except FileNotFoundError:
                    pass
                else:
                    raise ValueError('The new objective string-list path already exists. Choose a fresh copy.')
            after = strings.project(edit.translations)
            if after != snapshot.contents:
                strings.write_contents(tag, snapshot.contents, after)
                raw = tag.write_to_bytes()
            elif raw is None:
                raw = tag.write_to_bytes()
            record = (destination, raw, None if edit.creating else snapshot.stamp)
            snapshot = strings.Snapshot(sha256(raw).hexdigest(), after)
    if target != edit.original:
        document.tag.root().field('objectives').set((document.api.parse_group_tag('unic'),
            str(PureWindowsPath(target).with_suffix(''))) if target else None)
    return Saved(target, snapshot, record)
