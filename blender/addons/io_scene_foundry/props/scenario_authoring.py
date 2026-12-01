"""Shared scenario authoring controls for the asset editor."""
from ..tags.scenario_objects import authoring_property, object_types


METADATA_PROPERTIES = (
    'player_starts_from_blender',
    'cutscene_flags_from_blender',
    'camera_points_from_blender',
)


def metadata_properties(settings):
    from .. import utils
    game = utils.get_game(settings.scene_project, use_external=False)
    if utils.supports_game_feature('cubemap_points', game):
        return (*METADATA_PROPERTIES, 'cubemap_points_from_blender')
    return METADATA_PROPERTIES


def scenario_authoring_properties(settings):
    from .. import utils
    game = utils.get_game(settings.scene_project, use_external=False)
    properties = ['skies_authored_from_blender', 'decals_from_blender',
                  'decorators_from_blender', *metadata_properties(settings)]
    properties.extend(authoring_property(block) for block, *_ in object_types(game))
    if utils.supports_game_feature('airprobes', game):
        properties.append('airprobes_from_blender')
    return properties


def get_scenario_authoring_all(settings):
    return all(getattr(settings, prop) for prop in scenario_authoring_properties(settings))


def set_scenario_authoring_all(settings, enabled):
    for prop in scenario_authoring_properties(settings):
        setattr(settings, prop, enabled)


def scenario_export_on_save_properties(settings):
    from .. import utils
    from ..game_capabilities import CORINTH_GAMES, supports
    game = utils.get_game(settings.scene_project, use_external=False)
    properties = ['scenario_objects_export_on_save', 'scenario_metadata_export_on_save',
                  'decals_export_on_save', 'decorators_export_on_save']
    if supports(game, 'lighting_info'):
        properties.append('lights_export_on_save')
    if supports(game, 'airprobes'):
        properties.append('airprobes_export_on_save')
    if supports(game, 'structure_metadata'):
        properties.append('structure_metadata_export_on_save')
    if game in CORINTH_GAMES:
        properties.append('prefabs_export_on_save')
    return properties


def get_scenario_export_all_on_save(settings):
    return all(getattr(settings, prop) for prop in scenario_export_on_save_properties(settings))


def set_scenario_export_all_on_save(settings, enabled):
    for prop in scenario_export_on_save_properties(settings):
        setattr(settings, prop, enabled)


def scenario_metadata_enabled(settings):
    return any(getattr(settings, prop) for prop in metadata_properties(settings))
