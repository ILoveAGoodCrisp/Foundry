"""Read the current MCC appearance for a game launch, without editing saves/tags."""
from dataclasses import dataclass, replace
from pathlib import Path
import re

from .. import mcc_customization as mcc


@dataclass(frozen=True)
class Appearance:
    # Byte offsets in the game's native player appearance, not MCC item order.
    writes: dict
    flags_mask: int = 0
    flags_value: int = 0
    warnings: tuple = ()


MODERN_AREAS = (
    ('HelmetIndex', 'helmet selections', 0x10),
    ('LeftShoulderIndex', 'left shoulder', 0x11),
    ('RightShoulderIndex', 'right shoulder', 0x12),
    ('ChestIndex', 'chest selections', 0x13),
    ('ArmsIndex', 'arms', 0x14), ('LegsIndex', 'legs', 0x15),
    ('EliteArmorIndex', 'elite selections', 0x17),
    ('SpartanArmorEffectIndex', 'spartan armor effect selections', 0x18),
    ('EliteArmorEffectIndex', 'elite armor effect selections', 0x19),
)
H3_AREAS = {'helmet': 'HelmetIndex', 'head': 'EliteHelmetIndex',
    'leftshoulder': 'LeftShoulderIndex', 'rightshoulder': 'RightShoulderIndex',
    'chest': 'ChestIndex', 'arms': 'ArmsIndex', 'legs': 'LegsIndex',
    'techsuit': 'SpartanBodyIndex', 'body': 'SpartanBodyIndex', 'backpack': 'BackpackIndex'}

# ODST's MCC character numbers are not native body-selection indices. Resolve
# the named character to its source tag selection, including helmet variants.
ODST_CHARACTERS = {
    'ROOKIE': (False, 'odst_standard'), 'BUCK': (False, 'odst_sergeant'),
    'DUTCH': (False, 'odst_dutch'), 'ROMEO': (False, 'odst_romeo'),
    'MICKEY': (False, 'odst_mickey'), 'DARE': (True, 'odst_oni'),
    'JOHNSON': (False, 'odst_johnson'),
    'BUCK_BUG_SPLATTERED': (False, 'odst_sergeant_splatter'),
    'BUCK_BUGSPLATTERED': (False, 'odst_sergeant_splatter'),
    'ROMEO_INJURED': (False, 'odst_romeo_damaged'),
}
ODST_COLORS = ('BLACK', 'GRAY', 'SNOW', 'MAROON', 'BRICK', 'ROSE', 'BROWN',
    'WOODLAND', 'COCOA', 'TAN', 'KHAKI', 'DESERT', 'CORAL', 'GOLD', 'SAND',
    'SAGE', 'OLIVE', 'DRAB', 'FOREST', 'GREEN', 'SEA_FOAM', 'TEAL', 'AQUA',
    'CYAN', 'BLUE', 'COBALT', 'ICE', 'VIOLET', 'LAVENDER', 'PINK')


def _colors(game, interface):
    values = mcc.color_indices(interface, game)
    for slot, part in enumerate(('Primary', 'Secondary', 'Tertiary')):
        item = interface.get(f'PlayerModel{part}Color', mcc.NONE)
        if game in {'halo1', 'halo2'} and isinstance(item, str):
            # MCC's legacy IDs are numbered 1..18; native colours are 0..17.
            match = re.fullmatch(r'H[12]_Color_(\d+)', item)
            if match and 1 <= int(match[1]) <= 18:
                values[slot] = int(match[1])-1
            elif item not in (mcc.NONE, ''):
                values[slot] = None
        elif game == 'halo3odst' and isinstance(item, str) and item.startswith('ODST_COLOR_'):
            name = item.removeprefix('ODST_COLOR_')
            values[slot] = ODST_COLORS.index(name) if name in ODST_COLORS else None
    return values


def _selection(game, interface, key, choices, character, warnings):
    item = interface.get(key, mcc.NONE)
    if item in (mcc.NONE, '', None):
        return 0 if choices else None
    lookup = {mcc.normalized(name): i for i, name in enumerate(choices)}
    if isinstance(item, str):
        for candidate in mcc.selection_candidates(game, key, item, character):
            index = lookup.get(mcc.normalized(candidate))
            if index is not None and index < 128:
                return index
    warnings.append(f'MCC {key.removesuffix("Index")} is unavailable in this editing kit; using Game Default.')
    return None


def _choices(doc, root, block):
    field = root.field(block)
    return [doc.value(row, 'selection name') for row in field.as_block()] if field is not None else []


def resolve(game, interface, tags_root):
    """Translate names against this kit. Unknown seasonal content stays default."""
    if game not in mcc.GAME_KEYS or game == 'reach':
        raise ValueError(f'Unsupported MCC launch appearance: {game}')
    from ..tags.backend import TagDocument, read_only_tags
    root = Path(tags_root)
    warnings, writes = [], {}
    colors = _colors(game, interface)
    elite = game != 'halo4' and interface.get('UseEliteModel') is True
    female = interface.get('UseFemaleVoice') is True
    body = interface.get('SpartanBodyIndex', '')
    female_model = isinstance(body, str) and body.endswith(('_Female', '_FEMALE'))
    if female_model:
        female = True
    with read_only_tags():
        with TagDocument('globals/globals.globals', tags_root=root, game=game, must_exist=True) as doc:
            data = doc.tag.root()
            field = data.field('profile colors')
            count = len(field.as_block()) if field is not None else (18 if game == 'halo1' else 18 if game == 'halo2' else 0)
            slots = 1 if game == 'halo1' else 2 if game in {'halo2', 'halo4', 'halo2a', 'halo3odst'} else 3
            for slot, index in enumerate(colors[:slots]):
                if type(index) is int and 0 <= index < min(count, 32):
                    writes[slot if game in {'halo1', 'halo2'} else slot + 1] = index
                elif interface.get(f'PlayerModel{("Primary", "Secondary", "Tertiary")[slot]}Color', mcc.NONE) not in (mcc.NONE, '', None):
                    warnings.append('An MCC armour colour is unavailable in this editing kit; using Game Default.')
            if game in {'halo4', 'halo2a'}:
                field = data.field('visor colors')
                names = [doc.value(row, 'name') for row in field.as_block()] if field is not None else []
                visor = interface.get('VisorColorIndex', mcc.NONE)
                native = mcc.catalog().get('visors', {}).get(game, {}).get(visor)
                source = dict(interface, VisorColorIndex=native) if native else interface
                index = _selection(game, source, 'VisorColorIndex', names, 'spartan', warnings)
                if index is not None:
                    writes[3] = index
            elif game == 'halo1' and interface.get('VisorColorIndex', mcc.NONE) not in (mcc.NONE, 'H1S2_VISOR_DEFAULT'):
                warnings.append('This Halo 1 editing kit uses its source visor material.')
            elif game == 'halo3':
                visor = interface.get('VisorColorIndex', mcc.NONE)
                if isinstance(visor, str) and visor != mcc.NONE:
                    reference = doc.reference(data, 'render object skins')
                    if reference and Path(reference.Filename).is_file():
                        with TagDocument(reference.Filename, tags_root=root, game=game, must_exist=True) as skins:
                            wanted = mcc.normalized(visor).removeprefix('h3')
                            rows = skins.block(skins.tag.root(), 'render_skins_object')
                            row_index = next((i for i, row in enumerate(rows)
                                if skins.value(row, 'types') == 'skinned_object_visor'
                                and mcc.normalized(skins.value(row, 'name')) == wanted), None)
                            # H3's native skin setter maps visor slot 5 to the
                            # flat render-skins index (not the tag type enum).
                            if row_index is not None and row_index < 256:
                                parameters = skins.block(rows[row_index], 'replace_params')
                                if wanted == 'visordefault' or any(skins.value(p, 'type') == 'albedo_color' for p in parameters):
                                    writes[0x26 + 5] = row_index
                                elif not elite:
                                    warnings.append('This MCC visor requires external MCC textures; using the source visor.')
                            elif not elite:
                                warnings.append('MCC visor is unavailable in this editing kit; using Game Default.')
                    elif not elite:
                        warnings.append('MCC visor needs this editing kit\'s render object skins tag.')
        if game in {'halo3', 'halo3odst'}:
            with TagDocument('multiplayer/multiplayer_globals.multiplayer_globals', tags_root=root, game=game, must_exist=True) as doc:
                universal = doc.block(doc.tag.root(), 'universal')
                characters = doc.block(universal[0], 'customized characters') if universal else ()
                characters = {doc.value(row, 'character name'): row for row in characters}
                if game == 'halo3odst':
                    character_id = str(body).removeprefix('ODST_')
                    helmet = 0 if character_id.endswith('_WITH_HELMET') else 1
                    character_id = character_id.removesuffix('_WITH_HELMET').removesuffix('_WITHOUT_HELMET')
                    choice = ODST_CHARACTERS.get(character_id)
                    if choice is None:
                        warnings.append('MCC Firefight character is unavailable in this editing kit; using Game Default.')
                    else:
                        elite, wanted = choice
                        female = elite
                        character = characters.get('dervish' if elite else 'masterchief')
                        areas = doc.block(character, 'customized areas') if character is not None else ()
                        bodies = next((_choices(doc, a, 'customized selection') for a in areas if doc.value(a, 'area name') == 'body'), [])
                        if wanted in bodies:
                            base = 0x12 if elite else 0x0e
                            writes.update({base: helmet, base+1: 0, base+2: 0, base+3: bodies.index(wanted)})
                        else:
                            warnings.append('MCC Firefight character is missing from this editing kit; using Game Default.')
                else:
                    for character_index, name in enumerate(('masterchief', 'dervish')):
                        character = characters.get(name)
                        if character is None:
                            if bool(character_index) == elite:
                                warnings.append('MCC player armour needs this kit\'s customised character definition.')
                            continue
                        kind = 'elite' if character_index else 'spartan'
                        character_warnings = warnings if bool(character_index) == elite else []
                        for area_index, area in enumerate(doc.block(character, 'customized areas')):
                            name = doc.value(area, 'area name')
                            key = H3_AREAS.get(name)
                            if key is None or area_index >= 8:
                                continue
                            if character_index and name == 'backpack':
                                writes[0x0e + character_index*8 + area_index] = 0
                                continue
                            if character_index and name in {'leftshoulder', 'rightshoulder', 'chest', 'arms', 'legs'}:
                                key = 'Elite' + key
                            # Elite body geometry follows the selected elite armour.
                            source = interface
                            if character_index and name == 'body':
                                source = dict(interface, SpartanBodyIndex=('base' if str(interface.get('EliteHelmetIndex', '')).startswith('H3E_') else 'legacy'))
                            index = _selection(game, source, key, _choices(doc, area, 'customized selection'), kind, character_warnings)
                            if index is not None:
                                writes[0x0e + character_index*8 + area_index] = index
        elif game in {'halo4', 'halo2a'}:
            with TagDocument('globals/player_model_customization.player_model_customization_globals', tags_root=root, game=game, must_exist=True) as doc:
                data = doc.tag.root()
                for key, block, offset in MODERN_AREAS:
                    source = interface
                    if game == 'halo2a' and elite:
                        if key in {'HelmetIndex', 'ChestIndex', 'ArmsIndex', 'LegsIndex'}:
                            key = 'Elite' + key
                        elif key in {'LeftShoulderIndex', 'RightShoulderIndex'}:
                            continue
                        elif key == 'EliteArmorIndex' and interface.get(key, mcc.NONE) == mcc.NONE:
                            # Classic H2A elite armour is a whole-body variant.
                            # MCC stores its identity in the individual part IDs.
                            match = re.fullmatch(r'H2A_Elite_Helmet_VAR(\d+)', str(interface.get('EliteHelmetIndex', '')))
                            if match:
                                source = dict(interface, EliteArmorIndex=f'var_{match[1]}')
                    names = _choices(doc, data, block)
                    if not names:
                        continue
                    index = _selection(game, source, key, names, 'elite' if elite else 'spartan', warnings)
                    if index is not None:
                        writes[offset] = index
        if game != 'halo1':
            writes[4] = int(elite)
    mask = 0 if game in {'halo1', 'halo2'} else 3 if game in {'halo4', 'halo2a'} else 1
    flags = ((2 if female_model else 0) | int(female)) if mask == 3 else int(female) if mask else 0
    return Appearance(writes, mask, flags, tuple(dict.fromkeys(warnings)))


def launch_patches(executable, game, tool, tags_root, *, use_mcc=True, report=None):
    """Prepare before launch side effects; automatic defaults fail gracefully."""
    from . import tagtest_profiles as profiles
    def warn(message):
        if report:
            report({'WARNING'}, message)
        else:
            print(f'Foundry: {message}')
    if not use_mcc:
        return profiles.launch_patches(executable, game, tool, tags_root)
    saved = profiles.load().selected(game)
    if saved is not None and saved.appearance_source=='SAVED':
        return profiles.launch_patches(executable, game, tool, tags_root)
    try:
        _, settings = mcc.read_settings()
        interface = mcc.interface_settings(settings, game)
        if game == 'reach':
            from . import tagtest_profile_mcc, tagtest_profile_native
            catalog = profiles.catalog(tags_root)
            appearance = tagtest_profile_mcc.resolve(interface, catalog)
            base = saved or profiles.Profile('mcc', 'MCC', 'MCC')
            profile = replace(base, armor=appearance.armor, body=appearance.body,
                primary_color=appearance.colors[0], secondary_color=appearance.colors[1],
                visor=appearance.visor, firefight_voice=appearance.firefight_voice)
            records = tagtest_profile_native.patch_records(executable, profile, catalog.resolve(profile),
                game=game, tool=tool, appearance_only=saved is None)
        else:
            from .mcc_profile_native import patch_records
            appearance = resolve(game, interface, tags_root)
            records = patch_records(executable, game, tool, appearance)
            if saved is not None:
                profiles.validate(saved)
                from .player_profile_names import patch_records as name_records
                records += name_records(executable,game,tool,saved.gamertag)
        for message in appearance.warnings:
            warn(message)
        return records
    except (OSError, ValueError, RuntimeError) as error:
        warn(f'MCC launch appearance could not be applied: {error}')
        return profiles.launch_patches(executable, game, tool, tags_root)
