"""Check a newly assigned Reach tag and the files it directly references."""
from .backend import group_names
from .scenario_player_representations import reference_path
from .scenario_structure_publish import reference_fields


def read_tag(document, path, extension, code, label):
    path = reference_path(path, {extension: code})
    try:
        tag = document.api.TagFile.read(document.tags_root / path)
    except (OSError, ValueError, RuntimeError, document.api.BlamTagsError) as exc:
        raise ValueError(f'Cannot read the {label} tag {path}.') from exc
    group = tag.group_tag
    if (group if isinstance(group, str) else document.api.format_group_tag(group)) != code:
        raise ValueError(f'{path} contains the wrong type of tag for {label}.')
    return tag


def check_dependencies(document, tag, path):
    extensions = group_names(str(document.definitions / document.definitions_profile / '_meta.json'))
    for field in reference_fields(tag.root(), {}):
        if not (ref := field.value) or not ref[1]:
            continue
        group, name = ref
        group = document.api.format_group_tag(group).rstrip()
        extension = extensions.get(group)
        if not extension:
            raise ValueError(f'{path} references an unknown tag type at {name}.')
        dependency = reference_path(f'{name}.{extension}', {'.' + extension: group})
        if not (document.tags_root / dependency).is_file():
            raise ValueError(f'{path} references missing {dependency}.')


def check_tag(document, path, extension, code, label):
    tag = read_tag(document, path, extension, code, label)
    check_dependencies(document, tag, path)
