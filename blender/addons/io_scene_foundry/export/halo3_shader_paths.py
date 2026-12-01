"""Preserve H3/ODST shader classes through Tool's extensionless lookup."""
from contextlib import contextmanager
from io import TextIOWrapper
import json
from pathlib import Path, PureWindowsPath
import re
from shutil import copyfileobj

from ..exceptions import ExportCancelled
from ..legacy.import_info import shader_alias_path


GAMES = {'halo3', 'halo3odst'}
ALIAS_NAME = re.compile(r'\bfoundry_[0-9a-f]{16}_s\b', re.IGNORECASE)
MANIFEST_SUFFIX = '.shader_paths.json'


def shader_path(value):
    path = PureWindowsPath(str(value).replace('/', '\\'))
    if (path.is_absolute() or path.drive or path.root or '..' in path.parts
            or not path.suffix.casefold().startswith('.shader')):
        raise ExportCancelled(f'Invalid H3/ODST shader path: {value}')
    return path


def alias_path(path):
    return shader_alias_path(shader_path(path))


def manifest_path(source):
    return Path(str(source) + MANIFEST_SUFFIX)


def source_aliases(source):
    """Scan without loading potentially very large geometry files into memory."""
    names = set()
    with source.open('rb') as raw:
        encoding = 'utf-16' if raw.read(2) in (b'\xff\xfe', b'\xfe\xff') else 'utf-8-sig'
        raw.seek(0)
        # Aliases are ASCII; replacing undecodable legacy text preserves them.
        with TextIOWrapper(raw, encoding=encoding, errors='replace') as stream:
            tail = ''
            while chunk := stream.read(65536):
                text = tail + chunk
                names.update(match.group().casefold() for match in ALIAS_NAME.finditer(text)
                             if match.end() < len(text))
                tail = text[-64:]
            names.update(match.group().casefold() for match in ALIAS_NAME.finditer(tail))
    return names


class Halo3ShaderPaths:
    def __init__(self, tags_root, game):
        self.tags_root = Path(tags_root).resolve()
        self.game = game
        self.aliases = {}

    def resolve(self, value):
        """Alias both classes when a folder contains same-stem shader tags."""
        if self.game not in GAMES:
            return value
        original = shader_path(value)
        source = self.tags_root.joinpath(*original.parts)
        if not source.is_file():
            return value  # The exporter retains its normal missing-tag warning.
        ambiguous = any(
            candidate.is_file() and candidate.stem.casefold() == original.stem.casefold()
            and candidate.suffix.casefold().startswith('.shader')
            and candidate.suffix.casefold() != original.suffix.casefold()
            for candidate in source.parent.iterdir())
        if not ambiguous:
            return value
        alias = alias_path(original)
        self.aliases[str(alias)] = str(original)
        return str(alias)

    def manifest(self, materials):
        """Keep each source's mapping independent of other BSP selections."""
        names = {match.group().casefold() for material in materials
                 for match in ALIAS_NAME.finditer(material.name)}
        aliases = {alias: original for alias, original in self.aliases.items()
                   if PureWindowsPath(alias).stem.casefold() in names}
        return json.dumps({'version': 1, 'game': self.game, 'aliases': aliases},
                          indent=2, sort_keys=True) + '\n'


def read_shader_paths(sources, game):
    """Read saved choices, including on tags-only runs with no virtual scene."""
    expected = {}
    for source in sources:
        source = Path(source)
        names = source_aliases(source)
        if not names:
            continue  # Existing, unaliased JMS/ASS files still compile normally.
        manifest = manifest_path(source)
        try:
            saved = json.loads(manifest.read_text(encoding='utf-8'))
            if saved['version'] != 1 or saved['game'] != game or not isinstance(saved['aliases'], dict):
                raise ValueError('unsupported version, game or aliases')
            found = set()
            for alias, original in saved['aliases'].items():
                alias, original = shader_path(alias), shader_path(original)
                if str(alias).casefold() != str(alias_path(original)).casefold():
                    raise ValueError(f'alias does not match selected shader: {alias}')
                if alias.stem.casefold() not in names:
                    continue
                found.add(alias.stem.casefold())
                key = str(alias).casefold()
                previous = expected.setdefault(key, str(original))
                if previous.casefold() != str(original).casefold():
                    raise ValueError(f'conflicting shader choices for {alias}')
            if found != names:
                raise ValueError('missing shader choices')
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise ExportCancelled(
                f'{source}: cannot restore shader choices from {manifest.name}. '
                f'Export geometry again before exporting tags ({error})') from error
    return expected


@contextmanager
def shader_import_paths(tags_root, sources, game):
    """Provide exact-class copies only while their sources are compiled."""
    if game not in GAMES:
        yield {}
        return
    expected = read_shader_paths(sources, game)
    root = Path(tags_root).resolve()
    copies = []
    try:
        for alias, original in sorted(expected.items()):
            destination = root.joinpath(*shader_path(alias).parts)
            source = root.joinpath(*shader_path(original).parts)
            if (not source.resolve().is_relative_to(root)
                    or not destination.resolve().is_relative_to(root) or not source.is_file()):
                raise ExportCancelled(f'Selected shader is missing or outside the tags directory: {original}')
            # Never overwrite an existing tag, including another running export's copy.
            try:
                stream = destination.open('xb')
            except FileExistsError as error:
                raise ExportCancelled(f'Shader alias is already in use: {destination}') from error
            copies.append(destination)
            with stream, source.open('rb') as input_stream:
                copyfileobj(input_stream, stream)
        yield expected
    finally:
        for path in copies:
            path.unlink(missing_ok=True)


def repair_shader_references(destination, tags_root, game, expected):
    """Repair path and group without changing material indices or geometry."""
    if not expected:
        return 0
    from ..tags.backend import TagDocument

    if game not in GAMES:
        raise ValueError(f'Unsupported shader repair game: {game}')
    suffix = Path(destination).suffix.lower()
    blocks = ['materials']
    if suffix == '.scenario_structure_bsp':
        blocks.append('collision materials')
    elif suffix != '.render_model':
        raise ValueError(f'Unsupported shader repair tag: {destination}')
    # Match the alias path even if Tool wrote an unexpected group.
    aliases = {str(PureWindowsPath(alias).with_suffix('')).casefold(): original
               for alias, original in expected.items()}
    repaired = []
    with TagDocument(destination, tags_root=tags_root, game=game, must_exist=True) as tag:
        for block_name in blocks:
            for index, record in enumerate(tag.block(tag.tag.root(), block_name)):
                reference = tag.reference(record, 'render method')
                if reference is None:
                    continue  # Special BSP materials have no shader.
                key = str(PureWindowsPath(reference.RelativePath)).casefold()
                wanted = aliases.get(key)
                if wanted is not None:
                    tag.set_reference(record, 'render method', wanted)
                    repaired.append((block_name, index, wanted))
                elif ALIAS_NAME.fullmatch(reference.ShortName):
                    raise ExportCancelled(f'{destination}: unknown compiled shader alias {reference.RelativePathWithExtension}')
    # Check the saved tag before temporary shader tags are removed.
    with TagDocument(destination, tags_root=tags_root, game=game, must_exist=True) as tag:
        for block_name, index, wanted in repaired:
            record = tag.block(tag.tag.root(), block_name)[index]
            reference = tag.reference(record, 'render method')
            if (reference is None or str(PureWindowsPath(reference.RelativePathWithExtension)).casefold()
                    != str(PureWindowsPath(wanted)).casefold()):
                raise ExportCancelled(f'{destination}: could not restore shader reference {wanted}')
    return len(repaired)
