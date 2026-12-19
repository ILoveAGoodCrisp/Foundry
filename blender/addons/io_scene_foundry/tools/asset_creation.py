"""Asset destinations and folder scaffolds shared by creation and its preview."""
from pathlib import Path
import re


LEGACY_GAMES = frozenset({'halo1', 'halo2', 'halo3', 'halo3odst'})
MODEL_OUTPUTS = (
    'scenery', 'crate', 'biped', 'creature', 'device_control', 'device_machine',
    'device_terminal', 'device_dispenser', 'effect_scenery', 'equipment',
    'giant', 'vehicle', 'weapon',
)


def template_tag_extensions(game, asset_type, object_type='custom', outputs=()):
    """Tag classes for the selected asset, using the source game's names."""
    if asset_type == 'cinematic' and game in {'halo1', 'halo2'}:
        return ()
    if asset_type in {'model', 'multi_model'}:
        types = outputs if object_type == 'custom' else (object_type,)
        excluded = {'crate'} if game == 'halo1' else set()
        if game in {'halo1', 'halo2'}:
            excluded.update(('device_terminal', 'giant', 'effect_scenery'))
        if game not in {'halo4', 'halo2a'}:
            excluded.add('device_dispenser')
        result = tuple('.' + name for name in types if name in MODEL_OUTPUTS and name not in excluded)
        if types:
            return result
        return ('.model', '.gbxmodel') if game == 'halo1' else ('.model',)
    return {
        'sky': ('.sky',) if game in {'halo1', 'halo2'} else ('.model', '.render_model'),
        'animation': ('.model_animations',) if game == 'halo1' else ('.model_animation_graph',),
        'single_animation': ('.model_animations',) if game == 'halo1' else ('.model_animation_graph',),
        'scenario': ('.scenario',), 'decorator_set': ('.decorator_set',),
        'particle_model': ('.particle_model',), 'cinematic': ('.cinematic',),
        'camera_track_set': ('.camera_track',), 'prefab': ('.prefab',),
        'multi_prefab': ('.prefab',), 'polyart': ('.polyart_asset',),
    }.get(asset_type, ())


def expected_tag_files(game, asset_type, name, *, model_outputs=(), halo1_model_type='gbxmodel',
                       halo2_multi_model_type='crate', particle_uses_custom_points=False):
    """Preview relative tag paths, using placeholders for scene-dependent names."""
    legacy = game in LEGACY_GAMES
    corinth = game in {'halo4', 'halo2a'}
    halo1_or_halo2 = game in {'halo1', 'halo2'}
    graph = 'model_animations' if game == 'halo1' else 'model_animation_graph'
    if asset_type in {'model', 'multi_model'}:
        if asset_type == 'multi_model':
            name = r'<collection>\<collection>'
            model_outputs = (halo2_multi_model_type if game == 'halo2' else 'crate',)
        components = ((halo1_model_type, 'model_collision_geometry', 'physics') if game == 'halo1'
                      else ('model', 'render_model', 'collision_model', 'physics_model'))
        return tuple(f'{name}.{tag}' for tag in (*model_outputs, *components, graph))
    if asset_type == 'scenario':
        files = (f'{name}.scenario', '<bsp>.scenario_structure_bsp')
        if not legacy:
            return (*files, '<bsp>.scenario_structure_lighting_info', '<bsp>.structure_design',
                    f'{name}.structure_seams', f'{name}_faux_lightmap.scenario_lightmap')
        if not halo1_or_halo2:
            return (*files, '<bsp>_design.structure_design', f'{name}.structure_seams')
        return files
    if asset_type == 'sky':
        if halo1_or_halo2:
            components = (halo1_model_type,) if game == 'halo1' else ('model', 'render_model')
            return tuple(f'{name}.{tag}' for tag in ('sky', *components))
        return (f'{name}.scenery', f'{name}.model', f'{name}.render_model')
    if asset_type == 'animation' or (asset_type == 'single_animation' and legacy):
        return (f'{name}.{graph}',)
    if asset_type == 'decorator_set':
        files = (f'{name}.decorator_set',)
        if game == 'halo2':
            return files
        if legacy:
            return (*files, f'{name}.render_model')
        return (*files, f'{name}_lod<lod>.render_model')
    if asset_type == 'particle_model':
        files = (f'{name}.particle_model',)
        if not legacy and particle_uses_custom_points:
            return (*files, f'{name}.particle_emitter_custom_points')
        return files
    if asset_type in {'prefab', 'multi_prefab'}:
        if not corinth:
            return (f'{name}.prefab', f'{name}.scenario_structure_bsp')
        if asset_type == 'multi_prefab':
            name = r'<collection>\<collection>'
        return (f'{name}.prefab', f'{name}.scenario_structure_bsp', f'{name}.scenario_structure_lighting_info')
    if asset_type == 'cinematic':
        if halo1_or_halo2:
            return (fr'camera\<scene>\<scene>.{graph}',)
        files = (f'{name}.cinematic', f'{name}_<scene>.cinematic_scene')
        return (*files, f'{name}_<scene>.cinematic_scene_data') if corinth else files
    return {
        'camera_track_set': ('<animation>.camera_track',),
        'polyart': ('<region>.polyart_asset',),
    }.get(asset_type, ())


def resolve_template_tag(tags_directory, value, extensions):
    if not extensions:
        raise ValueError('This asset type has no matching tag in the selected source project.')
    if not value.strip():
        raise ValueError('Choose an existing asset tag to start with.')
    root = Path(tags_directory).resolve()
    tag = Path(value.strip().strip('"'))
    if not tag.is_absolute():
        tag = root / tag
    tag = tag.resolve()
    if not tag.is_relative_to(root):
        raise ValueError("Choose a tag inside the source project's tags folder.")
    if tag.suffix.casefold() not in extensions:
        raise ValueError('Choose a matching tag: ' + ', '.join(extensions) + '.')
    if not tag.is_file():
        raise ValueError('The selected asset tag does not exist.')
    return tag


def asset_folders(game, asset_type):
    """Return relative leaf directories; mkdir also creates their parents."""
    if asset_type in {'resource', 'camera_track_set'}:
        return ()
    animations = asset_type in {'model', 'multi_model', 'animation', 'single_animation'}
    geometry = asset_type not in {'animation', 'single_animation', 'cinematic'}
    if game in LEGACY_GAMES:
        if asset_type == 'cinematic':
            return ('camera', 'objects') if game in {'halo1', 'halo2'} else ('objects',)
        folders = []
        if asset_type == 'scenario':
            folders.append('models' if game == 'halo1' else 'structure')
        elif geometry:
            # H2 particle/decorator JMI children receive their own render folder
            # at export, once the child model names are known.
            if game != 'halo2' or asset_type not in {'particle_model', 'decorator_set'}:
                folders.append('models' if game == 'halo1' else 'render')
            if asset_type in {'model', 'multi_model'}:
                folders.extend(('physics',) if game == 'halo1' else ('collision', 'physics'))
        if animations:
            folders.append('animations')
        return tuple(folders)
    folders = []
    if geometry:
        folders.extend(('models/work', 'export/models'))
    if animations:
        folders.extend(('animations/work', 'export/animations'))
        if asset_type == 'animation':
            folders.extend(('animations/rigs', 'export/models'))
    if asset_type == 'cinematic':
        folders.extend(('cinematics', 'export/models', 'export/animations'))
    return tuple(folders)


def folder_tree(folders):
    """Stable (depth, label) rows, including implicit parent folders."""
    tree = {}
    for folder in folders:
        branch = tree
        for part in folder.split('/'):
            branch = branch.setdefault(part, {})
    def walk(branch, depth):
        for name, children in branch.items():
            yield depth, name
            yield from walk(children, depth + 1)
    return tuple(walk(tree, 0))


def suggested_parent(asset_type, object_type='scenery'):
    if asset_type in {'model', 'multi_model'}:
        return {
            'biped': 'objects/characters', 'creature': 'objects/characters',
            'giant': 'objects/characters', 'vehicle': 'objects/vehicles',
            'weapon': 'objects/weapons', 'equipment': 'objects/equipment',
            'crate': 'objects/crates', 'scenery': 'objects/scenery',
            'device_machine': 'objects/device_machines',
            'device_control': 'objects/device_controls',
            'device_terminal': 'objects/device_terminals',
            'device_dispenser': 'objects/device_dispensers',
        }.get(object_type, 'objects')
    return {
        'scenario': 'levels', 'sky': 'skies', 'animation': 'objects/animations',
        'single_animation': 'objects/animations', 'decorator_set': 'objects/decorators',
        'particle_model': 'effects/particle_models', 'cinematic': 'cinematics',
        'resource': 'resources', 'prefab': 'levels/shared/prefabs',
        'multi_prefab': 'levels/shared/prefabs',
    }.get(asset_type, 'objects')


def name_suggestion(name):
    name = re.sub(r'\.blend$', '', name, flags=re.IGNORECASE).lower()
    return re.sub(r'[^a-z0-9_]+', '_', name).strip('_')


def name_error(name):
    if not name:
        return 'Enter an asset name.'
    if not re.fullmatch(r'[a-z0-9][a-z0-9_]*', name):
        return 'Use lowercase letters, numbers, and underscores, without a file extension.'
    if re.fullmatch(r'(con|prn|aux|nul|com[0-9]|lpt[0-9])', name):
        return 'This name is reserved by Windows. Choose another asset name.'
    return ''


def resolve_parent(data_directory, directory):
    root = Path(data_directory).resolve()
    parent = Path(directory) if directory else root
    if not parent.is_absolute():
        parent = root / parent
    parent = parent.resolve()
    if not parent.is_relative_to(root):
        raise ValueError("Choose a parent folder inside this project's data directory.")
    if parent.exists() and not parent.is_dir():
        raise ValueError('The parent location is a file. Choose a folder.')
    return root, parent


def folder_conflict(folder, name, save_blend=True):
    """Report only collisions with the destination or files creation writes."""
    if not folder.exists():
        return ''
    if not folder.is_dir():
        return 'A file already has this asset name. Choose another name.'
    filenames = [f'{name}.sidecar.xml']
    if save_blend:
        filenames.append(f'{name}.blend')
    overwritten = [filename for filename in filenames if (folder / filename).is_file()]
    if overwritten:
        return f"Creating this asset will overwrite {' and '.join(overwritten)}. Other files will be kept."
    return ''
