"""Author H3/ODST instance visibility without duplicating ASS placements."""
import json
from pathlib import Path

from ..exceptions import ExportCancelled
from ..tags.backend import TagDocument


def instance_scope(node, region_permutations, permutations, selected=None):
    nwo = node.ob.nwo
    if not nwo.marker_uses_regions:
        return None
    region = node.region or 'default'
    listed = {item.name for item in nwo.marker_permutations}
    if listed and nwo.marker_permutation_type == 'include':
        allowed = listed.intersection(permutations)
    else:
        allowed = set(region_permutations.get(region, ())) or {node.permutation or 'default'}
        if listed:
            allowed.difference_update(listed)
    if selected is not None:
        allowed.intersection_update(selected)
    return dict(region=region, permutations=sorted(allowed))


def manifest_path(source):
    return Path(source).with_suffix('.ass.instance_scopes.json')


def apply_instance_scopes(destination, tags_dir, game, sources):
    """Apply current authored scopes, never fields copied from a template.

    ASS names express one region/permutation. The companion source file keeps
    multi-permutation include/exclude results for Full and Tags Only exports.
    Compiled instance order is resolved by name rather than source indices.
    """
    scopes = {}
    for source in sources:
        if Path(source).suffix.lower() != '.ass':
            continue
        path = manifest_path(source)
        if not path.is_file():
            continue
        data = json.loads(path.read_text(encoding='utf-8'))
        if data.get('version') != 1:
            raise ExportCancelled(f'Unsupported ASS instance scope file: {path}')
        for name, scope in data['instances'].items():
            key = name.casefold()
            if key in scopes:
                raise ExportCancelled(f'{name}: repeated ASS instance; run Full Export to consolidate render sources')
            scopes[key] = scope
    if not scopes:
        return
    with TagDocument(destination, tags_root=tags_dir, game=game, must_exist=True) as tag:
        placements = tag.block(tag.tag.root(), 'instance placements')
        indices = {str(tag.value(row, 'name')).casefold(): i for i, row in enumerate(placements)}
        missing = scopes.keys() - indices.keys()
        if missing:
            raise ExportCancelled(f'Compiled render model is missing ASS instances: {", ".join(sorted(missing))}')
        # Include-only permutations can have no ordinary mesh of their own.
        wanted = {}
        for scope in scopes.values():
            if scope is not None:
                wanted.setdefault(scope['region'], set()).update(scope['permutations'])
        for name, names in wanted.items():
            regions = tag.block(tag.tag.root(), 'regions')
            index = next((i for i, row in enumerate(regions) if tag.value(row, 'name') == name), None)
            if index is None:
                index = regions.add()
                tag.required_field(regions[index], 'name').set(name)
            for permutation in sorted(names):
                regions = tag.block(tag.tag.root(), 'regions')
                block = tag.block(regions[index], 'permutations')
                if any(tag.value(row, 'name') == permutation for row in block):
                    continue
                row = block[block.add()]
                tag.required_field(row, 'name').set(permutation)
                tag.required_field(row, 'mesh index').set(-1)
                tag.required_field(row, 'mesh count').set(0)
        for region in tag.block(tag.tag.root(), 'regions'):
            region_name = tag.value(region, 'name')
            for permutation in tag.block(region, 'permutations'):
                permutation_name = tag.value(permutation, 'name')
                for name, scope in scopes.items():
                    index = indices[name]
                    word = index // 32
                    field = permutation.field(f'instance mask {word * 32}-{word * 32 + 31}')
                    if field is None:
                        raise ExportCancelled(f'{name}: compiled tag cannot represent instance index {index}')
                    enabled = scope is None or (region_name == scope['region'] and permutation_name in scope['permutations'])
                    field.set_flag(str(index % 32), enabled)
        tag.tag_has_changes = True
