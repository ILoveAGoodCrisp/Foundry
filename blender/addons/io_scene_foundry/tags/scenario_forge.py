"""Reach scenario-local Forge categories, entries and object variants."""
from dataclasses import dataclass, replace
from math import isfinite
from pathlib import PureWindowsPath
import struct

from .scenario_objects import object_types
from .scenario_requisition_palette import groups, reference_path
from .scenario_save_history import read_bytes


ORIGIN = 'sandbox origin point'
BUDGET = 'sandbox budget'
BLOCK = 'map variant palettes'
COMPATIBILITY = 'map variant palettes compatibility'
VERSION = 'minimum thorage version'
LIMITS = (16, 256, 32)
METADATA = struct.Struct('<4f')
CRC_ROW = struct.Struct('<Ii8x32s')
CRC_LIMIT = 32
MASK = 0xffffffff
EXTENSIONS = tuple(sorted({spec[2] for spec in object_types('reach')} | {'object', 'unit'}))


@dataclass(frozen=True)
class Variant:
    display: str = ''
    path: str = ''
    model: str = ''


@dataclass(frozen=True)
class Entry:
    name: str = ''
    maximum: int = 0
    price: int = 0
    version: int = 0
    variants: tuple[Variant, ...] = ()


@dataclass(frozen=True)
class Palette:
    name: str = ''
    flags: int = 0
    version: int = 0
    entries: tuple[Entry, ...] = ()


@dataclass(frozen=True)
class Forge:
    origin: tuple[float, float, float] = (0., 0., 0.)
    budget: float = 0.
    palettes: tuple[Palette, ...] = ()
    compatibility: tuple[tuple[bytes, ...], ...] | None = ()


def encode(forge):
    if forge is None:
        return None
    return (forge.origin, forge.budget, [(p.name, p.flags, p.version, [
        (e.name, e.maximum, e.price, e.version, [(v.display, v.path, v.model) for v in e.variants]) for e in p.entries
    ]) for p in forge.palettes], None if forge.compatibility is None else
        [[row.hex() for row in records] for records in forge.compatibility])


def decode(data):
    if data is None:
        return None
    origin, budget, palettes, *extra = data
    records = extra[0] if extra else None
    return Forge(tuple(origin), budget, tuple(Palette(name, flags, version, tuple(
        Entry(n, maximum, price, requirement, tuple(Variant(*v) for v in variants))
        for n, maximum, price, requirement, variants in entries)) for name, flags, version, entries in palettes),
        None if records is None else tuple(tuple(bytes.fromhex(raw) for raw in group) for group in records))


def read_variant(document, row):
    ref = document.reference(row, 'object')
    path = ref.RelativePathWithExtension.replace('\\', '/').casefold() if ref else ''
    return Variant(row.field('display name').value or '', path, row.field('variant name').value or '')


def read(document):
    root = document.tag.root()
    palettes = []
    for row in document.block(root, BLOCK):
        entries = []
        for entry in document.block(row, 'entries'):
            version = entry.field(VERSION)
            entries.append(Entry(entry.field('name').value or '', document.value(entry, 'maximum allowed'),
                                 document.value(entry, 'price per instance'), version.value if version is not None else 0,
                                 tuple(read_variant(document, v) for v in entry.field('variants').as_block())))
        version = row.field(VERSION)
        palettes.append(Palette(row.field('name').value or '', row.raw[4],
                                version.value if version is not None else 0, tuple(entries)))
    compatibility = None
    if root.field(COMPATIBILITY) is not None:
        compatibility = tuple(tuple(record.raw for record in row.field('crcs').as_block())
                              for row in document.block(root, COMPATIBILITY))
    return Forge(tuple(root.field(ORIGIN).value.to_array()), root.field(BUDGET).value, tuple(palettes), compatibility)


def paths(forge):
    return {v.path for p in forge.palettes for e in p.entries for v in e.variants if v.path}


def quota_slots(palettes):
    return tuple(tuple((variant.path, variant.model) for variant in entry.variants)
                 for palette in palettes for entry in palette.entries)


def palette_crc(palettes):
    """Match Reach's native palette check, which hashes the nested row counts."""
    def layout_counts():
        yield len(palettes)
        for palette in palettes:
            yield len(palette.entries)
            yield from (len(entry.variants) for entry in palette.entries)

    def mix(value, other, rotation):
        rotated = ((other << rotation) | (other >> (32 - rotation))) & MASK
        return ((value ^ other) - rotated) & MASK

    crc = MASK
    for count in layout_counts():
        b = c = (0xdeadbef3 + crc) & MASK
        a = (b + count) & MASK
        c = mix(c, b, 14)
        a = mix(a, c, 11)
        b = mix(b, a, 25)
        c = mix(c, b, 16)
        a = mix(a, c, 4)
        b = mix(b, a, 14)
        crc = mix(c, b, 24)
    return crc


def compatibility_for(before, palettes):
    existing = before.compatibility
    if existing is None:
        raise ValueError('Reload the workspace to read the saved Forge compatibility records.')
    if before.palettes == palettes:
        return existing
    previous = quota_slots(before.palettes)
    desired = quota_slots(palettes)
    if len(desired) < len(previous) or any(
            len(new) < len(old) or any(pair[0] and pair != next_pair for pair, next_pair in zip(old, new))
            for old, new in zip(previous, desired)):
        raise ValueError('Existing Forge variants use these palette slots. Keep existing entries and bindings in place, and append new ones.')
    if not previous:
        return existing
    old_crc, new_crc = palette_crc(before.palettes), palette_crc(palettes)
    if old_crc == new_crc:
        if len(previous) != len(desired):
            raise ValueError('These Forge layouts share a checksum but have different quota counts.')
        return existing
    rows = existing[0] if existing else ()
    counts = {(crc, count) for crc, count, _ in map(CRC_ROW.unpack, rows)}
    if len(existing) > 1 or len(rows) > CRC_LIMIT:
        raise ValueError('The existing Forge compatibility table needs repair before it can be extended.')
    for crc, quota_count in ((old_crc, len(previous)), (new_crc, len(desired))):
        if any(saved_crc == crc and count != quota_count for saved_crc, count in counts):
            raise ValueError('A saved Forge checksum already belongs to a different quota count.')
    if (old_crc, len(previous)) in counts:
        return existing
    if len(rows) == CRC_LIMIT:
        raise ValueError('Reach’s Forge compatibility table is full.')
    return ((*rows, CRC_ROW.pack(old_crc, len(previous), b'Foundry previous palette')),)


def validate_reference(document, path):
    path = reference_path(path)
    ext = PureWindowsPath(path).suffix[1:]
    if ext not in EXTENSIONS:
        raise ValueError('Choose a Reach object tag for the Forge variant.')
    tag = document.api.TagFile.read_from_bytes(read_bytes(document.tags_root / path))
    if tag.group_tag != groups(document).get(ext):
        raise ValueError(f'{path} contains a different tag type.')
    return path


def validate(before, after):
    try:
        *origin, budget = METADATA.unpack(METADATA.pack(*after.origin, after.budget))
    except (OverflowError, struct.error) as exc:
        raise ValueError('Enter a finite Forge origin and budget.') from exc
    if not all(map(isfinite, (*origin, budget))):
        raise ValueError('Enter a finite Forge origin and budget.')
    if budget != before.budget and not -(1 << 31) <= budget < (1 << 31):
        raise ValueError('Enter a Forge budget within Reach’s signed 32-bit range.')
    if before.palettes == after.palettes:
        return Forge(tuple(origin), budget, after.palettes, before.compatibility)
    if len(after.palettes) > LIMITS[0]:
        raise ValueError('Reach supports up to 16 Forge categories.')
    originals = set(before.palettes)
    old_paths = paths(before)
    palettes = []
    for palette in after.palettes:
        if palette in originals:
            palettes.append(palette)
            continue
        if len(palette.entries) > LIMITS[1]:
            raise ValueError('A Forge category supports up to 256 entries.')
        check_name(palette.name)
        check_range('<Bh', palette.flags, palette.version)
        entries = []
        for entry in palette.entries:
            if len(entry.variants) > LIMITS[2]:
                raise ValueError('A Forge entry supports up to 32 variants.')
            check_name(entry.name)
            check_range('<iih', entry.maximum, entry.price, entry.version)
            variants = []
            for variant in entry.variants:
                check_name(variant.display)
                check_name(variant.model)
                path = reference_path(variant.path) if variant.path and variant.path not in old_paths else variant.path
                variants.append(replace(variant, path=path))
            entries.append(replace(entry, variants=tuple(variants)))
        palettes.append(replace(palette, entries=tuple(entries)))
    palettes = tuple(palettes)
    return Forge(tuple(origin), budget, palettes, compatibility_for(before, palettes))


def check_name(value):
    if len(value) > 127 or not value.isascii() or (value and not value.isprintable()):
        raise ValueError('Forge names require up to 127 printable ASCII characters.')


def check_range(form, *values):
    try:
        struct.pack(form, *values)
    except struct.error as exc:
        raise ValueError('A Forge setting exceeds Reach’s numeric range.') from exc


def stage(document, before, after):
    if after == before:
        return
    compatibility = compatibility_for(before, after.palettes)
    root = document.tag.root()
    point = root.field(ORIGIN)
    if after.origin != before.origin:
        point.set(type(point.value)(*after.origin))
    if after.budget != before.budget:
        root.field(BUDGET).set(after.budget)
    if before.palettes == after.palettes:
        return
    for path in paths(after) - paths(before):
        validate_reference(document, path)
    rows = document.block(root, BLOCK)
    originals = {p.flags & ~1: rows.snapshot(i) for i, p in enumerate(before.palettes) if p.flags & ~1}
    if any(p.flags & ~1 and (p.flags & ~1) not in originals for p in after.palettes):
        raise ValueError('Unknown Forge flags must come from an imported category.')
    rows.clear()
    codes = groups(document)
    for category in after.palettes:
        extra = category.flags & ~1
        row = rows[rows.paste(len(rows), originals[extra]) if extra else rows.add()]
        row.field('name').set(category.name)
        row.field('flags').set_flag('hidden', bool(category.flags & 1))
        row.field(VERSION).set(category.version)
        entries = row.field('entries').as_block()
        entries.clear()
        for item in category.entries:
            entry = entries[entries.add()]
            for name, value in (('name', item.name), ('maximum allowed', item.maximum),
                                ('price per instance', item.price), (VERSION, item.version)):
                entry.field(name).set(value)
            variants = entry.field('variants').as_block()
            for variant in item.variants:
                element = variants[variants.add()]
                element.field('display name').set(variant.display)
                element.field('variant name').set(variant.model)
                if variant.path:
                    path = PureWindowsPath(variant.path)
                    code = document.api.parse_group_tag(codes[path.suffix[1:]])
                    element.field('object').set((code, str(path.with_suffix(''))))
    if compatibility != before.compatibility:
        parents = document.block(root, COMPATIBILITY)
        rows = parents[0 if len(parents) else parents.add()].field('crcs').as_block()
        for raw in compatibility[0][len(rows):]:
            crc, count, name = CRC_ROW.unpack(raw)
            row = rows[rows.add()]
            row.field('crc').set(crc if crc < 0x80000000 else crc - 0x100000000)
            row.field('quota count').set(count)
            row.field('debug name').set(name.rstrip(b'\0').decode('ascii'))
