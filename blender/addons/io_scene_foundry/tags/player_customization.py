"""Resolve MCC appearances against the player's source editing-kit tags."""
from pathlib import Path

from ..mcc_customization import (NONE, catalog, normalized, resolve_selections,
                                 selection_candidates, color_indices as _color_indices)
from .backend import TagDocument, read_only_tags
from ..mcc_assets import armor_palette, visor_asset


PARTS = {
    'HelmetIndex': 'helmet selections', 'LeftShoulderIndex': 'left shoulder selections',
    'RightShoulderIndex': 'right shoulder selections', 'ChestIndex': 'chest selections',
    'WristIndex': 'wrist selections', 'UtilityIndex': 'utility selections',
    'KneesIndex': 'paint scheme selections', 'EliteArmorIndex': 'elite selections',
    'SpartanArmorEffectIndex': 'spartan armor effect selections',
    'EliteArmorEffectIndex': 'elite armor effect selections',
}
H3_PARTS = {'helmet': 'HelmetIndex', 'head': 'EliteHelmetIndex',
            'leftshoulder': 'LeftShoulderIndex', 'rightshoulder': 'RightShoulderIndex',
            'chest': 'ChestIndex', 'arms': 'ArmsIndex', 'legs': 'LegsIndex',
            'techsuit': 'SpartanBodyIndex', 'backpack': 'BackpackIndex'}


def _bits(document, block):
    return [(document.value(row, 'region name'), document.value(row, 'permutation name'),
             document.value(row, 'flags') if row.field('flags') is not None else ())
            for row in block]


def _choices(document, block):
    return {document.value(row, 'selection name'): _bits(document, document.block(row, 'customized bits'))
            for row in block}


def _tag_key(path):
    return str(path).replace('/', '\\').casefold()


def _visor_colors(document, field, game, visor, character, result):
    choices = {document.value(v, 'name'): v for v in field.as_block()}
    name = catalog().get('visors', {}).get(game, {}).get(visor)
    if name not in choices:
        candidates = selection_candidates(game, 'VisorColorIndex', visor, character)
        name = next((n for n in choices if any(normalized(n) == normalized(c) for c in candidates)), None)
    if name in choices:
        # These are shader constants already in the engine's colour space.
        # Preserve both channels; primary/secondary belong to the armour.
        for slot, key in ((2, 'tertiary color'), (3, 'quaternary color')):
            rgb = document.value(choices[name], key)
            result.colors[slot] = (rgb.red, rgb.green, rgb.blue, 1.)
    else:
        result.warnings.append(f'Visor {visor} is not available as a colour selection in this tag set')


def _halo3_visor(root, globals_doc, visor, materials, result):
    """Read MCC's material/bitmap/constant substitutions, not change colours.

    Pattern rows in the kit reference shared placeholders. Read their actual
    cube/projected textures from the local MCC archive, retaining the source
    material substitutions, projection parameters and colour constants.
    """
    if normalized(visor) == 'h3visordefault':
        return
    data = globals_doc.tag.root()
    reference = globals_doc.reference(data, 'render object skins') if data.field('render object skins') is not None else None
    if reference is None or not Path(reference.Filename).is_file():
        result.warnings.append(f'Visor {visor} requires the source kit\'s render object skins tag')
        return
    name = normalized(visor).removeprefix('h3')
    with TagDocument(reference.Filename, tags_root=root, game='halo3', must_exist=True) as doc:
        row = next((r for r in doc.block(doc.tag.root(), 'render_skins_object')
                    if doc.value(r, 'types') == 'skinned_object_visor'
                    and normalized(doc.value(r, 'name')) == normalized(name)), None)
        external = None
        if row is None:
            try:
                external = visor_asset('halo3', visor)
            except (OSError, ValueError) as error:
                result.warnings.append(f'Visor {visor} is unavailable: {error}')
                return
            # Rainbow/Trippy use the source kit's generic custom-cube material.
            row = next((r for r in doc.block(doc.tag.root(), 'render_skins_object')
                        if doc.value(r, 'name') == 'visor_none'), None)
            if row is None:
                result.warnings.append(f'Visor {visor} requires the source kit\'s custom visor material')
                return
        parameters = {}
        for parameter in doc.block(row, 'replace_params'):
            values = doc.block(parameter, 'value')
            if len(values) != 1:
                continue
            vector = doc.value(values[0], 'vector')
            parameters[doc.value(parameter, 'type')] = (vector.i, vector.j, vector.k,
                                                        doc.value(values[0], 'vector w'))
        if 'albedo_color' not in parameters:
            try:
                external = external or visor_asset('halo3', visor)
            except (OSError, ValueError) as error:
                result.warnings.append(f'Visor {visor} needs an external MCC visor texture: {error}; the source visor is used')
                return
        replacements = {_tag_key(doc.reference(r, 'base_material').RelativePathWithExtension):
                        doc.reference(r, 'new_material').RelativePathWithExtension
                        for r in doc.block(row, 'replace_material')}
        parameter_materials = {_tag_key(doc.reference(r, 'replace_params_material').RelativePathWithExtension)
                               for r in doc.block(row, 'replace_params_material_indices')}
        bitmaps = {_tag_key(doc.reference(r, 'base_bitmap').RelativePathWithExtension):
                   doc.reference(r, 'new_bitmap').RelativePathWithExtension
                   for r in doc.block(row, 'replace_bitmaps')}
        for source in materials:
            key = _tag_key(source)
            if key not in parameter_materials and key not in replacements:
                continue
            shader = replacements.get(key, source)
            if not (root / shader).is_file() or any(not (root / p).is_file() for p in bitmaps.values()):
                result.warnings.append(f'Visor {visor} is missing a source shader or bitmap; the source visor is used')
                continue
            result.material_overrides[key] = {
                'skin': doc.value(row, 'name'), 'shader': shader, 'bitmaps': bitmaps,
                'parameters': parameters if _tag_key(shader) in parameter_materials else {},
            }
            if external:
                result.material_overrides[key]['skin'] = visor
                parameter = 'color_texture' if external['kind'] == 'projected' else 'custom_cube'
                result.material_overrides[key]['external_textures'] = {parameter: external}


def _embedded_visors(document, regions):
    """Detect a visor built into a helmet mesh, using its actual material parts.

    H4's Olympus/Keystone selection requests visor:olympus, but its visor
    triangles are in armor_head:olympus. A missing visor name alone does not
    establish that: require a nonempty part referencing that helmet's visor.
    """
    if document.game != 'halo4':
        return set()
    result = set()
    root = document.tag.root()
    geometry = root.field('render geometry').as_struct()
    meshes = document.block(geometry, 'meshes')
    materials = document.block(root, 'materials')
    for region in document.block(root, 'regions'):
        if document.value(region, 'name') != 'armor_head':
            continue
        for permutation in document.block(region, 'permutations'):
            name = document.value(permutation, 'name')
            if name in regions.get('visor', ()):
                continue
            first = document.value(permutation, 'mesh index')
            count = document.value(permutation, 'mesh count')
            if first < 0 or first + count > len(meshes):
                continue
            for mesh in (meshes[i] for i in range(first, first + count)):
                for part in document.block(mesh, 'parts'):
                    index = document.value(part, 'render method index')
                    if document.value(part, 'index count') <= 0 or not 0 <= index < len(materials):
                        continue
                    reference = document.reference(materials[index], 'render method')
                    if reference and reference.ShortName.lower().endswith(f'_{name.lower()}_visor'):
                        result.add(('visor', name))
    return result


def resolve_player_customization(tags_root, game, character, interface, render_path, *, base_colors=None):
    """Read only. Never create a missing customization or render-model tag."""
    root = Path(tags_root).resolve()
    render_path = root / render_path
    required = [render_path, root / 'globals/globals.globals']
    if game == 'halo3':
        required.append(root / 'multiplayer/multiplayer_globals.multiplayer_globals')
    elif game in {'reach', 'halo4', 'halo2a'}:
        required.append(root / 'globals/player_model_customization.player_model_customization_globals')
    for path in required:
        if not path.is_file():
            raise ValueError(f'MCC customisation requires this source tag: {path}')
    selections, defaults = {}, []
    with read_only_tags():
        with TagDocument(render_path, tags_root=root, game=game, must_exist=True) as render:
            regions = {render.value(r, 'name'): [render.value(p, 'name') for p in render.block(r, 'permutations')]
                       for r in render.block(render.tag.root(), 'regions')}
            embedded_visors = _embedded_visors(render, regions)
            materials = ([reference.RelativePathWithExtension
                          for row in render.block(render.tag.root(), 'shaders' if game == 'halo1' else 'materials')
                          if (reference := render.reference(row, 'shader' if game == 'halo1' else 'render method'))]
                         if game in {'halo1', 'halo3'} else [])
            placements = render.tag.root().field('instance placements')
            instance_names = ([render.value(row, 'name') for row in placements.as_block()]
                              if placements is not None else [])
            instance_choices = {}
            if instance_names:
                for region in render.block(render.tag.root(), 'regions'):
                    for permutation in render.block(region, 'permutations'):
                        indices = set()
                        for word, field_name in enumerate(('instance mask 0-31', 'instance mask 32-63',
                                                           'instance mask 64-95', 'instance mask 96-127')):
                            mask = permutation.field(field_name)
                            if mask is not None:
                                indices.update(word * 32 + bit for bit, _, enabled in mask.options().flags if enabled)
                        instance_choices[(render.value(region, 'name'), render.value(permutation, 'name'))] = indices

        if game == 'halo3':
            with TagDocument('multiplayer/multiplayer_globals.multiplayer_globals',
                             tags_root=root, game=game, must_exist=True) as doc:
                for universal in doc.block(doc.tag.root(), 'universal'):
                    for player in doc.block(universal, 'customized characters'):
                        if doc.value(player, 'character name') != ('masterchief' if character == 'spartan' else 'dervish'):
                            continue
                        for area in doc.block(player, 'customized areas'):
                            name = doc.value(area, 'area name')
                            key = H3_PARTS.get(name)
                            if character == 'elite':
                                if name == 'backpack':
                                    continue
                                if name == 'body':
                                    defaults.append(('body', 'base', ()))
                                    continue
                                key = {'chest': 'EliteChestIndex', 'leftshoulder': 'EliteLeftShoulderIndex',
                                       'rightshoulder': 'EliteRightShoulderIndex', 'arms': 'EliteArmsIndex',
                                       'legs': 'EliteLegsIndex'}.get(name, key)
                            if key:
                                selections[key] = _choices(doc, doc.block(area, 'customized selection'))
        elif game in {'reach', 'halo4', 'halo2a'}:
            with TagDocument('globals/player_model_customization.player_model_customization_globals',
                             tags_root=root, game=game, must_exist=True) as doc:
                data = doc.tag.root()
                # Check identity so an unrelated elite or campaign-only model
                # cannot accidentally inherit a multiplayer armour selection.
                reference = doc.reference(data, f'{character} render model')
                if reference is None or Path(reference.Filename).resolve() != Path(render_path).resolve():
                    raise ValueError('This biped does not use the source kit\'s customisable player render model')
                defaults.extend(_bits(doc, doc.block(data, f'{character} model defaults')))
                if character == 'spartan':
                    sex = 'female' if 'female' in str(interface.get('SpartanBodyIndex', '')).lower() else 'male'
                    defaults.extend(_bits(doc, doc.block(data, f'{sex} spartan selections')))
                parts = dict(PARTS)
                if game in {'halo4', 'halo2a'}:
                    parts.update({'LeftShoulderIndex': 'left shoulder', 'RightShoulderIndex': 'right shoulder',
                                  'ArmsIndex': 'arms', 'LegsIndex': 'legs'})
                if game == 'halo2a' and character == 'elite':
                    parts = {'EliteHelmetIndex': 'helmet selections', 'EliteChestIndex': 'chest selections',
                             'EliteArmsIndex': 'arms', 'EliteLegsIndex': 'legs'}
                for key, name in parts.items():
                    if character == 'elite' and not key.startswith('Elite'):
                        continue
                    if character == 'spartan' and key.startswith('Elite'):
                        continue
                    block = data.field(name)
                    if block is not None:
                        selections[key] = _choices(doc, block.as_block())

        result = resolve_selections(game, character, interface, selections, defaults, regions,
                                    embedded_permutations=embedded_visors)
        if instance_names:
            # Only selected armour pieces belong to a custom player. Some kits
            # contain stray placements unreferenced by any permutation mask.
            indices = {index for pair in result.permutations for index in instance_choices.get(pair, ())}
            result.instance_names = {name for index, name in enumerate(instance_names) if index in indices}
        if game in {'halo1', 'halo2'}:
            # These games only expose player colours, not modular armour.
            result.permutations.clear()
        elif not selections:
            raise ValueError('The source kit has no customisation selections for this player')
        if base_colors is not None:
            result.colors = list(base_colors)
        with TagDocument('globals/globals.globals', tags_root=root, game=game, must_exist=True) as globals_doc:
            data = globals_doc.tag.root()
            profile_field = data.field('profile colors')
            profiles = profile_field.as_block() if profile_field is not None else ()
            indices = _color_indices(interface, game)
            palette = {}
            if game == 'halo1' and indices[0] is not None:
                try:
                    palette = armor_palette(game)
                except (OSError, ValueError) as error:
                    result.warnings.append(f'MCC armour colour is unavailable: {error}')
            for slot, index in enumerate(indices):
                if game == 'halo1' and isinstance(index, int):
                    color = palette.get(f'H1_Color_{index + 1}')
                    if color is not None:
                        # CE's cyborg armour shader reads engine colour C.
                        # A/B belong to its shield effects, not suit colours.
                        result.colors[2] = color
                    elif palette:
                        result.warnings.append('An MCC armour colour is unavailable in the MCC palette')
                    continue
                if isinstance(index, int) and 0 <= index < len(profiles):
                    rgb = globals_doc.value(profiles[index], 'color')
                    result.colors[slot] = (rgb.red, rgb.green, rgb.blue, 1.)
                elif interface.get(f'PlayerModel{("Primary", "Secondary", "Tertiary")[slot]}Color', NONE) != NONE:
                    result.warnings.append('An MCC armour colour is unavailable in the source kit')
            visor = interface.get('VisorColorIndex', NONE)
            visor_field = data.field('visor colors')
            if character == 'spartan' and visor != NONE:
                if game == 'halo3':
                    _halo3_visor(root, globals_doc, visor, materials, result)
                elif game == 'halo1' and visor == 'H1S2_VISOR_DEFAULT':
                    pass  # The original gold visor is already in the source material.
                elif game == 'halo1':
                    try:
                        asset = visor_asset(game, visor)
                        for source in materials:
                            if source.lower().endswith('visor.shader_model'):
                                result.material_overrides[_tag_key(source)] = {
                                    'skin': visor, 'shader': source,
                                    'external_textures': {'Reflection Cube Map': asset}}
                    except (OSError, ValueError) as error:
                        result.warnings.append(f'Visor {visor} is unavailable: {error}')
                elif visor_field is None:
                    result.warnings.append(f'Visor {visor} is not available as a colour selection in this tag set')
                else:
                    _visor_colors(globals_doc, visor_field, game, visor, character, result)
        effect = interface.get('SpartanArmorEffectIndex' if character == 'spartan' else 'EliteArmorEffectIndex', NONE)
        if isinstance(effect, str) and effect != NONE and not effect.lower().endswith('_default'):
            result.warnings.append('MCC armour particle effects are not imported')
        body = interface.get('SpartanBodyIndex', NONE)
        if game == 'halo3' and character == 'spartan' and isinstance(body, str) and body != NONE and not body.lower().endswith(('_default', '_original', '_legacy')):
            result.warnings.append('MCC techsuit material overrides are not imported; using the selected geometry\'s source material')
        if game == 'halo3' and character == 'spartan' and ('body', 'legacy') not in result.permutations:
            if any(interface.get(key) == f'H3_{part}_MARK_VI' for key, part in
                   (('ChestIndex', 'CHEST'), ('ArmsIndex', 'ARMS'), ('LegsIndex', 'LEGS'))):
                result.warnings.append('Classic Halo 3 Mark VI torso, arms and legs are part of the original body mesh; their combination with an enhanced techsuit is unavailable in the source tags')
        return result
