"""Global material channels on shaders and physics material channels on .material tags."""
from functools import lru_cache
import json
from pathlib import Path
import warnings

from .backend import PROFILES, TagDocument, read_only_tags
from .metadata import GlobalsDocument


SHADER_MATERIAL_PROPERTIES = ('global_material', *(f'global_material_{i}' for i in range(2, 9)))


@lru_cache(maxsize=1)
def halo1_material_names():
    # CE's globals block is indexed by the shader enum and has no name field.
    schema = Path(__file__).parent / 'definitions' / PROFILES['halo1'] / 'shader.json'
    return tuple(json.loads(schema.read_text(encoding='utf8'))['enums_flags']['material_type_enum']['options'])


@lru_cache(maxsize=8)
def _globals_names(game, tags_root, modified):
    with read_only_tags(), GlobalsDocument('globals/globals.globals', tags_root=tags_root, game=game,
                                           must_exist=True, allow_linked_read=True) as tag:
        return tuple(sorted({name for name in tag.get_global_materials() if name}))


def global_material_names(project):
    """Read the requested kit even during an import from a different kit."""
    if project is None:
        return ()
    if project.game == 'halo1':
        return halo1_material_names()
    if not getattr(project, 'tags_directory', ''):
        return ()
    root = Path(project.tags_directory)
    path = root / 'globals' / 'globals.globals'
    try:
        return _globals_names(project.game, root, path.stat().st_mtime_ns)
    except FileNotFoundError:
        return ()
    except Exception as error:
        warnings.warn(f'Cannot read global materials from {path}: {error}')
        return ()


def shader_material_fields(game, suffix):
    if suffix in {'.shader_decal', '.shader_water', '.decal', '.decal_system'}:
        return ()
    if game == 'halo1':
        return ('material type',)
    if suffix == '.material':
        return ('physics material name', *(f'physics material name {i}' for i in range(2, 5)))
    if suffix in {'.shader_terrain', '.shader_mux'}:
        count = 8 if suffix == '.shader_mux' and game == 'reach' else 4
        return tuple(f'material name {i}' for i in range(count))
    return ('material name',)


def _fields(tag):
    root = tag.tag.root()
    if tag.game == 'halo1':
        physics = root.field('physics')
        if physics is None:
            return
        root = physics.as_struct()
    for name in shader_material_fields(tag.game, tag.system_path.suffix.lower()):
        field = root.field(name)
        if field is None:  # Older Reach mux shaders have only four channels.
            break
        yield field


def resolved_shader_materials(tag, visited=frozenset()):
    """Resolve each channel independently, including sparse terrain overrides."""
    names = {key: field.value or '' for key, field in zip(SHADER_MATERIAL_PROPERTIES, _fields(tag))}
    if all(names.values()):
        return names
    method = tag.tag.root().field('render_method')
    if method is None:
        return names
    method = method.as_struct()
    if method.field('reference') is None:
        return names
    # ShaderTag uses the instance attribute "reference" for its native field.
    reference = TagDocument.reference(tag, method, 'reference')
    visited = visited | {tag.system_path}
    if not tag.path_exists(reference) or Path(reference.Filename) in visited:
        return names
    try:
        with read_only_tags(), TagDocument(reference, tags_root=tag.tags_root, game=tag.game,
                                          must_exist=True, allow_linked_read=True) as parent:
            inherited = resolved_shader_materials(parent, visited)
    except Exception as error:
        warnings.warn(f'{tag.path}: could not read inherited material names: {error}')
        return names
    return {key: name or inherited.get(key, '') for key, name in names.items()}


def read_shader_materials(tag, material, *, keep_edits=False):
    """Keep imported defaults separate so writing one edit preserves all other fields."""
    nwo = material.nwo
    nwo['shader_material_defaults'] = resolved_shader_materials(tag)
    if not keep_edits:
        for key in SHADER_MATERIAL_PROPERTIES:
            nwo.property_unset(key)


def copy_shader_materials(source, material):
    if 'shader_material_defaults' in source.nwo:
        material.nwo['shader_material_defaults'] = source.nwo['shader_material_defaults']
    elif 'shader_material_defaults' in material.nwo:
        del material.nwo['shader_material_defaults']
    for key in SHADER_MATERIAL_PROPERTIES:
        if source.nwo.is_property_set(key):
            setattr(material.nwo, key, getattr(source.nwo, key))
        else:
            material.nwo.property_unset(key)


def material_name_getter(index):
    def get(nwo, value, is_set):
        if is_set:
            return value
        if 'shader_material_defaults' in nwo:
            return nwo['shader_material_defaults'].get(SHADER_MATERIAL_PROPERTIES[index], '')
        # Pre-existing blends stored just the primary name, plus H3 terrain
        # channels in the serialized render settings.
        material = nwo.id_data
        if index == 0 and material.get('foundry_source_physics_material'):
            return material['foundry_source_physics_material']
        settings = material.get('foundry_h3_render_settings')
        if settings and index < 4:
            try:
                values = json.loads(settings)
            except (TypeError, ValueError):
                return ''
            if not isinstance(values, dict):
                return ''
            if index == 0:
                return values.get('material name 0') or values.get('material name') or ''
            return values.get(f'material name {index}') or ''
        return ''
    return get


def shader_material_names(material):
    return tuple(getattr(material.nwo, key, '') for key in SHADER_MATERIAL_PROPERTIES)


def write_shader_materials(tag, material):
    """An explicitly cleared name must write an empty string. Unset names inherit."""
    for key, field in zip(SHADER_MATERIAL_PROPERTIES, _fields(tag)):
        value = getattr(material.nwo, key)
        if not material.nwo.is_property_set(key) and not (tag.tag_is_new and value):
            continue
        if tag.game == 'halo1':
            options = field.options().names
            value = value or options[0]
            if value not in options:
                warnings.warn(f'{tag.path}: unknown Halo 1 material type {value!r}, keeping the tag value')
                continue
        if field.value != value:
            field.set(value)
            tag.tag_has_changes = True
