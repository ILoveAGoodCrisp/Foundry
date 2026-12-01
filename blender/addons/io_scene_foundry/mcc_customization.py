"""Read MCC's local AceSettings and translate item IDs to tag selection names.

This module deliberately has no Blender dependency. Settings are only read;
neither the player's save nor any source tags are modified.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import struct
import zlib


GAME_KEYS = {'halo1': 'halo1', 'halo2': 'halo2', 'halo3': 'halo3',
             'halo3odst': 'halo3odst', 'reach': 'haloreach', 'halo4': 'halo4',
             'halo2a': 'crosstitle-h2a'}
NONE = 'CustomizationItem_None'
MAX_SETTINGS_SIZE = 16 * 1024 * 1024
CUSTOMIZATION_CACHE_VERSION = 5


def decode_settings(data: bytes) -> dict:
    """Read either observed ACC header variant (1/1 and 1/2).

    Both use a 44-byte header and zlib JSON. MCC can change the header
    variant when it rewrites an otherwise unchanged player profile.
    """
    if data.startswith(b'ACC\0'):
        if len(data) < 46:
            raise ValueError('MCC settings are truncated')
        if data[4:8] not in (b'\x01\x01\0\0', b'\x01\x02\0\0'):
            raise ValueError('Unsupported MCC AceSettings header')
        decoder = zlib.decompressobj()
        try:
            decoded = decoder.decompress(data[44:], MAX_SETTINGS_SIZE + 1)
        except zlib.error as exc:
            raise ValueError('MCC settings contain invalid compressed data') from exc
        if len(decoded) > MAX_SETTINGS_SIZE or not decoder.eof:
            raise ValueError('MCC settings are truncated or too large')
        expected_version = struct.unpack_from('<I', data, 8)[0]
    else:
        decoded = data  # Also accept an explicitly selected, decoded JSON file.
        expected_version = None
    if len(decoded) > MAX_SETTINGS_SIZE:
        raise ValueError('MCC settings are too large')
    try:
        result = json.loads(decoded)
    except (ValueError, UnicodeError) as exc:
        raise ValueError('MCC settings do not contain valid JSON') from exc
    if not isinstance(result, dict) or not any(f'GameData[{k}]' in result for k in GAME_KEYS.values()):
        raise ValueError('This file does not contain MCC player settings')
    if expected_version is not None and result.get('Version') != expected_version:
        raise ValueError('MCC settings header and JSON versions differ')
    return result


def steam_roots() -> tuple[Path, ...]:
    paths = []
    try:
        import winreg
        for hive, key, name in ((winreg.HKEY_CURRENT_USER, r'Software\Valve\Steam', 'SteamPath'),
                                (winreg.HKEY_LOCAL_MACHINE, r'SOFTWARE\WOW6432Node\Valve\Steam', 'InstallPath')):
            try:
                with winreg.OpenKey(hive, key) as handle:
                    paths.append(Path(winreg.QueryValueEx(handle, name)[0]))
            except OSError:
                pass
    except ImportError:
        pass
    for name in ('ProgramFiles(x86)', 'ProgramFiles'):
        if os.environ.get(name):
            paths.append(Path(os.environ[name]) / 'Steam')
    return tuple(dict.fromkeys(paths))


def find_settings_files(roots=None, local_root=None) -> list[Path]:
    """Search account/profile slots rather than embedding Steam or Xbox IDs."""
    found = set()
    for root in steam_roots() if roots is None else roots:
        root = Path(root)
        userdata = root if root.name.lower() == 'userdata' else root / 'userdata'
        found.update(userdata.glob('*/976730/remote/*/Saves/AceSettings/data'))
    if local_root is None and os.environ.get('USERPROFILE'):
        local_root = Path(os.environ['USERPROFILE']) / 'AppData/LocalLow/MCC'
    if local_root is not None:
        root = Path(local_root)
        for pattern in ('*/Saves/AceSettings/data', 'Saved/*/Saves/AceSettings/data'):
            found.update(root.glob(pattern))
    # Most recently saved profile first; path breaks ties deterministically.
    candidates = []
    for path in found:
        try:
            candidates.append((path.stat().st_mtime_ns, str(path), path))
        except OSError:
            continue
    return [p for _, _, p in sorted(candidates, reverse=True)]


@lru_cache(maxsize=16)
def _read_settings(path: str, modified: int, size: int) -> dict:
    return decode_settings(Path(path).read_bytes())


def read_settings(path='') -> tuple[Path, dict]:
    candidates = [Path(path)] if path else find_settings_files()
    errors = []
    for candidate in candidates:
        try:
            info = candidate.stat()
            if info.st_size > MAX_SETTINGS_SIZE:
                raise ValueError('MCC settings are too large')
            return candidate, _read_settings(str(candidate.resolve()), info.st_mtime_ns, info.st_size)
        except (OSError, ValueError) as exc:
            errors.append(str(exc))
    if errors:
        raise ValueError('Cannot read MCC settings: ' + errors[0])
    raise ValueError('MCC AceSettings were not found in the default save locations')


def interface_settings(settings: dict, game: str) -> dict:
    record = settings.get(f'GameData[{GAME_KEYS.get(game, game)}]')
    interface = record.get('InterfaceData') if isinstance(record, dict) else None
    if not isinstance(interface, dict):
        raise ValueError(f'MCC settings have no customisation data for {game}')
    return interface


def customization_signature(interface: dict) -> str:
    # Profiles alone are insufficient: correcting an item mapping must also
    # invalidate collections saved with an older, incorrect appearance.
    payload = {'version': CUSTOMIZATION_CACHE_VERSION, 'catalog': catalog(), 'interface': interface}
    visor = interface.get('VisorColorIndex', '')
    armor = interface.get('PlayerModelPrimaryColor', '')
    if ((isinstance(visor, str) and visor.startswith(('H1S2_VISOR_', 'H3_VISOR_'))) or
            (isinstance(armor, str) and armor.startswith('H1_Color_'))):
        from .mcc_assets import find_mcc_pak
        try:
            path = find_mcc_pak()
            info = path.stat() if path is not None else None
            payload['mcc_assets'] = (str(path), info.st_size, info.st_mtime_ns) if info else None
        except OSError:
            payload['mcc_assets'] = None
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def player_character(path, game: str) -> str | None:
    """Only offer armour selection on player bipeds that expose those parts."""
    path = PureWindowsPath(str(path).replace('/', '\\'))
    if path.suffix.lower() != '.biped':
        return None
    name = path.stem.lower()
    players = {
        'halo1': ({'cyborg', 'cyborg_mp'}, set()),
        'halo2': ({'masterchief', 'masterchief_mp'}, {'elite', 'elite_mp'}),
        'halo3': ({'mp_masterchief'}, {'mp_elite'}),
        'reach': ({'spartans'}, {'elite'}),
        'halo4': ({'storm_masterchief'}, set()),
        'halo2a': ({'storm_masterchief'}, {'h2a_elite'}),
    }
    spartan, elite = players.get(game, (set(), set()))
    return 'spartan' if name in spartan else 'elite' if name in elite else None


def normalized(name: str) -> str:
    return re.sub(r'[^a-z0-9]', '', name.lower())


@lru_cache(maxsize=1)
def catalog() -> dict:
    return json.loads((Path(__file__).parent / 'mcc/customization.json').read_text(encoding='utf-8'))


def selection_candidates(game: str, key: str, item: str, character: str) -> list[str]:
    entries = catalog().get('selections', {}).get(game, {})
    if game == 'reach' and key.endswith('ArmorEffectIndex'):
        # AceSettings uses a shared ArmorEffect ID family, while MCC's menu
        # catalog also names the Spartan/Elite variants of the same effects.
        family = 'Elite' if character == 'elite' else 'Spartan'
        item = re.sub(r'^HR_ArmorEffect_', f'HR_{family}ArmorEffect_', item, flags=re.I)
    explicit = entries.get(item)
    if explicit is None:
        # MCC IDs and original menu labels differ in punctuation/capitalisation.
        explicit = next((value for name, value in entries.items()
                         if normalized(name) == normalized(item)), None)
    if explicit:
        return [explicit]
    value = re.sub(r'^(HR|H3E|H3|H4|H2A)_', '', item, flags=re.I)
    value = re.sub(r'^(Spartan_?|Elite_?)?(Helmet|LeftShoulder|RightShoulder|Chest|Arms|Legs|Backpack|Techsuit|KneeGuards|Wrist|Utility|ArmorEffect|VisorColor|Visor)_', '', value, flags=re.I)
    if key.endswith('ArmorEffectIndex') and value.lower() == 'default':
        return ['default_armor']
    area = {'HelmetIndex': 'helmet', 'ChestIndex': 'chest',
            'LeftShoulderIndex': 'leftshoulder', 'RightShoulderIndex': 'rightshoulder',
            'ArmsIndex': 'arms', 'LegsIndex': 'legs', 'SpartanBodyIndex': 'techsuit',
            'EliteHelmetIndex': 'head', 'EliteChestIndex': 'chest',
            'EliteLeftShoulderIndex': 'leftshoulder', 'EliteRightShoulderIndex': 'rightshoulder',
            'EliteArmsIndex': 'arms', 'EliteLegsIndex': 'legs'}.get(key, '')
    if game == 'halo3':
        if character == 'elite':
            alias = {'combat': 'base', 'assault': 'mp_predator', 'flight': 'mp_raptor',
                     'commando': 'mp_scythe', 'ascetic': 'mp_blades'}.get(value.lower())
            return ([alias] if alias else []) + [value, f'el_{value}']
        if item.startswith('H3_'):
            # MCC uses H3_ for both original armour and later seasonal items.
            return [value] + (['legacy'] if normalized(value) in {'markvi', 'default'} else []) + [f'legacy_{area}_{value}']
        return [value, f'mp_{area}_{value}', f'el_{area}_{value}', f'odst_{area}_{value}', f'techsuit_{value}']
    if game == 'halo4':
        aliases = catalog().get('halo4_names', {})
        value = aliases.get(value.upper(), value.lower())
        prefixes = {'LeftShoulderIndex': 'lshoulder', 'RightShoulderIndex': 'rshoulder'}
        return [f'{prefixes.get(key, area)}_{value}', value]
    if game == 'halo2a':
        prefix = {'HelmetIndex': 'helmet', 'EliteHelmetIndex': 'helmet_elite',
                  'ChestIndex': 'chest', 'EliteChestIndex': 'torso_elite',
                  'LeftShoulderIndex': 'left_shoulder', 'RightShoulderIndex': 'right_shoulder',
                  'EliteArmsIndex': 'arms_elite', 'EliteLegsIndex': 'legs_elite'}.get(key, area)
        value = {'var1': 'spartan_iv'}.get(value.lower(), value.lower()) if character == 'spartan' else re.sub(r'var(\d)', r'var_\1', value.lower())
        return [f'{prefix}_{value}', f'{prefix}_spartan_{value}', value]
    return [value]


def color_indices(interface: dict, game: str) -> list[int | None]:
    """Translate the named MCC colours before considering legacy numeric slots."""
    lookup = {normalized(name): index for name, index in catalog()['colors'].get(game, {}).items()}
    indices = []
    slots = {'halo1': 1, 'halo2': 2}.get(game, 3)
    for slot, part in enumerate(('Primary', 'Secondary', 'Tertiary')):
        key = f'PlayerModel{part}Color'
        item = interface.get(key)
        if slot >= slots or item == NONE:
            indices.append(None)
            continue
        index = lookup.get(normalized(item)) if isinstance(item, str) else None
        if index is None and not item:
            index = interface.get(key + 'Index')
        indices.append(index)
    return indices


@dataclass
class Appearance:
    permutations: set[tuple[str, str]] = field(default_factory=set)
    extra_permutations: set[tuple[str, str]] = field(default_factory=set)
    instance_names: set[str] | None = None
    colors: list = field(default_factory=lambda: [(1., 1., 1., 1.)] * 4)
    material_overrides: dict = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


def resolve_selections(game, character, interface, selections, defaults, render_regions,
                       *, embedded_permutations=()) -> Appearance:
    """Resolve entire appearance, keeping unused regions explicitly hidden.

    Selections map settings keys to ordered {tag selection name: bits} tables;
    bits are (region, permutation, flags) tuples read from the source kit.
    """
    result = Appearance()
    chosen = {name: '' for name in render_regions}
    female = 'female' in str(interface.get('SpartanBodyIndex', '')).lower()
    hide_mandibles = False

    def apply(bits):
        nonlocal hide_mandibles
        for region, permutation, flags in bits:
            if ('male_only' in flags and female) or ('female_only' in flags and not female):
                continue
            hide_mandibles |= 'mandibles_hidden' in flags
            if region not in render_regions:
                if game == 'halo3' and region == 'chest_flair':
                    result.extra_permutations.add((region, permutation))
                else:
                    result.warnings.append(f'MCC region {region} is missing from this render model')
            elif (region, permutation) in embedded_permutations:
                # Some helmets include the visor as another material on the
                # helmet mesh. Hide the separate visor supplied by defaults.
                chosen[region] = ''
            elif not permutation or permutation in render_regions[region]:
                chosen[region] = permutation
            else:
                result.warnings.append(f'MCC permutation {region}:{permutation} is missing from this render model')
                if 'default' in render_regions[region]:
                    chosen[region] = 'default'

    apply(defaults)
    for key, options in selections.items():
        if not options:
            continue
        item = interface.get(key, NONE)
        match = None
        if isinstance(item, str) and item != NONE:
            lookup = {normalized(name): name for name in options}
            match = next((lookup[normalized(candidate)] for candidate in
                          selection_candidates(game, key, item, character) if normalized(candidate) in lookup), None)
            if match is None:
                detail = catalog().get('unavailable_selections', {}).get(game, {}).get(item)
                reason = detail['reason'] if detail else f'MCC item {item} has no mapping in this tag set'
                result.warnings.append(f'{reason}; using the default {key.removesuffix("Index")}')
        apply(options[match if match is not None else next(iter(options))])
    if hide_mandibles and 'mandibles' in chosen:
        chosen['mandibles'] = ''
    elif hide_mandibles:
        result.warnings.append('This Elite armour requests hidden mandibles, which this tag set does not expose as a separate permutation')
    result.permutations = set(chosen.items())
    return result
