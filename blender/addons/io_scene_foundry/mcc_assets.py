"""Read selected customisation assets from a local MCC installation, without extracting
or redistributing the game's archive. No Blender or native-tag dependency.

The shipped MCC archive uses UE4's unencrypted version-7 pak and tagged cooked
packages (UE4 version 517). Only suit-colour collections, material properties
and the top texture mip needed for visor previews are interpreted; unfamiliar
layouts fail explicitly.
"""
from dataclasses import dataclass
from functools import lru_cache
import hashlib
import math
import re
import struct
from pathlib import Path
import zlib

from .mcc_customization import steam_roots

MAX_ASSET = 64 * 1024 * 1024
PAK_PATH = Path('MCC/Content/Paks/MCC-WindowsNoEditor.pak')


def find_mcc_pak(roots=None):
    for steam in steam_roots() if roots is None else roots:
        libraries = [Path(steam)]
        folders = Path(steam) / 'steamapps/libraryfolders.vdf'
        if folders.is_file():
            libraries.extend(Path(p.replace('\\\\', '\\')) for p in
                             re.findall(r'"path"\s+"([^"\r\n]+)"', folders.read_text(encoding='utf-8')))
        for library in dict.fromkeys(libraries):
            manifest = library / 'steamapps/appmanifest_976730.acf'
            directory = 'Halo The Master Chief Collection'
            if manifest.is_file():
                match = re.search(r'"installdir"\s+"([^"\r\n]+)"', manifest.read_text(encoding='utf-8'))
                if match:
                    directory = match[1]
            pak = library / 'steamapps/common' / directory / PAK_PATH
            if pak.is_file():
                return pak.resolve()
    return None


class Reader:
    def __init__(self, data, pos=0, names=()):
        self.data, self.pos, self.names = data, pos, names

    def bytes(self, size):
        if size < 0 or self.pos < 0 or self.pos + size > len(self.data):
            raise ValueError('Truncated MCC asset')
        value = self.data[self.pos:self.pos + size]
        self.pos += size
        return value

    def take(self, fmt):
        values = struct.unpack('<' + fmt, self.bytes(struct.calcsize('<' + fmt)))
        return values[0] if len(values) == 1 else values

    def count(self, limit=100000):
        count = self.take('i')
        if not 0 <= count <= limit:
            raise ValueError('Invalid MCC asset count')
        return count

    def string(self):
        length = self.take('i')
        if abs(length) > 1024 * 1024:
            raise ValueError('Invalid MCC asset string')
        return self.bytes(abs(length) * (2 if length < 0 else 1)).decode(
            'utf-16-le' if length < 0 else 'utf-8').rstrip('\0')

    def name(self):
        index, number = self.take('II')
        if index >= len(self.names):
            raise ValueError('Invalid MCC asset name index')
        return self.names[index] + ('_' + str(number - 1) if number else '')


@dataclass(frozen=True)
class Entry:
    offset: int
    size: int
    compressed: int
    method: int
    blocks: tuple
    flags: int
    header_size: int


class Pak:
    def __init__(self, path):
        self.path = Path(path)
        with self.path.open('rb') as stream:
            stream.seek(-61, 2)
            footer = stream.read(61)
            magic, version, offset, size = struct.unpack_from('<IIQQ', footer, 17)
            if magic != 0x5a6f12e1 or version != 7 or footer[16]:
                raise ValueError('Unsupported MCC asset archive format')
            if size > MAX_ASSET or offset + size > self.path.stat().st_size - 61:
                raise ValueError('Invalid MCC asset archive index')
            self.index_offset = offset
            stream.seek(offset)
            data = stream.read(size)
        if hashlib.sha1(data).digest() != footer[41:61]:
            raise ValueError('MCC asset archive index checksum differs')
        self.fingerprint = footer[41:61].hex()
        reader = Reader(data)
        reader.string()  # Mount point, not an extraction destination.
        self.entries = {}
        for _ in range(reader.count()):
            name = reader.string()
            offset, compressed, size, method = reader.take('QQQI')
            reader.bytes(20)
            blocks = tuple(reader.take('QQ') for _ in range(reader.count())) if method else ()
            flags, block_size = reader.take('BI')
            header_size = 53 + (4 + 16 * len(blocks) if method else 0)
            self.entries[name.casefold()] = Entry(offset, size, compressed, method, blocks, flags, header_size)
        if reader.pos != len(data):
            raise ValueError('Unsupported MCC asset archive index layout')

    def read(self, name):
        entry = self.entries.get(name.casefold())
        if entry is None:
            raise ValueError(f'MCC installation does not contain {Path(name).name}')
        if entry.flags & 1 or entry.method not in {0, 1} or entry.size > MAX_ASSET:
            raise ValueError('Unsupported MCC asset compression or size')
        if entry.offset + entry.header_size + entry.compressed > self.index_offset:
            raise ValueError('MCC asset data exceeds archive bounds')
        with self.path.open('rb') as stream:
            if entry.method:
                chunks = []
                remaining = entry.size
                for start, end in entry.blocks:
                    if start < entry.header_size or end < start or entry.offset + end > self.index_offset:
                        raise ValueError('Invalid MCC asset compression block')
                    stream.seek(entry.offset + start)
                    decoder = zlib.decompressobj()
                    block = decoder.decompress(stream.read(end - start), remaining + 1)
                    if len(block) > remaining:
                        raise ValueError('MCC compressed asset exceeds its declared size')
                    chunks.append(block)
                    remaining -= len(block)
                    if not decoder.eof:
                        raise ValueError('Truncated MCC compressed asset')
                data = b''.join(chunks)
            else:
                stream.seek(entry.offset + entry.header_size)
                data = stream.read(entry.size)
        if len(data) != entry.size:
            raise ValueError('MCC asset size differs')
        return data

    def package(self, name):
        return Package(self.read(name + '.uasset'), self.read(name + '.uexp'))


@lru_cache(maxsize=2)
def _pak(path, modified, size):
    return Pak(path)


def open_pak(path):
    path = Path(path).resolve()
    info = path.stat()
    return _pak(str(path), info.st_mtime_ns, info.st_size)


class Package:
    def __init__(self, asset, export):
        reader = Reader(asset)
        magic, legacy, ue3, version, licensee = reader.take('Iiiii')
        if magic != 0x9e2a83c1 or legacy != -7 or version != 517:
            raise ValueError('Unsupported cooked MCC package version')
        reader.bytes(20 * reader.count())  # Custom version GUIDs.
        self.header_size = reader.take('i')
        reader.string()
        reader.take('I')
        name_count, name_offset = reader.take('ii')
        reader.take('ii')  # Gatherable text.
        export_count, export_offset, import_count, import_offset = reader.take('iiii')
        if not all(0 <= n <= 100000 for n in (name_count, export_count, import_count)):
            raise ValueError('Invalid MCC package tables')
        self.names = []
        reader = Reader(asset, name_offset)
        for _ in range(name_count):
            self.names.append(reader.string())
            reader.take('I')  # Name hashes.
        reader = Reader(asset, import_offset, self.names)
        self.imports = [(reader.name(), reader.name(), reader.take('i'), reader.name())
                        for _ in range(import_count)]
        exports = []
        for index in range(export_count):
            reader = Reader(asset, export_offset + index * 104, self.names)
            cls, super_index, template, outer = reader.take('iiii')
            name, flags = reader.name(), reader.take('I')
            size, offset = reader.take('qq')
            if outer == 0:
                exports.append((size, offset))
        if not exports:
            raise ValueError('MCC package has no root asset')
        size, offset = max(exports)
        reader = Reader(export, offset - self.header_size, self.names)
        if reader.pos < 0 or reader.pos + size > len(export):
            raise ValueError('Invalid MCC package export bounds')
        self.data = export
        self.properties = self._properties(reader)
        self.properties_end = reader.pos

    def _reference(self, index, depth=0):
        if index >= 0:
            return index
        if depth > 16 or -index > len(self.imports):
            raise ValueError('Invalid MCC package reference')
        _, _, outer, name = self.imports[-index - 1]
        return self._reference(outer, depth + 1) + '.' + name if outer else name

    def _tag(self, reader):
        name = reader.name()
        if name == 'None':
            return None
        kind = reader.name()
        size, index = reader.take('ii')
        if size < 0 or size > MAX_ASSET:
            raise ValueError('Invalid MCC property size')
        meta = None
        if kind == 'StructProperty':
            meta = reader.name()
            reader.bytes(16)
        elif kind == 'BoolProperty':
            meta = reader.take('B')
        elif kind in {'ByteProperty', 'EnumProperty', 'ArrayProperty', 'SetProperty'}:
            meta = reader.name()
        elif kind == 'MapProperty':
            meta = (reader.name(), reader.name())
        if reader.take('B'):
            reader.bytes(16)
        return name, kind, size, meta

    def _properties(self, reader, depth=0):
        if depth > 16:
            raise ValueError('MCC property nesting exceeds limit')
        result = {}
        while (tag := self._tag(reader)) is not None:
            name, kind, size, meta = tag
            end = reader.pos + size
            if end > len(reader.data):
                raise ValueError('Truncated MCC property')
            if kind == 'ObjectProperty':
                value = self._reference(reader.take('i'))
            elif kind == 'NameProperty':
                value = reader.name()
            elif kind == 'FloatProperty':
                value = reader.take('f')
            elif kind == 'IntProperty':
                value = reader.take('i')
            elif kind == 'BoolProperty':
                value = bool(meta)
            elif kind == 'ByteProperty':
                value = reader.name() if size == 8 else reader.take('B')
            elif kind == 'StructProperty':
                if meta == 'LinearColor':
                    value = reader.take('ffff')
                elif meta == 'Guid':
                    value = reader.bytes(size).hex()
                elif meta == 'IntPoint':
                    value = reader.take('ii')
                else:
                    value = self._properties(reader, depth + 1)
            elif kind == 'ArrayProperty' and meta == 'StructProperty':
                count = reader.count()
                self._tag(reader)  # Inner struct type/size header.
                value = [self._properties(reader, depth + 1) for _ in range(count)]
            elif (name == 'ColorSelections' and kind == 'MapProperty' and
                  meta == ('NameProperty', 'StructProperty')):
                for _ in range(reader.count()):
                    reader.name()  # Removed keys precede the current entries.
                value = {reader.name(): self._properties(reader, depth + 1)
                         for _ in range(reader.count())}
            else:
                value = None  # Shader bytecode and unrelated metadata are unused.
            if reader.pos > end:
                raise ValueError('MCC property exceeds its declared size')
            reader.pos = end
            result[name] = value
        return result

    def texture(self, pak, name):
        reader = Reader(self.data, self.properties_end, self.names)
        if reader.take('I'):
            reader.bytes(16)  # Optional UObject GUID.
        reader.bytes(4)  # Texture and Texture2D/Cube strip flags.
        if reader.take('I') != 1:
            raise ValueError('MCC texture is not cooked')
        reader.name()
        reader.take('q')  # End of platform data.
        width, height, slices = reader.take('iii')
        pixel_format = reader.string()
        first_mip, mip_count = reader.take('ii')
        if (not 0 < width <= 8192 or not 0 < height <= 8192 or slices not in {1, 6}
                or not 0 < mip_count <= 16 or pixel_format not in {'PF_DXT1', 'PF_DXT5', 'PF_B8G8R8A8'}):
            raise ValueError('Unsupported MCC visor texture layout')
        reader.take('I')  # Cooked mip flag.
        flags, elements, stored, offset = reader.take('Iiiq')
        if not 0 < stored <= MAX_ASSET or flags & 2:  # Compressed bulk data.
            raise ValueError('Unsupported MCC visor bulk data')
        if flags & 64:  # Inline payload.
            raw = reader.bytes(stored)
        elif flags & 256:  # Separate .ubulk; offsets are relative to bulk start.
            raw = pak.read(name + '.ubulk')
            start = offset + self.header_size + len(self.data) - 4
            if start < 0 or start + stored > len(raw):
                raise ValueError('Invalid MCC texture bulk offset')
            raw = raw[start:start + stored]
        else:
            raise ValueError('Unsupported MCC visor bulk storage')
        return width, height, slices, pixel_format, raw


def _asset_path(reference):
    if not isinstance(reference, str) or not reference.startswith('/Game/'):
        raise ValueError('MCC visor has no game texture reference')
    return 'MCC/Content/' + reference[6:].partition('.')[0]


def armor_palette(game, *, pak_path=None):
    """Read MCC's named, linear RGBA suit colours, without texture sampling.

    CE has no profile-colour block in its globals tag. Its MCC menu collection
    supplies the actual colours, including black, instead of tag defaults or
    the obsolete numeric slots stored alongside the named save selections.
    """
    if game not in {'halo1', 'halo2'}:
        raise ValueError(f'Unsupported MCC armour palette: {game}')
    path = pak_path or find_mcc_pak()
    if path is None:
        raise ValueError('MCC installation was not found in the Steam libraries')
    family = {'halo1': 'H1', 'halo2': 'H2'}[game]
    name = f'MCC/Content/UI/Features/Customization/{game}/{family}_CharacterColor_Collection'
    selections = open_pak(path).package(name).properties.get('ColorSelections', {})
    if not isinstance(selections, dict):
        raise ValueError('MCC armour palette has no named colour selections')
    palette = {}
    for index in range(1, 19):
        key = f'{family}_Color_{index}'
        entry = selections.get(key)
        color = entry.get('Color') if isinstance(entry, dict) else None
        if (not isinstance(color, (tuple, list)) or len(color) != 4 or
                any(not isinstance(c, (int, float)) or not math.isfinite(c) or not 0 <= c <= 1 for c in color)):
            raise ValueError(f'MCC armour palette has no valid colour for {key}')
        palette[key] = tuple(color)
    return palette


def visor_asset(game, item, *, pak_path=None):
    if not re.fullmatch(r'H1S2_VISOR_[A-Z0-9_]+|H3_VISOR_[A-Z0-9_]+', item):
        raise ValueError(f'Unknown MCC visor ID: {item}')
    path = pak_path or find_mcc_pak()
    if path is None:
        raise ValueError('MCC installation was not found in the Steam libraries')
    pak = open_pak(path)
    family = {'halo1': 'H1', 'halo3': 'H3'}[game]
    name = f'MCC/Content/UI/Features/Customization/Characters/{family}/Visors/MI_{item}'
    properties = pak.package(name).properties
    textures = {v['ParameterInfo']['Name']: v['ParameterValue']
                for v in properties.get('TextureParameterValues', ())}
    texture = textures.get('ScrollTexture') if 'Animated' in str(properties.get('Parent')) else textures.get('Cubemap')
    texture = _asset_path(texture)
    return {'pak': str(path), 'fingerprint': pak.fingerprint, 'texture': texture, 'item': item,
            'kind': 'projected' if 'ScrollTexture' in textures and texture == _asset_path(textures['ScrollTexture']) else 'cube',
            'scalars': {v['ParameterInfo']['Name']: v['ParameterValue']
                        for v in properties.get('ScalarParameterValues', ())}}


def texture_pixels(asset):
    """Return top-mip RGBA bytes, width, height, face count and sRGB flag."""
    pak = open_pak(asset['pak'])
    name = asset['texture']
    package = pak.package(name)
    width, height, slices, fmt, raw = package.texture(pak, name)
    from .mcc_texture import decode_texture
    pixels = decode_texture(raw, width, height * slices, fmt)
    return pixels, width, height, slices, package.properties.get('SRGB', True)
