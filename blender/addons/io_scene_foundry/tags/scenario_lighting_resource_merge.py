"""Translate Reach sky and reflection resources into the scenario's BSP slots."""
from math import isfinite

from . import scenario_cubemaps as cubemaps, scenario_skies as skies
from .scenario_markers import block_definition, scenario_schema
from .scenario_object_resource_merge import Metadata, bsp_mapping, measure
from .scenario_resources import _compact_metadata, _copy_struct, _fingerprint


BSP_REFS = 'structure references'
NAMES = 'object names'
SKY_MASK = 'active on bsps'
CUBE_MASK = 'manual bsp flags'
SKY_GROUP, CUBE_GROUP, LIGHTING_GROUP = 'sky*', 'cub*', 'sslt'
CATEGORIES = {
    'SKIES': (SKY_GROUP, ((skies.SKIES, skies.SKIES),)),
    'CUBEMAPS': (CUBE_GROUP, ((cubemaps.BLOCK, cubemaps.BLOCK),)),
    'STRUCTURE_LIGHTING': (LIGHTING_GROUP, ()),
}
LIMIT_BSPS = 16


def bsp_slots(document, main, resource):
    if not len(document.block(resource, BSP_REFS)):
        # An omitted table uses scenario indices directly, including legacy
        # mask bits for slots without a current BSP.
        return {i: i for i in range(LIMIT_BSPS)}
    slots = bsp_mapping(document, main, resource)
    del slots[-1]
    if max((*slots, *slots.values())) >= LIMIT_BSPS:
        raise ValueError('This resource exceeds the Reach BSP mask capacity.')
    return slots


def map_mask(mask, slots):
    bits = [i for i in range(LIMIT_BSPS) if mask & (1 << i)]
    if any(i not in slots for i in bits):
        raise ValueError('A split lighting point uses a BSP absent from its reference table.')
    return sum(1 << slots[i] for i in bits)


def bsp_paths(document, root):
    return tuple(skies.reference(document, row, 'structure bsp') for row in document.block(root, skies.BSPS))


def sky_records(document, root):
    names = document.block(root, NAMES)
    result = []
    for row in document.block(root, skies.SKIES):
        index = row.field('name').value
        if not -1 <= index < len(names):
            raise ValueError('A sky uses a missing object name.')
        label = names[index].field('name').value.casefold() if index >= 0 else ''
        result.append((label, *(skies.reference(document, row, field) for field, _, _ in skies.TAGS),
                       *(row.field(field).value for field in skies.CLOUD)))
    # Reach derives active BSP masks when it loads the map and zone set.
    return tuple(result)


def cube_records(document, root, slots):
    return tuple((map_mask(row.field(CUBE_MASK).value, slots),
                  *(_fingerprint(row.field(name), canonical_block_counts=True)
                    for name in ('name', 'cubemap position', 'cubemap resolution', 'reference points')))
                 for row in document.block(root, cubemaps.BLOCK))


def matches(document, scenario, resource, group):
    if group == LIGHTING_GROUP:
        # Reach's empty structure-lighting layout contains one padding byte.
        return bytes(resource.raw) == b'\0' and not any(field.clean_name for field in resource.fields())
    if group == SKY_GROUP:
        return sky_records(document, scenario) == sky_records(document, resource)
    main_slots = {i: i for i in range(LIMIT_BSPS)}
    return (cube_records(document, scenario, main_slots)
            == cube_records(document, resource, bsp_slots(document, scenario, resource)))


def check_live(document, group):
    from .scenario_resource_layout import read_tag, references
    from .scenario_structure_inspection import dependency_path

    linked = [relative for _, kind, relative in references(document) if kind == group]
    if not linked:
        return
    block = skies.SKIES if group == SKY_GROUP else cubemaps.BLOCK
    if len(linked) != 1:
        raise ValueError(f'The scenario uses several split {block} resources. Consolidate them before editing.')
    path = dependency_path(document.tags_root, linked[0])
    try:
        resource, _ = read_tag(document, path, group)
    except OSError as exc:
        raise ValueError(f'Cannot read the linked {block} resource {path.name}. {exc}') from exc
    if not matches(document, document.tag.root(), resource.root(), group):
        raise ValueError(f'Merge the linked {block} in Scenario Resources before editing the different split definitions.')


def merge(document, resource, category, dependencies):
    root = document.tag.root()
    fields = {field.clean_name for field in resource.fields() if field.clean_name}
    if category == 'STRUCTURE_LIGHTING':
        if not matches(document, root, resource, LIGHTING_GROUP):
            raise ValueError('The linked structure-lighting tag contains data outside the supported Reach layout.')
        return ()
    block = skies.SKIES if category == 'SKIES' else cubemaps.BLOCK
    expected = {block, BSP_REFS, NAMES} if category == 'SKIES' else {block, BSP_REFS}
    if fields != expected:
        raise ValueError(f'The linked {category.lower()} tag has an incompatible Reach resource layout.')
    rows = document.block(resource, block)
    if len(rows) > block_definition('reach', block)['max_count']:
        raise ValueError(f'The linked {block} exceed the Reach row limit.')
    slots = bsp_slots(document, root, resource)
    touched = (block, NAMES) if category == 'SKIES' else (block,)
    before = {name: measure(root.field(name)) for name in touched}
    original_skies = skies.read(document) if category == 'SKIES' else None
    target = document.block(root, block)
    target.copy_from(rows)
    if original_skies is not None:
        metadata = Metadata(document, root, resource, source_names=NAMES)
        for row in target:
            name, mask = row.field('name'), row.field(SKY_MASK)
            name.set(metadata.name(name.value))
            mask.set(map_mask(mask.value, slots))
            if not all(isfinite(row.field(field).value) for field in skies.CLOUD):
                raise ValueError('The linked sky contains non-finite cloud settings.')
        if len(metadata.names) > block_definition('reach', NAMES)['max_count']:
            raise ValueError('Merging skies would exceed the Reach object name limit.')
        desired = skies.read(document)
        if any(not row.scenery and (i >= len(original_skies.skies) or original_skies.skies[i].scenery)
               for i, row in enumerate(desired.skies)):
            raise ValueError('A new or replaced split sky is missing its scenery tag.')
        for slot, attribute in enumerate(('scenery', 'texture')):
            previous = {getattr(row, attribute) for row in original_skies.skies}
            for path in {getattr(row, attribute) for row in desired.skies} - previous - {''}:
                skies.checked_reference(document, path, slot)
        named = {row.name for row in desired.skies}
        if any(row.name >= 0 and row.name not in named for row in original_skies.skies):
            raise ValueError('A named scenario sky would be removed. Keep its name to preserve script references.')
        if any(len(desired.skies) <= row.default < len(original_skies.skies) for row in desired.bsps):
            raise ValueError('Assign different BSP defaults before removing their sky slots.')
        sky_edit = skies.Edit(original_skies, desired)
        skies.check_added(document, sky_edit, read_dependencies=dependencies)
        skies.check_removed(document, sky_edit, read_dependencies=dependencies)
    else:
        reference_limit = scenario_schema('reach')['blocks']['cubemap_reference_points_block']['max_count']
        for row in target:
            mask = row.field(CUBE_MASK)
            mask.set(map_mask(mask.value, slots))
            cubemaps.float_position(row.field('cubemap position').value.to_array())
            if not 0 <= row.field('cubemap resolution').options().current < len(cubemaps.RESOLUTIONS):
                raise ValueError('The linked cubemap has an invalid resolution.')
            points = document.block(row, 'reference points')
            if len(points) > reference_limit:
                raise ValueError('The linked cubemap exceeds the Reach reference-point limit.')
            for point in points:
                cubemaps.float_position(point.field('reference point').value.to_array())
    return tuple((name, before[name], measure(root.field(name))) for name in touched)


def local_slots(document, main, resource, slots, mask):
    """Keep the compact table and append a BSP only when a new mask uses it."""
    mapping = {main_slot: local for local, main_slot in slots.items()}
    refs = document.block(resource, BSP_REFS)
    if len(refs):
        bsps = document.block(main, skies.BSPS)
        for i in range(min(len(bsps), LIMIT_BSPS)):
            if mask & (1 << i) and i not in mapping:
                if len(refs) >= LIMIT_BSPS:
                    raise ValueError('The linked lighting resource has no free BSP slot.')
                mapping[i] = refs.add()
                _copy_struct(bsps[i], refs[mapping[i]])
    return mapping


def sync(document, resource, original, changed, baseline):
    """Synchronize only the linked category's active data."""
    group = original.group_tag
    if group == LIGHTING_GROUP:
        return False
    sky = group == SKY_GROUP
    block, mask_name = (skies.SKIES, SKY_MASK) if sky else (cubemaps.BLOCK, CUBE_MASK)
    old, current, target = original.root(), document.tag.root(), resource.tag.root()
    if skies.BSPS in changed and len(document.block(old, block)) and bsp_paths(document, baseline) != bsp_paths(document, current):
        raise ValueError(f'Merge the linked {block} before changing the scenario BSP list.')
    if block in changed:
        slots = bsp_slots(document, baseline, old)
        if not matches(document, baseline, old, group):
            raise ValueError(f'Merge the linked {block} before saving changes to the different split definitions.')
        rows = document.block(target, block)
        rows.copy_from(document.block(current, block))
        used = 0
        for row in rows:
            used |= row.field(mask_name).value
        inverse = local_slots(document, current, target, slots, used)
        for row in rows:
            mask = row.field(mask_name)
            mask.set(map_mask(mask.value, inverse))
    elif not sky or NAMES not in changed:
        return False
    if sky:
        _compact_metadata(document, resource, original,
                          {block: 'scenario' if block in changed else 'resource'}, baseline, changed)
    updated = resource.tag.write_to_bytes() != original.write_to_bytes()
    if updated and not resource.system_path.is_relative_to(document.tags_root):
        raise ValueError(f'Prepare a Resource Copy or merge the linked {block} before saving to another tag folder.')
    return updated
