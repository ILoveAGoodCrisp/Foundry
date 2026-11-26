"""H1 controls verified against hs_doc, debug_menu and the native registry.

H1 has no readable AI-enabled state and its camouflage command has no boolean
argument. Keep explicit actions for those instead of inventing toggle states.
"""
COMMON = frozenset('''CAMERA_OFF TELEPORT PAUSE RESUME SPEED GRAVITY SAVE REVERT RESTART
CORE_SAVE CORE_LOAD SAVE_CANCEL SAVE_IMMEDIATE SAFE_TO_SAVE SAVE_IN_PROGRESS
MISSION_WIN MISSION_LOSE BREAKABLES RUN_GAME_SCRIPTS SCRIPT_RECOMPILE IGNORE ACKNOWLEDGE
AI_GRENADES_ON AI_GRENADES_OFF AI_ERASE AI_DESELECT LIGHTS_ON LIGHTS_OFF
HUD_ON HUD_OFF CURRENT_ZONE SWITCH LOAD_SCENARIO WIREFRAME
CHEAT_POWERUPS CHEAT_WEAPONS CHEAT_VEHICLES CHEATS_LOAD
DEATHLESS AMMO CLIP COLLISION TRIGGERS PATHS SCRIPT_DEBUG STRUCTURE_DEBUG
COLLISION_RAYS STRUCTURE_AUTOMATIC AI_RENDER AI_ALL_ACTORS AI_INACTIVE
AI_CURRENT_STATE AI_DETAILED_STATE AI_VITALITY AI_TEAMS AI_ACTIVATION
AI_PATHS_CURRENT AI_PATHS_RAW AI_PATHS_SMOOTHED AI_PATHS_AVOIDED
AI_PATHS_DESTINATION AI_PATHS_FAILED AI_PATHS_SELECTED AI_PATH_OBSTACLES
AI_VEHICLE_AVOIDANCE AI_VISION AI_SIGHT AI_LINE_OF_FIRE AI_TARGETS AI_PROPS
AI_PROP_WEB AI_THREATS AI_AUDIBILITY AI_EVALUATIONS AI_AIMING AI_SHOOTING
AI_BURSTS AI_DANGER_ZONES AI_SPEECH CHEAT_JETPACK CHEAT_BUMP_POSSESSION
CHEAT_SUPER_JUMP CHEAT_REFLEXIVE_DAMAGE CHEAT_MEDUSA CHEAT_OMNIPOTENT
CHEAT_CONTROLLER'''.split())

OVERRIDES = {
    'SAVE_IMMEDIATE': '(game_save_totally_unsafe)', 'MISSION_LOSE': '(game_lost)',
    'AI_DESELECT': '(ai_deselect)',
}

# Each entry has a real, non-null boolean backing global in this exact build.
TOGGLES = {
    'Object Debug': (
        ('OBJECTS', 'Object Debugging', 'debug_objects', None),
        ('NAMES', 'Names', 'debug_objects_names', 'debug_objects'),
        ('BOUNDS', 'Bounding Spheres', 'debug_objects_bounding_spheres', 'debug_objects'),
        ('PHYSICS', 'Physics', 'debug_objects_physics', 'debug_objects'),
        ('VELOCITY', 'Position / Velocity', 'debug_objects_position_velocity', 'debug_objects'),
        ('ROOT', 'Root Node', 'debug_objects_root_node', 'debug_objects'),
        ('SEATS', 'Unit Seats', 'debug_objects_unit_seats', 'debug_objects'),
        ('DEVICES', 'Devices', 'debug_objects_devices', 'debug_objects'),
        ('NODES', 'Model Nodes', 'render_model_nodes', None),
        ('MARKERS', 'Model Markers', 'render_model_markers', None)),
    'Rendering': (
        ('ENVIRONMENT', 'Environment', 'rasterizer_environment', None),
        ('LIGHTMAPS', 'Lightmaps', 'rasterizer_environment_lightmaps', None),
        ('SHADOWS', 'Shadows', 'render_shadows', None),
        ('DIFFUSE', 'Diffuse Textures', 'rasterizer_environment_diffuse_textures', None),
        ('DECALS', 'Decals', 'rasterizer_environment_decals', None),
        ('REFLECTIONS', 'Reflections', 'rasterizer_environment_reflections', None),
        ('FOG', 'Fog', 'rasterizer_environment_fog', None),
        ('SCREEN_FOG', 'Screen Fog', 'rasterizer_environment_fog_screen', None),
        ('PARTICLES', 'Particles', 'render_particles', None),
        ('PSYSTEMS', 'Particle Systems', 'render_psystems', None),
        ('CONTRAILS', 'Contrails', 'render_contrails', None),
        ('LIGHT_DEBUG', 'Light Debugging', 'debug_lights', None),
        ('PORTALS', 'Portals', 'debug_portals', None),
        ('FPS', 'Frame Rate', 'display_framerate', None)),
    'Audio Debug': (
        ('SOUND', 'Sounds', 'debug_sound', None),
        ('LOOPING', 'Looping Sounds', 'debug_looping_sound', None),
        ('CHANNELS', 'Channels', 'debug_sound_channels', None),
        ('CHANNEL_DETAIL', 'Channel Detail', 'debug_sound_channels_detail', None),
        ('SOUND_CACHE', 'Sound Cache', 'debug_sound_cache', None)),
    'Skulls': tuple(('SKULL_' + name.upper(), name.replace('_', ' ').title(),
                    'debug_ice_cream_flavor_status_' + name, None) for name in (
        'grunt_birthday_party', 'assassins', 'famine', 'i_would_have_been_your_daddy',
        'blind', 'ghost', 'black_eye', 'catch', 'sputnik', 'mythic', 'anger',
        'thunderstorm', 'iron', 'thats_just_wrong', 'bandanna', 'boom', 'eye_patch',
        'fog', 'foreign', 'grunt_funeral', 'pinata', 'recession', 'malfunction',
        'streaking', 'styx', 'feather', 'bonded_pair', 'masterblaster')),
}

ACTIONS = {
    'H1_AI_IGNORE': ('AI Ignore Player', 'CHEATS', '(ai_disregard (players) true)'),
    'H1_AI_ACKNOWLEDGE': ('AI Acknowledge Player', 'CHEATS', '(ai_disregard (players) false)'),
    'H1_AI_ON': ('Enable AI', 'GAMEPLAY', '(ai true)'),
    'H1_AI_OFF': ('Disable AI', 'GAMEPLAY', '(ai false)'),
    'H1_CAMOUFLAGE': ('Activate Camouflage', 'CHEATS', '(cheat_active_camouflage)'),
    'H1_CHARACTERS': ('Drop All Characters', 'CHEATS', '(cheat_all_chars)'),
    'H1_WARTHOG': ('Drop Warthog', 'CHEATS', '(cheat_spawn_warthog)'),
    'H1_MENU': ('Rebuild Debug Menu', 'DISPLAY', '(debug_menu_rebuild)'),
    'H1_EFFECTS_ON': ('Show Effects', 'DISPLAY', '(render_effects true)'),
    'H1_EFFECTS_OFF': ('Hide Effects', 'DISPLAY', '(render_effects false)'),
    'H1_SOUND_ON': ('Enable Sound', 'GRAPHICS', '(sound_enable true)'),
    'H1_SOUND_OFF': ('Disable Sound', 'GRAPHICS', '(sound_enable false)'),
}
GAINS = {'H1_MASTER_GAIN': ('Master Volume', 'sound_set_master_gain'),
         'H1_MUSIC_GAIN': ('Music Volume', 'sound_set_music_gain'),
         'H1_EFFECTS_GAIN': ('Effects Volume', 'sound_set_effects_gain')}
SUPPORTED = COMMON | ACTIONS.keys() | GAINS.keys() | {
    'H1_' + key for entries in TOGGLES.values() for key, *_ in entries}


def register(commands, special, toggle, command_type):
    games = frozenset({'halo1'})
    for section, entries in TOGGLES.items():
        group = 'OBJECTS' if section == 'Object Debug' else 'CHEATS' if section == 'Skulls' else 'GRAPHICS'
        for key, label, variable, master in entries:
            toggle('H1_' + key, label, variable, master=master, games=games, group=group)
    for key, (label, group, expression) in ACTIONS.items():
        commands[key] = command_type(label, group, expression, label + ' in Halo 1', games)
    for key, (label, _) in GAINS.items():
        special[key] = (label, 'GRAPHICS', 'Set ' + label.lower() + ' from zero to one', games)
