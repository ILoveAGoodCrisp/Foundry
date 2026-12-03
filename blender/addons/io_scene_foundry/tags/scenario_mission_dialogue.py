"""Reach scenario mission dialogue references and compiled line validation."""
from collections import Counter
from dataclasses import dataclass
import json
from pathlib import Path, PureWindowsPath

from .backend import read_only_tags
from .scenario import ScenarioDocument
from .scenario_ai import block, value


BLOCK = 'mission dialogue'
EXTENSION = '.ai_mission_dialogue'
GROUP = 0x6d646c67
AI_LINE = 24


@dataclass(frozen=True)
class Reference:
    present: bool
    path: str = ''

    def encode(self):
        return json.dumps((self.present, self.path))

    @classmethod
    def decode(cls, encoded):
        return cls(*json.loads(encoded))


@dataclass(frozen=True)
class Edit:
    before: Reference
    after: Reference


def relative(path):
    if not path:
        return ''
    name = PureWindowsPath(path)
    stem = str(name.with_suffix(''))
    if (name.drive or name.root or '..' in name.parts or name.suffix.casefold() != EXTENSION
            or any(c in path for c in '\0\r\n<>:"|?*') or not stem.isascii() or len(stem) >= 256):
        raise ValueError('Choose an AI mission dialogue tag inside the project tags folder.')
    return name.as_posix().lower()


def catalog(document):
    rows = block(document.tag.root(), BLOCK)
    if len(rows) > 1:
        raise ValueError('Reach supports one mission dialogue reference.')
    ref = document.reference(rows[0], BLOCK) if len(rows) else None
    if ref and ref.Extension.casefold() != EXTENSION[1:]:
        raise ValueError('The scenario mission dialogue reference has the wrong tag type.')
    return Reference(bool(len(rows)), relative(ref.RelativePathWithExtension) if ref else '')


def read(path, root):
    with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as doc:
        return catalog(doc)


def lines(root, path, *, verify_sounds=False):
    path = relative(path)
    if not path:
        return ()
    import blam_tags
    # Existing tags may live under a project junction. Open the validated
    # relative name for reading, as Sapien does when resolving dependencies.
    try:
        tag = blam_tags.TagFile.read(Path(root)/path)
    except (OSError, RuntimeError, ValueError, getattr(blam_tags, 'BlamTagsError', RuntimeError)) as exc:
        raise ValueError(f'Cannot read the mission dialogue tag {path}: {exc}') from exc
    group = tag.group_tag
    if (group if isinstance(group, str) else blam_tags.format_group_tag(group)) != 'mdlg':
        raise ValueError('The selected file is not an AI mission dialogue tag.')
    rows = block(tag.root(), 'lines')
    result = tuple(value(row, 'name') for row in rows)
    if len(result) > 32767 or any(not name for name in result) or len(set(result)) != len(result):
        raise ValueError('Mission dialogue line names must be nonempty and unique.')
    if verify_sounds:
        for row in rows:
            for variant in block(row, 'variants'):
                ref = variant.field('sound').value
                if ref and ref[1]:
                    sound = PureWindowsPath(ref[1]+'.sound')
                    if sound.drive or sound.root or '..' in sound.parts or not (Path(root)/sound).is_file():
                        raise ValueError(f'Missing mission dialogue sound: {sound}')
    return result


def line_names_preserved(needed, desired):
    missing = set(needed)-set(desired)
    if missing:
        name = min(missing)
        raise ValueError(f'Compiled scripts still use mission dialogue line {name}. Choose a tag that includes it or update and compile the scripts separately.')


def dialogue_actions(performance):
    for i, line in enumerate(block(performance, 'Lines')):
        for j, action in enumerate(block(line, 'Dialog lines')):
            if name := value(action, 'dialog'):
                yield i, j, name


def performance_lines(performance):
    return tuple(name for _, _, name in dialogue_actions(performance))


def performance_uses(document):
    return Counter(name for row in block(document.tag.root(), 'thespian') for name in performance_lines(row))


class MissingPerformanceLine(ValueError):
    pass


def require_performance_lines(needed, available):
    missing = set(needed).difference(available)
    if missing:
        raise MissingPerformanceLine(f'Performance dialogue line "{min(missing)}" is missing from the mission dialogue tag. '
                                     'Choose a bank containing the line or change the performance dialogue action.')


def validate(document, edit, current=None, *, uses=None, added=()):
    if catalog(document) != edit.before:
        raise ValueError('Mission dialogue changed on disk. Reload the Mission Editing workspace.')
    if edit.after.path != relative(edit.after.path) or (edit.after.path and not edit.after.present):
        raise ValueError('Invalid mission dialogue reference.')
    names = lines(document.tags_root, edit.after.path, verify_sounds=True) if edit.after.path else ()
    existing = set(current if current is not None else lines(document.tags_root, edit.before.path))
    require_performance_lines(added, names)
    removed = existing.difference(names)
    if not removed:
        return names
    # AI line literals store string IDs. The tag's source string supplies
    # the stable name when available. With a stripped/unresolved literal,
    # conservatively retain the previous bank's names.
    root = document.tag.root()
    strings = value(root, 'script string data')
    needed = set()
    for row in block(root, 'hs syntax datums'):
        flags = value(row, 'flags')
        if value(row, 'type') != AI_LINE or not flags & 1 or flags & 20 or value(row, 'data') in (0, -1):
            continue
        offset = value(row, 'source_offset')
        name = ''
        if 0 <= offset < len(strings):
            name = strings[offset:offset+256].split(b'\0', 1)[0].decode('ascii', errors='replace').strip('"')
        if name not in existing:
            needed = existing
            break
        needed.add(name)
    line_names_preserved(needed, names)
    used = performance_uses(document) if uses is None else uses
    require_performance_lines(removed.intersection(used), names)
    return names


def stage(document, edit, *, previous_uses=None):
    uses = performance_uses(document) if previous_uses is not None else None
    added = uses - previous_uses if uses is not None else ()
    if edit is None or edit.before == edit.after:
        if added:
            require_performance_lines(added, lines(document.tags_root, catalog(document).path))
        return None
    validate(document, edit, uses=uses, added=added)
    rows = block(document.tag.root(), BLOCK)
    if edit.after.present:
        row = rows[0] if len(rows) else rows[rows.add()]
        document.set_reference(row, BLOCK, edit.after.path or None)
    else:
        rows.clear()
    return edit.after
