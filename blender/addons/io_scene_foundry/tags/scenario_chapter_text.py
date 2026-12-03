"""Localized chapter text and scenario-owned copies of Unicode string lists."""
from base64 import b64decode, b64encode
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path, PureWindowsPath
import re
import struct
from uuid import uuid4

from .backend import TagDocument, read_only_tags
from .scenario_save_history import read_bytes


EXTENSION = '.multilingual_unicode_string_list'
LANGUAGES = ('English', 'Japanese', 'German', 'French', 'Spanish', 'Mexican Spanish', 'Italian', 'Korean',
             'Traditional Chinese', 'Simplified Chinese', 'Portuguese', 'Polish')
OFFSETS = tuple(language.casefold() + ' offset' for language in LANGUAGES)
ROW = struct.Struct('<I12i')
MAX_BYTES = 16 * 1024 * 1024
MAX_ROWS = 65536


@dataclass(frozen=True)
class Contents:
    rows: tuple[tuple[str, tuple[int, ...]], ...]
    pool: bytes

    def text(self, offset):
        end = self.pool.find(b'\0', offset) if 0 <= offset < len(self.pool) else -1
        return self.pool[offset:end].decode('utf-8', errors='replace') if end >= 0 else None

    def for_language(self, language):
        return tuple((name, self.text(offsets[language])) for name, offsets in self.rows if name)


@dataclass(frozen=True)
class Snapshot:
    stamp: str
    contents: Contents

    def encode(self):
        return json.dumps((self.stamp, self.contents.rows, b64encode(self.contents.pool).decode('ascii')))

    @classmethod
    def decode(cls, encoded):
        stamp, rows, pool = json.loads(encoded)
        return cls(stamp, Contents(tuple((name, tuple(offsets)) for name, offsets in rows), b64decode(pool)))


@dataclass(frozen=True)
class Edit:
    baseline: Snapshot
    changes: tuple[tuple[str, int, str | None], ...]


@dataclass(frozen=True)
class Saved:
    path: Path
    stamp: str
    data: bytes
    snapshot: Snapshot


def relative_text(path):
    if not path:
        return ''
    candidate = PureWindowsPath(path)
    if (candidate.drive or candidate.root or '..' in candidate.parts or candidate.suffix.casefold() != EXTENSION
            or any(c in path for c in '\0\r\n<>:"|?*')):
        raise ValueError('Choose a multilingual Unicode string list inside the project tags folder.')
    return candidate.as_posix().casefold()


def private_path(scenario, root, relative, *, purpose='chapter'):
    """Recognize only local string lists owned by this scenario and editor."""
    if not relative:
        return None
    root = Path(root).resolve()
    scenario = Path(scenario).resolve()
    path = root / relative_text(relative)
    expected = re.escape(f'{scenario.stem.casefold()}_{purpose}_') + r'[0-9a-f]{8}' + re.escape(EXTENSION)
    if (path.parent == scenario.parent and re.fullmatch(expected, path.name.casefold())
            and scenario.is_relative_to(root) and path.resolve() == path):
        return path


def parsed(tag):
    root = tag.root()
    if root.field('string data utf8') is None or root.field('string references') is None:
        raise ValueError('The chapter text tag is not a multilingual Unicode string list.')
    rows = root.field('string references').as_block()
    pool = root.field('string data utf8').value
    if len(rows) > MAX_ROWS or len(pool) > MAX_BYTES:
        raise ValueError('The chapter text exceeds Reach’s supported editing size.')
    result = []
    for row in rows:
        if len(row.raw) != ROW.size or any(row.field(field) is None for field in OFFSETS):
            raise ValueError('This chapter text uses a different language layout.')
        result.append((row.field('string id').value or '', tuple(row.field(field).value for field in OFFSETS)))
    return Contents(tuple(result), pool)


def read(root, relative):
    root = Path(root).resolve()
    path = (root / relative_text(relative)).resolve()
    if path.suffix.casefold() != EXTENSION:
        raise ValueError('Choose a multilingual Unicode string list.')
    raw = read_bytes(path)
    # Shared resources can be read through junctions. Writes always go through
    # private_path, which requires an exact local path next to the scenario.
    with read_only_tags(), TagDocument(path, tags_root=root if path.is_relative_to(root) else path.parent,
                                       game='reach', must_exist=True) as doc:
        return Snapshot(sha256(raw).hexdigest(), parsed(doc.api.TagFile.read_from_bytes(raw)))


def copy(scenario, root, relative):
    root, scenario = Path(root).resolve(), Path(scenario).resolve()
    if not scenario.is_relative_to(root):
        raise ValueError('Use a local scenario to create its editable chapter text.')
    source = root / relative_text(relative)
    raw = source.read_bytes()
    candidate = scenario.with_name(f'{scenario.stem}_chapter_{uuid4().hex[:8]}{EXTENSION}')
    relative_copy = relative_text(candidate.relative_to(root).as_posix())
    path = private_path(scenario, root, relative_copy)
    if path is None:
        raise ValueError('The chapter copy must be a local tag beside the scenario.')
    stem = path.relative_to(root).with_suffix('').as_posix()
    if not stem.isascii() or len(stem) >= 256:
        raise ValueError('Reach chapter tag names must use ASCII and be shorter than 256 bytes.')
    snapshot = read(root, relative)
    if sha256(raw).hexdigest() != snapshot.stamp:
        raise ValueError('The chapter text changed while copying it. Try again.')
    created = False
    try:
        with path.open('xb') as file:
            created = True
            file.write(raw)
    except BaseException:
        if created:
            path.unlink(missing_ok=True)
        raise
    return relative_copy, snapshot


def project(edit):
    """Keep every unedited offset and byte, including shared text offsets."""
    original = edit.baseline.contents
    if not edit.changes:
        return original
    rows = [(name, list(offsets)) for name, offsets in original.rows]
    by_name = {name: index for index, (name, _) in reversed(tuple(enumerate(rows)))}
    blob = bytearray(original.pool)
    changes = set()
    for name, language, text in edit.changes:
        key = name, language
        if (not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_-]{0,126}', name) or not 0 <= language < len(LANGUAGES)
                or key in changes or (text is not None and '\0' in text)):
            raise ValueError('Choose a valid string ID, one language and text without null characters.')
        changes.add(key)
        if name not in by_name:
            if text is None:
                continue
            by_name[name] = len(rows)
            rows.append((name, [-1] * len(LANGUAGES)))
        _, offsets = rows[by_name[name]]
        old = offsets[language]
        if text is None:
            offsets[language] = -1
        elif original.text(old) != text:
            offsets[language] = len(blob)
            blob.extend(text.encode('utf-8') + b'\0')
    if len(rows) > MAX_ROWS or len(blob) > MAX_BYTES:
        raise ValueError('The translated chapter text exceeds the tag’s supported size.')
    return Contents(tuple((name, tuple(offsets)) for name, offsets in rows), bytes(blob))


def write_contents(tag, before, after):
    """Retain unchanged string slots and all data outside the translation table."""
    tag.root().field('string data utf8').set(after.pool)
    rows = tag.root().field('string references').as_block()
    for i, (name, offsets) in enumerate(after.rows):
        if i == len(rows):
            row = rows[rows.add()]
            row.field('string id').set(name)
            previous = (None,) * len(LANGUAGES)
        else:
            row = rows[i]
            previous = before.rows[i][1]
        for field, old, new in zip(OFFSETS, previous, offsets):
            if old != new:
                row.field(field).set(new)


def stage(scenario, root, relative, edit):
    if edit is None or not edit.changes:
        return None
    path = private_path(scenario, root, relative)
    if path is None:
        raise ValueError('Make an editable copy of the chapter text for this scenario before saving translations.')
    raw = read_bytes(path)
    stamp = sha256(raw).hexdigest()
    if stamp != edit.baseline.stamp:
        raise ValueError('Chapter text changed on disk. Reload the Titles editor before saving translations.')
    with read_only_tags(), TagDocument(path, tags_root=root, game='reach', must_exist=True) as document:
        tag = document.api.TagFile.read_from_bytes(raw)
        before = parsed(tag)
        if before != edit.baseline.contents:
            raise ValueError('The chapter translation baseline no longer matches its tag.')
        after = project(edit)
        if after == before:
            return None
        write_contents(tag, before, after)
        data = tag.write_to_bytes()
    return Saved(path, stamp, data, Snapshot(sha256(data).hexdigest(), after))
