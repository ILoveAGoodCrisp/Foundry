"""Stage local copies of Reach world environment presets."""
from dataclasses import dataclass
from base64 import b64decode
from hashlib import sha256
from math import isfinite
from pathlib import Path, PureWindowsPath
import re
import struct
from uuid import uuid4

from . import scenario_tag_references as refs
from . import scenario_screen_falloffs as falloffs
from . import scenario_interpolators as interpolators
from . import scenario_sound_effects as sound_effects
from .scenario_save_history import current, disk_revision, read_bytes


OCCLUSION = {
    'Sampling': ('ssao type', 'downsample', 'max intensity', 'min intensity'),
    'Lighting': ('hdao ambient shadow', 'hdao point shadow', 'sharp ambient shadow', 'sharp point shadow'),
    'Falloff': ('falloff width', 'corner scale', 'corner bias', 'bounds scale', 'bounds offset'),
    'Distance (world units)': ('near clip', 'near fade width', 'far clip', 'far fade width'),
}
FOG = ('Fog Bitmap', 'Texture repeat rate', 'Distance between sheets', 'Depth fade factor',
       'Transparent sort distance', 'Transparent sort layer')
CAMERA = {
    'exposure': 'Exposure',
    'auto_exposure_sensitivity': 'Auto-Exposure Sensitivity',
    'bloom_highlight': 'Highlight Bloom',
    'bloom_inherent': 'Inherent Bloom',
    'bloom_intensity': 'Bloom Intensity',
    'bloom_large_color': 'Large Bloom Color',
    'bloom_medium_color': 'Medium Bloom Color',
    'bloom_small_color': 'Small Bloom Color',
    'bling_intensity': 'Bling Intensity',
    'bling_size': 'Bling Length',
    'bling_angle': 'Bling Angle',
    'bling_count': 'Bling Spikes',
    'self_illum_preferred': 'Self-Illumination Exposure',
    'self_illum_scale': 'Self-Illumination Scale',
}
SCREEN = {
    'Timing & Scope': ('maximum distance', 'delay', 'lifetime'),
    'Color & Exposure': ('exposure boost', 'exposure deboost', 'hue left', 'hue right', 'saturation',
                         'desaturation', 'contrast enhance', 'gamma enhance', 'gamma reduce',
                         'bright noise', 'dark noise', 'color filter', 'color floor'),
    'Motion & HUD': ('tron', 'motion suck', 'motion suck direction', 'horizontal blur', 'vertical blur',
                     'vision mode', 'hud fade', 'fov in', 'fov out', 'screen shake'),
    'Shader': ('shader effect',),
}
PERFORMANCE = {'game_performance': 'gptd', 'render_performance': 'perf'}
PROFILES = {'ambient_occlusion': 'ssao', 'atmosphere': 'atgf', 'camera_effects': 'cfxs', 'screen_effect': 'sefc',
            'interpolators': 'sirp', 'sound_effects': 'sfx+', **PERFORMANCE}
REFERENCES = {'Fog Bitmap': ('.bitmap', 'bitm'), 'shader effect': ('.shader_screen', 'rmss')}
PRESET_ROWS = {'atgf': ('underwater settings', 'Name', 16), 'sefc': ('screen effects', 'name', 8)}


@dataclass(frozen=True)
class Member:
    field: str
    group: str
    row: int
    kind: str
    value: object
    choices: tuple = ()
    flag: str = ''

    @property
    def label(self):
        words = (self.flag or self.field).capitalize().split()
        acronyms = {'cpu', 'gpu', 'lod', 'ssao', 'hdao', 'prt', 'chud', 'fxaa'}
        return ' '.join(word.upper() if word.lower() in acronyms else word for word in words)


@dataclass(frozen=True)
class Edit:
    kind: str
    source: str
    stamp: str
    destination: str
    changes: tuple
    row_order: tuple | None = None
    reference: str | None = None
    payload: str = ''


@dataclass(frozen=True)
class Update:
    source: Path
    source_stamp: str
    path: Path
    data: bytes


def member(document, owner, name, heading, index):
    field = owner.field(name)
    if field is None:
        raise ValueError(f'The environment tag is missing {name}.')
    kind = field.type_name
    value = field.value
    choices = ()
    if kind in ('char enum', 'long enum'):
        choices = tuple(field.options().names)
    elif kind == 'real rgb color':
        value = (value.red, value.green, value.blue)
    elif kind == 'real vector 3d':
        value = (value.i, value.j, value.k)
    elif kind == 'tag reference' and name in REFERENCES:
        extension, group = REFERENCES[name]
        reference = document.reference(owner, name)
        value = refs.reference_path(reference.RelativePathWithExtension, {extension: group}) if reference else ''
    elif kind not in ('real', 'real fraction', 'short integer', 'long integer', 'string id'):
        raise ValueError(f'The environment tag has an unsupported definition for {name}.')
    return Member(name, heading, index, kind, value, choices)


def named_flags(row, title, index):
    flags = row.field('flags')
    if flags is None:
        return ()
    return tuple(Member('flags/' + flag, title, index, 'bool', flags.get_flag(flag), flag=flag)
                 for flag in flags.options().names if flag not in ('(unused)', 'bit3'))


def performance_rows(root, code):
    entries = root.field('entries' if code == 'gptd' else 'Performance Throttles')
    if entries is None:
        raise ValueError('The tag is missing its performance profiles.')
    return entries.as_block()


def performance_sections(entry, code):
    if code == 'perf':
        return (entry,)
    sections = tuple(entry.field(name) for name in ('filter', 'profile'))
    if any(section is None for section in sections):
        raise ValueError('The tag contains an incomplete game performance entry.')
    return tuple(section.as_struct() for section in sections)


def members(document, tag, code):
    root = tag.root()
    if code in {'ssao', 'atgf'}:
        sections = OCCLUSION if code == 'ssao' else {'Patchy Fog': FOG}
        for heading, names in sections.items():
            for name in names:
                yield member(document, root, name, heading, -1)
        if code == 'atgf':
            for index, row in enumerate(root.field('underwater settings').as_block()):
                title = row.field('Name').value or f'Underwater Setting {index + 1}'
                for name in ('Name', 'Murkiness', 'Fog Color'):
                    yield member(document, row, name, title, index)
    elif code == 'cfxs':
        for index, (name, title) in enumerate(CAMERA.items()):
            fields = root.field(name)
            if fields is None:
                continue
            row = fields.as_struct()
            yield from named_flags(row, title, index)
            for field in row.fields():
                if field.type_name in ('real', 'real rgb color', 'short integer'):
                    yield member(document, row, field.clean_name, title, index)
    elif code == 'sefc':
        effects = root.field('screen effects')
        if effects is None:
            raise ValueError('The screen effect tag is missing its effects block.')
        for index, row in enumerate(effects.as_block()):
            name_field = row.field('name')
            name = name_field.value if name_field is not None else ''
            title = f'{index + 1} · {name}' if name else f'Effect {index + 1}'
            if name_field is not None:
                yield member(document, row, 'name', f'{title} · Timing & Scope', index)
            yield from named_flags(row, f'{title} · Timing & Scope', index)
            for name in falloffs.FIELDS:
                mapping, data = falloffs.mapping(row, name)
                if data is not None:
                    heading = f'{title} · Falloffs'
                    yield Member(name, heading, index, 'mapping', bytes(data.value or b'').hex())
                    if name == 'object falloff':
                        for variable in falloffs.VARIABLES:
                            if (selector := mapping.field(variable)) is not None:
                                yield Member(variable, heading, index, 'mapping variable', selector.value or '')
            for section, names in SCREEN.items():
                for field in names:
                    if row.field(field) is not None:
                        yield member(document, row, field, f'{title} · {section}', index)
    elif code == 'sirp':
        for index, row in enumerate(root.field('interpolators').as_block()):
            name = row.field('name').value
            title = f'{index + 1} · {name}' if name and name != '<empty>' else f'Channel {index + 1}'
            yield from named_flags(row, title, index)
            for field in ('name', 'duration', 'map reset type', 'custom map reset value',
                          'start type', 'stop type', 'custom stop value'):
                if row.field(field) is not None:
                    yield member(document, row, field, title, index)
            data = interpolators.mapping(row)
            yield Member('function', title, index, 'mapping', bytes(data.value or b'').hex())
    elif code in PERFORMANCE.values():
        for index, entry in enumerate(performance_rows(root, code)):
            title = f'Profile {index + 1}'
            for section in performance_sections(entry, code):
                for field in section.fields():
                    name = field.clean_name
                    if name and field.type_name in ('long integer', 'real'):
                        lighting = 'light' in name or 'shadow' in name
                        group = f'{title} · {"Lighting" if lighting else "Detail"}' if code == 'perf' else title
                        yield member(document, section, name, group, index)
            if code == 'perf':
                yield from named_flags(entry, f'{title} · Features', index)


def owner(root, code, index, field):
    if index == -1:
        return root
    if code == 'cfxs':
        return root.field(tuple(CAMERA)[index]).as_struct()
    if code == 'sirp':
        return root.field('interpolators').as_block()[index]
    if code in PERFORMANCE.values():
        entry = performance_rows(root, code)[index]
        if code == 'gptd':
            return next(section for section in performance_sections(entry, code) if section.field(field) is not None)
        return entry
    return root.field(PRESET_ROWS[code][0]).as_block()[index]


def reorder_rows(document, tag, code, order):
    if code == 'sirp':
        block_name, limit = 'interpolators', None
    elif code in PRESET_ROWS:
        block_name, _, limit = PRESET_ROWS[code]
    else:
        raise ValueError('This preset does not support row changes.')
    if limit is not None and len(order) > limit:
        raise ValueError(f'Reach supports at most {limit} {block_name} per tag.')
    rows = tag.root().field(block_name).as_block()
    if any(i is not None and (type(i) is not int or not 0 <= i < len(rows)) for i in order):
        raise ValueError('The source preset rows changed. Reopen the editor.')
    snapshots = {i: rows.snapshot(i) for i in set(order) if i is not None}
    rows.clear()
    for index in order:
        if index is not None:
            rows.paste(len(rows), snapshots[index])
            continue
        row = rows[rows.add()]
        if code == 'sirp':
            from . import scenario_spawn_curves as curves
            interpolators.mapping(row).set(curves.encode_graph(curves.ScalarGraph('IDENTITY', ())))
        elif code == 'sefc':
            row.field('color filter').set(document.api.RealRgbColor(1., 1., 1.))


def load(document, field, source, *, row_order=None):
    _, label, ext, code = field
    try:
        file = document.tags_root / refs.reference_path(source, {ext: code})
        raw = read_bytes(file)
        tag = document.api.TagFile.read_from_bytes(raw)
    except (OSError, RuntimeError, ValueError, document.api.BlamTagsError) as exc:
        raise ValueError(f'Cannot read the {label} preset {source}.') from exc
    if tag.group_tag != code:
        raise ValueError(f'{source} contains the wrong tag type for {label}.')
    if row_order is not None:
        reorder_rows(document, tag, code, row_order)
    return tag, sha256(raw).hexdigest(), tuple(members(document, tag, code))


def new_reference(document, field):
    _, _, extension, code = field
    scenario = document.system_path
    path = scenario.with_name(f'{scenario.stem}_{code}_{uuid4().hex[:8]}{extension}')
    return refs.reference_path(path.relative_to(document.tags_root).as_posix(), {extension: code})


def destination(document, field, relative):
    _, _, ext, code = field
    path = document.tags_root / refs.reference_path(relative, {ext: code})
    scenario = document.system_path
    pattern = re.escape(f'{scenario.stem.casefold()}_{code}_') + r'[0-9a-f]{8}' + re.escape(ext)
    if path.parent != scenario.parent or path.resolve() != path or not re.fullmatch(pattern, path.name.casefold()):
        raise ValueError('Create an environment preset beside the active scenario tag.')
    return path


def scalar(value):
    if not isinstance(value, (float, int)) or not isfinite(value) or abs(value) > 3.4028234663852886e38:
        raise ValueError('Environment settings require finite Reach float values.')
    return struct.unpack('<f', struct.pack('<f', value))[0]


def entry_name(value):
    if isinstance(value, str) and value.strip() == value and value.isascii() and value.isprintable() and len(value) <= 127 and value != '<empty>':
        return value
    raise ValueError('Enter a name of up to 127 printable ASCII characters.')


def normalize(document, setting, value):
    if setting.kind == 'mapping':
        return falloffs.checked_data(document.api, value)
    if setting.kind == 'mapping variable':
        if isinstance(value, str) and '\0' not in value and len(value.encode('utf8')) <= 255:
            return value
        raise ValueError('Enter a valid object function name.')
    if setting.kind == 'real':
        return scalar(value)
    if setting.kind == 'real fraction':
        value = scalar(value)
        if 0. <= value <= 1.:
            return value
        raise ValueError(f'{setting.label} must be between zero and one.')
    if setting.kind == 'string id':
        return entry_name(value)
    if setting.kind in ('real rgb color', 'real vector 3d'):
        if not isinstance(value, (tuple, list)) or len(value) != 3:
            raise ValueError(f'Enter three values for {setting.label}.')
        return tuple(map(scalar, value))
    if setting.kind == 'tag reference':
        extension, group = REFERENCES[setting.field]
        path = refs.reference_path(value, {extension: group})
        if path:
            refs.read_tag(document, path, extension, group, setting.label)
        return path
    if setting.kind == 'bool' and type(value) is bool:
        return value
    if setting.kind == 'short integer' and type(value) is int and -32768 <= value <= 32767:
        return value
    if setting.kind == 'long integer' and type(value) is int and -(1 << 31) <= value < (1 << 31):
        return value
    if value in setting.choices:
        return value
    raise ValueError(f'Choose a supported value for {setting.field}.')


def project(document, field, edit):
    tag, stamp, members = load(document, field, edit.source, row_order=edit.row_order)
    if stamp != edit.stamp:
        raise ValueError('The source environment preset changed. Discard the draft and open the preset again.')
    if field[3] == 'sfx+' and edit.payload:
        try:
            authored = document.api.TagFile.read_from_bytes(b64decode(edit.payload, validate=True))
        except (ValueError, RuntimeError, document.api.BlamTagsError) as exc:
            raise ValueError('The sound effect draft could not be read.') from exc
        sound_effects.validate_draft(document, tag, authored)
        return authored, ()
    fields = {(setting.row, setting.field): setting for setting in members}
    root = tag.root()
    normalized = []
    seen = set()
    for index, name, value in edit.changes:
        key = index, name
        if key not in fields or key in seen:
            raise ValueError('The selected environment field changed. Open the preset again.')
        seen.add(key)
        setting = fields[key]
        if value == setting.value:
            continue
        wanted = normalize(document, setting, value)
        if field[3] == 'sirp' and name == 'duration' and wanted < 0.:
            raise ValueError('Interpolator duration must be zero or greater.')
        if wanted == setting.value:
            continue
        row = owner(root, field[3], index, name)
        if setting.kind == 'mapping':
            data = interpolators.mapping(row) if field[3] == 'sirp' else falloffs.mapping(row, name)[1]
            data.set(bytes.fromhex(wanted))
        elif setting.kind == 'mapping variable':
            mapping, _ = falloffs.mapping(row, 'object falloff')
            mapping.field(name).set(wanted)
        elif setting.flag:
            row.field('flags').set_flag(setting.flag, wanted)
        else:
            f = row.field(name)
            native = wanted
            if setting.kind in ('real rgb color', 'real vector 3d'):
                native = type(f.value)(*wanted)
            elif setting.kind == 'tag reference':
                _, group = REFERENCES[name]
                native = ((document.api.parse_group_tag(group), str(PureWindowsPath(wanted).with_suffix('')))
                          if wanted else None)
            f.set(native)
        normalized.append((index, name, wanted))
    if field[3] == 'sirp':
        names = tuple(row.name.casefold() for row in interpolators.tag_channels(tag) if row.name and row.name != '<empty>')
        if len(names) != len(set(names)):
            raise ValueError('Interpolator channel names must be unique.')
    elif field[3] in PRESET_ROWS:
        block_name, name_field, _ = PRESET_ROWS[field[3]]
        renamed = tuple(value for _, name, value in normalized if name == name_field)
        if renamed:
            names = [row.field(name_field).value.casefold() for row in root.field(block_name).as_block()]
            if any(name and names.count(name.casefold()) != 1 for name in renamed):
                raise ValueError('Use a unique name for the preset row.')
    return tag, tuple(normalized)


def stage(document, field, edit):
    target = destination(document, field, edit.destination)
    try:
        read_bytes(target)
    except FileNotFoundError:
        pass
    else:
        raise ValueError('The new environment preset path already exists. Discard the draft and make a fresh copy.')
    tag, _ = project(document, field, edit)
    if field[3] == 'atgf':
        bitmap = document.reference(tag.root(), 'Fog Bitmap')
        if bitmap:
            refs.read_tag(document, bitmap.RelativePathWithExtension, '.bitmap', 'bitm', 'Fog Bitmap')
    if field[3] == 'sefc':
        refs.check_dependencies(document, tag, edit.destination)
    raw = tag.write_to_bytes()
    source = document.tags_root / edit.source
    return Update(source, edit.stamp, target, raw)


def verify(updates):
    scope = current()
    for update in updates:
        if sha256(read_bytes(update.source)).hexdigest() != update.source_stamp:
            raise ValueError('An environment preset changed during Save Scenario Tag. Reopen its draft.')
        expected = scope.expected.get(update.path) if scope is not None else None
        if update.path.resolve() != update.path or disk_revision(update.path) != expected:
            raise ValueError('The new environment preset destination changed during Save Scenario Tag.')
