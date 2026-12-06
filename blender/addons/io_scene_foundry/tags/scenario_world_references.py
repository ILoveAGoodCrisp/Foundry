"""Scenario-wide Reach tag references read when a map opens."""
from pathlib import PureWindowsPath

from .scenario_player_representations import reference_path
from .scenario_save_history import read_bytes
from . import scenario_environment_profiles as profiles, scenario_multiplayer_catalogs as multiplayer, scenario_tag_references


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
    multiplayer.OBJECT_TYPES,
    multiplayer.VARIANTS,
)
REQUIRED_RESOURCES = ('required resources', 'Required Resources', '.scenario_required_resource', 'sdzg')
OBJECT_CATALOGUE_INDEX = FIELDS.index(multiplayer.OBJECT_TYPES)


def read_reference(document, name):
    root = document.tag.root()
    if root.field(name) is None:
        return None  # This version of the native scenario layout omits the field.
    ref = document.reference(root, name)
    return PureWindowsPath(ref.RelativePathWithExtension).as_posix().lower() if ref else ''


def read(document):
    return tuple(read_reference(document, name) for name, *_ in FIELDS)


def object_catalogue(paths):
    return paths[OBJECT_CATALOGUE_INDEX] if paths is not None and OBJECT_CATALOGUE_INDEX < len(paths) else None


def environment_profile(document, field, path, *, tag=None):
    """Read the authored screen-space lighting and fog controls from a referenced tag."""
    _, label, extension, group = field
    if tag is None:
        path = reference_path(path, {extension: group})
        try:
            tag = document.api.TagFile.read_from_bytes(read_bytes(document.tags_root / path))
        except (OSError, ValueError, RuntimeError, document.api.BlamTagsError) as exc:
            raise ValueError(f'Cannot read the {label} tag {path}.') from exc
    if group not in {'cfxs', 'sefc', 'ssao', 'atgf'} or group != tag.group_tag:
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
    if group in {'cfxs', 'sefc'}:
        result = {}
        for item in profiles.members(document, tag, group):
            value = item.value
            if item.kind == 'mapping':
                text = profiles.falloffs.describe(bytes.fromhex(value))
            elif isinstance(value, tuple):
                text = ', '.join(f'{component:.4g}' for component in value)
            elif isinstance(value, bool):
                text = 'On' if value else 'Off'
            elif isinstance(value, float):
                text = f'{value:.6g}'
            else:
                text = str(value) or 'None'
            result.setdefault(item.group, {})[item.label] = text
        return result
    if group == 'ssao':
        return {title: display(root, names) for title, names in profiles.OCCLUSION.items()}
    fog = display(root, profiles.FOG[1:])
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
    result = []
    for entry in profiles.performance_rows(tag.root(), group):
        members = (member for section in profiles.performance_sections(entry, group) for member in section.fields())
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
    if len(paths) != len(before) or len(paths) not in (3, 5, 6, 8, len(FIELDS)):
        raise ValueError('Reload the scenario settings before editing these tag references.')
    if any((old is None) != (new is None) for old, new in zip(before, paths)):
        raise ValueError('This scenario layout does not support the selected tag reference.')
    return tuple(old if path == old else reference_path(path, {ext: code})
                 for old, path, (_, _, ext, code) in zip(before, paths, FIELDS))


def check_tag(document, path, field, *, previous=''):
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
    elif field == multiplayer.OBJECT_TYPES:
        multiplayer.check_catalogue(document, path, previous)
    else:
        scenario_tag_references.check_tag(document, path, ext, code, label)
        if field == multiplayer.VARIANTS:
            multiplayer.variant_filenames(document, path)


def assign(document, field, path):
    name, _, _, code = field
    # Keep the tag-relative spelling through project junctions.
    value = (document.api.parse_group_tag(code), str(PureWindowsPath(path).with_suffix(''))) if path else None
    document.tag.root().field(name).set(value)


def stage(document, before, after, local_profiles=()):
    if after is None or after == before:
        if local_profiles:
            raise ValueError('The environment preset draft is missing its scenario link.')
        return ()
    changes = [(i, new) for i, (old, new) in enumerate(zip(before, after, strict=True)) if old != new]
    edits = {profiles.PROFILES[edit.kind]: edit for edit in local_profiles}
    if len(edits) != len(local_profiles) or edits.keys() - {FIELDS[i][3] for i, _ in changes}:
        raise ValueError('The environment preset draft is missing its scenario link.')
    updates = []
    for index, new in changes:
        field = FIELDS[index]
        edit = edits.get(field[3])
        update = None
        if edit is not None:
            if edit.destination != new:
                raise ValueError('The environment preset destination changed. Reopen its draft.')
            if (field[3] in profiles.PERFORMANCE.values() and edit.reference == ''
                    and edit.source != project_performance_path(document, field)):
                raise ValueError('The project’s default performance profile changed. Reopen the editor.')
            update = profiles.stage(document, field, edit)
            updates.append(update)
        else:
            check_tag(document, new, field, previous=before[index])
        if field[0] == 'interpolators':
            from .scenario_interpolators import check_replacement
            projected = document.api.TagFile.read_from_bytes(update.data) if update is not None else None
            check_replacement(document, before[index], new, projected=projected)
        elif field[0] == 'sound effect collection':
            from .scenario_sound_effects import check_replacement
            projected = document.api.TagFile.read_from_bytes(update.data) if update is not None else None
            if edit is not None and not edit.reference:
                from .scenario_sound_effects import project_default
                if edit.source != project_default(document):
                    raise ValueError('The project’s default sound collection changed. Reopen the sound editor.')
            check_replacement(document, before[index], new, projected=projected)
    for index, new in changes:
        assign(document, FIELDS[index], new)
    return tuple(updates)
