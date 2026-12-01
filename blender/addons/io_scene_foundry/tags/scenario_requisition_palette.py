"""Reach's scenario-local playtest requisition catalogue."""
from dataclasses import asdict, dataclass, replace
from math import isfinite
from pathlib import PureWindowsPath
import struct

from .backend import group_names, PROFILES
from .scenario_players import path as tag_path
from .scenario_save_history import read_bytes


BLOCK = 'Playtest req palette'
LIMIT = 256
REFERENCES = ('name', 'second name', 'third name')
SUBMENUS = ('Weapons', 'Equipment', 'Vehicles')
GROUPS = {'weapon': 'weap', 'equipment': 'eqip', 'vehicle': 'vehi'}
FLAGS = ('empty palette', 'full palette', 'spartan palette', 'elite palette')
KNOWN_FLAGS = (1 << len(FLAGS)) - 1
METADATA = struct.Struct('<IiifIfhbbI')
STRIDE = 3 * 16 + METADATA.size


@dataclass(frozen=True)
class Item:
    paths: tuple[str, str, str] = ('', '', '')
    name: str = ''
    category: int = 0
    maximum: int = 0
    price: float = 0.
    variant: str = ''
    bounty: float = 0.
    fireteam_tier: int = 0
    frags: int = 0
    plasmas: int = 0
    flags: int = 0

    def payload(self, names):
        return METADATA.pack(names[self.name], self.category, self.maximum, self.price, names[self.variant], self.bounty,
                             self.fireteam_tier, self.frags, self.plasmas, self.flags)


def encode(items):
    return None if items is None else [asdict(item) for item in items]


def decode(data):
    return None if data is None else tuple(Item(**{**row, 'paths': tuple(row['paths'])}) for row in data)


def groups(document):
    """Map on-disk tag extensions to the project's known Reach groups."""
    return {extension: group for group, extension in
            group_names(str(document.definitions / PROFILES['reach'] / '_meta.json')).items()}


def reference_path(path):
    extension = PureWindowsPath(path).suffix[1:].lower()
    return PureWindowsPath(tag_path(path, extension)).as_posix()


def validate_reference(document, path):
    path = reference_path(path)
    extension = PureWindowsPath(path).suffix[1:]
    group = GROUPS.get(extension)
    if group is None:
        raise ValueError('Choose a weapon, equipment or vehicle tag for a new requisition item.')
    file = document.tags_root / path
    tag = document.api.TagFile.read_from_bytes(read_bytes(file))
    if tag.group_tag != group:
        raise ValueError(f'{path} contains a different tag type.')
    return path


def read(document):
    entries = []
    for row in document.block(document.tag.root(), BLOCK):
        paths = tuple(ref.RelativePathWithExtension.replace('\\', '/').casefold() if ref else ''
                      for ref in (document.reference(row, name) for name in REFERENCES))
        _, cat, maximum, price, _, bounty, tier, frags, plasmas, flags = METADATA.unpack(row.raw[48:])
        entries.append(Item(paths, document.value(row, 'display_name') or '', cat, maximum, price,
                            document.value(row, 'model variant name') or '', bounty, tier, frags, plasmas, flags))
    return tuple(entries)


def validate(before, after):
    if len(after) > LIMIT:
        raise ValueError(f'Reach supports up to {LIMIT} playtest requisition items.')
    previous = set(before)
    paths = {p for row in before for p in row.paths}
    retained_flags = {item.flags & ~KNOWN_FLAGS for item in before}
    result = []
    for item in after:
        if item in previous:
            result.append(item)
            continue
        if len(item.paths) != len(REFERENCES):
            raise ValueError('The requisition item has an incomplete tag list.')
        names = (item.name, item.variant)
        if any(len(name) > 127 or not name.isascii() or (name and not name.isprintable()) for name in names):
            raise ValueError('Requisition string IDs need up to 127 printable ASCII characters.')
        extra_flags = item.flags & ~KNOWN_FLAGS
        if extra_flags and extra_flags not in retained_flags:
            raise ValueError('Unknown requisition flags must come from an imported item.')
        refs = tuple(reference_path(path) if path and path not in paths else path for path in item.paths)
        try:
            packed = item.payload(dict.fromkeys(names, 0))
        except (OverflowError, struct.error) as exc:
            raise ValueError('A requisition setting exceeds Reach’s numeric range.') from exc
        _, _, _, price, _, bounty, *_ = METADATA.unpack(packed)
        if not isfinite(price) or not isfinite(bounty):
            raise ValueError('Requisition price and bounty must be finite.')
        result.append(replace(item, paths=refs, price=price, bounty=bounty))
    return tuple(result)


def stage(document, before, after):
    if before == after:
        return
    old_paths = {path for row in before for path in row.paths}
    for path in {path for row in after for path in row.paths if path} - old_paths:
        validate_reference(document, path)
    rows = document.block(document.tag.root(), BLOCK)
    originals = {row.flags & ~KNOWN_FLAGS: rows.snapshot(i)
                 for i, row in enumerate(before) if row.flags & ~KNOWN_FLAGS}
    tag_groups = groups(document)
    rows.clear()
    for item in after:
        extra_flags = item.flags & ~KNOWN_FLAGS
        index = rows.paste(len(rows), originals[extra_flags]) if extra_flags else rows.add()
        row = rows[index]
        for name, path in zip(REFERENCES, item.paths):
            tag = PureWindowsPath(path)
            group = document.api.parse_group_tag(tag_groups[tag.suffix[1:]]) if path else None
            row.field(name).set((group, str(tag.with_suffix(''))) if path else None)
        for name, value in (
            ('display_name', item.name), ('Submenu', item.category), ('maximum allowed', item.maximum),
            ('price per instance', item.price), ('model variant name', item.variant),
            ('bounty for destruction', item.bounty), ('min fireteam tier', item.fireteam_tier),
            ('additional frag grenades', item.frags), ('additional plasma grenades', item.plasmas),
        ):
            row.field(name).set(value)
        flags = row.field('built-in palettes for which item is enabled by default')
        for bit, name in enumerate(FLAGS):
            flags.set_flag(name, bool(item.flags & (1 << bit)))
