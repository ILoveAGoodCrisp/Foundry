"""Copy MCC's saved appearance into an editable local launch-profile draft."""
from dataclasses import dataclass

from .. import mcc_customization as mcc
from . import tagtest_profiles as profiles


MCC_AREAS = {
    'helmet': 'HelmetIndex', 'left_shoulder': 'LeftShoulderIndex',
    'right_shoulder': 'RightShoulderIndex', 'chest': 'ChestIndex',
    'wrist': 'WristIndex', 'utility': 'UtilityIndex', 'paint_scheme': 'KneesIndex',
    'elite': 'EliteArmorIndex', 'spartan_effect': 'SpartanArmorEffectIndex',
    'elite_effect': 'EliteArmorEffectIndex',
}


@dataclass(frozen=True)
class Appearance:
    armor: dict
    body: str
    colors: tuple[int, ...]
    warnings: tuple[str, ...]
    visor: str = profiles.DEFAULT
    firefight_voice: str = profiles.DEFAULT


def resolve(interface, catalog):
    """Use the same MCC IDs and colour mappings as the biped importer.

    Resolve selection names against this project's actual catalog, never MCC's
    item order. Missing or unsupported pieces use Game Default with a warning.
    Identity and credits are deliberately not inferred from settings/account IDs.
    """
    if not isinstance(interface, dict):
        raise ValueError('MCC settings have no Reach customisation data')
    armor, warnings = {}, []
    for area, label, _ in profiles.AREAS:
        key = MCC_AREAS[area]
        item = interface.get(key, mcc.NONE)
        choices = catalog.areas[area]
        lookup = {mcc.normalized(choice.id): choice.id for choice in choices}
        character = 'elite' if area in {'elite', 'elite_effect'} else 'spartan'
        if item in (mcc.NONE, '', None):
            # An explicit default selection clears any older saved override.
            if choices:
                armor[area] = choices[0].id
            continue
        match = None
        if isinstance(item, str):
            match = next((lookup[mcc.normalized(candidate)] for candidate in
                mcc.selection_candidates('reach', key, item, character)
                if mcc.normalized(candidate) in lookup), None)
        if match is None:
            warnings.append(f'{label} is unavailable in this editing kit; using Game Default.')
        else:
            armor[area] = match
    body = profiles.DEFAULT
    elite = interface.get('UseEliteModel')
    spartan = interface.get('SpartanBodyIndex', mcc.NONE)
    if elite is True:
        body = 'ELITE'
    elif isinstance(spartan, str) and spartan in {'HR_Spartan_Male', 'HR_Spartan_Female'}:
        body = 'SPARTAN_FEMALE' if spartan.endswith('_Female') else 'SPARTAN_MALE'
    else:
        warnings.append('Character type is unavailable; using Game Default.')
    colors = []
    for label, index in zip(('Primary', 'Secondary'), mcc.color_indices(interface, 'reach')):
        if type(index) is int and 0 <= index < min(len(catalog.colors), 32):
            colors.append(index)
        else:
            colors.append(-1)
            warnings.append(f'{label} color is unavailable; using Game Default.')
    personal = {}
    for area, label, key, mapping in (('visor', 'Visor color', 'VisorColorIndex', 'visors'),
                                     ('firefight_voice', 'Firefight voice', 'VoiceIndex', 'voices')):
        item = interface.get(key, mcc.NONE)
        choices = catalog.areas.get(area, ())
        selected = profiles.DEFAULT
        if item in (mcc.NONE, '', None):
            if choices:
                selected = choices[0].id
        elif isinstance(item, str):
            table = mcc.catalog().get(mapping, {}).get('reach', {})
            native = next((value for name, value in table.items() if mcc.normalized(name) == mcc.normalized(item)), None)
            selected = next((c.id for c in choices if c.id == native), profiles.DEFAULT)
        if selected == profiles.DEFAULT and item not in (mcc.NONE, '', None):
            warnings.append(f'{label} is unavailable in this editing kit; using Game Default.')
        personal[area] = selected
    return Appearance(armor, body, tuple(colors), tuple(warnings), **personal)


def resolve_game(game, interface, tags_root):
    """Reuse launch translation, then retain named choices for future editing.

    Native indices are resolved back through the same kit's catalog. Saving a
    snapshot therefore preserves item identity if tag entries are reordered.
    """
    if game == 'reach':
        return resolve(interface, profiles.catalog(tags_root))
    from . import mcc_launch_profile, player_profile_catalog
    catalog = player_profile_catalog.catalog(tags_root, game)
    native = mcc_launch_profile.resolve(game, interface, tags_root)
    warnings = list(native.warnings)
    armor = {}
    visor = profiles.DEFAULT
    elite = native.writes.get(4) == 1
    if game in {'halo1', 'halo3odst'}:
        body = profiles.DEFAULT
    elif elite:
        body = 'ELITE'
    elif game in {'halo4', 'halo2a'} and native.flags_value & 2:
        body = 'SPARTAN_FEMALE'
    else:
        body = 'SPARTAN_MALE'

    def selected(key, index):
        choice = next((c.id for c in catalog.areas.get(key, ()) if c.index == index), None)
        if choice is None:
            label = player_profile_catalog.AREA_LABELS.get(key, key)
            warnings.append(f'{label} is unavailable in this editing kit; using Game Default.')
        return choice

    if game == 'halo3odst':
        base = 0x12 if elite else 0x0e
        if base + 3 in native.writes:
            character = selected('character', int(elite) * 128 + native.writes[base + 3])
            if character is not None:
                armor['character'] = character
                helmet = selected('helmet', native.writes[base])
                if helmet is not None:
                    armor['helmet'] = helmet
    else:
        for key, offset in catalog.offsets.items():
            group = catalog.groups.get(key, 'all')
            if group != 'all' and (group == 'elite') != elite:
                continue
            if offset not in native.writes:
                continue
            choice = selected(key, native.writes[offset])
            if choice is None:
                continue
            if key == 'visor':
                visor = choice
            else:
                armor[key] = choice
    colors = tuple(native.writes.get(slot if game in {'halo1', 'halo2'} else slot + 1, -1)
                   for slot, _ in enumerate(player_profile_catalog.color_fields(game)))
    return Appearance(armor, body, colors, tuple(dict.fromkeys(warnings)), visor=visor)


def read(tags_root, *, game='reach'):
    """Discover the MCC save and resolve its appearance against the source tags."""
    source, settings = mcc.read_settings()
    appearance = resolve_game(game, mcc.interface_settings(settings, game), tags_root)
    return source, appearance
