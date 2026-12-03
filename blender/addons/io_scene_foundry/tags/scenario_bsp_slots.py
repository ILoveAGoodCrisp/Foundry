"""Remap scenario fields when a full geometry export removes BSP slots."""
from functools import lru_cache

from .scenario_markers import field_name, scenario_schema


@lru_cache(maxsize=7)
def bsp_fields(game):
    schema = scenario_schema(game)
    structs = schema['structs']
    root = structs[schema['blocks'][schema['block']]['struct']]
    bsp_block = next(field['definition'] for field in root['fields']
                     if field_name(field.get('name')) == 'structure bsps')
    indices, flags = set(), set()
    for struct_name, definition in structs.items():
        for field in definition['fields']:
            name = field.get('name')
            kind = field.get('type') or ''
            if field.get('definition') == bsp_block:
                if kind.endswith('block_index'):
                    indices.add((struct_name, name))
                elif kind.endswith('block_flags'):
                    flags.add((struct_name, name))
            elif kind.endswith('_integer') and field_name(name) in {
                    'bsp index', 'manual bsp index', 'precomputed bsp index', 'origin bsp index',
                    'source bsp', 'runtime bsp index', 'bsp index key'}:
                indices.add((struct_name, name))
    return indices, flags


def remap_references(document, retained, paths, old_count):
    root = document.tag.root()
    indices, flags = bsp_fields(document.game)

    def walk(struct):
        for field in struct.fields():
            identity = struct.name, field.name
            if identity in indices:
                value = int(field.value)
                if 0 <= value < old_count:
                    field.set(retained.get(value, -1))
            elif identity in flags:
                mask = int(field.value)
                value = sum(1 << new for old, new in retained.items() if mask & (1 << old))
                if value != mask:
                    field.set(value)
            elif field.type_name == 'struct':
                walk(field.as_struct())
            elif field.type_name in {'block', 'array'}:
                for row in field.as_block() if field.type_name == 'block' else field.as_array():
                    walk(row)

    for name in ('zone set pvs', 'zone set audibility', 'lighting zone sets', 'ai pathfinding data'):
        field = root.field(name)
        if field is not None:
            field.as_block().clear()
    clusters_field = root.field('scenario cluster data')
    if clusters_field is not None:
        rows = clusters_field.as_block()
        for index in range(len(rows) - 1, -1, -1):
            reference = document.reference(rows[index], 'bsp')
            if reference is None:
                remove = index < old_count and index not in retained
            else:
                remove = reference.RelativePathWithExtension.casefold() not in paths
            if remove:
                rows.delete(index)
    root = document.tag.root()
    zones = root.field('zone sets')
    for row in zones.as_block() if zones is not None else ():
        for name in ('pvs index', 'audibility index'):
            field = row.field(name)
            if field is not None:
                field.set(-1)
    walk(root)
