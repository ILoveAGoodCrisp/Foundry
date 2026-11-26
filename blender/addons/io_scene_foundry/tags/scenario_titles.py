"""Reach cutscene title rows and their localized chapter text reference."""
from collections import Counter
from dataclasses import astuple, dataclass, replace
import json
import re
import struct

from .backend import read_only_tags
from .scenario import ScenarioDocument
from .scenario_ai import block, value
from .scenario_chapter_text import Edit as ChapterEdit, EXTENSION, read as read_chapter, relative_text
from .scenario_markers import enum_options
from .scenario_mission import remap
from .scenario_mission_signatures import POSITIONS
from .scenario_navigation import f32
from .scenario_script_point_sources import stage_renames


BLOCK = 'cutscene titles'
TEXT = 'chapter title text'
LIMIT = 128
HS_TYPE = 16
FORMATS = ('justification', 'vertical justification', 'font')
TIMES = ('fade in time [seconds]', 'up time [seconds]', 'fade out time [seconds]')
STYLING = struct.Struct('<4f3h2x2I3f')


@dataclass(frozen=True)
class Title:
    uid: str
    name: str
    x: tuple[float, float] = (0., 1.)
    y: tuple[float, float] = (0., 1.)
    align: int = 2
    vertical: int = 2
    font: int = 4
    text_color: int = 0xffffff
    shadow: int = 0
    timing: tuple[float, float, float] = (0.25, 3., 0.25)


@dataclass(frozen=True)
class Catalog:
    titles: tuple[Title, ...]
    text: str

    def encode(self):
        return json.dumps(astuple(self))

    @classmethod
    def decode(cls, data):
        rows, text = json.loads(data)
        return cls(tuple(Title(uid, name, tuple(x), tuple(y), a, v, f, c, s, tuple(t))
                         for uid, name, x, y, a, v, f, c, s, t in rows), text)


@dataclass(frozen=True)
class Edit:
    before: Catalog
    after: Catalog
    chapter: ChapterEdit | None = None


def unpack(uid, name, raw):
    x1, x2, y1, y2, align, vertical, font, text, shadow, *timing = STYLING.unpack_from(raw, 4)
    return Title(uid, name, (x1, x2), (y1, y2), align, vertical, font, text, shadow, tuple(timing))


def pack(title, sid, old):
    return (struct.pack('<I4f3h', sid, *title.x, *title.y, title.align, title.vertical, title.font)
            + old[26:28] + struct.pack('<2I3f', title.text_color, title.shadow, *title.timing))


def catalog(document, identities=()):
    root = document.tag.root()
    reference = document.reference(root, TEXT)
    text = reference.RelativePathWithExtension.replace('\\', '/').casefold() if reference else ''
    titles = tuple(unpack(identities[i].uid if i < len(identities) else f'title:{i}', value(row, 'name') or '', row.raw)
                   for i, row in enumerate(block(root, BLOCK)))
    return Catalog(titles, text)


def read(path, root):
    with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as doc:
        return catalog(doc)


def localized(root, path):
    if not path:
        return ()
    return tuple((name, text or '') for name, text in read_chapter(root, path).contents.for_language(0))


def values(catalog):
    return replace(catalog, titles=tuple(replace(row, uid='') for row in catalog.titles))


def validate(before, after):
    rows = after.titles
    if len(rows) > LIMIT or len({row.uid for row in rows if row.uid}) != len(rows):
        raise ValueError('Cutscene titles require unique identities and support up to 128 rows.')
    original = {r.uid: r for r in before.titles}
    old_names = Counter(row.name.casefold() for row in before.titles)
    names = Counter(row.name.casefold() for row in rows)
    counts = tuple(len(enum_options('reach', BLOCK, field)) for field in FORMATS)
    for row in rows:
        old = original.get(row.uid)
        if old == row:
            continue
        if old is None or row.name != old.name:
            if not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_-]{0,126}', row.name):
                raise ValueError('A title needs an ASCII string ID of up to 127 letters, digits, underscores or hyphens.')
            name = row.name.casefold()
            if names[name] > max(1, old_names[name]):
                raise ValueError('Each new cutscene title needs a different string ID.')
        for bounds, previous in ((row.x, old and old.x), (row.y, old and old.y)):
            if bounds != previous and (len(bounds) != 2 or f32(bounds[0]) > f32(bounds[1])):
                raise ValueError(f'{row.name}: enter the lower screen bound before the upper bound.')
        for option, previous, limit in zip((row.align, row.vertical, row.font),
                                            (old.align, old.vertical, old.font) if old else (None,) * 3, counts):
            if option != previous and not 0 <= option < limit:
                raise ValueError(f'{row.name}: choose a supported font and alignment.')
        if any(not 0 <= v <= 0xffffffff for v in (row.text_color, row.shadow)):
            raise ValueError(f'{row.name}: invalid title color.')
        if row.timing != (old and old.timing) and (len(row.timing) != 3 or any(f32(x) < 0 for x in row.timing)):
            raise ValueError(f'{row.name}: title durations must be finite and nonnegative.')
    relative_text(after.text)


def mapping(before, after):
    slots = {r.uid: i for i, r in enumerate(after)}
    return {i: slots.get(row.uid) for i, row in enumerate(before)}


def source_changes(document, before, after):
    by_id = {row.uid: row.name for row in after}
    renames = {row.name.casefold(): by_id.get(row.uid) for row in before if row.name and by_id.get(row.uid) != row.name}
    if renames:
        stage_renames(document, renames, reference_type='cutscene_title', positions=POSITIONS['cutscene_title'])


def compiled_changes(document, slots):
    if not any(i != j for i, j in slots.items()):
        return ()
    root = document.tag.root()
    changes = []
    for row in block(root, 'hs syntax datums'):
        flags = value(row, 'flags')
        # Stored indirect nodes address parameters/globals, not title rows.
        # Their typed initializers and call arguments are literal nodes below.
        if value(row, 'type') != HS_TYPE or not flags & 1 or flags & (4 | 16):
            continue
        data = value(row, 'data') & 0xffffffff
        new = remap(data, slots, 'a removed cutscene title')
        if new != data:
            changes.append((row.field('data'), new if new < 0x80000000 else new - 0x100000000))
    return tuple(changes)


def style(row, title, old=None):
    if old is None or title.name != old.name:
        row.field('name').set(title.name)
    for field, new, previous in (('text bounds X', title.x, old and old.x), ('text bounds Y', title.y, old and old.y)):
        if new != previous:
            target = row.field(field)
            target.set(type(target.value)(*new))
    for field, option, previous in zip(FORMATS, (title.align, title.vertical, title.font),
                                       (old.align, old.vertical, old.font) if old else (None,) * 3):
        if option != previous:
            row.field(field).set(option)
    for field, color, previous in (('text color', title.text_color, old and old.text_color), ('shadow color', title.shadow, old and old.shadow)):
        if color != previous:
            target = row.field(field)
            target.set(type(target.value)(color))
    for field, seconds, previous in zip(TIMES, title.timing, old.timing if old else (None,) * 3):
        if seconds != previous:
            row.field(field).set(seconds)


def stage(document, edit):
    if edit is None:
        return None
    before, after = edit.before, edit.after
    current = catalog(document, before.titles)
    if current != before:
        raise ValueError('Cutscene titles changed on disk. Reload their draft before saving.')
    if before == after:
        return current
    validate(before, after)
    chapter = relative_text(after.text)
    if chapter != before.text and chapter:
        localized(document.tags_root, chapter)
    slots = mapping(before.titles, after.titles)
    changes = compiled_changes(document, slots)
    source_changes(document, before.titles, after.titles)
    rows = block(document.tag.root(), BLOCK)
    snapshots = {r.uid: (rows.snapshot(i), r) for i, r in enumerate(before.titles)}
    rows.clear()
    for title in after.titles:
        if title.uid in snapshots:
            snapshot, old = snapshots[title.uid]
            index = rows.paste(len(rows), snapshot)
        else:
            index, old = rows.add(), None
        if old != title:
            style(rows[index], title, old)
    if chapter != before.text:
        document.set_reference(document.tag.root(), TEXT, chapter or None)
    for field, value in changes:
        field.set(value)
    return catalog(document, after.titles)
