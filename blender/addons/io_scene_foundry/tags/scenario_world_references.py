"""Scenario-wide Reach environment references read when a map opens."""
from pathlib import PureWindowsPath

from .scenario_player_representations import reference_path
from . import scenario_tag_references


# Native scenario fields, UI labels, tag extensions and group codes.
FIELDS = (
    ('global screen effect', 'Screen Effect', '.area_screen_effect', 'sefc'),
    ('global ssao', 'Ambient Occlusion', '.ssao_definition', 'ssao'),
    ('atmosphere globals', 'Atmosphere', '.atmosphere_globals', 'atgf'),
    ('camera effects', 'Camera Effects', '.camera_fx_settings', 'cfxs'),
    ('sound effect collection', 'Sound Effect Collection', '.sound_effect_collection', 'sfx+'),
    ('interpolators', 'Scenario Interpolators', '.scenario_interpolator', 'sirp'),
    ('game performance throttles', 'Game Performance Throttles', '.game_performance_throttle', 'gptd'),
    ('performance throttles', 'Rendering Throttles', '.performance_throttles', 'perf'),
)
REQUIRED_RESOURCES = ('required resources', 'Required Resources', '.scenario_required_resource', 'sdzg')


def read_reference(document, name):
    root = document.tag.root()
    if root.field(name) is None:
        return None  # This version of the native scenario layout omits the field.
    ref = document.reference(root, name)
    return PureWindowsPath(ref.RelativePathWithExtension).as_posix().lower() if ref else ''


def read(document):
    return tuple(read_reference(document, name) for name, *_ in FIELDS)


_OCCLUSION_SECTIONS = {
    'Sampling': ('ssao type', 'downsample', 'max intensity', 'min intensity'),
    'Lighting': ('hdao ambient shadow', 'hdao point shadow', 'sharp ambient shadow', 'sharp point shadow'),
    'Falloff': ('falloff width', 'corner scale', 'corner bias', 'bounds scale', 'bounds offset'),
    'Distance (world units)': ('near clip', 'near fade width', 'far clip', 'far fade width'),
}


def environment_profile(document, field, path):
    """Read the authored screen-space lighting and fog controls from a referenced tag."""
    _, label, extension, group = field
    path = reference_path(path, {extension: group})
    try:
        tag = document.api.TagFile.read(document.tags_root / path)
    except (OSError, ValueError, RuntimeError, document.api.BlamTagsError) as exc:
        raise ValueError(f'Cannot read the {label} tag {path}.') from exc
    if group not in {'ssao', 'atgf'} or group != tag.group_tag:
        raise ValueError(f'{path} contains the wrong type of tag for {label}.')

    def display(row, names):
        values = {}
        for name in names:
            field = row.field(name)
            if field is None:
                continue
            value = field.value
            if field.type_name == 'real rgb color':
                text = ', '.join(f'{v:.4g}' for v in (value.red, value.green, value.blue))
            elif isinstance(value, float):
                text = f'{value:.6g}'
            else:
                text = str(value)
            values[name.capitalize().replace('Ssao', 'SSAO').replace('Hdao', 'HDAO')] = text
        return values

    root = tag.root()
    if group == 'ssao':
        return {title: display(root, names) for title, names in _OCCLUSION_SECTIONS.items()}
    fog = display(root, ('Texture repeat rate', 'Distance between sheets', 'Depth fade factor',
                         'Transparent sort distance', 'Transparent sort layer'))
    bitmap = document.reference(root, 'Fog Bitmap')
    result = {'Patchy fog': {'Fog bitmap': PureWindowsPath(bitmap.RelativePathWithExtension).as_posix()
                             if bitmap else 'None', **fog}}
    for index, row in enumerate(root.field('underwater settings').as_block()):
        result[f'Underwater setting {index + 1}'] = display(row, ('Name', 'Murkiness', 'Fog Color'))
    return result


def project_performance_path(document, field):
    """Follow the project's globals, including its selected rasterizer globals."""
    def linked(owner, name, extension, code):
        if owner.root().field(name) is None or not (ref := document.reference(owner.root(), name)):
            return ''
        return reference_path(ref.RelativePathWithExtension, {extension: code})

    _, _, ext, group = field
    try:
        globals_tag = document.api.TagFile.read(document.tags_root / 'globals/globals.globals')
        if globals_tag.group_tag != 'matg':
            raise ValueError('The project globals tag has the wrong type.')
        if group == 'gptd':
            # Native spelling in the shipped Reach globals tag.
            return linked(globals_tag, 'game performance thortles default', ext, group)
        rasterizer = linked(globals_tag, 'rasterizer_globals_ref', '.rasterizer_globals', 'rasg')
        if not rasterizer:
            return ''
        settings = document.api.TagFile.read(document.tags_root / rasterizer)
        if settings.group_tag != 'rasg':
            raise ValueError('The selected rasterizer globals tag has the wrong type.')
        return linked(settings, 'default performance throttles', ext, group)
    except (OSError, RuntimeError, document.api.BlamTagsError) as exc:
        raise ValueError('Cannot read the project globals for this performance profile.') from exc


def performance_profiles(document, field, path):
    _, label, extension, group = field
    path = reference_path(path, {extension: group})
    try:
        tag = document.api.TagFile.read(document.tags_root / path)
    except (OSError, ValueError, RuntimeError, document.api.BlamTagsError) as exc:
        raise ValueError(f'Cannot read the {label} tag {path}.') from exc
    if group not in ('gptd', 'perf') or tag.group_tag != group:
        raise ValueError(f'{path} contains the wrong type of tag for {label}.')
    profiles = tag.root().field('entries' if group == 'gptd' else 'Performance Throttles')
    if profiles is None:
        raise ValueError(f'{path} is missing its performance profiles.')
    result = []
    for entry in profiles.as_block():
        if group == 'gptd':
            sections = tuple(entry.field(name) for name in ('filter', 'profile'))
            if any(section is None for section in sections):
                raise ValueError(f'{path} contains an incomplete game performance entry.')
            members = (member for section in sections for member in section.as_struct().fields())
        else:
            members = entry.fields()
        values = []
        for member in members:
            raw = member.value
            if not member.name.strip() or raw is None:
                continue
            if isinstance(raw, (tuple, list)):
                text = ', '.join(map(str, raw)) or 'None'
            else:
                text = f'{raw:g}' if isinstance(raw, float) else str(raw)
            title = member.name.strip().capitalize().replace('cpu', 'CPU').replace('gpu', 'GPU').replace('lod', 'LOD')
            values.append((title, text))
        result.append(tuple(values))
    return tuple(result)


def normalized(paths, before):
    # Older blends can save their three known fields before reopening the workspace.
    if len(paths) != len(before) or len(paths) not in (3, 5, 6, len(FIELDS)):
        raise ValueError('Reload World Settings before editing the environment tags.')
    if any((old is None) != (new is None) for old, new in zip(before, paths)):
        raise ValueError('This scenario layout does not support the environment reference.')
    return tuple(old if path == old else reference_path(path, {ext: code})
                 for old, path, (_, _, ext, code) in zip(before, paths, FIELDS))


def check_tag(document, path, field):
    """Check the selected file and its direct dependencies without editing shared tags."""
    if not path:
        return
    _, label, ext, code = field
    if field == REQUIRED_RESOURCES:
        from .scenario_structure_inspection import check_required_resources
        issues = check_required_resources(document, path).issues
        if issues:
            issue = issues[0]
            raise ValueError(f'{issue.owner} · {issue.path}. {issue.detail}')
    else:
        scenario_tag_references.check_tag(document, path, ext, code, label)


def assign(document, field, path):
    name, _, _, code = field
    # Keep the tag-relative spelling through project junctions.
    value = (document.api.parse_group_tag(code), str(PureWindowsPath(path).with_suffix(''))) if path else None
    document.tag.root().field(name).set(value)


def stage(document, before, after):
    if after is None or after == before:
        return
    changes = [(i, new) for i, (old, new) in enumerate(zip(before, after, strict=True)) if old != new]
    for index, new in changes:
        check_tag(document, new, FIELDS[index])
        if FIELDS[index][0] == 'interpolators':
            from .scenario_interpolators import check_replacement
            check_replacement(document, before[index], new)
    for index, new in changes:
        assign(document, FIELDS[index], new)
