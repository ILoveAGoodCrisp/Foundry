"""Documented H2+ quick commands and bounded screenshot capture (no Blender API)."""
from dataclasses import dataclass
import math
from pathlib import Path
import struct
import time
import uuid

from .reach_remote_command import PROTOCOLS, encode_expression

GAMES = frozenset({'halo2', 'halo3', 'halo3odst', 'reach', 'halo4', 'halo2a'})
SUPPORTED_GAMES = GAMES | {'halo1'}  # H1 exposes only the explicit subset below.
LATER = GAMES - {'halo2'}
CORINTH = frozenset({'halo4', 'halo2a'})
REACH_PLUS = frozenset({'reach'}) | CORINTH
DIFFICULTIES = ('easy', 'normal', 'heroic', 'legendary')
QUERY_ACTIONS = frozenset({'CURRENT_ZONE', 'SAFE_TO_SAVE', 'SAVE_IN_PROGRESS', 'DIFFICULTY_CURRENT'})
CAMERA_MODE_ACTIONS = ('CAMERA_ON', 'CAMERA_OFF', 'CAMERA_THIRD_PERSON')


def difficulty_command(game, difficulty):
    """Return the console command that sets the next map's difficulty."""
    if game == 'halo1':
        difficulty = {'heroic': 'hard', 'legendary': 'impossible'}.get(difficulty, difficulty)
        return f'game_difficulty_set {difficulty}'
    return f'game_difficulty {difficulty}'


def gameplay_camera_command(game):
    """Restore the gameplay director, including while the player is respawning.

    The named camera tools deliberately bind a particular unit. A live player
    view must instead let the engine choose its next living player/cinematic.
    """
    if game in REACH_PLUS:
        return '(begin (director_debug_camera false) (camera_control false))'
    return command(game, 'CAMERA_OFF')


@dataclass(frozen=True)
class Command:
    label: str
    group: str
    expression: str
    description: str
    games: frozenset = GAMES


COMMANDS = {
    'TELEPORT': Command('Teleport Player to Camera', 'CAMERA', '(cheat_teleport_to_camera)', 'Move the player to the game camera'),
    'CAMERA_ON': Command('Freecam', 'CAMERA', '(director_debug_camera true)', 'Stop camera sync and enable the free-flying debug camera'),
    'PAUSE': Command('Pause Game', 'GAMEPLAY', '(set game_speed 0)', 'Pause the game simulation'),
    'RESUME': Command('Resume Game', 'GAMEPLAY', '(set game_speed 1)', 'Resume the game simulation at normal speed'),
    'AI': Command('Toggle AI', 'GAMEPLAY', '(ai_enable (not (ai_enabled)))', 'Turn AI on or off using its current engine state'),
    'IGNORE': Command('AI Ignore Players', 'GAMEPLAY', '(ai_disregard (players) true)', 'Make actors disregard the living players'),
    'ACKNOWLEDGE': Command('AI Acknowledge Players', 'GAMEPLAY', '(ai_disregard (players) false)', 'Let actors acknowledge players again'),
    'LIGHTS_ON': Command('Show Dynamic Lights', 'DISPLAY', '(render_lights true)', 'Enable dynamic lighting'),
    'LIGHTS_OFF': Command('Hide Dynamic Lights', 'DISPLAY', '(render_lights false)', 'Disable dynamic lighting'),
    'BREAKABLES': Command('Reset Breakable Surfaces', 'SCENARIO', '(breakable_surfaces_reset)', 'Restore all breakable surfaces for another test'),
    'SAVE': Command('Save Checkpoint', 'SCENARIO', '(game_save)', 'Request a safe checkpoint; the engine may give up after eight seconds'),
    'REVERT': Command('Revert to Checkpoint', 'SCENARIO', '(game_revert)', 'Return to the previous saved checkpoint'),
    'CORE_SAVE': Command('Core Save', 'SCENARIO', '(core_save)', 'Save debug game state to core/core.bin'),
    'CORE_LOAD': Command('Core Load', 'SCENARIO', '(core_load)', 'Restore debug game state from core/core.bin'),
    'RESTART': Command('Restart Map', 'SCENARIO', '(map_reset)', 'Start the loaded map from the beginning'),
    'RESTART_RANDOM': Command('Restart with New Seed', 'SCENARIO', '(map_reset_random)', 'Restart the map with a new random seed', LATER),
    'SAVE_CANCEL': Command('Cancel Pending Save', 'SCENARIO', '(game_save_cancel)', 'Cancel a pending checkpoint save'),
    'SAVE_IMMEDIATE': Command('Save Immediately', 'SCENARIO', '(game_save_immediate)', 'Save immediately, even if the current situation is unsafe to resume'),
    'SAVE_QUIT': Command('Save and Quit', 'SCENARIO', '(game_save_and_quit)', 'Save and quit to the main menu'),
    'SAFE_TO_SAVE': Command('Check Safe to Save', 'SCENARIO', '(game_safe_to_save)', 'Report whether the current player state is safe for a checkpoint'),
    'SAVE_IN_PROGRESS': Command('Check Save in Progress', 'SCENARIO', '(game_saving)', 'Report whether a checkpoint save is in progress'),
    'DIFFICULTY_CURRENT': Command('Current Difficulty', 'SCENARIO', '(game_difficulty_get_real)', 'Report the actual current difficulty'),
    'MISSION_WIN': Command('Complete Level', 'SCENARIO', '(game_won)', 'Complete this level and advance to the next one'),
    'MISSION_LOSE': Command('Fail Level', 'SCENARIO', '(game_lost true)', 'Mark the current game as lost'),
    'MISSION_CLEAR_LOSS': Command('Clear Failure', 'SCENARIO', '(game_lost false)', 'Clear the current game-lost state'),
    'SCRIPT_DEBUG_ON': Command('Enable Script Debugging', 'SCENARIO', '(debug_scripting true)', 'Enable script debugging', LATER),
    'SCRIPT_DEBUG_OFF': Command('Disable Script Debugging', 'SCENARIO', '(debug_scripting false)', 'Disable script debugging', LATER),
    'SCRIPT_GLOBALS_ON': Command('Show Script Globals', 'SCENARIO', '(debug_scripting_globals true)', 'Show script globals', LATER),
    'SCRIPT_GLOBALS_OFF': Command('Hide Script Globals', 'SCENARIO', '(debug_scripting_globals false)', 'Hide script globals', LATER),
    'SCRIPT_RECOMPILE': Command('Recompile Scripts', 'SCENARIO', '(script_recompile)', 'Recompile the loaded scenario scripts'),
    'CONTENT_RELOAD': Command('Refresh Content Status', 'SCENARIO', '(scenario_content_status_reload)', 'Look for local scenario tags that are not already loaded', REACH_PLUS),
    'CONTENT_LOCAL': Command('Use Local Tags', 'SCENARIO', '(scenario_content_status_force_local)', 'Force the game to use local tags if available', REACH_PLUS),
    'CONTENT_CONTENT': Command('Use Content Tags', 'SCENARIO', '(scenario_content_status_force_content)', 'Force the game to use content tags', REACH_PLUS),
    'CONTENT_CLEAR': Command('Clear Content Override', 'SCENARIO', '(scenario_content_status_force_clear)', 'Clear the forced content source', REACH_PLUS),
    'AI_GRENADES_ON': Command('Enable AI Grenades', 'GAMEPLAY', '(ai_grenades true)', 'Enable AI grenade inventory'),
    'AI_GRENADES_OFF': Command('Disable AI Grenades', 'GAMEPLAY', '(ai_grenades false)', 'Disable AI grenade inventory'),
    'AI_DIALOGUE_ON': Command('Enable Combat Dialogue', 'GAMEPLAY', '(ai_dialogue_enable true)', 'Enable AI combat dialogue'),
    'AI_DIALOGUE_OFF': Command('Disable Combat Dialogue', 'GAMEPLAY', '(ai_dialogue_enable false)', 'Disable AI combat dialogue'),
    'AI_ERASE': Command('Erase All AI', 'GAMEPLAY', '(ai_erase_all)', 'Erase all AI from the loaded map'),
    'AI_PATHS_ALL': Command('Show All Path Diagnostics', 'GAMEPLAY', '(begin (set ai_render true) (set ai_render_paths true) (set ai_render_paths_current true) (ai_render_paths_all))', 'Enable paths, raw, smoothed and avoided paths and avoidance obstacles'),
    'AI_DESELECT': Command('Clear Squad Selection', 'GAMEPLAY', '(ai_select none)', 'Clear the game AI debug selection'),
    'CHEAT_POWERUPS': Command('Drop All Powerups', 'CHEATS', '(cheat_all_powerups)',
                             'Drop all powerups near the player', GAMES - {'reach', 'halo4', 'halo2a'}),
    'CHEAT_WEAPONS': Command('Drop All Weapons', 'CHEATS', '(cheat_all_weapons)', 'Drop all weapons near the player'),
    'CHEAT_VEHICLES': Command('Drop All Vehicles', 'CHEATS', '(cheat_all_vehicles)', 'Drop all vehicles on the player'),
    'CHEAT_CAMOUFLAGE_ON': Command('Enable Active Camouflage', 'CHEATS', '(cheat_active_camouflage true)',
                                  'Give the player active camouflage'),
    'CHEAT_CAMOUFLAGE_OFF': Command('Disable Active Camouflage', 'CHEATS', '(cheat_active_camouflage false)',
                                   'Remove the player active camouflage'),
    'CHEATS_LOAD': Command('Reload cheats.txt', 'CHEATS', '(cheats_load)', 'Reload the tool cheats.txt file'),
}


_toggle_variables = {}
_toggle_masters = {}


def _toggle(key, label, variable, *, master=None, games=GAMES, group=None):
    _toggle_variables[key] = variable
    _toggle_masters[key] = master
    expression = f'(set {variable} (not {variable}))'
    if master:
        expression = f'(begin (set {master} true) {expression})'
    category = group or ('GAMEPLAY' if key in {'DEATHLESS', 'AMMO', 'CLIP'} else 'DISPLAY')
    COMMANDS[key] = Command('Toggle ' + label, category,
                            expression, 'Toggle ' + label.lower() + ' using its current engine state', games)


for _key, _label, _variable, _master in (
    ('DEATHLESS', 'Deathless Player', 'cheat_deathless_player', None),
    ('AMMO', 'Infinite Ammo', 'cheat_infinite_ammo', None),
    ('CLIP', 'Bottomless Clip', 'cheat_bottomless_clip', None),
    ('COLLISION', 'Object Collision', 'debug_objects_collision_models', 'debug_objects'),
    ('PHYSICS', 'Object Physics', 'debug_objects_physics_models', 'debug_objects'),
    ('TRIGGERS', 'Trigger Volumes', 'debug_trigger_volumes', None),
    ('PATHS', 'AI Paths', 'ai_render_paths', 'ai_render'),
    ('FIRING', 'All Firing Positions', 'ai_render_firing_positions_all', 'ai_render'),
):
    _toggle(_key, _label, _variable, master=_master)
_toggle('FIRST_PERSON', 'First-Person Model', 'render_first_person', games=LATER)
_toggle('RUN_GAME_SCRIPTS', 'Run Game Scripts', 'run_game_scripts', games=SUPPORTED_GAMES, group='SCENARIO')
_toggle('CHEAT_AI_IGNORE', 'AI Ignore Player', 'ai_debug_invisible_player', group='CHEATS')
_toggle('RENDER_SCREEN_EFFECTS', 'Screen Effect Rendering', 'render_screen_effects', games=frozenset({'reach'}))
_toggle('SCREEN_EFFECTS_DEBUG', 'Screen Effect Diagnostics', 'render_debug_screen_effects', games=frozenset({'reach'}))

_set_dressing_debug = (
    ('RENDER_DECALS', 'Decal Rendering', 'render_decals'),
    ('RENDER_EMITTERS', 'Particle Emitter Rendering', 'neuticle_render'),
    ('RENDER_DECORATORS', 'Decorator Rendering', 'render_decorators'),
    ('INFINITE_DECORATORS', 'Infinite Decorators', 'render_infinite_decorators'),
    ('LIGHT_DECORATORS', 'Decorator Lighting', 'light_decorators'),
    ('DECORATOR_BOUNDS', 'Decorator Bounds', 'render_decorator_bounds'),
    ('DECORATOR_SPHERES', 'Decorator Spheres', 'render_decorator_spheres'),
    ('DECORATOR_DESCRIPTIONS', 'Decorator Descriptions', 'render_decorator_descriptions'),
)
SET_DRESSING_DIAGNOSTICS = tuple(action for action, _, _ in _set_dressing_debug)
for _key, _label, _variable in _set_dressing_debug:
    _toggle(_key, _label, _variable, games=frozenset({'reach'}))

# Reach audio overlays are temporary debugger state. Each control changes only
# its own global, so hiding an overlay does not affect the other audio views.
_audio_debug = (
    ('AUDIO_ACOUSTIC_SECTORS', 'Acoustic Sectors', 'render_debug_acoustic_sectors'),
    ('AUDIO_ACOUSTICS', 'Acoustic Diagnostics', 'debug_acoustics'),
    ('AUDIO_DEBUG', 'Sound Diagnostics', 'debug_sound'),
    ('AUDIO_CHANNELS', 'Sound Channels', 'debug_sound_channels'),
    ('AUDIO_CHANNEL_FADEOUT', 'Channel Fadeouts', 'debug_sound_channels_fadeout'),
    ('AUDIO_LOOPING', 'Looping Sounds', 'debug_looping_sound'),
    ('AUDIO_SPATIALIZED', 'Spatialized Sounds', 'debug_sound_spatialized'),
    ('AUDIO_SPATIALIZED_FADEOUT', 'Spatialized Fadeouts', 'debug_sound_spatialized_fadeout'),
    ('AUDIO_LISTENERS', 'Sound Listeners', 'debug_sound_listeners'),
    ('AUDIO_REVERB', 'Reverb', 'debug_sound_reverb'),
    ('AUDIO_ENVIRONMENT', 'Sound Environment Parameters', 'debug_sound_environment_parameters'),
)
AUDIO_DIAGNOSTICS = tuple(action for action, _, _ in _audio_debug)
_audio_mix_debug = (
    ('AUDIO_PLATFORM_CHANNELS', 'Platform Sound Channels', 'debug_platform_sound_channels'),
    ('AUDIO_OUTPUT_PEAK', 'Speaker Peak Levels', 'debug_speaker_output_peak'),
    ('AUDIO_OUTPUT_RMS', 'Speaker RMS Levels', 'debug_speaker_output_rms'),
    ('AUDIO_SOURCE_STATES', 'Sound Source States', 'debug_display_sources_data_state'),
    ('AUDIO_MIX_DATA', 'Mix Parameters', 'debug_display_mix_data'),
    ('AUDIO_REVERB_DATA', 'Reverb Mix Parameters', 'debug_display_reverb_data'),
    ('AUDIO_CHANNEL_OVERFLOW', 'Channel Overflow', 'debug_sound_channel_overflow'),
)
AUDIO_MIX_DIAGNOSTICS = tuple(action for action, _, _ in _audio_mix_debug)
for _key, _label, _variable in (*_audio_debug, *_audio_mix_debug):
    _toggle(_key, _label, _variable, games=frozenset({'reach'}))

# Tokens match substrings in Reach's native sound channel display.
AUDIO_CHANNEL_CLASSES = (
    ('ALL', 'All Channels', 'Match every sound class'),
    ('projectile', 'Projectiles', ''), ('weapon', 'Weapons', ''), ('object', 'Objects', ''),
    ('particle', 'Particles', ''), ('unit', 'Units', ''), ('unit_dialog', 'Unit Dialogue', ''),
    ('vehicle', 'Vehicles', ''), ('device', 'Devices', ''), ('music', 'Music', ''),
    ('ambient', 'Ambience', ''), ('dialog', 'Dialogue', ''), ('surr', 'Surround Tails', ''),
    ('first', 'First Person', ''),
)
AUDIO_FILTER_ACTIONS = ('AUDIO_FILTER_SHOW', 'AUDIO_FILTER_HIDE')


# Animation globals from the installed kits' hs_doc.txt files.
for _key, _label, _variable, _games in (
    ('ANIM_PARENT_RELATIVE', 'Parent-Relative Blend Input', 'debug_animation_blend_test_parent_relative', REACH_PLUS),
    ('ANIM_SNAP_POSE', 'Snap to Nearest Blend Pose', 'debug_animation_snap_nearest_pose_blend', REACH_PLUS),
    ('ANIM_OBJECT_OFFSET', 'Draw Object-Space Offset', 'debug_animation_object_space_offset_draw', REACH_PLUS),
    ('ANIM_COMPOSITE_GRAPH', 'Draw Composite Graph', 'debug_animation_composite_draw_graph', CORINTH),
    ('ANIM_TURN_RADIUS', 'Draw Turn Radius', 'debug_animation_turn_radius_draw', REACH_PLUS),
    ('ANIM_FOOTLOCK_DRAW', 'Draw Foot Lock', 'debug_animation_footlock_draw', REACH_PLUS),
    ('ANIM_FOOTLOCK_DISABLE', 'Disable Foot Lock', 'debug_animation_footlock_disable', REACH_PLUS),
    ('ANIM_IK_CHAINS_DISABLE', 'Disable IK Chains', 'debug_animation_ik_chains_disable', REACH_PLUS),
    ('ANIM_FP_SKELETON', 'Draw First-Person Skeleton', 'debug_first_person_skeleton', CORINTH),
    ('ANIM_FP_HIDE_OVERLAY', 'Hide First-Person Overlay', 'debug_first_person_hide_overlay', GAMES),
    ('ANIM_FP_HIDE_IK', 'Hide First-Person IK', 'debug_first_person_hide_ik', LATER),
):
    _toggle(_key, _label, _variable, games=_games, group='ANIMATION')

for _key, _label, _variable, _group, _games, _master in (
    ('SCENARIO_CONTENT_DEBUG', 'Content Status', 'debug_scenario_content_status', 'SCENARIO', REACH_PLUS, None),
    ('SCRIPT_DEBUG', 'Script Debugging', 'debug_scripting', 'SCENARIO', frozenset({'halo2'}), None),
    ('PVS', 'Potential Visibility Set', 'debug_pvs', 'DISPLAY', GAMES, None),
    ('PVS_ALL', 'All Visibility Clusters', 'debug_pvs_render_all', 'DISPLAY', GAMES, 'debug_pvs'),
    ('STRUCTURE_DEBUG', 'Structure Debugging', 'debug_structure', 'DISPLAY', GAMES, None),
    ('STRUCTURE_INVISIBLE', 'Invisible Surfaces', 'debug_structure_invisible', 'DISPLAY', LATER, 'debug_structure'),
    ('STRUCTURE_SLIP', 'Slip Surfaces', 'debug_structure_slip_surfaces', 'DISPLAY', LATER, 'debug_structure'),
    ('SOFT_CEILINGS', 'Soft Ceilings', 'debug_structure_soft_ceilings', 'DISPLAY', LATER, 'debug_structure'),
    ('TRIGGER_TRIANGLES', 'Trigger Triangulation', 'debug_trigger_volume_triangulation', 'DISPLAY', GAMES - {'halo2', 'halo3'}, 'debug_trigger_volumes'),
    ('ZONE_PORTALS', 'Critical Zone Portals', 'debug_zone_set_critical_portals', 'DISPLAY', LATER, None),
    ('AI_ORDERS', 'Orders / Objectives', 'ai_render_orders', 'GAMEPLAY', GAMES, 'ai_render'),
    ('AI_BEHAVIOR', 'AI Behavior Stacks', 'ai_render_behavior_stack_all', 'GAMEPLAY', GAMES, 'ai_render'),
    ('AI_COMMAND_SCRIPTS', 'AI Command Scripts', 'ai_render_command_scripts', 'GAMEPLAY', GAMES, 'ai_render'),
    ('AI_NON_WALKABLE', 'Non-Walkable Sectors', 'ai_render_non_walkable_sectors', 'GAMEPLAY', GAMES - CORINTH, 'ai_render'),
    ('AI_HINTS', 'Active Object Hints', 'ai_render_object_hints', 'GAMEPLAY', GAMES, 'ai_render'),
    ('AI_HINTS_ALL', 'All Object Hints', 'ai_render_object_hints_all', 'GAMEPLAY', GAMES, 'ai_render'),
    ('RENDER_STRUCTURE', 'Structure Rendering', 'render_structure', 'DISPLAY', REACH_PLUS, None),
    ('RENDER_INSTANCES', 'Instance Rendering', 'render_instanced_geometry', 'DISPLAY', GAMES, None),
    ('RENDER_SKY', 'Sky Rendering', 'render_sky', 'DISPLAY', GAMES, None),
    ('COLLISION_RAYS', 'Collision Queries', 'collision_debug', 'DISPLAY', GAMES, None),
    ('PHYSICS_DEBUG', 'Physics Debugging', 'physics_debug', 'DISPLAY', GAMES, None),
    ('HAVOK_STATS', 'Havok Statistics', 'havok_display_stats', 'DISPLAY', GAMES, None),
    ('INSTANCE_BOUNDS', 'Instance Bounding Spheres', 'debug_instanced_geometry_bounding_spheres', 'DISPLAY', GAMES, None),
    ('INSTANCE_PHYSICS', 'Instance Physics', 'debug_instanced_geometry_physics', 'DISPLAY', REACH_PLUS, None),
    ('INSTANCE_VERTICES', 'Instance Vertex Counts', 'debug_instanced_geometry_vertex_counts', 'DISPLAY', GAMES, None),
    ('PORTALS_2D', 'Portals in 2D', 'visibility_debug_portals_2d', 'DISPLAY', REACH_PLUS, None),
    ('PORTALS_3D', 'Visible Portals in 3D', 'visibility_debug_portals_3d', 'DISPLAY', REACH_PLUS, None),
    ('PORTALS_ALL', 'All Active BSP Portals', 'visibility_debug_all_portals_3d', 'DISPLAY', REACH_PLUS, None),
):
    _toggle(_key, _label, _variable, master=_master, games=_games, group=_group)

# Boolean BSP diagnostics verified against the H2, H3, ODST, Reach, H4 and
# H2A kit hs_doc.txt files. Index/threshold globals are not checkbox controls.
BSP_DIAGNOSTICS = {
    'Structure': ('STRUCTURE_DEBUG', 'STRUCTURE_AUTOMATIC', 'STRUCTURE_COMPLEXITY',
        'STRUCTURE_INVISIBLE', 'STRUCTURE_SLIP', 'STRUCTURE_CLUSTER_SKIES',
        'STRUCTURE_MARKERS', 'STRUCTURE_REFERENCES', 'STRUCTURE_COLORS',
        'STRUCTURE_OCCLUDE', 'STRUCTURE_SAMPLING'),
    'BSP Seams': ('STRUCTURE_SEAMS', 'SEAM_EDGES', 'SEAM_TRIANGLES',
        'SEAM_TRIANGLE_STATUS', 'SEAM_INSTANCES'),
    'Instanced Geometry': ('INSTANCE_DEBUG', 'INSTANCE_NAMES', 'INSTANCE_COLLISION',
        'INSTANCE_BOUNDS', 'INSTANCE_PHYSICS', 'INSTANCE_PHYSICS_MEMORY',
        'INSTANCE_COOKIE_CUTTERS', 'INSTANCE_VERTICES', 'INSTANCE_GROUPS'),
    'Portals & Visibility': ('PORTALS', 'PORTALS_2D', 'PORTALS_2D_VERBOSE',
        'PORTALS_3D', 'PORTALS_VISIBLE', 'PORTALS_ALL', 'PORTALS_WORKING',
        'ZONE_PORTALS', 'VISIBLE_CLUSTERS', 'AUDIO_CLUSTERS',
        'PVS', 'PVS_ALL', 'PVS_ACTIVATION', 'PVS_EDITOR'),
    'Design': ('SOFT_CEILINGS', 'SOFT_CEILINGS_BIPED', 'SOFT_CEILINGS_VEHICLE',
        'SOFT_CEILINGS_HUGE_VEHICLE', 'SOFT_CEILINGS_CAMERA', 'SOFT_CEILINGS_OBSERVER',
        'SOFT_KILL', 'STRUCTURE_COOKIE_CUTTERS', 'TRIGGERS', 'TRIGGER_TRIANGLES'),
    'Water': ('STRUCTURE_WATER', 'WATER_PHYSICS', 'WATER_COLLISION',
        'RENDER_WATER', 'WATER_WIREFRAME', 'WATER_TESSELLATION',
        'WATER_INTERACTION', 'WATER_REFRACTION'),
}
BSP_TOGGLES = frozenset(action for actions in BSP_DIAGNOSTICS.values() for action in actions)

for _key, _label, _variable, _games, _master in (
    ('STRUCTURE_AUTOMATIC', 'Automatic Structure Debugging', 'debug_structure_automatic', GAMES, None),
    ('STRUCTURE_COMPLEXITY', 'Structure Complexity', 'debug_structure_complexity', LATER, 'debug_structure'),
    ('STRUCTURE_CLUSTER_SKIES', 'Cluster Skies', 'debug_structure_cluster_skies', LATER, 'debug_structure'),
    ('STRUCTURE_MARKERS', 'Structure Markers', 'debug_structure_markers', LATER, 'debug_structure'),
    ('STRUCTURE_REFERENCES', 'Surface References', 'debug_structure_surface_references', GAMES, 'debug_structure'),
    ('STRUCTURE_COLORS', 'Unique Structure Colors', 'debug_structure_unique_colors', LATER, 'debug_structure'),
    ('STRUCTURE_OCCLUDE', 'Occlude Structure Debugging', 'debug_structure_occlude', REACH_PLUS, 'debug_structure'),
    ('STRUCTURE_SAMPLING', 'Structure Sampling', 'debug_structure_sampling', GAMES - REACH_PLUS, 'debug_structure'),
    ('STRUCTURE_SEAMS', 'Structure Seams', 'debug_structure_seams', LATER, 'debug_structure'),
    ('SEAM_EDGES', 'Seam Edges', 'debug_structure_seam_edges', LATER, 'debug_structure_seams'),
    ('SEAM_TRIANGLES', 'Seam Triangles', 'debug_structure_seam_triangles', LATER, 'debug_structure_seams'),
    ('SEAM_TRIANGLE_STATUS', 'Seam Triangle Status', 'debug_structure_seam_triangles_status', REACH_PLUS, 'debug_structure_seam_triangles'),
    ('SEAM_INSTANCES', 'Identical Seam Instances', 'debug_structure_seam_identical_instances', REACH_PLUS, 'debug_structure_seams'),
    ('INSTANCE_DEBUG', 'Instance Debugging', 'debug_instanced_geometry', GAMES - CORINTH, None),
    ('INSTANCE_PHYSICS_MEMORY', 'Instance Physics Memory', 'debug_instanced_geometry_physics_memory', REACH_PLUS, None),
    ('INSTANCE_COOKIE_CUTTERS', 'Instance Cookie Cutters', 'debug_instanced_geometry_cookie_cutters', REACH_PLUS, None),
    ('INSTANCE_GROUPS', 'Instance Groups', 'debug_instanced_geometry_groups', CORINTH, None),
    ('PORTALS', 'Portals', 'visibility_debug_portals', GAMES - REACH_PLUS, None),
    ('PORTALS_2D_VERBOSE', 'Detailed 2D Portals', 'visibility_debug_portals_2d_verbose', REACH_PLUS, 'visibility_debug_portals_2d'),
    ('PORTALS_VISIBLE', 'Visible Cluster Portals', 'visibility_debug_visible_cluster_portals_3d', REACH_PLUS, None),
    ('PORTALS_WORKING', 'Working Portals', 'visibility_debug_working_portals', frozenset({'halo2'}), 'visibility_debug_portals'),
    ('VISIBLE_CLUSTERS', 'Visible Clusters', 'visibility_debug_visible_clusters', LATER, None),
    ('AUDIO_CLUSTERS', 'Audio Clusters', 'visibility_debug_audio_clusters', frozenset({'halo3', 'halo3odst'}), None),
    ('PVS_ACTIVATION', 'Visibility Activation', 'debug_pvs_activation', GAMES, 'debug_pvs'),
    ('PVS_EDITOR', 'Editor Visibility', 'debug_pvs_editor_mode', LATER, 'debug_pvs'),
    ('SOFT_CEILINGS_BIPED', 'Biped Soft Ceilings', 'debug_structure_soft_ceilings_biped', LATER, 'debug_structure_soft_ceilings'),
    ('SOFT_CEILINGS_VEHICLE', 'Vehicle Soft Ceilings', 'debug_structure_soft_ceilings_vehicle', LATER, 'debug_structure_soft_ceilings'),
    ('SOFT_CEILINGS_HUGE_VEHICLE', 'Huge Vehicle Soft Ceilings', 'debug_structure_soft_ceilings_huge_vehicle', LATER, 'debug_structure_soft_ceilings'),
    ('SOFT_CEILINGS_CAMERA', 'Camera Soft Ceilings', 'debug_structure_soft_ceilings_camera', LATER, 'debug_structure_soft_ceilings'),
    ('SOFT_CEILINGS_OBSERVER', 'Test Soft Ceilings at Observer', 'debug_structure_soft_ceilings_test_observer', LATER, 'debug_structure_soft_ceilings'),
    ('SOFT_KILL', 'Soft-Kill Volumes', 'debug_structure_soft_kill', LATER, 'debug_structure'),
    ('STRUCTURE_COOKIE_CUTTERS', 'Structure Cookie Cutters', 'debug_structure_cookie_cutters', REACH_PLUS, 'debug_structure'),
    ('STRUCTURE_WATER', 'Water Volumes', 'debug_structure_water', LATER, 'debug_structure'),
    ('WATER_PHYSICS', 'Water Physics', 'water_physics_debug', LATER, None),
    ('WATER_COLLISION', 'Water Collision Proxies', 'collision_debug_water_proxy', LATER, 'collision_debug'),
    ('RENDER_WATER', 'Water Rendering', 'render_water', GAMES, None),
    ('WATER_WIREFRAME', 'Water Wireframe', 'render_water_wireframe', LATER, None),
    ('WATER_TESSELLATION', 'Water Tessellation', 'render_water_tessellated', LATER, None),
    ('WATER_INTERACTION', 'Water Interaction', 'render_water_interaction', LATER, None),
    ('WATER_REFRACTION', 'Water Refraction', 'render_water_refraction', REACH_PLUS, None),
):
    _toggle(_key, _label, _variable, master=_master, games=_games, group='DISPLAY')


def _bsp_prerequisites(game, action):
    if action.startswith('INSTANCE_') and action != 'INSTANCE_DEBUG' and game not in CORINTH:
        return ('debug_instanced_geometry',)
    prerequisites = []
    master = _toggle_masters.get(action)
    while master:
        prerequisites.append(master)
        parent = next((key for key, variable in _toggle_variables.items() if variable == master), None)
        master = _toggle_masters.get(parent)
    return tuple(prerequisites)

# Collision query options are independent of the query display switch.
REACH_COLLISION_FILTERS = (
    ('COLLISION_STRUCTURE_FILTER', 'Structure', 'flag_structure'),
    ('COLLISION_INSTANCE_FILTER', 'Instanced Geometry', 'flag_instanced_geometry'),
    ('COLLISION_OBJECT_FILTER', 'Objects', 'flag_objects'),
    ('COLLISION_WATER_FILTER', 'Water', 'flag_water'),
    ('COLLISION_VISIBLE_FILTER', 'Ignore Invisible Surfaces', 'flag_ignore_invisible_surfaces'),
)
for _key, _label, _suffix in (*REACH_COLLISION_FILTERS,
        ('COLLISION_FEATURES', 'Collision Features', 'features'),
        ('COLLISION_HIT_FACE', 'Fill Hit Surface', 'fill_face')):
    _toggle(_key, _label, 'collision_debug_' + _suffix, games=frozenset({'reach'}), group='DISPLAY')

# Keep the useful diagnostic families compact in the UI. These are boolean
# globals from each kit's hs_doc; numeric selectors are not boolean toggles.
_toggle('THESPIAN_DEBUG', 'Thespian Performances', 'debug_performances',
        games=frozenset({'reach'}), group='GAMEPLAY')

AI_DIAGNOSTICS = {
    'Actors & Behavior': ('AI_CURRENT_STATE', 'AI_DETAILED_STATE', 'AI_VITALITY', 'AI_NAMES',
        'AI_ORDERS', 'AI_BEHAVIOR_SELECTED', 'AI_BEHAVIOR', 'AI_COMMAND_SCRIPTS',
        'AI_COMBAT_STATUS', 'AI_DECISIONS', 'AI_TEAMS', 'AI_ACTIVATION'),
    'Paths & Movement': ('PATHS', 'AI_PATHS_CURRENT', 'AI_PATHS_RAW', 'AI_PATHS_SMOOTHED',
        'AI_PATHS_AVOIDED', 'AI_PATHS_DESTINATION', 'AI_PATHS_TEXT', 'AI_PATHS_FAILED',
        'AI_PATHS_SELECTED', 'AI_PATH_OBSTACLES', 'AI_VEHICLE_AVOIDANCE', 'AI_PATHS_ALL'),
    'Perception & Targets': ('AI_VISION', 'AI_SIGHT', 'AI_LINE_OF_FIRE', 'AI_TARGETS',
        'AI_TARGETS_ALL', 'AI_PROPS', 'AI_PROP_WEB', 'AI_THREATS', 'AI_AUDIBILITY'),
    'Combat & Firing': ('FIRING', 'AI_FIRING_INFO', 'AI_FIRING_INDEX', 'AI_EVALUATIONS',
        'AI_EVALUATIONS_TEXT', 'AI_AIMING', 'AI_SHOOTING', 'AI_BURSTS', 'AI_GRENADES_DEBUG',
        'AI_DANGER_ZONES', 'AI_COMBAT_RANGE', 'AI_DYNAMIC_FIRING_POSITIONS'),
    'Navigation & Hints': ('AI_SECTORS', 'AI_SECTOR_BSPS', 'AI_GIANT_SECTOR_BSPS', 'AI_NON_WALKABLE',
        'AI_LINKS', 'AI_LINKS_DETAILED',
        'AI_USER_HINTS', 'AI_HINTS', 'AI_HINTS_ALL', 'AI_NAV_HINTS', 'AI_HINTS_DETAILED', 'AI_FLIGHT_HINTS'),
    'Pathfinding Errors': ('AI_SECTOR_GEOMETRY_ERRORS', 'AI_SECTOR_LINK_ERRORS',
        'AI_INTERSECTION_LINKS', 'AI_THRESHOLD_LINKS'),
    'Mission AI': ('AI_PATROL_ROUTES', 'AI_PATROL_STATE', 'AI_FORMATIONS', 'THESPIAN_DEBUG'),
    'Dialogue': ('AI_SPEECH', 'AI_DIALOGUE', 'AI_DIALOGUE_QUEUE', 'AI_DIALOGUE_RECORDS'),
}
for _key, _label, _suffix, _games in (
    ('AI_RENDER', 'AI Diagnostics', '', GAMES),
    ('AI_ALL_ACTORS', 'All Actors', 'all_actors', GAMES),
    ('AI_INACTIVE', 'Include Inactive Actors', 'inactive_actors', GAMES),
    ('AI_CURRENT_STATE', 'Current State', 'current_state', GAMES),
    ('AI_DETAILED_STATE', 'Detailed State', 'detailed_state', GAMES),
    ('AI_VITALITY', 'Vitality', 'vitality', GAMES),
    ('AI_NAMES', 'Character Names', 'character_names', LATER),
    ('AI_BEHAVIOR_SELECTED', 'Selected Behavior Stack', 'behavior_stack', GAMES),
    ('AI_COMBAT_STATUS', 'Combat Status', 'combat_status', GAMES),
    ('AI_DECISIONS', 'Decisions', 'decisions', GAMES),
    ('AI_TEAMS', 'Teams', 'teams', GAMES),
    ('AI_ACTIVATION', 'Activation', 'activation', GAMES),
    ('AI_PATHS_CURRENT', 'Current Paths', 'paths_current', GAMES),
    ('AI_PATHS_RAW', 'Raw Paths', 'paths_raw', GAMES),
    ('AI_PATHS_SMOOTHED', 'Smoothed Paths', 'paths_smoothed', GAMES),
    ('AI_PATHS_AVOIDED', 'Avoided Paths', 'paths_avoided', GAMES),
    ('AI_PATHS_DESTINATION', 'Destinations', 'paths_destination', GAMES),
    ('AI_PATHS_TEXT', 'Path Text', 'paths_text', LATER),
    ('AI_PATHS_FAILED', 'Failed Paths', 'paths_failed', GAMES),
    ('AI_PATHS_SELECTED', 'Paths for Selected Actors Only', 'paths_selected_only', GAMES),
    ('AI_PATH_OBSTACLES', 'Avoidance Obstacles', 'paths_avoidance_obstacles', GAMES),
    ('AI_VEHICLE_AVOIDANCE', 'Vehicle Avoidance', 'vehicle_avoidance', GAMES),
    ('AI_VISION', 'Vision Cones', 'vision_cones', GAMES),
    ('AI_SIGHT', 'Line of Sight', 'lineofsight', GAMES),
    ('AI_LINE_OF_FIRE', 'Line of Fire', 'lineoffire', GAMES),
    ('AI_TARGETS', 'Targets', 'targets', GAMES),
    ('AI_TARGETS_ALL', 'All Targets', 'targets_all', LATER),
    ('AI_PROPS', 'Perceived Objects', 'props', GAMES),
    ('AI_PROP_WEB', 'Perception Web', 'props_web', GAMES),
    ('AI_THREATS', 'Threats', 'threats', GAMES),
    ('AI_AUDIBILITY', 'Audibility', 'audibility', GAMES),
    ('AI_FIRING_INFO', 'Firing Position Details', 'firing_position_info', GAMES),
    ('AI_FIRING_INDEX', 'Firing Position Indices', 'firing_position_index', REACH_PLUS),
    ('AI_EVALUATIONS', 'Position Evaluations', 'evaluations', GAMES),
    ('AI_EVALUATIONS_TEXT', 'Evaluation Text', 'evaluations_text', LATER),
    ('AI_AIMING', 'Aiming Vectors', 'aiming_vectors', GAMES),
    ('AI_SHOOTING', 'Shooting', 'shooting', GAMES),
    ('AI_BURSTS', 'Burst Geometry', 'burst_geometry', GAMES),
    ('AI_GRENADES_DEBUG', 'Grenades', 'grenades', GAMES),
    ('AI_DANGER_ZONES', 'Danger Zones', 'danger_zones', GAMES),
    ('AI_COMBAT_RANGE', 'Combat Range', 'combat_range', LATER),
    ('AI_DYNAMIC_FIRING_POSITIONS', 'Dynamic Firing Positions', 'dynamic_firing_positions', frozenset({'reach'})),
    ('AI_SECTORS', 'Pathfinding Sectors', 'sectors', GAMES - CORINTH),
    ('AI_SECTOR_BSPS', 'Sector BSPs', 'sector_bsps', GAMES - CORINTH),
    ('AI_GIANT_SECTOR_BSPS', 'Giant Sector BSPs', 'giant_sector_bsps', frozenset({'reach'})),
    ('AI_LINKS', 'Pathfinding Links', 'links', GAMES - CORINTH),
    ('AI_LINKS_DETAILED', 'Link Details', 'link_detailed', frozenset({'reach'})),
    ('AI_SECTOR_GEOMETRY_ERRORS', 'Sector Geometry Errors', 'sector_geometry_errors', frozenset({'reach'})),
    ('AI_SECTOR_LINK_ERRORS', 'Sector Link Errors', 'sector_link_errors', frozenset({'reach'})),
    ('AI_INTERSECTION_LINKS', 'Intersection Links', 'intersection_links', frozenset({'reach'})),
    ('AI_THRESHOLD_LINKS', 'Threshold Links', 'threshold_links', frozenset({'reach'})),
    ('AI_USER_HINTS', 'User Hints', 'user_hints', GAMES),
    ('AI_NAV_HINTS', 'Navigation Hints', 'hints', GAMES),
    ('AI_HINTS_DETAILED', 'Detailed Hints', 'hints_detailed', LATER),
    ('AI_FLIGHT_HINTS', 'Area Flight Hints', 'area_flight_hints', frozenset({'reach'})),
    ('AI_PATROL_ROUTES', 'Squad Patrol Routes', 'squad_patrol', frozenset({'reach'})),
    ('AI_PATROL_STATE', 'Squad Patrol State', 'squad_patrol_state', frozenset({'reach'})),
    ('AI_FORMATIONS', 'Squad Formations', 'formations', frozenset({'reach'})),
    ('AI_SPEECH', 'Speech', 'speech', GAMES),
    ('AI_DIALOGUE', 'Dialogue', 'dialogue', GAMES),
    ('AI_DIALOGUE_QUEUE', 'Dialogue Queue', 'dialogue_queue', GAMES),
    ('AI_DIALOGUE_RECORDS', 'Dialogue Records', 'dialogue_records', LATER),
):
    _toggle(_key, _label, 'ai_render' + ('_' + _suffix if _suffix else ''),
            master=None if _key == 'AI_RENDER' else 'ai_render', games=_games, group='GAMEPLAY')

AI_TOGGLES = frozenset(action for actions in AI_DIAGNOSTICS.values() for action in actions
                      if _toggle_masters.get(action) == 'ai_render') | {'AI_RENDER', 'AI_ALL_ACTORS', 'AI_INACTIVE'}


def _ai_prerequisites(action):
    if action == 'AI_RENDER':
        return ()
    prerequisites = ['ai_render']
    if action == 'PATHS':
        prerequisites.append('ai_render_paths_current')
    elif action.startswith('AI_PATHS_') or action == 'AI_PATH_OBSTACLES':
        prerequisites.append('ai_render_paths')
    elif action in {'AI_FIRING_INFO', 'AI_FIRING_INDEX'}:
        prerequisites.append('ai_render_firing_positions_all')
    elif action == 'AI_EVALUATIONS_TEXT':
        prerequisites.append('ai_render_evaluations')
    elif action == 'AI_HINTS_DETAILED':
        prerequisites.append('ai_render_hints')
    elif action == 'AI_LINKS_DETAILED':
        prerequisites.append('ai_render_links')
    elif action == 'AI_PROP_WEB':
        prerequisites.append('ai_render_props')
    return tuple(prerequisites)

# Keep the existing Camera/Gameplay shortcuts available as well as listing all
# documented cheat* functions and globals together in the Cheats menu.
CHEAT_ACTIONS = (
    'CHEAT_POWERUPS', 'CHEAT_WEAPONS', 'CHEAT_VEHICLES', 'TELEPORT',
    'CHEAT_CAMOUFLAGE_ON', 'CHEAT_CAMOUFLAGE_OFF',
    'CHEAT_PLAYER_CAMOUFLAGE_ON', 'CHEAT_PLAYER_CAMOUFLAGE_OFF', 'CHEATS_LOAD',
    'DEATHLESS', 'AMMO', 'CLIP', 'CHEAT_AI_IGNORE', 'H1_AI_IGNORE', 'H1_AI_ACKNOWLEDGE',
)
for _key, _label, _variable, _games in (
    ('CHEAT_VALHALLA', 'Valhalla', 'cheat_valhalla', GAMES),
    ('CHEAT_JETPACK', 'Jetpack', 'cheat_jetpack', GAMES),
    ('CHEAT_BUMP_POSSESSION', 'Bump Possession', 'cheat_bump_possession', GAMES),
    ('CHEAT_SUPER_JUMP', 'Super Jump', 'cheat_super_jump', GAMES),
    ('CHEAT_REFLEXIVE_DAMAGE', 'Reflexive Damage Effects', 'cheat_reflexive_damage_effects', GAMES),
    ('CHEAT_MEDUSA', 'Medusa', 'cheat_medusa', GAMES),
    ('CHEAT_OMNIPOTENT', 'Omnipotent', 'cheat_omnipotent', GAMES),
    ('CHEAT_CONTROLLER', 'Controller', 'cheat_controller', GAMES),
    ('CHEAT_CHEVY', 'Chevy', 'cheat_chevy', GAMES),
    ('CHEAT_PORCUPINE', 'Porcupine', 'cheat_porcupine', frozenset({'reach'}) | CORINTH),
    ('CHEAT_EQUIPMENT_ENERGY', 'Infinite Equipment Energy', 'cheat_infinite_equipment_energy', frozenset({'reach'}) | CORINTH),
    ('CHEAT_AMMOPACK', 'Ammo Pack', 'cheat_ammopack', CORINTH),
    ('CHEAT_GRENADIER', 'Grenadier', 'cheat_grenadier', CORINTH),
    ('CHEAT_EXPLODE_ON_DEATH', 'Explode on Death', 'cheat_explode_on_death', CORINTH),
    ('CHEAT_RESOURCEFUL', 'Resourceful', 'cheat_resourceful', CORINTH),
    ('CHEAT_INFINITE_MONEY', 'Infinite Money', 'cheat_infinite_money', CORINTH),
    ('CHEAT_SUPER_SHIELD', 'Super Shield', 'cheat_super_shield', CORINTH),
):
    _toggle(_key, _label, _variable, games=_games, group='CHEATS')
    CHEAT_ACTIONS += (_key,)

# These vary by game or require a user-supplied value.
SPECIAL = {
    'CAMERA_OFF': ('Player Camera', 'CAMERA', 'Stop camera sync and restore the normal first-person player camera', GAMES),
    'CAMERA_THIRD_PERSON': ('Third Person', 'CAMERA', 'Stop camera sync and follow the first player in third person', LATER),
    'DEBUGGING': ('Toggle All Debugging', 'DISPLAY',
                  'Toggle error geometry, AI errors, terminal text, status text and debug spew together, like Show Debugging/Errors in the launcher', GAMES),
    'HUD_ON': ('Show HUD', 'DISPLAY', 'Show the player HUD', GAMES),
    'HUD_OFF': ('Hide HUD', 'DISPLAY', 'Hide the player HUD', GAMES),
    'INSTANCE_COLLISION': ('Toggle Instance Collision', 'DISPLAY', 'Show collision for instanced geometry', GAMES),
    'INSTANCE_NAMES': ('Toggle Instance Names', 'DISPLAY', 'Show instanced geometry names', GAMES),
    'WIREFRAME': ('Toggle Wireframe', 'DISPLAY', 'Toggle the game wireframe renderer', frozenset({'halo2'}) | CORINTH),
    'SPEED': ('Apply Game Speed', '', 'Set simulation speed; zero pauses and one is normal speed', GAMES),
    'GRAVITY': ('Apply Gravity', '', 'Set gravity relative to normal Halo gravity', GAMES),
    'BOOKMARK_SAVE': ('Save Camera Bookmark', 'CAMERA', 'Save the game camera in the selected bookmark slot', GAMES),
    'BOOKMARK_LOAD': ('Restore Camera Bookmark', 'CAMERA', 'Restore the game camera from the selected bookmark slot', GAMES),
    'SWITCH': ('Switch BSP / Zone Set', 'SCENARIO', 'Switch to a BSP or zone set from a scenario tag', GAMES),
    'PREPARE_ZONE': ('Prepare Zone Set', 'SCENARIO', 'Prepare the selected zone set before switching', LATER),
    'CURRENT_ZONE': ('Current BSP / Zone Set', 'SCENARIO', 'Report the currently active BSP or zone-set index', GAMES),
    'LOAD_SCENARIO': ('Load Scenario', 'SCENARIO', 'Launch the chosen scenario with the selected difficulty and player count', GAMES),
    'INSERTION_POINT': ('Set Insertion Point', 'SCENARIO', 'Set the game insertion point index', LATER),
    'AI_SELECT': ('Select Squad', 'GAMEPLAY', 'Select a squad from the loaded scenario for AI diagnostics; turns off All Actors', GAMES),
    'AI_SQUAD_ROUTE': ('Show Squad Route', '', 'Show the selected squad’s current and failed paths and destinations', frozenset({'reach'})),
    'AUDIO_FILTER_SHOW': ('Show Channel Family…', 'DISPLAY',
                          'Include matching channels in the sound channel display', frozenset({'reach'})),
    'AUDIO_FILTER_HIDE': ('Hide Channel Family…', 'DISPLAY',
                          'Exclude matching channels from the sound channel display', frozenset({'reach'})),
    'SCREENSHOT': ('Take Screenshot', '', 'Save a screenshot, optionally importing an image reference into Blender', GAMES),
    'CHEAT_PLAYER_CAMOUFLAGE_ON': ('Enable Active Camouflage (Player 1)', 'CHEATS',
                                  'Give the first player active camouflage', GAMES),
    'CHEAT_PLAYER_CAMOUFLAGE_OFF': ('Disable Active Camouflage (Player 1)', 'CHEATS',
                                   'Remove active camouflage from the first player', GAMES),
}
from . import halo1_debug
halo1_debug.register(COMMANDS, SPECIAL, _toggle, Command)
ACTION_ITEMS = tuple((key, entry.label, entry.description) for key, entry in COMMANDS.items()) + tuple(
    (key, value[0], value[2]) for key, value in SPECIAL.items())


def available(game, action):
    if game == 'halo1':
        return action in halo1_debug.SUPPORTED
    return game in (COMMANDS[action].games if action in COMMANDS else SPECIAL.get(action, ('', '', '', ()))[3])


def toggle_read(game, action):
    """Only expose states the kit can actually report; setters are not getters."""
    if not available(game, action):
        return None
    if action in _toggle_variables:
        if action == 'AI_ORDERS' and game in LATER:
            return 'ai_render_objectives'
        if action == 'RENDER_WATER' and game == 'halo2':
            return 'render_water_enable'
        return _toggle_variables[action]
    return {
        'AI': '(ai_enabled)', 'DEBUGGING': 'terminal_render',
        'INSTANCE_COLLISION': 'debug_instanced_geometry_collision_geometry',
        'INSTANCE_NAMES': 'debug_instanced_geometry_names',
        'WIREFRAME': 'rasterizer_wireframe' if game in {'halo1', 'halo2'} else None,
    }.get(action)


def toggle_changes(game, action, enabled):
    """Known setter effects, for the local checkbox cache without another read."""
    changes = {toggle_read(game, action): enabled}
    if action in AI_TOGGLES:
        if enabled:
            changes.update((variable, True) for variable in _ai_prerequisites(action))
        return changes
    if action in BSP_TOGGLES:
        if enabled:
            changes.update((variable, True) for variable in _bsp_prerequisites(game, action))
        return changes
    master = _toggle_masters.get(action)
    if master:
        changes[master] = True
    return changes


def command(game, action, *, factor=1.0, slot='1', pid=0, destination='', scenario='', difficulty='normal',
            players=1, enabled=None, squad='', insertion_point=None, sound_class='ALL'):
    if not available(game, action):
        raise ValueError('This quick command is not available for the selected game')
    state = toggle_read(game, action)
    if enabled is not None and (type(enabled) is not bool or state is None):
        raise ValueError('This command has no readable boolean state')
    if game == 'halo1' and action in halo1_debug.OVERRIDES:
        expression = halo1_debug.OVERRIDES[action]
    elif game == 'halo1' and action in halo1_debug.GAINS:
        if not math.isfinite(factor) or not 0 <= factor <= 1:
            raise ValueError('Use a volume between zero and one')
        expression = f'({halo1_debug.GAINS[action][1]} {factor:.9g})'
    elif action == 'INSERTION_POINT':
        expression = insertion_command(insertion_point)
    elif action in AUDIO_FILTER_ACTIONS:
        from .reach_model import quote
        if sound_class not in {key for key, _, _ in AUDIO_CHANNEL_CLASSES}:
            raise ValueError('Choose a sound channel family.')
        pattern = '' if sound_class == 'ALL' else sound_class
        visible = 'true' if action == 'AUDIO_FILTER_SHOW' else 'false'
        expression = f'(sound_class_show_channel {quote(pattern)} {visible})'
    elif action in AI_TOGGLES or action in BSP_TOGGLES:
        value = ('true' if enabled else 'false') if enabled is not None else f'(not {state})'
        expression = f'(set {state} {value})'
        prerequisites = _ai_prerequisites(action) if action in AI_TOGGLES else _bsp_prerequisites(game, action)
        if prerequisites:
            setters = ' '.join(f'(set {variable} true)' for variable in prerequisites)
            expression = f'(begin {expression} (if {state} (begin {setters})))'
    elif action in {'AI_SELECT', 'AI_SQUAD_ROUTE'}:
        from .reach_model import quote
        if not squad.strip() or squad.casefold() == 'none':
            raise ValueError('Choose a squad from the loaded scenario')
        commands = [f'(ai_select {quote(squad)})', '(set ai_render true)', '(set ai_render_all_actors false)']
        if action == 'AI_SQUAD_ROUTE':
            commands.extend(f'(set ai_render_paths{suffix} true)' for suffix in ('', '_current', '_failed', '_destination', '_selected_only'))
        expression = '(begin ' + ' '.join(commands) + ')'
    elif action in {'CAMERA_OFF', 'CAMERA_THIRD_PERSON'}:
        third_person = action == 'CAMERA_THIRD_PERSON'
        if game == 'halo1':
            expression = '(camera_control false)'
        elif game == 'halo2':
            expression = '(begin (director_debug_camera false) (camera_control false))'
        elif game in {'halo3', 'halo3odst'}:
            # H3/ODST camera functions take an output-user index, not a unit.
            commands = ['(director_debug_camera false)',
                        f'(set_camera_third_person 0 {"true" if third_person else "false"})']
            if game == 'halo3odst':
                commands.append('(camera_set_target 0 (player_get 0))')
            expression = '(begin ' + ' '.join(commands) + ')'
        else:
            # Use Mantini's director transition for a stable follow camera;
            # the normal gameplay director can otherwise replace the mode.
            commands = (['(director_debug_camera true)', '(director_debug_camera false)',
                         '(director_cycle_debug_camera 0)'] if third_person else
                        ['(director_debug_camera false)'])
            commands.extend((f'(camera_set_mode (player_get 0) {1 if third_person else 0})',
                             '(camera_set_target (player_get 0) (player_get 0))'))
            expression = '(begin ' + ' '.join(commands) + ')'
    elif action in COMMANDS:
        expression = COMMANDS[action].expression
        if game == 'halo1' and action in {'PAUSE', 'RESUME'}:
            expression = f'(set game_speed_value {0 if action == "PAUSE" else 1})'
    elif action in {'CHEAT_PLAYER_CAMOUFLAGE_ON', 'CHEAT_PLAYER_CAMOUFLAGE_OFF'}:
        # H2/H3/ODST take a player index; Reach/H4/2AMP take a player datum,
        # not the unit datum returned by player_get.
        player = '(player_in_game_get 0)' if game in {'reach'} | CORINTH else '0'
        enabled = 'true' if action == 'CHEAT_PLAYER_CAMOUFLAGE_ON' else 'false'
        expression = f'(cheat_active_camouflage_by_player {player} {enabled})'
    elif action == 'CURRENT_ZONE':
        expression = '(structure_bsp_index)' if game in {'halo1', 'halo2'} else '(current_zone_set)'
    elif action == 'LOAD_SCENARIO':
        if difficulty not in DIFFICULTIES or type(players) is not int or not 1 <= players <= 4:
            raise ValueError('Choose a supported difficulty and one to four players')
        from .reach_model import quote
        source = scenario.strip().replace('\\', '/')
        path = Path(source)
        if (not source or path.anchor or ':' in source or '..' in path.parts
                or path.suffix.lower() != '.scenario'):
            raise ValueError('Choose a scenario tag relative to the project tags folder')
        source = path.with_suffix('').as_posix()
        set_difficulty = difficulty_command(game, difficulty)
        expression = f'(begin ({set_difficulty}) (game_coop_players {players}) (game_start {quote(source)}))'
        if game in LATER and insertion_point is not None:
            expression = expression.replace('(game_start ', insertion_command(insertion_point) + ' (game_start ', 1)
        if game == 'halo1':
            # H1 requires backslashes in tag paths. Validate before introducing them.
            h1_scenario = quote(source).replace('/', '\\')
            expression = f'(begin ({set_difficulty}) (map_name {h1_scenario}))'
    elif action == 'DEBUGGING':
        # Use the tool's current terminal state, so launch settings, console
        # changes and switching between sessions cannot stale a Blender flag.
        def debugging(enabled):
            value = 'true' if enabled else 'false'
            commands = [f'(error_geometry_{"show" if enabled else "hide"}_all)',
                        f'(set ai_hide_actor_errors {"false" if enabled else "true"})',
                        f'(set terminal_render {value})',
                        f'(set console_status_string_render {value})']
            # H2 lacks the event controls used by the later launchers.
            if game != 'halo2':
                commands.extend((f'(events_enabled {value})',
                                 f'(set events_debug_spam_render {value})'))
            return '(begin ' + ' '.join(commands) + ')'

        expression = (debugging(enabled) if enabled is not None else
                      f'(if terminal_render {debugging(False)} {debugging(True)})')
    elif action in {'SPEED', 'GRAVITY'}:
        if not math.isfinite(factor) or factor < 0 or (action == 'SPEED' and factor > 10):
            raise ValueError('Use a finite, nonnegative factor (game speed: 0 to 10)')
        expression = f'(set game_speed {factor:.9g})' if action == 'SPEED' else f'(physics_set_gravity {factor:.9g})'
        if game == 'halo1' and action == 'SPEED':
            expression = f'(set game_speed_value {factor:.9g})'
    elif action.startswith('HUD_'):
        function = 'show_hud' if game in {'halo1', 'halo2'} else 'hud_show' if game in CORINTH else 'chud_show'
        expression = f'({function} {"true" if action == "HUD_ON" else "false"})'
    elif action == 'WIREFRAME':
        expression = '(set rasterizer_wireframe (not rasterizer_wireframe))' if game in {'halo1', 'halo2'} else '(toggle_wireframe)'
    elif action.startswith('BOOKMARK_'):
        if slot not in {'1', '2', '3'} or type(pid) is not int or pid <= 0:
            raise ValueError('Choose a camera bookmark slot and a launched tool')
        verb = 'save' if action == 'BOOKMARK_SAVE' else 'load'
        expression = f'(debug_camera_{verb}_name "foundry_bookmark_{pid}_{slot}")'
    elif action in {'SWITCH', 'PREPARE_ZONE'}:
        # Destinations are validated against the selected tag again by the UI.
        if game in {'halo1', 'halo2'}:
            if not destination.isdecimal() or not 0 <= int(destination) <= 32767:
                raise ValueError('Choose a valid BSP index')
            expression = f'(switch_bsp {int(destination)})'
        else:
            if not destination or any(c in destination for c in '\\"\r\n\0'):
                raise ValueError('Choose a zone set with a valid script name')
            function = 'switch_zone_set' if action == 'SWITCH' else 'prepare_to_switch_to_zone_set'
            expression = f'({function} "{destination}")'
    else:
        raise ValueError('Use screenshot capture for this action')
    if enabled is not None and action != 'DEBUGGING':
        expression = expression.replace(f'(not {state})', 'true' if enabled else 'false')
    encode_expression(expression, PROTOCOLS[game])
    return expression


def insertion_command(index):
    if type(index) is not int or not 0 <= index <= 32767:
        raise ValueError('Use an insertion point index between 0 and 32767')
    return f'(game_insertion_point_set {index})'


def scenario_tag(tags_root, source):
    """Validate a chosen scenario without changing it or permitting another kit."""
    root = Path(tags_root).resolve()
    path = (root / source.strip().strip('"')).resolve()
    if not path.is_relative_to(root) or path.suffix.lower() != '.scenario' or not path.is_file():
        raise ValueError('Choose an existing .scenario tag inside the current project tags folder')
    return path.relative_to(root).as_posix()


def loaded_scenario(tags_root, session):
    """Read the selected tool's actual map without a HaloScript request."""
    if session.info().state != 'connected':
        raise ValueError('Connect the selected tool to detect its loaded scenario')
    if session.protocol.game == 'halo1':
        return scenario_tag(tags_root, session.process.model_context()[0] + '.scenario')
    if session.protocol.game not in GAMES or not hasattr(session, 'process'):
        raise ValueError('Automatic scenario detection is unavailable for this tool')
    from .scenario_live import loaded_map
    try:
        found = loaded_map(session)
    except (OSError, ValueError) as exc:
        raise ValueError(f'Cannot detect the loaded scenario: {exc}') from exc
    if not found.name:
        raise ValueError('No scenario is loaded in the selected tool')
    try:
        return scenario_tag(tags_root, found.name + '.scenario')
    except ValueError as exc:
        raise ValueError(f'The loaded scenario tag is missing from the current project: {found.name}.scenario') from exc


def read_destinations(tags_root, source, game):
    """Read actual BSP indices or zone-set names without saving any tags."""
    from ..tags.backend import TagDocument, read_only_tags
    root = Path(tags_root).resolve()
    path = root / scenario_tag(root, source)
    with read_only_tags(), TagDocument(path, tags_root=root, game=game, must_exist=True) as doc:
        result = []
        block = 'structure bsps' if game in {'halo1', 'halo2'} else 'zone sets'
        for index, row in enumerate(doc.block(doc.tag.root(), block)):
            if game in {'halo1', 'halo2'}:
                reference = doc.reference(row, 'structure bsp')
                if reference is not None:
                    result.append((str(index), f'{index}: {reference.ShortName}'))
            else:
                name = str(doc.value(row, 'name'))
                if name:
                    result.append((name, name))
        return tuple(result)


def read_squads(tags_root, source, game):
    """Read the scenario's merged squad names, without changing authoring tags."""
    from ..tags.backend import TagDocument, read_only_tags
    root = Path(tags_root).resolve()
    path = root / scenario_tag(root, source)
    with read_only_tags(), TagDocument(path, tags_root=root, game=game, must_exist=True) as doc:
        names = {str(doc.value(row, 'name')) for row in doc.block(doc.tag.root(), 'squads')}
    return tuple(sorted(names - {''}, key=str.casefold))


def action_changes(action):
    """Known boolean effects of successful one-shot actions, without readback."""
    if action in {'LIGHTS_ON', 'LIGHTS_OFF'}:
        return {'render_lights': action == 'LIGHTS_ON'}
    if action in {'AI_SELECT', 'AI_SQUAD_ROUTE'}:
        changes = {'ai_render': True, 'ai_render_all_actors': False}
        if action == 'AI_SQUAD_ROUTE':
            changes.update(dict.fromkeys(('ai_render_paths', 'ai_render_paths_current', 'ai_render_paths_failed',
                                          'ai_render_paths_destination', 'ai_render_paths_selected_only'), True))
        return changes
    if action == 'AI_PATHS_ALL':
        return dict.fromkeys(('ai_render', 'ai_render_paths', 'ai_render_paths_current',
            'ai_render_paths_raw', 'ai_render_paths_smoothed', 'ai_render_paths_avoided',
            'ai_render_paths_avoidance_obstacles'), True)
    return {}


class ScreenshotError(RuntimeError):
    pass


def _tiff_complete(path):
    """Check directory and pixel extents so a stalled partial write is not imported."""
    with path.open('rb') as stream:
        size = path.stat().st_size
        header = stream.read(8)
        if len(header) != 8 or header[:4] not in (b'II*\0', b'MM\0*'):
            return False
        order = '<' if header[:2] == b'II' else '>'
        offset = struct.unpack(order + 'I', header[4:])[0]
        visited = set()
        while offset:
            if offset in visited or len(visited) >= 16 or offset + 2 > size:
                return False
            visited.add(offset)
            stream.seek(offset)
            count = struct.unpack(order + 'H', stream.read(2))[0]
            if count > 4096 or offset + 2 + count * 12 + 4 > size:
                return False
            entries = stream.read(count * 12)
            next_offset = struct.unpack(order + 'I', stream.read(4))[0]
            pixels = {}
            for index in range(count):
                entry = entries[index * 12:(index + 1) * 12]
                tag, kind, length, value = struct.unpack(order + 'HHII', entry)
                unit = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1, 8: 2, 9: 4, 10: 8, 11: 4, 12: 8}.get(kind)
                if unit is None:
                    return False
                total = unit * length
                if total > 4 and value + total > size:
                    return False
                if tag not in {273, 279, 324, 325}:
                    continue
                if kind not in {3, 4} or not 0 < length <= 65536:
                    return False
                if total <= 4:
                    data = entry[8:8 + total]
                else:
                    stream.seek(value)
                    data = stream.read(total)
                pixels[tag] = struct.unpack(order + ('H' if kind == 3 else 'I') * length, data)
            offsets, counts = (pixels.get(273), pixels.get(279)) if 273 in pixels else (pixels.get(324), pixels.get(325))
            if not offsets or not counts or len(offsets) != len(counts):
                return False
            if any(start <= 0 or length <= 0 or start + length > size for start, length in zip(offsets, counts)):
                return False
            offset = next_offset
        return bool(visited)


def screenshot(session, timeout=30.0, *, size=None):
    game = session.protocol.game
    if game not in GAMES:
        raise ValueError('Screenshots require a supported H2+ connection')
    root = Path(session.project_path).resolve()
    name = f'foundry_screenshot_{session.pid}_{uuid.uuid4().hex}'
    expression = f'(screenshot "{name}")'
    if size is not None and game in LATER:
        width, height = size
        if any(type(side) is not int or not 1 <= side <= 32767 for side in (width, height)):
            raise ValueError('Halo screenshots need dimensions between 1 and 32767 pixels')
        expression = f'(screenshot_size {width} {height} "{name}")'
    encode_expression(expression, session.protocol)
    # Native kits save in the working directory or its screenshots directory.
    paths = tuple(folder / (name + extension) for folder in (root, root / 'screenshots')
                  for extension in ('.tif', '.tiff'))

    def candidates():
        return [p for p in paths if p.is_file() and not p.is_symlink()
                and p.resolve().parent in {root, root / 'screenshots'}]

    def operation(client, deadline):
        if any(p.exists() for p in paths):
            raise ScreenshotError('Screenshot filename already exists; try again')
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ScreenshotError('Screenshot request expired before it was sent')
        client.request(expression, remaining)
        previous, stable_since = None, time.monotonic()
        while time.monotonic() < deadline:
            if client.socket.fileno() < 0:
                raise ConnectionError('Disconnected while waiting for the screenshot')
            found = candidates()
            if len(found) > 1:
                raise ScreenshotError('The tool produced multiple screenshot files')
            try:
                path = found[0] if found else None
                stat = path.stat() if path else None
                current = (path, stat.st_size, stat.st_mtime_ns) if stat and stat.st_size > 8 else None
                if current is not None and current == previous:
                    if time.monotonic() - stable_since >= 0.5:
                        # Rendering/writing may finish after the script reply.
                        if _tiff_complete(path):
                            return path
                else:
                    previous, stable_since = current, time.monotonic()
            except (OSError, struct.error):
                previous, stable_since = None, time.monotonic()
            time.sleep(min(0.05, max(0, deadline - time.monotonic())))
        raise ScreenshotError('No completed screenshot was produced; check the selected tool console')

    # Preserve captures, including late files after timeouts. UUIDs prevent reuse.
    return session._submit_operation(operation, timeout)
