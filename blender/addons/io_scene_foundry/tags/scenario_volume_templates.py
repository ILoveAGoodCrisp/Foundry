"""Authored trigger metadata retained when a new copy outlives its source."""
from dataclasses import astuple, dataclass
from functools import lru_cache
import json
import struct

from .scenario_markers import editor_folder_table, folder_chain


@dataclass(frozen=True)
class Metadata:
    folder: tuple
    points: tuple
    extent_xy: tuple


@dataclass(frozen=True)
class Template:
    main: Metadata
    resource: Metadata | None

    def encode(self):
        return json.dumps(astuple(self), separators=(',', ':'))

    @staticmethod
    @lru_cache(maxsize=128)
    def decode(encoded):
        if not encoded:
            return None
        def metadata(item):
            if item is None:
                return None
            folder, points, extent = item
            return Metadata(tuple((slot, tuple(row)) for slot, row in folder), tuple(map(tuple, points)), tuple(extent))
        main, resource = json.loads(encoded)
        return Template(metadata(main), metadata(resource))


def saved_folder(folders, row):
    slot = row.field('editor folder').value
    # Older rows can refer to slot zero with an entirely absent folder table.
    return () if slot == -1 or slot == 0 and not folders else folder_chain(folders, slot)


def folder_slot(folder):
    return folder[-1][0] if folder else -1


@lru_cache(maxsize=256)
def decode_folder(encoded):
    return tuple((slot, tuple(info)) for slot, info in json.loads(encoded)) if encoded else None


def split_folder(resource, folder):
    """Map an authored main-scenario path into the split tag's local table."""
    if not folder:
        return -1
    from .scenario_markers import block_definition
    rows = resource.block(resource.tag.root(), 'editor folders')
    parent = -1
    for _, (_, label) in folder:
        matches = [i for i, row in enumerate(rows) if row.field('parent folder').value == parent
                   and row.field('name').value == label]
        if len(matches) > 1:
            raise ValueError('The trigger resource contains ambiguous editor folders. Merge Trigger Volumes first.')
        if matches:
            parent = matches[0]
        else:
            if len(rows) >= block_definition('reach', 'editor folders')['max_count']:
                raise ValueError('The trigger resource has reached its editor folder limit.')
            index = rows.add()
            rows[index].field('parent folder').set(parent)
            rows[index].field('name').set(label)
            parent = index
    return parent


def verify_split_folders(document, resource):
    # Ordinary paired saves compact folders from the main scenario into the
    # split resource. Refuse to discard different existing local assignments.
    def assignments(owner):
        folders = editor_folder_table(owner)
        return [tuple(info[1] for _, info in saved_folder(folders, row))
                for row in owner.block(owner.tag.root(), 'trigger volumes')]
    if assignments(document) != assignments(resource):
        raise ValueError('The scenario and its trigger resource use different editor folders. Merge Trigger Volumes before editing folders.')


def capture(document, index):
    row = document.block(document.tag.root(), 'trigger volumes')[index]
    folder = saved_folder(editor_folder_table(document), row)
    points, extent_xy = (), ()
    if document.value(row, 'type') == 'sector':
        from .scenario_sectors import signed_area
        points = tuple(struct.unpack('<5f', p.raw) for p in document.block(row, 'sector points'))
        if len(points) >= 3 and signed_area(points) < 0:
            points = points[:1] + points[:0:-1]
        extent_xy = tuple(document.value(row, 'extents').to_array())[:2]
    return Metadata(folder, points, extent_xy)


def seed(document, row, metadata, *, inherit_folder=True):
    if inherit_folder and metadata.folder:
        slot = metadata.folder[-1][0]
        if folder_chain(editor_folder_table(document), slot) != metadata.folder:
            raise ValueError('The copied trigger’s editor folder changed. Duplicate the source again with its current folder.')
        row.field('editor folder').set(slot)
    if metadata.extent_xy:
        field = row.field('extents')
        field.set(type(field.value)(*metadata.extent_xy, 0))
        points = document.block(row, 'sector points')
        for data in metadata.points:
            point = points[points.add()]
            for name, components in (('position', data[:3]), ('normal', data[3:])):
                field = point.field(name)
                field.set(type(field.value)(*components))
