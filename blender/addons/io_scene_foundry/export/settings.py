"""Report the settings selected for a Foundry asset export."""

from bpy.types import UILayout

from .. import utils
from ..game_capabilities import CORINTH_GAMES
from ..tools.asset_types import is_camera_animation_graph, supports_material_export


def _setting(owner, name, label=None):
    prop = owner.bl_rna.properties[name]
    value = getattr(owner, name)
    if prop.type == 'BOOLEAN':
        value = 'On' if value else 'Off'
    elif prop.type == 'ENUM' and value:
        value = UILayout.enum_item_name(owner, name, value) or value
    elif prop.type == 'POINTER' and value is not None:
        value = value.name
    if value is None or value == '':
        value = 'None'
    return f'{label or prop.name}: {value}'


def _tool_options(asset, game, legacy, corinth):
    scenario = asset == 'scenario'
    structure = scenario or asset in {'prefab', 'multi_prefab'}
    if asset in {'model', 'animation'}:
        yield ('disable_automatic_suspension_computation', None)
    if asset in {'model', 'multi_model'} and game != 'halo1':
        yield ('auto_precise', None)
    if legacy:
        if scenario:
            yield ('preserve_non_asset_bsps', None)
            if game == 'halo1':
                yield ('halo1_fix_phantom_bsp', None)
            if utils.supports_game_feature('scenario_wrl', game):
                yield ('import_wrl', None)
            if game not in {'halo1', 'halo2'}:
                yield ('create_debug_zone_set', None)
                yield ('allow_proxy_decals', None)
        return

    if asset not in {'model', 'multi_model', 'scenario', 'prefab', 'multi_prefab', 'sky',
                     'particle_model', 'decorator_set', 'animation'}:
        return
    if structure:
        yield ('force_imposter_policy_never', None)
    if scenario:
        yield ('create_debug_zone_set', None)
        yield ('relink_lighting' if corinth else 'allow_proxy_decals', None)
    if asset in {'model', 'animation'} and corinth:
        yield ('debug_composites', None)
    yield ('import_force', 'Force full export')
    if not corinth:
        yield ('import_suppress_errors', "Don't write errors to VRML")
        if scenario and utils.supports_game_feature('scenario_wrl', game):
            yield ('import_wrl', None)
    if scenario:
        yield ('import_seam_debug', 'Show more seam debugging info')
        yield ('import_skip_instances', 'Skip importing instances')
    if corinth and structure:
        yield ('import_meta_only', 'Only import structure_meta tag')
        yield ('import_lighting', 'Only reimport lighting information')
        yield ('import_disable_hulls', 'Skip instance convex hull decomp')
        yield ('import_disable_collision', "Don't generate complex collision")
    elif corinth:
        yield ('import_no_pca', 'Skip PCA calculations')
        yield ('import_force_animations', 'Force import error animations')


def print_export_settings(scene, settings, *, legacy, for_cache_build):
    asset = scene.asset_type
    game = utils.get_game(scene.scene_project)
    corinth = game in CORINTH_GAMES
    camera_graph = is_camera_animation_graph(scene)
    camera_tracks = asset == 'camera_track_set'
    scenario = asset == 'scenario'
    model = asset in {'model', 'multi_model'}
    render = asset in {'model', 'sky'}
    layers = scenario or asset in {'prefab', 'multi_prefab'}

    def show(name, label=None, *, owner=settings):
        print('  ' + _setting(owner, name, label))

    utils.print_section('Export Settings')
    if not for_cache_build:
        show('export_quick', 'Use Saved Settings')
        show('show_output')
    if not camera_tracks:
        show('export_mode')
        show('event_level')
    if supports_material_export(scene) and settings.export_mode != 'GRANNY':
        show('material_export')
    if scenario or (corinth and render):
        if utils.supports_game_feature('lighting_info', game):
            show('update_lighting_info')
    if scenario or (render and game != 'halo1'):
        lighting_label = 'Light Scenario' if scenario else 'Light Model' if corinth else 'Light Model (PRT)'
        if for_cache_build and settings.lightmap_structure:
            print(f'  {lighting_label}: Skipped during cache export')
        else:
            show('lightmap_structure', lighting_label)
    if render and not legacy:
        show('generate_imposter')
    if not camera_graph and asset in {'model', 'animation', 'single_animation', 'cinematic'}:
        show('faster_animation_export')

    if model or layers or asset in {'sky', 'animation', 'single_animation', 'cinematic', 'camera_track_set'}:
        print('Scope')
    if camera_tracks:
        show('camera_track_scope')
    if model:
        for name, label in (('export_render', 'Render'), ('export_collision', 'Collision'),
                            ('export_physics', 'Physics'), ('export_markers', 'Markers')):
            show(name, label)
    if model or (asset == 'animation' and not camera_graph):
        show('export_skeleton')
    if scenario:
        if game not in {'halo1', 'halo2'}:
            show('export_structure')
            show('export_design', 'Design')
        show('lightmap_all_bsps')
        if not settings.lightmap_all_bsps:
            show('lightmap_specific_bsp')
    if model or layers or asset == 'sky':
        show('export_all_permutations', 'All Layers' if layers else 'All Permutations')
        if not settings.export_all_permutations:
            show('export_specific_perm', 'Specific Layer' if layers else 'Specific Permutation')
    if model or asset in {'animation', 'sky', 'single_animation'}:
        show('export_animations')
    if asset == 'cinematic':
        show('cinematic_scope')
        show('current_scene_only')
        if settings.current_scene_only:
            show('current_shot_only')
            show('selected_cinematic_objects_only')
    if asset in {'multi_model', 'multi_prefab'}:
        show('active_collections_only')

    print('Scene Convention')
    show('scale', owner=scene)
    show('forward_direction', owner=scene)
    if not camera_tracks:
        show('granny_mirror')
        if not legacy:
            show('gr2_writer')
    show('export_visible_only', owner=scene)
    show('export_selected_only', owner=scene)

    if model or layers or asset in {'sky', 'particle_model', 'decorator_set'} or (
            asset == 'animation' and not camera_graph):
        print('Triangulation')
        show('triangulate_quad_method', 'Quad Method')
        show('triangulate_ngon_method', 'N-gon Method')
        if game == 'halo1' and scenario:
            show('halo1_instance_cut_mode')

    if not for_cache_build and settings.lightmap_structure and (scenario or (corinth and render)):
        print('Lightmap Settings')
        if game == 'halo1':
            show('lightmap_quality_h1')
            show('lightmap_stop_threshold_h1')
            show('lightmap_noassert_h1')
        elif corinth:
            show('lightmap_quality_h4')
        else:
            show('lightmap_quality')
            print(f"  Thread Count: {settings.get('lightmap_threads') or 'Automatic'}")
        if utils.supports_game_feature('lightmap_region', game) and (
                not corinth or settings.lightmap_quality_h4 in {'__custom__', '__asset__'}):
            show('lightmap_region')

    tool_options = list(_tool_options(asset, game, legacy, corinth)) if not camera_graph else []
    if legacy and not camera_tracks:
        if game == 'halo1':
            tool_options.append(('legacy_maya_order', None))
            if (asset in {'model', 'sky', 'multi_model', 'animation', 'single_animation'}
                    and utils.get_prefs().halo1_use_invader):
                tool_options.append(('halo1_model_type', None))
        tool_options.append(('legacy_generate_checksum', None))
        if not settings.legacy_generate_checksum:
            tool_options.append(('legacy_file_checksum', None))
    if tool_options:
        print('Tool Compilation Options')
        for name, label in tool_options:
            show(name, label)

    if not legacy and not (camera_tracks or camera_graph) and utils.has_gr2_viewer():
        print('GR2 Debug Settings')
        show('granny_open')
        show('granny_textures')
        if asset == 'animation':
            show('granny_animations_mesh')
