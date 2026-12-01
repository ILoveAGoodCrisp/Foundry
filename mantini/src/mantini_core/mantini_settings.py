"""Read Mantini2 XML and Bonobo settings as data, without .NET deserialization.

The bounded NRBF subset follows Microsoft's MS-NRBF record structures:
https://learn.microsoft.com/openspecs/windows_protocols/ms-nrbf
It never resolves a type, loads an assembly, or invokes serialization callbacks.
"""
from dataclasses import dataclass
import json
import os
from pathlib import Path
import struct
import uuid

from mantini_core.mantini_legacy import xml_root
from mantini_core import mantini_spatial

LIMIT = 1024 * 1024


@dataclass(frozen=True)
class _Reference:
    index: int


@dataclass(frozen=True)
class _Nulls:
    count: int


class _Reader:
    def __init__(self, data):
        self.data, self.pos = data, 0
        self.objects, self.metadata = {}, {}
        self.records, self.items = 0, 0

    def take(self, size):
        if size < 0 or self.pos + size > len(self.data): raise ValueError('Truncated Bonobo settings')
        value = self.data[self.pos:self.pos + size]
        self.pos += size
        return value

    def unpack(self, fmt): return struct.unpack('<' + fmt, self.take(struct.calcsize('<' + fmt)))[0]
    def byte(self): return self.unpack('B')
    def integer(self): return self.unpack('i')

    def count(self, size):
        self.items += size
        if size < 0 or self.items > 16384: raise ValueError('Bonobo settings contain too many values')
        return size

    def string(self):
        length = 0
        for shift in range(0, 35, 7):
            value = self.byte()
            length |= (value & 127) << shift
            if not value & 128:
                if length > 65536: raise ValueError('Bonobo settings string is too long')
                return self.take(length).decode('utf-8')
        raise ValueError('Invalid Bonobo string length')

    def primitive(self, kind):
        formats = {1: '?', 2: 'B', 6: 'd', 7: 'h', 8: 'i', 9: 'q', 10: 'b', 11: 'f', 12: 'q', 13: 'Q', 14: 'H', 15: 'I', 16: 'Q'}
        if kind in formats: return self.unpack(formats[kind])
        if kind == 18: return self.string()
        if kind == 17: return None
        raise ValueError(f'Unsupported settings primitive {kind}')

    def type_info(self, kind):
        if kind in (0, 7): return self.byte()
        if kind == 3: return self.string()
        if kind == 4: return self.string(), self.integer()
        if kind in (1, 2, 5, 6): return None
        raise ValueError('Unsupported settings member type')

    def remember(self, index, value):
        # BinaryFormatter uses negative IDs for nested value types.
        if index == 0 or index in self.objects: raise ValueError('Duplicate settings object ID')
        self.objects[index] = value
        return value

    def value(self, depth=0):
        if depth > 32: raise ValueError('Bonobo settings are nested too deeply')
        self.records += 1
        if self.records > 16384: raise ValueError('Bonobo settings contain too many records')
        kind = self.byte()
        while kind == 12:  # Library names are inert strings, never imported.
            self.integer()
            self.string()
            self.records += 1
            if self.records > 16384: raise ValueError('Too many library records')
            kind = self.byte()
        if kind == 6:
            index = self.integer()
            return self.remember(index, self.string())
        if kind == 9: return _Reference(self.integer())
        if kind == 10: return None
        if kind in (13, 14): return _Nulls(self.byte() if kind == 13 else self.integer())
        if kind == 8: return self.primitive(self.byte())
        if kind in (1, 4, 5):
            index = self.integer()
            if kind == 1:
                metadata_id = self.integer()
                if metadata_id not in self.metadata: raise ValueError('Missing settings class metadata')
                name, members, types, info = self.metadata[metadata_id]
            else:
                name = self.string()
                members = [self.string() for _ in range(self.count(self.integer()))]
                if len(set(members)) != len(members): raise ValueError('Duplicate settings member')
                types = [self.byte() for _ in members]
                info = [self.type_info(t) for t in types]
                if kind == 5: self.integer()
                self.metadata[index] = name, members, types, info
            obj = self.remember(index, {'__type__': name})
            for member, typ, extra in zip(members, types, info):
                obj[member] = self.primitive(extra) if typ == 0 else self.value(depth + 1)
                if isinstance(obj[member], _Nulls): raise ValueError('Null run outside settings array')
            return obj
        if kind in (7, 15, 16, 17):
            index = self.integer()
            if kind == 7:
                array_kind, rank = self.byte(), self.integer()
                if array_kind not in (0, 3) or rank != 1: raise ValueError('Unsupported settings array shape')
                length = self.count(self.integer())
                if array_kind == 3 and self.integer() != 0: raise ValueError('Nonzero settings array offset')
                typ = self.byte()
                extra = self.type_info(typ)
            else:
                length = self.count(self.integer())
                typ, extra = (0, self.byte()) if kind == 15 else (2, None)
            result = self.remember(index, [])
            while len(result) < length:
                value = self.primitive(extra) if typ == 0 else self.value(depth + 1)
                if isinstance(value, _Nulls):
                    if not 1 <= value.count <= length - len(result): raise ValueError('Invalid settings null run')
                    result.extend([None] * value.count)
                else: result.append(value)
            return result
        raise ValueError(f'Unsupported Bonobo settings record {kind}')

    def dereference(self, value):
        if isinstance(value, _Reference):
            if value.index not in self.objects: raise ValueError('Missing settings reference')
            value = self.objects[value.index]
        return value

    def read(self):
        if self.byte() != 0: raise ValueError('Not a Bonobo settings stream')
        root = self.integer()
        self.integer()  # Header ID is unused by these settings.
        if (self.integer(), self.integer()) != (1, 0): raise ValueError('Unsupported settings stream version')
        while self.pos < len(self.data) and self.data[self.pos] != 11: self.value()
        if self.byte() != 11 or self.pos != len(self.data): raise ValueError('Invalid settings stream ending')
        return self.dereference(_Reference(root))


@dataclass(frozen=True)
class Settings:
    selections: dict
    origins: dict
    scenario: str = ''
    camera: str = ''
    action: str = ''
    notes: tuple = ()
    legacy_names: bool = False


def _text(value):
    if value is None: return ''
    if not isinstance(value, str) or len(value) > 4096 or '\x00' in value: raise ValueError('Invalid settings text')
    return value


def read(path):
    with Path(path).open('rb') as stream: data = stream.read(LIMIT + 1)
    if len(data) > LIMIT: raise ValueError('Settings file exceeds 1 MiB')
    if Path(path).suffix.lower() == '.xml':
        root = xml_root(data)
        if root.tag != 'Settings': raise ValueError('Choose Mantini2 m2settings.xml or Bonobo MantiniPlugin.dat')
        values = {key: _text(root.findtext(key)) for key in ('SelectedCharacter', 'SelectedVariant', 'SelectedWeapon') if root.find(key) is not None}
        names = {'SelectedCharacter': 'character', 'SelectedVariant': 'variant', 'SelectedWeapon': 'weapon'}
        camera = {'Follow Character': 'FOLLOW', 'Free Cam': 'FREE_CAMERA', 'Player': 'PLAYER_CAMERA', 'Player Camera': 'PLAYER_CAMERA'}.get(root.findtext('SelectedCamera'), '')
        action = {'Play Animation': 'ANIMATION', 'Play Animations': 'ANIMATION', 'Loop Single Animation': 'ANIMATION',
                  'Play Predefined Task Set': 'TASK_SET', 'Play Task Set': 'TASK_SET'}.get(root.findtext('SelectedAction'), '')
        notes = ('Task-type scripts, external paths and the selected task-set name are not imported.',)
        return Settings({names[k]: v for k, v in values.items()}, {}, _text(root.findtext('TestLevelTagPath')), camera, action, notes, True)
    reader = _Reader(data)
    root = reader.read()
    if not isinstance(root, dict) or root.get('__type__') != 'Bonobo.Plugins.Mantini.MantiniSettings': raise ValueError('Choose Bonobo MantiniPlugin.dat settings')
    def members(obj):
        if not isinstance(obj, dict): raise ValueError('Invalid Bonobo settings object')
        return {k[1:k.index('>')] if k.startswith('<') and '>k__BackingField' in k else k: reader.dereference(v) for k, v in obj.items()}
    root = members(root)
    names = {'SelectedCharacter': 'character', 'SelectedActorVariant': 'variant', 'SelectedPrimaryWeapon': 'weapon',
             'SelectedSecondaryWeapon': 'secondary_weapon', 'SelectedVehicle': 'vehicle', 'SelectedVehicleVariant': 'vehicle_variant'}
    selections = {dest: _text(root[key]) for key, dest in names.items() if key in root}
    origins = {}
    dictionary = root.get('MapOrigins')
    if dictionary is not None:
        dictionary = members(dictionary)
        if not dictionary.get('__type__', '').startswith('System.Collections.Generic.Dictionary`2'): raise ValueError('Invalid map-origin dictionary')
        pairs = dictionary.get('KeyValuePairs', [])
        if not isinstance(pairs, list) or len(pairs) > 1024: raise ValueError('Invalid map-origin entries')
        if dictionary.get('HashSize', 0) and 'KeyValuePairs' not in dictionary: raise ValueError('Missing map-origin entries')
        for entry in pairs:
            pair = members(reader.dereference(entry))
            key = mantini_spatial.scenario_key(_text(pair.get('key')))
            point = members(pair.get('value'))
            if not key or key in origins or point.get('__type__') != 'Bonobo.Plugins.Mantini.OriginPoint': raise ValueError('Invalid map origin')
            origins[key] = mantini_spatial.xy((point.get('X'), point.get('Y')))
    return Settings(selections, origins)


def selections_for_project(settings, project, *, tags_root=None):
    result = {}
    extensions = {'character': 'character', 'weapon': 'weapon', 'secondary_weapon': 'weapon', 'vehicle': 'vehicle'}
    tags = Path(tags_root).resolve() if tags_root is not None else (Path(project).resolve() / 'tags').resolve()
    # Mantini2 stores palette display names; Bonobo stores relative tag paths.
    # Resolve only unique matches, never guess between identically named tags.
    short_names = {key: value.strip().casefold() for key, value in settings.selections.items()
                   if settings.legacy_names and key in extensions and value.strip() and '/' not in value and '\\' not in value}
    matches = {key: [] for key in short_names}
    if short_names:
        visited = 0
        for folder, dirs, files in os.walk(tags, followlinks=False):
            dirs[:] = [d for d in dirs if (Path(folder) / d).resolve() == Path(folder) / d]
            visited += len(files) + 1
            if visited > 500000: raise ValueError('Tag search is too large; import selections using full tag paths')
            for name in files:
                for key, wanted in short_names.items():
                    if name.casefold() in {wanted, wanted + '.' + extensions[key]} and Path(name).suffix.lower() == '.' + extensions[key]:
                        matches[key].append(Path(folder) / name)
    for key, value in settings.selections.items():
        value = value.strip().strip('"')
        if key in extensions and value:
            if key in short_names:
                if len(matches[key]) != 1:
                    raise ValueError(f'Mantini2 {key} "{value}" has {len(matches[key])} matches; choose its tag manually or disable selection import')
                value = str(matches[key][0])
            path = Path(value.replace('\\', '/'))
            if path.is_absolute():
                try: path = path.resolve().relative_to(tags)
                except ValueError as exc: raise ValueError(f'{key}: imported tag is outside this project') from exc
            if '..' in path.parts or ':' in str(path): raise ValueError('Imported tags must be relative to this project')
            extension = '.' + extensions[key]
            if not path.suffix: path = path.with_suffix(extension)
            if path.suffix.lower() != extension: raise ValueError(f'Unexpected {key} tag type')
            value = path.as_posix()
        if len(value) > 512: raise ValueError('Imported tag or variant is too long')
        result[key] = value
    return result


def merge_origins(project, origins, *, overwrite=False):
    """One atomic write; preserve existing offsets unless explicitly replacing."""
    rows = mantini_spatial.profiles(project)
    incoming = {mantini_spatial.scenario_key(k): mantini_spatial.xy(v) for k, v in origins.items()}
    if '' in incoming: raise ValueError('Map origins need a scenario')
    applied = {k: v for k, v in incoming.items() if overwrite or k not in rows}
    if not applied: return 0
    rows.update(applied)
    path = Path(project).resolve() / 'user/all/mantini/foundry/map_origins.json'
    if path.resolve() != path: raise ValueError('Map origins must not redirect outside this project')
    data = json.dumps(dict(format='foundry-mantini-origins', version=1, origins=rows), indent=2).encode('utf-8')
    if len(data) > LIMIT: raise ValueError('Map origins exceed 1 MiB')
    path.parent.mkdir(parents=True, exist_ok=True)
    token = uuid.uuid4().hex
    if path.exists():
        backup = path.parent / 'backups' / ('origins_' + token + '.json')
        backup.parent.mkdir(parents=True, exist_ok=True)
        if backup.resolve() != backup: raise ValueError('Backup folder redirects through a link')
        backup.write_bytes(path.read_bytes())
    temporary = path.with_name('.origins_' + token + '.tmp')
    try:
        temporary.write_bytes(data)
        temporary.replace(path)
    finally: temporary.unlink(missing_ok=True)
    return len(applied)
