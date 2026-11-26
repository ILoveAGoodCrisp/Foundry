"""Saved local player profiles and read-only, project-specific armor catalogs."""
from dataclasses import asdict, dataclass, field
from functools import lru_cache
import json
import os
from pathlib import Path
import tempfile
from uuid import uuid4

VERSION = 2
GAMES = ('halo1', 'halo2', 'halo3', 'halo3odst', 'reach', 'halo4', 'halo2a')
DEFAULT = 'GAME_DEFAULT'
MAX_CREDITS = 0x7fffffff
MODEL_AREAS = (
    ('helmet', 'Helmet', 'helmet selections'),
    ('left_shoulder', 'Left Shoulder', 'left shoulder selections'),
    ('right_shoulder', 'Right Shoulder', 'right shoulder selections'),
    ('chest', 'Chest', 'chest selections'),
    ('wrist', 'Wrist', 'wrist selections'),
    ('utility', 'Utility', 'utility selections'),
    ('paint_scheme', 'Knee Guards', 'paint scheme selections'),
    ('elite', 'Elite Armor', 'elite selections'),
)
EFFECT_AREAS = (
    ('spartan_effect', 'Armor Effect', 'spartan armor effect selections'),
    ('elite_effect', 'Elite Armor Effect', 'elite armor effect selections'),
)
AREAS = MODEL_AREAS + EFFECT_AREAS
PERSONAL_AREAS = (('visor', 'Visor Color'), ('firefight_voice', 'Firefight Voice'))
ARMOR_COLORS = ('primary_color', 'secondary_color')
BODIES = ('GAME_DEFAULT', 'SPARTAN_MALE', 'SPARTAN_FEMALE', 'ELITE')
EXTRA_AREAS = ('arms', 'legs', 'techsuit', 'backpack', 'elite_helmet', 'elite_left_shoulder',
               'elite_right_shoulder', 'elite_chest', 'elite_arms', 'elite_legs', 'elite_body', 'character')


@dataclass(frozen=True)
class Profile:
    id: str
    name: str
    gamertag: str
    armor: dict = field(default_factory=dict)
    body: str = DEFAULT
    primary_color: int = -1
    secondary_color: int = -1
    detail_color: int = -1  # Legacy field; Reach's third appearance color is a visor index.
    credits: int = -1
    visor: str = DEFAULT
    firefight_voice: str = DEFAULT
    game: str = 'reach'
    tertiary_color: int = -1
    # Old Reach profiles retain the preference-controlled behaviour. New UI
    # presets explicitly choose SAVED and work without MCC, even if it is the
    # default for launches that have no saved-appearance override.
    appearance_source: str = 'PREFERENCE'


def validate(profile, *, check_gamertag=True):
    if not isinstance(profile, Profile):
        raise ValueError('Invalid TagTest profile')
    if profile.game not in GAMES or profile.appearance_source not in {'SAVED', 'PREFERENCE'}:
        raise ValueError('Invalid player profile game or appearance source')
    for label, value, maximum in (('Profile name', profile.name, 80), ('Gamertag', profile.gamertag, 15)):
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f'{label} cannot be empty')
        if any(ord(char) < 32 or 127 <= ord(char) < 160 or 0xd800 <= ord(char) <= 0xdfff for char in value):
            raise ValueError(f'{label} cannot contain control characters')
        if len(value.encode('utf-16le')) // 2 > maximum:
            raise ValueError(f'{label} must fit within {maximum} characters')
    # Reach's player-data codec has six character ranges: NUL, digits, lower
    # and upper case ASCII, parentheses, and space. Other characters fail its
    # encode/decode round-trip assertion even in a local standalone game.
    if check_gamertag and any(not (char.isascii() and (char.isalnum() or char in ' ()')) for char in profile.gamertag):
        raise ValueError('Gamertags may use only letters, numbers, spaces, and parentheses. Edit the profile before launching')
    if (not isinstance(profile.id, str) or not profile.id or len(profile.id) > 80
            or profile.id in {'NONE', DEFAULT}
            or any(not (char.isascii() and (char.isalnum() or char in '_-')) for char in profile.id)):
        raise ValueError('Invalid TagTest profile identifier')
    if profile.body not in BODIES:
        raise ValueError('Invalid player model in TagTest profile')
    allowed = {area[0] for area in AREAS} | (set(EXTRA_AREAS) if profile.game != 'reach' else set())
    if not isinstance(profile.armor, dict) or set(profile.armor) - allowed:
        raise ValueError('Invalid armor areas in TagTest profile')
    for value in profile.armor.values():
        if not isinstance(value, str) or not value or len(value) > 256 or '\0' in value:
            raise ValueError('Invalid armor selection in TagTest profile')
    for key, label in PERSONAL_AREAS:
        value = getattr(profile, key)
        if not isinstance(value, str) or not value or len(value) > 256 or '\0' in value:
            raise ValueError(f'Invalid {label.lower()} selection in TagTest profile')
    for value in (profile.primary_color, profile.secondary_color, profile.detail_color, profile.tertiary_color):
        if type(value) is not int or not -1 <= value < 32:
            raise ValueError('Invalid armor color in TagTest profile')
    if type(profile.credits) is not int or not -1 <= profile.credits <= MAX_CREDITS:
        raise ValueError(f'Credits must be between 0 and {MAX_CREDITS:,}, or use Game Default')
    return profile


def settings_path():
    return Path(os.environ['APPDATA'], 'Foundry', 'tagtest_profiles.json')


@dataclass
class Library:
    profiles: list = field(default_factory=list)
    active: str = ''
    active_games: dict = field(default_factory=dict)

    def selected(self, game='reach'):
        active = self.active if game == 'reach' else self.active_games.get(game, '')
        return next((profile for profile in self.profiles if profile.id == active and profile.game == game), None)

    def for_game(self, game):
        return [profile for profile in self.profiles if profile.game == game]

    def select(self, game, identifier):
        if game not in GAMES or identifier and not any(p.game == game and p.id == identifier for p in self.profiles):
            raise ValueError('The selected player profile is missing')
        if game == 'reach':
            self.active = identifier
        else:
            self.active_games[game] = identifier


def load(path=None):
    path = Path(path) if path is not None else settings_path()
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return Library()
    except (OSError, ValueError) as error:
        raise ValueError(f'Could not read saved TagTest profiles: {error}') from error
    try:
        if not isinstance(data, dict) or data.get('version') not in (1, VERSION) or not isinstance(data.get('profiles'), list):
            raise ValueError('Unsupported TagTest profiles file')
        # Preserve previously saved names so they can still be selected, edited,
        # or deleted. Enforce engine compatibility on Save Profile and launch.
        profiles = [validate(Profile(**value), check_gamertag=False) for value in data['profiles']]
        ids = [profile.id for profile in profiles]
        if len(ids) != len(set(ids)):
            raise ValueError('Duplicate TagTest profile identifiers')
        active = data.get('active', '')
        if not isinstance(active, str) or active and not any(p.id == active and p.game == 'reach' for p in profiles):
            raise ValueError('The selected TagTest profile is missing')
        active_games = data.get('active_games', {})
        if not isinstance(active_games, dict):
            raise ValueError('Invalid player profile selections')
        library = Library(profiles, active)
        for game, identifier in active_games.items():
            if game == 'reach' or not isinstance(identifier, str):
                raise ValueError('Invalid player profile selection')
            library.select(game, identifier)
        return library
    except (TypeError, ValueError) as error:
        raise ValueError(f'Invalid saved TagTest profiles: {error}') from error


def save(library, path=None):
    path = Path(path) if path is not None else settings_path()
    ids = [validate(profile, check_gamertag=False).id for profile in library.profiles]
    if len(set(ids)) != len(ids) or library.active and library.active not in ids:
        raise ValueError('Invalid TagTest profile selection')
    check = Library(library.profiles)
    check.select('reach', library.active)
    for game, identifier in library.active_games.items():
        if game == 'reach':
            raise ValueError('Invalid player profile selection')
        check.select(game, identifier)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(dict(version=VERSION, active=library.active, active_games=library.active_games,
                           profiles=[asdict(profile) for profile in library.profiles]), stream, indent=2, ensure_ascii=False)
            stream.write('\n')
        os.replace(temporary, path)
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()


def put(profile, path=None):
    validate(profile)
    library = load(path)
    if any(p.id==profile.id and p.game!=profile.game for p in library.profiles):
        raise ValueError('A saved profile cannot be moved to another game')
    if any(p.game == profile.game and p.name.casefold() == profile.name.casefold() and p.id != profile.id for p in library.profiles):
        raise ValueError('A TagTest profile already uses that name')
    index = next((i for i, item in enumerate(library.profiles) if item.id == profile.id), len(library.profiles))
    if index == len(library.profiles):
        library.profiles.append(profile)
    else:
        library.profiles[index] = profile
    library.select(profile.game, profile.id)
    save(library, path)


def new_id():
    return uuid4().hex


def launch_patches(executable, game, tool, tags_root):
    """Resolve and verify the selected preset before any launch side effects."""
    profile = load().selected(game)
    if profile is None:
        return []
    if tool not in {'tag_test', 'tag_play'}:
        raise ValueError('Saved profiles require TagTest or TagPlay. Choose Game Default for other tools')
    validate(profile)
    if game != 'reach':
        from .player_profile_catalog import catalog as game_catalog
        from .mcc_profile_native import patch_records as appearance_records
        from .player_profile_names import patch_records as name_records
        return [*appearance_records(executable, game, tool, game_catalog(tags_root, game).resolve(profile)),
                *name_records(executable, game, tool, profile.gamertag)]
    from .tagtest_profile_native import patch_records
    return patch_records(executable, profile, catalog(tags_root).resolve(profile), game=game, tool=tool)


@dataclass(frozen=True)
class Choice:
    id: str
    label: str
    index: int


@dataclass(frozen=True)
class Catalog:
    areas: dict
    colors: tuple

    def resolve(self, profile):
        validate(profile)
        result = {}
        for key, label, _ in AREAS:
            selected = profile.armor.get(key, DEFAULT)
            if selected == DEFAULT:
                continue
            choice = next((c for c in self.areas[key] if c.id == selected), None)
            if choice is None:
                raise ValueError(f'{profile.name}: {label} selection "{selected}" is missing from this editing kit. Edit the profile before launching')
            if not 0 <= choice.index < 128:
                raise ValueError(f'{label} selection is outside Reach\'s supported range')
            result[key] = choice.index
        for key, label in PERSONAL_AREAS:
            selected = getattr(profile, key)
            if selected == DEFAULT:
                continue
            choice = next((c for c in self.areas.get(key, ()) if c.id == selected), None)
            if choice is None:
                raise ValueError(f'{profile.name}: {label} selection "{selected}" is missing from this editing kit. Edit the profile before launching')
            if not 0 <= choice.index < 128:
                raise ValueError(f'{label} selection is outside Reach\'s supported range')
            result[key] = choice.index
        for name in ARMOR_COLORS:
            index = getattr(profile, name)
            if index >= len(self.colors):
                raise ValueError(f'{profile.name}: an armor color is missing from this editing kit')
        return result


CATALOG_PATHS = (
    'globals/player_model_customization.player_model_customization_globals',
    'globals/globals.globals',
    'ui/supply_depot.cookie_purchase_globals',
    'ui/cui/strings/start_menu_player_strings.multilingual_unicode_string_list',
)


def catalog(tags_root):
    root = Path(tags_root).resolve()
    stamps = []
    for relative in CATALOG_PATHS:
        path = root / relative
        try:
            stat = path.stat()
            stamps.append((stat.st_mtime_ns, stat.st_size))
        except FileNotFoundError:
            stamps.append(None)
    voice_path = _voice_path(str(root), stamps[1])
    try:
        info = Path(voice_path).stat() if voice_path else None
        stamps.append((info.st_mtime_ns, info.st_size) if info else None)
    except FileNotFoundError:
        stamps.append(None)
    return _catalog(str(root), tuple(stamps), voice_path)


@lru_cache(maxsize=8)
def _voice_path(root, globals_stamp):
    from ..tags.backend import TagDocument, read_only_tags
    with read_only_tags(), TagDocument(CATALOG_PATHS[1], tags_root=root, game='reach', must_exist=True) as document:
        reference = document.reference(document.tag.root(), 'survival_mode globals')
        return str(reference.Filename) if reference is not None else ''


@lru_cache(maxsize=8)
def _catalog(root, stamps, voice_path):
    from ..tags.backend import TagDocument, read_only_tags
    with read_only_tags():
        with TagDocument(CATALOG_PATHS[0], tags_root=root, game='reach', must_exist=True) as document:
            areas = {key: [Choice(e.field('selection name').value, e.field('selection name').value, i)
                           for i, e in enumerate(document.tag.root().field(block).as_block())]
                     for key, _, block in AREAS}
        strings = {}
        if stamps[3] is not None:
            with TagDocument(CATALOG_PATHS[3], tags_root=root, game='reach', must_exist=True) as document:
                raw = document.tag.root().field('string data utf8').value
                for entry in document.tag.root().field('string references').as_block():
                    offset = entry.field('english offset').value
                    if 0 <= offset < len(raw):
                        end = raw.find(b'\0', offset)
                        if end >= offset:
                            strings[entry.field('string id').value] = raw[offset:end].decode('utf-8')
        labels = {}
        if stamps[2] is not None:
            with TagDocument(CATALOG_PATHS[2], tags_root=root, game='reach', must_exist=True) as document:
                root_tag = document.tag.root()
                families = {}
                for family in root_tag.field('helmet purchasable families').as_block():
                    title = strings.get(family.field('display title').value, '')
                    for ref in family.field('purchasable items').as_block():
                        index = ref.field('purchasable item reference').as_struct().field('item reference').value
                        families[index] = title
                region_keys = {('spartan ' + block.removesuffix(' selections')): key for key, _, block in MODEL_AREAS[:-1]}
                region_keys['elite'] = 'elite'
                region_keys['spartan armour effect'] = 'spartan_effect'
                region_keys['elite armour effect'] = 'elite_effect'
                for i, item in enumerate(root_tag.field('purchasable items').as_block()):
                    label_id = item.field('display name').value
                    label = strings.get(label_id, label_id)
                    appearance = item.field('purchase player appearance').as_struct()
                    for block, region, selection in (
                        ('permutations', 'model_region', 'model_customization_selection_name'),
                        ('armor effects permutations', 'non_model_region', 'non_model_customization_selection_name'),
                    ):
                        for entry in appearance.field(block).as_block():
                            key = region_keys.get(entry.field(region).value)
                            if key:
                                name = entry.field(selection).value
                                labels[key, name] = f'{families[i]} / {label}' if key == 'helmet' and families.get(i) else label
                    for block, selection, key in (('visor tints', 'visor color name', 'visor'),
                                                   ('voices', 'voice name', 'firefight_voice')):
                        for entry in appearance.field(block).as_block():
                            labels[key, entry.field(selection).value] = label
        with TagDocument(CATALOG_PATHS[1], tags_root=root, game='reach', must_exist=True) as document:
            colors = tuple(strings.get(f'color_{i:02d}', f'Color {i + 1}')
                           for i, _ in enumerate(document.tag.root().field('profile colors').as_block()))
            visor_field = document.tag.root().field('visor colors')
            areas['visor'] = [Choice(e.field('name').value, e.field('name').value, i)
                             for i, e in enumerate(visor_field.as_block())] if visor_field is not None else []
        areas['firefight_voice'] = []
        if voice_path and stamps[4] is not None:
            with TagDocument(voice_path, tags_root=root, game='reach', must_exist=True) as document:
                field = document.tag.root().field('spartan voices')
                if field is not None:
                    areas['firefight_voice'] = [Choice(e.field('name').value, e.field('name').value, i)
                                               for i, e in enumerate(field.as_block())]
        areas = {key: tuple(Choice(c.id, labels.get((key, c.id), c.id.replace('_', ' ').title()), c.index)
                            for c in choices) for key, choices in areas.items()}
        return Catalog(areas, colors)
