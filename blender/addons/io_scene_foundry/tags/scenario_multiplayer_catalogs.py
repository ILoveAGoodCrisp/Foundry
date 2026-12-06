"""Read Reach multiplayer object IDs, remapping tables and variant filenames."""
from dataclasses import dataclass
from pathlib import PureWindowsPath

from .backend import group_names
from . import scenario_tag_references as references


OBJECT_TYPES = ('multiplayer object types', 'Multiplayer Object Types', '.multiplayer_object_type_list', 'motl')
VARIANTS = ('variant globals', 'Variant Globals', '.variant_globals', 'vtgl')
COLLECTIONS = ('weapons', 'vehicles', 'grenades', 'equipment')
REMAPS = {'weapons': 'weapon remapping', 'vehicles': 'vehicle remapping'}


@dataclass(frozen=True)
class ObjectType:
    name: str
    path: str


@dataclass(frozen=True)
class Remap:
    name: str
    pairs: tuple


@dataclass(frozen=True)
class Catalogue:
    objects: tuple
    collections: dict
    remaps: dict

    def slot(self, family, index):
        slot = self.collections[family][index]
        if slot == -1:
            return None
        return self.objects[slot]


def project_catalogue_path(document):
    tag = references.read_tag(document, 'globals/globals.globals', '.globals', 'matg', 'Project Globals')
    name = 'global multiplayer object type list'
    ref = document.reference(tag.root(), name) if tag.root().field(name) is not None else None
    if ref is None:
        return ''
    return references.reference_path(ref.RelativePathWithExtension, {OBJECT_TYPES[2]: OBJECT_TYPES[3]})


def block(row, field, path):
    value = row.field(field)
    if value is None or value.type_name != 'block':
        raise ValueError(f'{path} has no {field} block.')
    return value.as_block()


def slot(value, count, path, label):
    if type(value) is not int or not -1 <= value < count:
        raise ValueError(f'{path} has an invalid {label} selector ({value}).')
    return value


def catalogue(document, path):
    _, label, extension, group = OBJECT_TYPES
    root = references.read_tag(document, path, extension, group, label).root()
    extensions = group_names(str(document.definitions / document.definitions_profile / '_meta.json'))
    objects = []
    for row in block(root, 'object types', path):
        ref = row.field('object').value
        definition = ''
        if ref and ref[1]:
            code = document.api.format_group_tag(ref[0]).rstrip()
            ext = extensions.get(code)
            if not ext:
                raise ValueError(f'{path} contains an unsupported object tag type ({code}).')
            definition = references.reference_path(f'{ref[1]}.{ext}', {'.' + ext: code})
        objects.append(ObjectType(row.field('name').value or '', definition))
    collections = {name: tuple(slot(row.field('object type').value, len(objects), path, name)
                               for row in block(root, name, path)) for name in COLLECTIONS}
    remaps = {}
    for family, name in REMAPS.items():
        count = len(collections[family])
        remaps[family] = tuple(Remap(table.field('name').value,
            tuple((slot(row.field('from object').value, count, path, f'{name} source'),
                   slot(row.field('to object').value, count, path, f'{name} destination'))
                  for row in block(table, 'remap table', path))) for table in block(root, name, path))
    return Catalogue(tuple(objects), collections, remaps)


def referenced_slots(data):
    """Describe object use in collections and remapping targets by stable tag identity."""
    for family, entries in data.collections.items():
        for index in entries:
            if index != -1:
                yield family, '', None, data.objects[index]
    for family, tables in data.remaps.items():
        for table in tables:
            for source, target in table.pairs:
                if target != -1:
                    origin = data.slot(family, source) if source != -1 else None
                    yield family, table.name, origin, data.slot(family, target)


def check_catalogue(document, path, previous=''):
    data = catalogue(document, path)
    missing = {item for item in data.objects if item.path and not (document.tags_root / item.path).is_file()}
    if not missing:
        return
    # Reach's stock list retains retired object IDs for published variants.
    # Carry those slots forward unchanged and validate newly introduced uses.
    try:
        project = project_catalogue_path(document)
    except ValueError:
        project = ''
    existing = set()
    known = set()
    for source in dict.fromkeys(p for p in (project, previous) if p):
        try:
            base = data if source == path else catalogue(document, source)
        except ValueError:
            continue
        existing.update((i, item) for i, item in enumerate(base.objects) if item in missing)
        known.update(use for use in referenced_slots(base) if use[-1] in missing)
    for index, item in enumerate(data.objects):
        if item in missing and (index, item) not in existing:
            raise ValueError(f'{path} references missing {item.path} in object ID {index}.')
    for use in referenced_slots(data):
        if use[-1] in missing and use not in known:
            family, name, _, item = use
            raise ValueError(f'{name or family} introduces a reference to missing {item.path}.')


def vehicle_names(document, path=''):
    path = path or project_catalogue_path(document)
    if not path:
        return ()
    values = catalogue(document, path).remaps['vehicles']
    return tuple(dict.fromkeys(row.name for row in values if row.name))


def variant_filenames(document, path):
    _, label, extension, group = VARIANTS
    root = references.read_tag(document, path, extension, group, label).root()
    return {name: tuple(row.field('filename').value for row in block(root, name, path))
            for name in ('map_variants', 'game_variants')}


def remap_labels(data, family, remap):
    def name(index):
        if index == -1:
            return 'None'
        entry = data.slot(family, index)
        if entry:
            return entry.name or PureWindowsPath(entry.path).stem or f'Unassigned slot {index}'
        return f'Unassigned slot {index}'

    wildcard = len(remap.pairs) == 1 and remap.pairs[0][0] == -1
    return tuple(('All ' + family if wildcard else name(source), name(target)) for source, target in remap.pairs)
