"""Independent Mantini sidebar, task editor and Reach preview controls."""
from pathlib import Path
from dataclasses import fields, replace
import json
import textwrap

import bpy

from . import mantini_help

from ..mantini import remote_mantini, mantini_tasks, mantini_live, mantini_pose
from .. import utils
from . import haloscript_performances, haloscript_mantini_spatial, haloscript_mantini_live, haloscript_mantini_exchange, haloscript_mantini_markers

_jobs = {}
_pending = {}
_tracking = {}

_PANEL_ITEMS = (
    ('PREVIEW', 'Preview', 'User Squad, animation playback, game speed and camera', 'OUTLINER_OB_ARMATURE', 0),
    ('TASKS', 'Tasks', 'Edit task sets, custom scripts and playback options', 'ACTION', 1),
    ('SQUADS', 'Squads', 'Additional actors, vehicles and squad start points', 'GROUP', 2),
    ('MAP', 'Map & Points', 'Load maps, place points and calibrate screenshot picking', 'WORLD', 3),
    ('PERFORMANCES', 'Performances', 'Edit scenario performances and preview their cast', 'SEQUENCE', 4),
    ('LIBRARY', 'Library', 'Presets, playlists, publishing, XML and settings import', 'ASSET_MANAGER', 5),
    ('DEBUG', 'Debug', 'Live debug settings, animation diagnostics and the blend pad', 'MODIFIER', 6),
)


def _point_space_changed(self, context):
    if self.space != 'WORLD':
        self.from_camera = False
        self.use_xyz = True
        if hasattr(self, 'use_scenario'): self.use_scenario = False
        if self.space in {'ACTOR', 'VEHICLE'} and not self.object_name: self.object_name = 'User Squad'
    else:
        self.marker = ''
        self.follow = False


def _from_camera_changed(self, context):
    if self.from_camera:
        self.space = 'WORLD'
        if hasattr(self, 'use_scenario'): self.use_scenario = False


def _scenario_point_changed(self, context):
    if self.use_scenario:
        self.space = 'WORLD'
        self.from_camera = False


class NWO_MantiniTask(bpy.types.PropertyGroup):
    kind: bpy.props.EnumProperty(description='Choose an operation; hover an item in the menu for its behaviour and requirements', name='Task', items=[(k, label, mantini_help.task_description(k, label)) for k, label in zip(mantini_tasks.KINDS, mantini_tasks.LABELS)])
    animation: bpy.props.StringProperty(description="Animation name from the targeted squad's graph. Refresh character options after changing or exporting tags", name='Animation')
    ticks: bpy.props.IntProperty(description='Game ticks to sleep. Pausing the game also pauses this wait', name='Ticks', default=30, min=0, max=18000)
    enabled: bpy.props.BoolProperty(description='Enable or disable the selected task setting. For Apply Starting Profile, Reset Loadout also resets health, shields and inventory', name='Weapon Up', default=True)
    note: bpy.props.StringProperty(name='Legacy Task')
    point: bpy.props.StringProperty(description='Named point used by this task. Configure it in Map & Points or import an authored scenario point', name='Point')
    facing: bpy.props.StringProperty(description='Facing point, or second point defining the Drive By crossing plane. Drive By requires two distinct positions', name='Facing Point')
    value: bpy.props.StringProperty(description='Text argument for this task, such as stance, posture, profile or team. Hover the task type for its requirements', name='Value')
    number: bpy.props.FloatProperty(description='Numeric task argument. Durations use seconds; shield strength is 0–1; combat status is 0 default, 1 idle, 2 alert, 3 active; grenade mode is 0 toss, 1 lob, 2 bounce; melee direction is 0 front, 1 back, 2 offhand, 3 tackle', name='Value')
    graph: bpy.props.StringProperty(name='Required Graph', description='Optional graph requirement retained from a legacy preset')
    target: bpy.props.StringProperty(description='Squad receiving this task. Every actor in the named squad is targeted. Configure additional squads in Squads; playback creates only referenced squads', name='Squad', default='User Squad')
    legacy_xml: bpy.props.StringProperty()
    vehicle: bpy.props.StringProperty(description='Vehicle squad used for this task. Choose its vehicle in Squads or the User Squad vehicle in Preview, then Read Vehicle Seats', name='Vehicle Squad')
    seat: bpy.props.StringProperty(name='Seat', description='Seat label or substring; empty matches any seat')
    other: bpy.props.StringProperty(description='Another squad used as the target of this action. Shoot/Action at Actor requires a one-actor target squad', name='Other Squad')
    wait: bpy.props.BoolProperty(name='Wait for Completion', description='Wait for every targeted actor to complete the movement or enter its requested seat')
    timeout_ticks: bpy.props.IntProperty(description='Maximum game ticks for this action. Pausing does not consume the timeout; unreachable points or unavailable actions report an error', name='Timeout (Ticks)', default=900, min=1, max=18000)
    objective: bpy.props.StringProperty(description='Scenario objective to assign to this squad. Read names from Objective Scenario and load that map before playback', name='Objective')
    scenario_task: bpy.props.StringProperty(description='Task inside the selected scenario objective; duplicate or ambiguous names are excluded from the lists', name='Scenario Task')
    tolerance: bpy.props.FloatProperty(name='Arrival Distance', default=0.5, min=0.05, max=5,
        description='Maximum distance from the point for every actor, in game world units')
    direction: bpy.props.FloatProperty(description='Movement or action direction in degrees; for Jump with Velocity this field supplies horizontal velocity', name='Direction (Degrees)', min=-100000, max=100000)
    distance: bpy.props.FloatProperty(name='Distance', default=1, min=0, max=100000,
        description='Travel distance in game units; zero turns in place')
    facing_angle: bpy.props.FloatProperty(description='Direction to face while moving, in degrees', name='Facing (Degrees)', min=-100000, max=100000)
    script: bpy.props.StringProperty(description='HaloScript executed only by Run Tasks. Bindings: %ai%, %ai_object%, %point:set/point%, %custom_squad:name%, %get_vehicle_variable:name%. Use the Text Editor for multiple lines', name='HaloScript')
    start_script: bpy.props.StringProperty(description='Runs before the task list on every pass. All task start scripts run in list order before any task body', name='Start Script')
    end_script: bpy.props.StringProperty(description='Runs after the task list on every completed pass. Stop and errors cancel scripts; this is not a guaranteed cleanup hook', name='End Script')
    script_each: bpy.props.BoolProperty(name='Run for Each Actor', description='Actor placeholders also enable per-actor execution automatically')


class NWO_MantiniSquad(bpy.types.PropertyGroup):
    inherit_user: bpy.props.BoolProperty(name='Use User Squad Setup', description='Bonobo User Squad 2 through 7 copy the main character, weapons, vehicle, actor count and start whenever the preview runs. Disable to configure this squad independently')
    marker: bpy.props.StringProperty(name='Marker', description='Exact model marker name; empty uses the object root')
    actor_index: bpy.props.IntProperty(description="One-based actor number within the reference squad; must not exceed that squad's actor count", name='Actor Number', default=1, min=1, max=8)
    follow: bpy.props.BoolProperty(name='Follow Continuously', description='Attach the spawned actor or vehicle to this reference; movement releases following')
    space: bpy.props.EnumProperty(description='Choose world coordinates or coordinates relative to an object, player, preview actor or vehicle. Local XYZ means forward, left, up', name='Coordinates', items=mantini_pose.SPACES, default='WORLD', update=_point_space_changed)
    object_name: bpy.props.StringProperty(name='Reference Object', description='Exact object name in the loaded scenario')
    name: bpy.props.StringProperty(description='Unique squad name used by task targets and relative points. If renamed, update existing task and point references to this name', name='Squad Name')
    character: bpy.props.StringProperty(description='Character tag for this squad. Its biped, animation and equipment resources must be available in the loaded map zone', name='Character')
    weapon: bpy.props.StringProperty(description="Optional primary weapon tag; leave empty to use the character's default loadout", name='Weapon')
    secondary_weapon: bpy.props.StringProperty(description='Optional secondary weapon tag, available in the loaded map zone', name='Secondary Weapon')
    variant: bpy.props.StringProperty(description='Model variant for the preview actor; leave empty for the character default', name='Actor Variant')
    team: bpy.props.EnumProperty(description='AI team for this squad; affects which other actors it treats as allies or enemies', name='Team', items=[(x, x.title(), '') for x in remote_mantini.TEAMS], default='default')
    vehicle: bpy.props.StringProperty(description='Optional vehicle tag. Mantini creates one vehicle per squad; use vehicle-entry tasks to assign seats', name='Vehicle')
    vehicle_variant: bpy.props.StringProperty(description='Vehicle model variant; leave empty for the vehicle default', name='Vehicle Variant')
    count: bpy.props.IntProperty(description='Number of actors in this squad, sharing its start point. One vehicle per squad; the whole preview supports up to 16 actors', name='Actors', default=1, min=1, max=8)
    x: bpy.props.FloatProperty(description='Game X in the selected coordinate frame. For relative points this is forward; world points also use Map Origin XY', name='X')
    y: bpy.props.FloatProperty(description='Game Y in the selected coordinate frame. For relative points this is left; world points also use Map Origin XY', name='Y')
    z: bpy.props.FloatProperty(description='Game Z in the selected coordinate frame; relative Z is up. Use Exact XYZ to preserve zero height instead of projecting onto the floor', name='Z')
    yaw: bpy.props.FloatProperty(description='Yaw in radians in the selected coordinate frame', name='Yaw')
    pitch: bpy.props.FloatProperty(description='Pitch in radians in the selected coordinate frame', name='Pitch')
    roll: bpy.props.FloatProperty(description='Roll in radians around the forward axis; applied at spawn and teleport on supported TagTest builds', name='Roll')
    from_camera: bpy.props.BoolProperty(description='Capture the surface under the game camera when the preview is created, including its height. Aim the game camera at a solid surface first', name='From Game Camera', update=_from_camera_changed)
    auto_spawn: bpy.props.BoolProperty(description='Spawn this squad when a task set references it. Disable to defer creation until a Spawn / Respawn Squad task. Test Squad explicitly spawns the selected squad regardless of this option', name='Spawn at Start', default=True)
    ready: bpy.props.BoolProperty(description="Enable after checking this squad's tags and start for the loaded map. Required before Test Squad or task playback", name='Use This Setup', default=False)
    use_xyz: bpy.props.BoolProperty(name='Use Exact XYZ', description='Keep the specified height, including zero, instead of projecting XY onto the map floor')


class NWO_MantiniTaskPoint(bpy.types.PropertyGroup):
    marker: bpy.props.StringProperty(name='Marker', description='Exact model marker name; empty uses the object root')
    actor_index: bpy.props.IntProperty(description="One-based actor number within the reference squad; must not exceed that squad's actor count", name='Actor Number', default=1, min=1, max=8)
    follow: bpy.props.BoolProperty(name='Follow Continuously', description='Teleporting here attaches the preview to this reference; use Chase Point for continuous AI pursuit')
    space: bpy.props.EnumProperty(description='Choose world coordinates or coordinates relative to an object, player, preview actor or vehicle. Local XYZ means forward, left, up', name='Coordinates', items=mantini_pose.SPACES, default='WORLD', update=_point_space_changed)
    object_name: bpy.props.StringProperty(name='Reference Object', description='Exact object name in the loaded scenario')
    name: bpy.props.StringProperty(description='Unique set/point name referenced by tasks and custom scripts', name='Point Name')
    from_camera: bpy.props.BoolProperty(name='Capture from Game Camera', update=_from_camera_changed,
        description='Capture the camera surface hit when creating the preview, including its height')
    use_scenario: bpy.props.BoolProperty(name='Use Loaded Map Point', default=False, update=_scenario_point_changed,
        description='Use an existing point-set/name in the loaded scenario, including its height and facing')
    x: bpy.props.FloatProperty(description='Game X in the selected coordinate frame. For relative points this is forward; world points also use Map Origin XY', name='X')
    y: bpy.props.FloatProperty(description='Game Y in the selected coordinate frame. For relative points this is left; world points also use Map Origin XY', name='Y')
    z: bpy.props.FloatProperty(description='Game Z in the selected coordinate frame; relative Z is up. Use Exact XYZ to preserve zero height instead of projecting onto the floor', name='Z')
    use_xyz: bpy.props.BoolProperty(name='Use Exact XYZ', description='Keep the specified height, including zero, instead of projecting XY onto the map floor')
    yaw: bpy.props.FloatProperty(description='Yaw in radians in the selected coordinate frame', name='Yaw')
    pitch: bpy.props.FloatProperty(description='Pitch in radians in the selected coordinate frame', name='Pitch')
    roll: bpy.props.FloatProperty(description='Roll in radians around the forward axis; applied at spawn and teleport on supported TagTest builds', name='Roll')
    ready: bpy.props.BoolProperty(name='Use These Coordinates', default=False,
        description='Confirm that this new point has been positioned for the loaded map')


class NWO_MantiniPreset(bpy.types.PropertyGroup):
    name: bpy.props.StringProperty()
    path: bpy.props.StringProperty()
    category: bpy.props.StringProperty(description='Category used to organize saved task sets', )
    legacy: bpy.props.BoolProperty()
    issues: bpy.props.IntProperty()


def _animation_selected(self, context):
    if 0 <= self.animation_index < len(self.animations):
        self.animation = self.animations[self.animation_index].name


class NWO_MantiniName(bpy.types.PropertyGroup):
    name: bpy.props.StringProperty(options={'SKIP_SAVE'})


class NWO_MantiniObjective(bpy.types.PropertyGroup):
    name: bpy.props.StringProperty(options={'SKIP_SAVE'})
    tasks: bpy.props.CollectionProperty(type=NWO_MantiniName, options={'SKIP_SAVE'})


class NWO_MantiniPoint(bpy.types.PropertyGroup):
    marker: bpy.props.StringProperty(name='Marker', description='Exact model marker name; empty uses the object root', options={'SKIP_SAVE'})
    actor_index: bpy.props.IntProperty(description="One-based actor number within the reference squad; must not exceed that squad's actor count", name='Actor Number', default=1, min=1, max=8, options={'SKIP_SAVE'})
    follow: bpy.props.BoolProperty(name='Follow Continuously', description='Attach the placed preview to the object or animated marker until released', options={'SKIP_SAVE'})
    space: bpy.props.EnumProperty(description='Choose world coordinates or coordinates relative to an object, player, preview actor or vehicle. Local XYZ means forward, left, up', name='Coordinates', items=mantini_pose.SPACES, default='WORLD', update=_point_space_changed, options={'SKIP_SAVE'})
    object_name: bpy.props.StringProperty(name='Reference Object', description='Exact object name in the loaded scenario', options={'SKIP_SAVE'})
    roll: bpy.props.FloatProperty(name='Roll', description='Bank around the forward axis in radians; applied at spawn and teleport', options={'SKIP_SAVE'})
    from_camera: bpy.props.BoolProperty(name='From Game Camera', options={'SKIP_SAVE'}, update=_from_camera_changed,
        description='Use the surface hit by the game camera when creating the setup')
    x: bpy.props.FloatProperty(name='X', options={'SKIP_SAVE'},
        description='Game world units; these are not Blender scene coordinates')
    y: bpy.props.FloatProperty(name='Y', options={'SKIP_SAVE'},
        description='Game world units; these are not Blender scene coordinates')
    z: bpy.props.FloatProperty(name='Z', options={'SKIP_SAVE'},
        description='Exact game height; nonzero Z uses the native point bridge')
    use_xyz: bpy.props.BoolProperty(name='Use Exact XYZ', options={'SKIP_SAVE'},
        description='Keep the specified height, including zero, instead of projecting XY onto the map floor')
    yaw: bpy.props.FloatProperty(name='Yaw', options={'SKIP_SAVE'},
        description='Facing angle passed to the Reach Mantini command')
    pitch: bpy.props.FloatProperty(name='Pitch', options={'SKIP_SAVE'},
        description='Pitch angle passed to the Reach Mantini command')


class NWO_MantiniPlaylistEntry(bpy.types.PropertyGroup):
    name: bpy.props.StringProperty()
    path: bpy.props.StringProperty(description='Saved task set file to run. Save editor changes before adding or running it in a playlist', subtype='FILE_PATH')
    repeat: bpy.props.IntProperty(description="Passes for this entry, replacing the task set's saved loop setting", name='Entry Passes', default=1, min=1, max=100000)


class NWO_MantiniProperties(bpy.types.PropertyGroup):
    active_panel: bpy.props.EnumProperty(name='Mantini Panel', items=_PANEL_ITEMS, default='PREVIEW', options={'SKIP_SAVE'})
    auto_map: bpy.props.BoolProperty(name='Follow Loaded Map', default=True,
        description='Detect the map and switch its origin profile automatically, saving outgoing origin edits')
    auto_debug: bpy.props.BoolProperty(name='Live Settings', default=True,
        description='Read camera mode, game speed and debug settings every few seconds while idle; keep unapplied edits')
    loaded_map: bpy.props.StringProperty(options={'SKIP_SAVE'})
    live_map_status: bpy.props.StringProperty(options={'SKIP_SAVE'})
    live_debug_status: bpy.props.StringProperty(options={'SKIP_SAVE'})
    live_filter_status: bpy.props.StringProperty(options={'SKIP_SAVE'})
    live_channel_status: bpy.props.StringProperty(options={'SKIP_SAVE'})
    live_camera_status: bpy.props.StringProperty(options={'SKIP_SAVE'})
    spatial: bpy.props.PointerProperty(type=haloscript_mantini_spatial.NWO_MantiniSpatial)
    performances: bpy.props.PointerProperty(type=haloscript_performances.NWO_PerformanceEditor)
    exchange: bpy.props.PointerProperty(type=haloscript_mantini_exchange.NWO_MantiniExchange)
    mode: bpy.props.EnumProperty(name='Mode', items=(('SIMPLE', 'Simple', ''), ('ADVANCED', 'Advanced', 'Edit and reorder tasks'),
        ('PERFORMANCES', 'Performances', 'Edit scenario performances and preview their cast')), default='SIMPLE')
    action: bpy.props.EnumProperty(description='Choose animation playback or the current task set for the Preview section', name='Action', items=(('ANIMATION', 'Play Animation', ''), ('TASK_SET', 'Play Task Set', '')), default='ANIMATION')
    loop: bpy.props.BoolProperty(description='Repeat playback according to Passes and Loop From Task; Stop / Remove ends playback', name='Loop', default=False)
    repeat_count: bpy.props.IntProperty(name='Passes', min=0, max=100000, default=0,
        description='Number of passes when looping; zero repeats until stopped')
    respawn_each_pass: bpy.props.BoolProperty(name='Respawn Each Pass',
        description='Create fresh preview actors and replay the entire task set on each pass')
    restart_on_death: bpy.props.BoolProperty(name='Restart on Death',
        description='Respawn owned preview actors and restart the set when a preview actor dies')
    playlist: bpy.props.CollectionProperty(type=NWO_MantiniPlaylistEntry)
    playlist_index: bpy.props.IntProperty(min=0)
    playlist_loop: bpy.props.BoolProperty(description='Repeat the entire playlist until stopped', name='Repeat Playlist')
    show_playlist: bpy.props.BoolProperty(description='Expand the saved-set playlist editor', name='Playlist')
    reset_position: bpy.props.BoolProperty(name='Reset Position', default=True, description='Return the actor to the start point between loop passes')
    loop_start: bpy.props.IntProperty(name='Loop From Task', default=1, min=1, max=mantini_tasks.MAX_TASKS,
        description='Tasks before this row run once; following passes start at this row')
    task_points: bpy.props.CollectionProperty(type=NWO_MantiniTaskPoint)
    point_index: bpy.props.IntProperty()
    show_task_points: bpy.props.BoolProperty(description='Expand named task point definitions', name='Task Points')
    show_legacy_details: bpy.props.BoolProperty(description='Show original imported parameters retained for unsupported or converted legacy tasks', name='Original Parameters')
    show_custom_scripts: bpy.props.BoolProperty(description='Expand per-task start/end scripts and Blender Text Editor transfer controls', name='Custom Start / End Scripts')
    script_text: bpy.props.PointerProperty(description='Blender Text datablock to apply to the selected script field', name='Text', type=bpy.types.Text, options={'SKIP_SAVE'})
    script_field: bpy.props.EnumProperty(description='Select which script field Copy to Text Editor and Apply Text to Script operate on', name='Script', items=(('script', 'Custom Task', ''), ('start_script', 'Start', ''), ('end_script', 'End', '')))
    movement_modes: bpy.props.CollectionProperty(type=NWO_MantiniName, options={'SKIP_SAVE'})
    source_scenario: bpy.props.StringProperty(description='Original preset scenario, retained as a reference; this field does not load a map', name='Original Scenario')
    objective_scenario: bpy.props.StringProperty(name='Objective Scenario',
        description='Read objective names from this scenario; load the corresponding map before running')
    objectives: bpy.props.CollectionProperty(type=NWO_MantiniObjective, options={'SKIP_SAVE'})
    objectives_source: bpy.props.StringProperty(options={'SKIP_SAVE'})
    task_description: bpy.props.StringProperty(description='Optional notes saved with this task set', name='Description')
    character_filter: bpy.props.StringProperty(default='[]')
    import_notes: bpy.props.StringProperty(default='[]')
    legacy_map_xml: bpy.props.StringProperty()
    legacy_squads: bpy.props.StringProperty(default='[]')
    squads: bpy.props.CollectionProperty(type=NWO_MantiniSquad)
    squad_names: bpy.props.CollectionProperty(type=NWO_MantiniName)
    squad_index: bpy.props.IntProperty()
    show_squads: bpy.props.BoolProperty(description='Expand additional squad and vehicle definitions', name='Squads and Vehicles')
    vehicle_seats: bpy.props.CollectionProperty(type=NWO_MantiniName)
    seat_vehicle: bpy.props.StringProperty()
    weapon_up: bpy.props.BoolProperty(description='Weapon-ready state for the User Squad when playback begins', name='Weapon Up', default=True)
    main_count: bpy.props.IntProperty(name='User Squad Actors', default=1, min=1, max=8,
        description='Actors receiving User Squad tasks; camera and character debug focus on the first actor. Counts toward the 16-actor preview limit')
    animation_index: bpy.props.IntProperty(default=0, update=_animation_selected)
    tasks: bpy.props.CollectionProperty(type=NWO_MantiniTask)
    task_index: bpy.props.IntProperty(default=0)
    task_name: bpy.props.StringProperty(description='Name used when saving this task set', name='Task Set', default='Untitled')
    category: bpy.props.StringProperty(description='Category used to organize saved task sets', name='Category', default='Custom')
    preset_path: bpy.props.StringProperty()
    preset_project: bpy.props.StringProperty()
    presets: bpy.props.CollectionProperty(type=NWO_MantiniPreset)
    preset_index: bpy.props.IntProperty(default=0)
    catalog_project: bpy.props.StringProperty()
    catalog_message: bpy.props.StringProperty()
    speed: bpy.props.FloatProperty(description='Game simulation speed. Zero pauses; one is normal speed. Apply Speed sends this value to the selected tool', name='Game Speed', default=1.0, min=0, max=10, soft_max=2, update=haloscript_mantini_live.changed('speed'))
    camera: bpy.props.EnumProperty(description='Camera mode to apply in TagTest. Follow Character uses the first User Squad actor; Other Camera is readback only', name='Camera', items=(('FREE_CAMERA', 'Free Cam', ''),
        ('FOLLOW', 'Follow Character', 'Follow the first User Squad actor'), ('PLAYER_CAMERA', 'Player Camera', ''),
        ('OTHER_CAMERA', 'Other Camera', 'Readback only: a cinematic, editor or unrelated target camera is active')),
        default='FREE_CAMERA', update=haloscript_mantini_live.changed('camera'))
    debug_objects: bpy.props.BoolProperty(description='Enable object debugging when applying debug settings to the selected tool', name='Debug Objects', update=haloscript_mantini_live.changed('debug_objects'))
    debug_vectors: bpy.props.BoolProperty(description='Enable unit direction vectors when applying debug settings to the selected tool', name='Unit Vectors', update=haloscript_mantini_live.changed('debug_vectors'))
    debug_bounds: bpy.props.BoolProperty(description='Enable bounding spheres when applying debug settings to the selected tool', name='Bounding Spheres', update=haloscript_mantini_live.changed('debug_bounds'))
    debug_physics: bpy.props.BoolProperty(description='Enable physics models when applying debug settings to the selected tool', name='Physics Model', update=haloscript_mantini_live.changed('debug_physics'))
    debug_collision: bpy.props.BoolProperty(description='Enable collision models when applying debug settings to the selected tool', name='Collision Model', update=haloscript_mantini_live.changed('debug_collision'))
    debug_nodes: bpy.props.BoolProperty(description='Enable render model nodes when applying debug settings to the selected tool', name='Render Model Nodes', update=haloscript_mantini_live.changed('debug_nodes'))
    debug_markers: bpy.props.BoolProperty(description='Enable render model markers when applying debug settings to the selected tool', name='Render Model Markers', update=haloscript_mantini_live.changed('debug_markers'))
    debug_animation: bpy.props.BoolProperty(description='Enable animation diagnostics when applying debug settings to the selected tool', name='Debug Animation', update=haloscript_mantini_live.changed('debug_animation'))
    debug_names: bpy.props.BoolProperty(description='Enable object names when applying debug settings to the selected tool', name='Object Names', update=haloscript_mantini_live.changed('debug_names'))
    debug_player_only: bpy.props.BoolProperty(description='Enable debug filtering to the player when applying debug settings to the selected tool', name='Player Only', update=haloscript_mantini_live.changed('debug_player_only'))
    debug_map_info: bpy.props.BoolProperty(description='Enable map information when applying debug settings to the selected tool', name='Map Info', update=haloscript_mantini_live.changed('debug_map_info'))
    debug_character_only: bpy.props.BoolProperty(description='Enable debug filtering to the first User Squad actor when applying debug settings to the selected tool', name='Preview Character Only', update=haloscript_mantini_live.changed('debug_character_only'))
    animation_debug_enabled: bpy.props.BoolProperty(description='Enable the selected animation debug view in the game', name='Animation Debug View', update=haloscript_mantini_live.changed('animation_debug_enabled'))
    animation_debug_view: bpy.props.EnumProperty(description='Animation channel to inspect after Apply Animation Debug', name='View', items=(('0', 'Standard', ''), ('1', 'Interpolation', ''),
        ('2', 'First Person Primary', ''), ('3', 'First Person Secondary', ''), ('4', 'Ranged Action', '')), update=haloscript_mantini_live.changed('animation_debug_view'))
    blend_screen: bpy.props.StringProperty(description="Blend screen from the character's animation graph; choose one before opening Blend Pad", name='Blend Screen', update=haloscript_mantini_live.changed('blend_screen'))
    blend_horizontal: bpy.props.FloatProperty(description='Horizontal blend input from -1 to 1; Apply Animation Debug sends it to the game', name='Horizontal', min=-1, max=1, update=haloscript_mantini_live.changed('blend_horizontal'))
    blend_vertical: bpy.props.FloatProperty(description='Vertical blend input from -1 to 1; Apply Animation Debug sends it to the game', name='Vertical', min=-1, max=1, update=haloscript_mantini_live.changed('blend_vertical'))
    blend_screens: bpy.props.CollectionProperty(type=NWO_MantiniName, options={'SKIP_SAVE'})
    stances: bpy.props.CollectionProperty(type=NWO_MantiniName, options={'SKIP_SAVE'})
    motion_blur: bpy.props.BoolProperty(description='Enable game motion blur when applying debug settings', name='Motion Blur', default=True, update=haloscript_mantini_live.changed('motion_blur'))
    show_debug: bpy.props.BoolProperty(description='Expand game debug controls', name='Show Debug Panel')
    show_map_setup: bpy.props.BoolProperty(description='Expand User Squad Start Point and Destination controls', name='Map Setup')
    result: bpy.props.StringProperty(options={'SKIP_SAVE'})
    result_session: bpy.props.StringProperty(options={'SKIP_SAVE'})
    initialized: bpy.props.BoolProperty(options={'SKIP_SAVE'})
    character: bpy.props.StringProperty(description='Character tag for this squad. Its biped, animation and equipment resources must be available in the loaded map zone', name='Character', options={'SKIP_SAVE'})
    weapon: bpy.props.StringProperty(name='Weapon', options={'SKIP_SAVE'},
        description='Optional primary weapon tag')
    secondary_weapon: bpy.props.StringProperty(description='Optional secondary weapon tag, available in the loaded map zone', name='Secondary Weapon', options={'SKIP_SAVE'})
    vehicle: bpy.props.StringProperty(description='Optional vehicle tag. Mantini creates one vehicle per squad; use vehicle-entry tasks to assign seats', name='Preview Vehicle', options={'SKIP_SAVE'})
    vehicle_variant: bpy.props.StringProperty(description='Vehicle model variant; leave empty for the vehicle default', name='Vehicle Variant', options={'SKIP_SAVE'})
    variant: bpy.props.StringProperty(description='Model variant for the preview actor; leave empty for the character default', name='Variant', options={'SKIP_SAVE'})
    team: bpy.props.EnumProperty(description='AI team for this squad; affects which other actors it treats as allies or enemies', name='Team', items=[(x, x.title(), '') for x in remote_mantini.TEAMS],
        default='default', options={'SKIP_SAVE'})
    origin: bpy.props.PointerProperty(type=NWO_MantiniPoint, options={'SKIP_SAVE'})
    destination: bpy.props.PointerProperty(type=NWO_MantiniPoint, options={'SKIP_SAVE'})
    animations: bpy.props.CollectionProperty(type=NWO_MantiniName, options={'SKIP_SAVE'})
    ai_actions: bpy.props.CollectionProperty(type=NWO_MantiniName, options={'SKIP_SAVE'})
    variants: bpy.props.CollectionProperty(type=NWO_MantiniName, options={'SKIP_SAVE'})
    animation: bpy.props.StringProperty(description="Animation name from the targeted squad's graph. Refresh character options after changing or exporting tags", name='Animation', options={'SKIP_SAVE'})
    animation_filter: bpy.props.StringProperty(description='Filter the displayed animation names; does not change the selected animation', name='Filter Animations', options={'SKIP_SAVE'})
    show_animation_library: bpy.props.BoolProperty(description='Expand the searchable User Squad animation library', name='Animation Library')
    graph: bpy.props.StringProperty(options={'SKIP_SAVE'})
    loaded_character: bpy.props.StringProperty(options={'SKIP_SAVE'})
    loaded_project: bpy.props.StringProperty(options={'SKIP_SAVE'})


def _project():
    project = utils.get_project()
    if not project or project.game not in remote_mantini.EDITOR_GAMES:
        raise remote_mantini.MantiniError('Select a Halo 2, Halo 3, ODST, Reach, Halo 4 or H2AMP project for Mantini')
    return project


def _props(context):
    props = context.window_manager.nwo_mantini
    if not props.initialized:
        props.origin.from_camera = True
        props.destination.x = 3
        props.initialized = True
    names = ('User Squad', *(s.name for s in props.squads))
    if tuple(props.squad_names.keys()) != names:
        props.squad_names.clear()
        for name in names: props.squad_names.add().name = name
    if not props.ai_actions:
        for name in mantini_tasks.AI_ACTIONS: props.ai_actions.add().name = name
    if not props.movement_modes:
        for name in mantini_tasks.MOVEMENT_MODES: props.movement_modes.add().name = name
    return props


def refresh(context):
    project = _project()
    props = _props(context)
    # Invalidate first: an unsuccessful refresh must not leave usable old options.
    props.loaded_project = ''
    props.loaded_character = ''
    props.graph = ''
    props.animations.clear()
    props.variants.clear()
    props.blend_screens.clear()
    props.stances.clear()
    info = remote_mantini.read_character(Path(project.project_path) / 'tags', props.character, game=project.game)
    props.character = info.character
    props.graph = info.graph
    for name in info.animations:
        props.animations.add().name = name
    for name in info.variants:
        props.variants.add().name = name
    for name in info.blend_screens: props.blend_screens.add().name = name
    for name in info.stances: props.stances.add().name = name
    if props.animation not in info.animations:
        props.animation = info.animations[0] if info.animations else ''
    props.animation_index = info.animations.index(props.animation) if props.animation in info.animations else 0
    if props.variant not in info.variants:
        props.variant = ''
    props.loaded_character = info.character
    props.loaded_project = str(Path(project.project_path).resolve()).casefold()
    return info


def _options_match(context, session):
    props = _props(context)
    return (props.loaded_project == str(Path(session.project_path).resolve()).casefold()
            and props.loaded_character == props.character and bool(props.loaded_character))


def start(context, session, action):
    project = _project()
    try:
        _validate_session(project, session)
    except ValueError as exc:
        raise remote_mantini.MantiniError(str(exc)) from exc
    props = _props(context)
    if action == 'CREATE':
        # Read the current tags before allocating any in-game resources.
        refresh(context)
        spec = _spec(props)
        return remote_mantini.start(session, action, spec=spec)
    if action == 'PLAY':
        if not _options_match(context, session):
            raise remote_mantini.MantiniError('Refresh character options before playing')
        # Re-read the graph so exported/removed animations cannot use stale options.
        animation = props.animation
        info = refresh(context)
        if animation not in info.animations:
            raise remote_mantini.MantiniError('The selected animation is no longer in the character graph')
        return remote_mantini.start(session, action, character=info.character,
            graph=info.graph, animation=animation)
    return remote_mantini.start(session, action)


def _spec(props, *, preview_squad=''):
    def point(p):
        return remote_mantini.Point(p.x, p.y, p.yaw, p.pitch, p.from_camera, z=p.z, use_xyz=p.use_xyz, roll=p.roll, space=p.space, object_name=p.object_name, marker=p.marker, actor_index=p.actor_index, follow=p.follow)
    spec = remote_mantini.PreviewSpec(props.character, props.weapon, props.variant, props.team,
                                     point(props.origin), point(props.destination), vehicle=props.vehicle,
                                     vehicle_variant=props.vehicle_variant, secondary_weapon=props.secondary_weapon,
                                     origin_offset=haloscript_mantini_spatial.offset(bpy.context), count=props.main_count)
    definitions = tuple(mantini_tasks.Squad(**{f.name:getattr(s,f.name) for f in fields(mantini_tasks.Squad)}).bind(spec) for s in props.squads)
    tasks = (mantini_tasks.Task('SPAWN_SQUAD', target=preview_squad),) if preview_squad else ()
    needed = mantini_tasks.referenced_squads(mantini_tasks.TaskSet('Preview', '', tasks, squads=definitions), (spec.origin, spec.destination))
    for name in needed:
        if not any(s.name == name and s.ready for s in definitions): raise ValueError(f'Configure referenced squad: {name}')
    # Test Squad is an explicit spawn request, even when its playlist definition
    # normally waits for a Spawn Squad task. Do not change that saved option.
    return replace(spec, squads=tuple(replace(s.spec(), auto_spawn=True) if preview_squad else s.spec()
                                     for s in definitions if s.name in needed))


def _task(row):
    return mantini_tasks.Task(**{field.name: getattr(row, field.name) for field in fields(mantini_tasks.Task)})


def _set_task(row, task):
    for key in (field.name for field in fields(mantini_tasks.Task)):
        setattr(row, key, getattr(task, key))


def _task_set(props):
    return mantini_tasks.TaskSet(props.task_name, props.category, tuple(_task(t) for t in props.tasks),
        props.loop, props.reset_position, loop_start=props.loop_start - 1,
        points=tuple(mantini_tasks.NamedPoint(**{f.name: getattr(p, f.name) for f in fields(mantini_tasks.NamedPoint)}) for p in props.task_points),
        scenario=props.source_scenario, objective_scenario=props.objective_scenario, description=props.task_description,
        repeat_count=props.repeat_count, respawn_each_pass=props.respawn_each_pass, restart_on_death=props.restart_on_death,
        main_count=props.main_count,
        character_filter=tuple(json.loads(props.character_filter)), import_notes=tuple(json.loads(props.import_notes)),
        legacy_map_xml=props.legacy_map_xml, legacy_squads=tuple(json.loads(props.legacy_squads)),
        squads=tuple(mantini_tasks.Squad(**{f.name: getattr(s, f.name) for f in fields(mantini_tasks.Squad)}) for s in props.squads))


def _load_task_set(props, item, project):
    props.tasks.clear()
    for task in item.tasks:
        _set_task(props.tasks.add(), task)
    props.task_name, props.category = item.name, item.category
    props.loop, props.reset_position = item.loop, item.reset_position
    props.repeat_count, props.respawn_each_pass, props.restart_on_death = item.repeat_count, item.respawn_each_pass, item.restart_on_death
    props.main_count = item.main_count
    props.preset_path, props.preset_project = item.source, project
    props.task_index = 0
    props.action = 'TASK_SET'
    props.loop_start = item.loop_start + 1
    props.task_points.clear()
    for point in item.points:
        row = props.task_points.add()
        for field in fields(mantini_tasks.NamedPoint):
            setattr(row, field.name, getattr(point, field.name))
    props.point_index = 0
    props.source_scenario, props.task_description = item.scenario, item.description
    props.objective_scenario = item.objective_scenario
    props.objectives.clear()
    props.objectives_source = ''
    props.character_filter, props.import_notes = json.dumps(item.character_filter), json.dumps(item.import_notes)
    props.legacy_map_xml, props.legacy_squads = item.legacy_map_xml, json.dumps(item.legacy_squads)
    props.squads.clear()
    for squad in item.squads:
        row = props.squads.add()
        for field in fields(mantini_tasks.Squad): setattr(row, field.name, getattr(squad, field.name))
    props.squad_index = 0


def _can_save(props):
    try:
        project = str(Path(_project().project_path).resolve())
        path = Path(props.preset_path).resolve()
        return (props.preset_project == project and path.parent == mantini_tasks.preset_directory(project)
                and path.suffix == '.json' and path.is_file())
    except (OSError, ValueError, RuntimeError):
        return False


def busy(pid):
    return haloscript_mantini_live.busy(pid) or haloscript_mantini_spatial.busy(pid) or pid in _pending or pid in _jobs and not _jobs[pid].done


def track(context, session, future):
    props = _props(context)
    props.result, props.result_session = 'Waiting for the tool…', str(session.pid)
    _pending[session.pid] = session, future
    return {'FINISHED'}


def _validate_session(project, session):
    if Path(session.project_path).resolve() != Path(project.project_path).resolve():
        raise ValueError('The selected tool belongs to another project')
    if session.protocol.game != project.game:
        raise ValueError('The selected tool belongs to another game')
    if session.protocol.game not in remote_mantini.SUPPORTED_GAMES:
        raise ValueError('Live Mantini preview currently requires Reach; the task and preset editors are available for this game')
    if session.info().state != 'connected':
        raise ValueError('Connect a tool first')


def _session(context):
    from . import haloscript
    project = _project()
    session = haloscript._selected(context)
    _validate_session(project, session)
    return session


def _tick():
    context = bpy.context
    if not hasattr(context.window_manager, 'nwo_mantini'):
        return .1
    props = _props(context)
    try: haloscript_mantini_spatial.sync(context)
    except (OSError, ValueError, RuntimeError) as exc: props.spatial.status = str(exc)
    try:
        selected = _session(context)
    except (OSError, ValueError, RuntimeError):
        selected = None
    live_redraw = haloscript_mantini_live.tick(context, selected)
    capture_redraw = haloscript_mantini_spatial.tick(context, selected)
    needs_redraw = bool(_jobs or _pending) or capture_redraw or live_redraw
    for pid, job in tuple(_jobs.items()):
        if selected is not job.session and not job.done:
            try:
                _pending[pid] = job.session, job.stop()
            except Exception:
                job.done = True
            job.status = 'Task set stopped because the selected tool or project changed'
        job.pump()
        if selected is job.session:
            props.result, props.result_session = job.status, str(pid)
        if job.done:
            _jobs.pop(pid, None)
    for pid, (session, future) in tuple(_pending.items()):
        if future.done():
            try:
                result = future.result()
                text = result if isinstance(result, str) else 'Completed'
            except Exception as exc:
                text = str(exc)
            if selected is session:
                props.result, props.result_session = text, str(pid)
            _pending.pop(pid, None)
    needs_redraw = _tick_tracking(context, selected, props) or needs_redraw
    if needs_redraw:
        for window in context.window_manager.windows:
            if window.screen:
                for area in window.screen.areas:
                    if area.type == 'VIEW_3D':
                        area.tag_redraw()
    return .1


def _tick_tracking(context, selected, props):
    """One bounded queued update per session; no network waits on Blender's UI."""
    redraw = False
    for pid, (session, rig, scene, future) in tuple(_tracking.items()):
        if session is not selected or scene != context.scene:
            future.cancel()
            try: remote_mantini.start(session, 'STOP_TRACKING', expected_rig=rig, timeout=5)
            except (ValueError, RuntimeError, OSError): pass
            _tracking.pop(pid, None)
            continue
        if not future.done(): continue
        try:
            future.result()
            notices = '; '.join(dict.fromkeys(m.recovery_notice for m in (rig, *rig.children) if m.recovery_notice))
            if notices and props.result != notices:
                props.result, props.result_session = notices, str(pid)
                redraw = True
        except Exception as exc:
            props.result, props.result_session = str(exc), str(pid)
            redraw = True
        _tracking.pop(pid, None)
    rig = remote_mantini.live_rig(selected) if selected else None
    if rig and selected.pid not in _tracking:
        try:
            future = remote_mantini.start(selected, 'LIVE', expected_rig=rig, timeout=5)
            _tracking[selected.pid] = selected, rig, context.scene, future
        except (ValueError, RuntimeError, OSError) as exc:
            props.result, props.result_session = str(exc), str(selected.pid)
            redraw = True
    return redraw


@bpy.app.handlers.persistent
def _load_pre(_):
    clear()


def clear():
    haloscript_mantini_markers.clear()
    haloscript_mantini_live.clear()
    haloscript_mantini_spatial.clear()
    from ..mantini import mantini_performances
    mantini_performances.clear()
    for job in tuple(_jobs.values()):
        try:
            job.stop()
        except Exception:
            job.future.cancel()
    _jobs.clear()
    _pending.clear()
    for session, rig, scene, future in tuple(_tracking.values()):
        future.cancel()
        try: remote_mantini.start(session, 'STOP_TRACKING', expected_rig=rig, timeout=5)
        except (ValueError, RuntimeError, OSError): pass
    _tracking.clear()


def register_runtime():
    bpy.app.timers.register(_tick, first_interval=.1, persistent=True)
    bpy.app.handlers.load_pre.append(_load_pre)


def unregister_runtime():
    if bpy.app.timers.is_registered(_tick):
        bpy.app.timers.unregister(_tick)
    if _load_pre in bpy.app.handlers.load_pre:
        bpy.app.handlers.load_pre.remove(_load_pre)
    clear()


class NWO_OT_MantiniRun(bpy.types.Operator):
    bl_idname = 'nwo.mantini_run'
    description = classmethod(mantini_help.operator_description)
    bl_label = 'Run Tasks'
    bl_options = {'INTERNAL'}

    source: bpy.props.EnumProperty(items=(('CURRENT', 'Current Mode', ''), ('ANIMATION', 'Animation', ''),
        ('TASKS', 'Task Set', '')), default='CURRENT', options={'HIDDEN', 'SKIP_SAVE'})

    def execute(self, context):
        try:
            from . import haloscript
            session = _session(context)
            if haloscript._busy(session.pid):
                raise ValueError('Stop the current operation before running another task set')
            props = _props(context)
            animation = props.animation
            info = refresh(context)
            task_set = _task_set(props)
            if self.source == 'ANIMATION' or self.source == 'CURRENT' and props.mode == 'SIMPLE' and props.action == 'ANIMATION':
                task_set = mantini_tasks.TaskSet('Play Animation', 'Animation',
                    (mantini_tasks.Task('ANIMATION', animation=animation),), props.loop, props.reset_position,
                    repeat_count=props.repeat_count, respawn_each_pass=props.respawn_each_pass, restart_on_death=props.restart_on_death,
                    main_count=props.main_count)
            job = mantini_tasks.Job(session, _spec(props), info, task_set, weapon_up=props.weapon_up)
            _jobs[session.pid] = job
            props.result, props.result_session = job.status, str(session.pid)
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_MantiniPlaylist(bpy.types.Operator):
    bl_idname = 'nwo.mantini_playlist'
    description = classmethod(mantini_help.operator_description)
    bl_label = 'Mantini Playlist'
    bl_options = {'INTERNAL'}
    action: bpy.props.EnumProperty(items=[(key, key.title(), '') for key in ('ADD', 'DELETE', 'UP', 'DOWN', 'RUN', 'SAVE', 'LOAD')])
    filepath: bpy.props.StringProperty(description='File to load or save for this operation', subtype='FILE_PATH')
    filter_glob: bpy.props.StringProperty(default='*.json', options={'HIDDEN'})
    check_existing: bpy.props.BoolProperty(default=True, options={'HIDDEN'})
    project_path: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    def invoke(self, context, event):
        if self.action not in {'SAVE', 'LOAD'}: return self.execute(context)
        try:
            self.project_path = str(Path(_project().project_path).resolve())
            self.filepath = str(Path(self.project_path) / 'user/all/mantini/foundry/playlists/playlist.json')
            context.window_manager.fileselect_add(self)
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'RUNNING_MODAL'}

    def execute(self, context):
        from ..mantini import mantini_playlist
        from . import haloscript
        try:
            props = _props(context)
            project = str(Path(_project().project_path).resolve())
            if self.project_path and self.project_path != project: raise ValueError('Project changed; reopen the playlist picker')
            index = props.playlist_index
            if self.action == 'ADD':
                if not props.preset_path: raise ValueError('Load or save a task set before adding it to the playlist')
                if len(props.playlist) >= mantini_playlist.MAX_ENTRIES: raise ValueError('Playlist is full')
                item = mantini_tasks.read(props.preset_path)
                row = props.playlist.add()
                row.path, row.name = props.preset_path, item.name
                props.playlist_index = len(props.playlist) - 1
            elif self.action in {'DELETE', 'UP', 'DOWN'}:
                if not 0 <= index < len(props.playlist): raise ValueError('Select a playlist entry')
                if self.action == 'DELETE':
                    props.playlist.remove(index)
                    props.playlist_index = max(0, min(index, len(props.playlist) - 1))
                else:
                    target = index + (1 if self.action == 'DOWN' else -1)
                    if 0 <= target < len(props.playlist):
                        props.playlist.move(index, target)
                        props.playlist_index = target
            elif self.action == 'LOAD':
                entries = mantini_playlist.read(self.filepath, project)
                props.playlist.clear()
                for entry in entries:
                    row = props.playlist.add()
                    row.name, row.path, row.repeat = Path(entry.path).stem, entry.path, entry.repeat
                props.playlist_index = 0
            else:
                entries = tuple(mantini_playlist.Entry(row.path, row.repeat) for row in props.playlist)
                if self.action == 'SAVE': mantini_playlist.save(self.filepath, project, entries)
                else:
                    session = _session(context)
                    if haloscript._busy(session.pid): raise ValueError('Stop the current operation before starting the playlist')
                    info = refresh(context)
                    job = mantini_playlist.Job(session, _spec(props), info, entries, loop=props.playlist_loop, weapon_up=props.weapon_up)
                    _jobs[session.pid] = job
                    props.result, props.result_session = job.status, str(session.pid)
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_MantiniQueueAnimation(bpy.types.Operator):
    bl_idname = 'nwo.mantini_queue_animation'
    description = classmethod(mantini_help.operator_description)
    bl_label = 'Edit Animation Set'
    bl_options = {'INTERNAL'}
    action: bpy.props.EnumProperty(items=(('ADD', 'Add Animation', ''), ('LOOP', 'Add Looping Animation', ''), ('NEW', 'New Animation Set', '')))

    def execute(self, context):
        try:
            props = _props(context)
            if self.action == 'NEW':
                _load_task_set(props, mantini_tasks.TaskSet('Animation Set', 'Animations', (), main_count=props.main_count), str(Path(_project().project_path).resolve()))
            else:
                if props.animation not in props.animations: raise ValueError('Read Character Options and select an animation')
                if len(props.tasks) >= mantini_tasks.MAX_TASKS: raise ValueError('Task set is full')
                _set_task(props.tasks.add(), mantini_tasks.Task('ANIMATION_LOOP' if self.action == 'LOOP' else 'ANIMATION',
                                                              animation=props.animation, graph=props.graph))
                props.task_index = len(props.tasks) - 1
            props.mode, props.action, props.show_animation_library = 'ADVANCED', 'TASK_SET', True
            props.active_panel = 'TASKS'
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_UL_MantiniAnimations(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        layout.label(text=item.name, icon='ACTION')

    def filter_items(self, context, data, propname):
        terms = data.animation_filter.casefold().split()
        return ([self.bitflag_filter_item if all(term in item.name.casefold() for term in terms) else 0
                 for item in getattr(data, propname)], [])


def animation_library(layout, props):
    layout.prop(props, 'animation_filter', text='Filter')
    layout.template_list('NWO_UL_MantiniAnimations', 'mantini_animation_library', props, 'animations', props, 'animation_index', rows=6)
    layout.prop_search(props, 'animation', props, 'animations')
    row = layout.row(align=True)
    row.operator('nwo.mantini_queue_animation', text='Add to Set').action = 'ADD'
    row.operator('nwo.mantini_queue_animation', text='Add Loop').action = 'LOOP'
    layout.operator('nwo.mantini_queue_animation', text='New Animation Set').action = 'NEW'


class NWO_OT_MantiniStop(bpy.types.Operator):
    bl_idname = 'nwo.mantini_stop'
    description = classmethod(mantini_help.operator_description)
    bl_label = 'Stop / Remove'
    bl_description = 'Stop playback and remove all Mantini preview actors and vehicles'
    bl_options = {'INTERNAL'}

    def execute(self, context):
        try:
            session = _session(context)
            job = _jobs.pop(session.pid, None)
            if haloscript_mantini_live.busy(session.pid):
                haloscript_mantini_live.close_pad(cancel=True)
            future = job.stop() if job else remote_mantini.start(session, 'STOP')
            return track(context, session, future)
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


class NWO_OT_MantiniControl(bpy.types.Operator):
    bl_idname = 'nwo.mantini_control'
    description = classmethod(mantini_help.operator_description)
    bl_label = 'Mantini Control'
    bl_options = {'INTERNAL'}
    action: bpy.props.EnumProperty(items=[(k, k.replace('_', ' ').title(), '') for k in
        ('SPEED', 'PAUSE', 'RESUME', 'CAMERA', 'DEBUG', 'ANIMATION_DEBUG', 'RESET_MAP', 'WEAPON_UP', 'STOP_MOVEMENT')])
    captured_pid: bpy.props.IntProperty(options={'HIDDEN', 'SKIP_SAVE'})

    def invoke(self, context, event):
        if self.action == 'RESET_MAP':
            try:
                self.captured_pid = _session(context).pid
            except (OSError, ValueError) as exc:
                self.report({'ERROR'}, str(exc))
                return {'CANCELLED'}
            return context.window_manager.invoke_confirm(self, event)
        return self.execute(context)

    def execute(self, context):
        try:
            session = _session(context)
            if self.captured_pid and self.captured_pid != session.pid:
                raise ValueError('The selected tool changed; choose Reset Map again')
            if session.pid in _pending:
                raise ValueError('Wait for the current control to finish')
            if haloscript_mantini_live.busy(session.pid):
                raise ValueError('Close the blend pad first')
            props = _props(context)
            if self.action == 'RESET_MAP':
                job = _jobs.pop(session.pid, None)
                if job:
                    job.stop()
            if self.action == 'STOP_MOVEMENT':
                job = _jobs.pop(session.pid, None)
                future = job.stop(remove=False) if job else remote_mantini.start(session, 'CANCEL_MOVEMENT')
            elif self.action == 'CAMERA':
                if props.camera == 'OTHER_CAMERA': raise ValueError('Choose Free Cam, Follow Character or Player Camera to apply')
                future = (remote_mantini.start(session, 'FOLLOW') if props.camera == 'FOLLOW'
                          else remote_mantini.control(session, props.camera))
            elif self.action == 'WEAPON_UP':
                future = remote_mantini.start(session, 'WEAPON_UP', weapon_up=props.weapon_up)
            elif self.action in {'PAUSE', 'RESUME', 'SPEED'}:
                speed = 0 if self.action == 'PAUSE' else (props.speed or 1.0)
                if self.action == 'SPEED':
                    speed = props.speed
                future = remote_mantini.control(session, 'SPEED', speed=speed)
            elif self.action == 'DEBUG':
                flags = {k: getattr(props, 'debug_' + k) for k in remote_mantini.DEBUG_FLAGS}
                flags['motion_blur'] = props.motion_blur
                future = remote_mantini.control(session, 'DEBUG', flags=flags, preview_only=props.debug_character_only)
            elif self.action == 'ANIMATION_DEBUG':
                future = remote_mantini.control(session, 'ANIMATION_DEBUG', animation_debug=dict(
                    enabled=props.animation_debug_enabled, view=int(props.animation_debug_view), blend=props.blend_screen,
                    horizontal=props.blend_horizontal, vertical=props.blend_vertical))
            else:
                future = remote_mantini.control(session, self.action)
            live = haloscript_mantini_live
            if self.action in {'PAUSE', 'RESUME', 'SPEED'}:
                live.submitted(session, future, props, ('speed',), {'speed': speed})
            elif self.action == 'DEBUG':
                live.submitted(session, future, props, mantini_live.DEBUG_FIELDS)
            elif self.action == 'ANIMATION_DEBUG':
                live.submitted(session, future, props, mantini_live.ANIMATION_FIELDS)
            elif self.action == 'CAMERA':
                live.submitted(session, future, props, ('camera',))
            elif self.action == 'RESET_MAP':
                live.invalidate_map(context)
            return track(context, session, future)
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


class NWO_OT_MantiniEditTask(bpy.types.Operator):
    bl_idname = 'nwo.mantini_edit_task'
    description = classmethod(mantini_help.operator_description)
    bl_label = 'Edit Task List'
    bl_options = {'INTERNAL'}
    action: bpy.props.EnumProperty(items=[(k, k.title(), '') for k in ('ADD', 'INSERT', 'COPY', 'DELETE', 'UP', 'DOWN')])

    def execute(self, context):
        props = _props(context)
        count = len(props.tasks)
        index = min(max(0, props.task_index), max(0, count - 1))
        boundary = props.loop_start - 1
        if self.action in {'ADD', 'INSERT', 'COPY'}:
            if count >= mantini_tasks.MAX_TASKS:
                self.report({'ERROR'}, 'Task list is full')
                return {'CANCELLED'}
            value = _task(props.tasks[index]) if count and self.action == 'COPY' else mantini_tasks.Task()
            _set_task(props.tasks.add(), value)
            target = count if self.action == 'ADD' else index + (self.action == 'COPY')
            props.tasks.move(count, target)
            props.task_index = target
            if target <= boundary and count:
                boundary += 1
        elif count and self.action == 'DELETE':
            props.tasks.remove(index)
            props.task_index = min(index, max(0, count - 2))
            if index < boundary:
                boundary -= 1
        elif count:
            target = min(max(0, index + (-1 if self.action == 'UP' else 1)), count - 1)
            props.tasks.move(index, target)
            props.task_index = target
            if boundary == index:
                boundary = target
            elif target <= boundary < index:
                boundary += 1
            elif index < boundary <= target:
                boundary -= 1
        props.loop_start = min(max(1, boundary + 1), max(1, len(props.tasks)))
        return {'FINISHED'}


class NWO_OT_MantiniScriptText(bpy.types.Operator):
    bl_idname = 'nwo.mantini_script_text'
    description = classmethod(mantini_help.operator_description)
    bl_label = 'Mantini Script Text'
    bl_options = {'INTERNAL', 'UNDO'}
    action: bpy.props.EnumProperty(items=(('TO_TEXT', 'Copy to Text Editor', ''), ('FROM_TEXT', 'Apply Text to Script', ''),
        ('EQUIPMENT', 'Use Reach Targeted Deployment', 'Deploy a new Reach equipment object at the point; no Halo 3 throw arc')))

    def execute(self, context):
        try:
            from . import haloscript
            from ..mantini import mantini_scripts, mantini_legacy
            props = _props(context)
            session = haloscript._selected(context)
            if session and haloscript._busy(session.pid): raise ValueError('Stop playback before changing scripts')
            if not 0 <= props.task_index < len(props.tasks): raise ValueError('Select a task')
            row = props.tasks[props.task_index]
            if self.action == 'EQUIPMENT':
                original = mantini_legacy.xml_root(row.legacy_xml.encode('utf-8'))
                command = original.findtext('ScriptCommand', '').replace('%ai_object%', '%ai%').strip()
                if command != '(vs_equipment %ai% TRUE %point:choice1%)': raise ValueError('Select the original Throw Equipment task')
                args = {r.get('index'): r.text or '' for r in original.findall('Choice')}
                converted = mantini_tasks.Task('EQUIPMENT_TARGET', point=mantini_legacy._reference(args['0'], args['1']),
                    target=row.target, wait=True, timeout_ticks=row.timeout_ticks, legacy_xml=row.legacy_xml,
                    start_script=row.start_script, end_script=row.end_script)
                converted = mantini_legacy._resolve_points([converted], _task_set(props).points, old=True)[0]
                _set_task(row, converted)
                self.report({'INFO'}, 'Replaced throw with targeted Reach deployment; use deployable equipment such as Drop Shield')
            elif self.action == 'TO_TEXT':
                text = bpy.data.texts.new(f'Mantini {props.task_index + 1} {props.script_field}')
                text.write(getattr(row, props.script_field))
                text.use_fake_user = True
                props.script_text = text
                for area in context.screen.areas if context.screen else ():
                    if area.type == 'TEXT_EDITOR': area.spaces.active.text = text
                self.report({'INFO'}, f'Edit {text.name} in Blender’s Text Editor, then Apply Text to Script')
            else:
                if props.script_text is None: raise ValueError('Choose a Blender text')
                value = props.script_text.as_string()
                mantini_scripts.references(value)
                setattr(row, props.script_field, value)
                if props.script_field == 'script': row.kind = 'SCRIPT'
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_MantiniEditPoint(bpy.types.Operator):
    bl_idname = 'nwo.mantini_edit_point'
    description = classmethod(mantini_help.operator_description)
    bl_label = 'Edit Task Points'
    bl_options = {'INTERNAL'}
    action: bpy.props.EnumProperty(items=(('ADD', 'Add', ''), ('DELETE', 'Delete', ''),
        ('MISSING', 'Add Missing Points', 'Add placeholders for referenced points; set their coordinates before playback')))

    def execute(self, context):
        props = _props(context)
        if self.action == 'DELETE':
            if 0 <= props.point_index < len(props.task_points):
                props.task_points.remove(props.point_index)
                props.point_index = max(0, min(props.point_index, len(props.task_points) - 1))
            return {'FINISHED'}
        names = {p.name for p in props.task_points}
        if self.action == 'MISSING':
            missing = sorted({n for t in props.tasks for n in mantini_tasks.point_references(_task(t)) if n} - names)
        else:
            number = 1
            while f'custom/point{number}' in names: number += 1
            missing = [f'custom/point{number}']
        if len(props.task_points) + len(missing) > 512:
            self.report({'ERROR'}, 'Task set supports at most 512 points')
            return {'CANCELLED'}
        for name in missing:
            props.task_points.add().name = name
        props.point_index = max(0, len(props.task_points) - len(missing))
        if missing:
            self.report({'INFO'}, 'Set the added point coordinates for the loaded map before running')
        return {'FINISHED'}


class NWO_OT_MantiniLibraryImport(bpy.types.Operator):
    bl_idname = 'nwo.mantini_library_import'
    description = classmethod(mantini_help.operator_description)
    bl_label = 'Import Mantini Library'
    bl_options = {'INTERNAL', 'UNDO'}
    kind: bpy.props.EnumProperty(items=(('POINTS', 'Point Set', ''), ('SQUADS', 'Squads', '')))
    filepath: bpy.props.StringProperty(description='File to load or save for this operation', subtype='FILE_PATH')
    filter_glob: bpy.props.StringProperty(default='*.json;*.xml', options={'HIDDEN'})
    project_path: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    replace_existing: bpy.props.BoolProperty(description='Replace definitions with matching names; leave off to preserve existing editor entries', name='Replace Matching Names', default=False)

    def invoke(self, context, event):
        self.project_path = str(Path(_project().project_path).resolve())
        folder = 'point_sets' if self.kind == 'POINTS' else 'squads'
        self.filepath = str(Path(self.project_path) / 'user/all/mantini' / folder) + '\\'
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        from ..mantini import mantini_library
        try:
            project = str(Path(_project().project_path).resolve())
            if self.project_path and self.project_path != project: raise ValueError('Project changed; reopen the picker')
            definitions = mantini_library.read(self.filepath, self.kind)
            props = _props(context)
            collection = props.task_points if self.kind == 'POINTS' else props.squads
            additions = sum(collection.get(row.name) is None for row in definitions)
            if len(collection) + additions > (512 if self.kind == 'POINTS' else 128): raise ValueError('Library exceeds the editor limit')
            imported = 0
            for definition in definitions:
                row = collection.get(definition.name)
                if row is not None and not self.replace_existing: continue
                if row is None: row = collection.add()
                for field in fields(definition): setattr(row, field.name, getattr(definition, field.name))
                imported += 1
            self.report({'INFO'}, f'Imported {imported} definitions')
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_MantiniLibraryExport(bpy.types.Operator):
    bl_idname = 'nwo.mantini_library_export'
    description = classmethod(mantini_help.operator_description)
    bl_label = 'Save Mantini Library'
    bl_options = {'INTERNAL'}
    kind: bpy.props.EnumProperty(items=(('POINTS', 'Point Set', ''), ('SQUADS', 'Squads', '')))
    filepath: bpy.props.StringProperty(description='File to load or save for this operation', subtype='FILE_PATH')
    filter_glob: bpy.props.StringProperty(default='*.json', options={'HIDDEN'})
    check_existing: bpy.props.BoolProperty(default=True, options={'HIDDEN'})
    project_path: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    def invoke(self, context, event):
        from ..mantini import mantini_library
        try:
            self.project_path = str(Path(_project().project_path).resolve())
            item = _task_set(_props(context))
            rows = item.points if self.kind == 'POINTS' else item.squads
            mantini_library.validate(rows, self.kind)
            self.filepath = str(mantini_library.directory(self.project_path, self.kind) / 'library.json')
            context.window_manager.fileselect_add(self)
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'RUNNING_MODAL'}

    def execute(self, context):
        from ..mantini import mantini_library
        try:
            project = str(Path(_project().project_path).resolve())
            if self.project_path and self.project_path != project: raise ValueError('Project changed; reopen the picker')
            item = _task_set(_props(context))
            mantini_library.save(self.filepath, self.kind, item.points if self.kind == 'POINTS' else item.squads)
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_MantiniReadPoints(bpy.types.Operator):
    bl_idname = 'nwo.mantini_read_points'
    bl_label = 'Read Map Points'
    bl_description = 'Add existing scenario point references, preserving their height and facing'
    bl_options = {'INTERNAL', 'UNDO'}

    def execute(self, context):
        try:
            props = _props(context)
            project = _project()
            points = remote_mantini.read_points(Path(project.project_path) / 'tags', props.objective_scenario, game=project.game)
            missing = [point for point in points if props.task_points.get(point.name) is None]
            if len(props.task_points) + len(missing) > 512: raise ValueError('Task set supports at most 512 points')
            for point in missing:
                row = props.task_points.add()
                for field in fields(point): setattr(row, field.name, getattr(point, field.name))
            self.report({'INFO'}, f'Added {len(missing)} map points; existing point settings were preserved')
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_MantiniEditSquad(bpy.types.Operator):
    bl_idname = 'nwo.mantini_edit_squad'
    description = classmethod(mantini_help.operator_description)
    bl_label = 'Edit Squads'
    bl_options = {'INTERNAL'}
    action: bpy.props.EnumProperty(items=(('ADD', 'Add', ''), ('DELETE', 'Delete', ''),
        ('MISSING', 'Add Missing Squads', ''), ('COPY_PREVIEW', 'Use Preview Character', 'Copy the main character and weapons into this squad')))

    def execute(self, context):
        props = _props(context)
        if self.action == 'DELETE':
            if 0 <= props.squad_index < len(props.squads):
                props.squads.remove(props.squad_index)
                props.squad_index = max(0, min(props.squad_index, len(props.squads) - 1))
        elif self.action == 'COPY_PREVIEW':
            if 0 <= props.squad_index < len(props.squads):
                row = props.squads[props.squad_index]
                for key in ('character', 'weapon', 'secondary_weapon', 'variant'): setattr(row, key, getattr(props, key))
        else:
            names = {'User Squad', *(s.name for s in props.squads)}
            if self.action == 'MISSING':
                missing = sorted(mantini_tasks.referenced_squads(_task_set(props)) - names)
            else:
                number = 2
                while f'User Squad {number}' in names: number += 1
                missing = [f'User Squad {number}']
            if len(props.squads) + len(missing) > 128:
                self.report({'ERROR'}, 'Task set supports at most 128 squad definitions')
                return {'CANCELLED'}
            for name in missing:
                row = props.squads.add()
                row.name = name
                row.inherit_user = row.ready = name in mantini_tasks.USER_SQUAD_COPIES
            props.squad_index = max(0, len(props.squads) - len(missing))
        return {'FINISHED'}


def _seat_vehicle(props, task):
    name = task.vehicle if task.kind in mantini_tasks.VEHICLE_ACTOR_TASKS else task.target
    if name == 'User Squad': return props.vehicle
    return next((props.vehicle if s.inherit_user else s.vehicle for s in props.squads if s.name == name), '')


class NWO_OT_MantiniReadSeats(bpy.types.Operator):
    bl_idname = 'nwo.mantini_read_seats'
    description = classmethod(mantini_help.operator_description)
    bl_label = 'Read Vehicle Seats'
    bl_options = {'INTERNAL'}

    def execute(self, context):
        try:
            props = _props(context)
            task = props.tasks[props.task_index]
            vehicle = _seat_vehicle(props, task)
            project = _project()
            seats = remote_mantini.read_vehicle_seats(Path(project.project_path) / 'tags', vehicle, game=project.game)
            props.vehicle_seats.clear()
            for seat in seats: props.vehicle_seats.add().name = seat
            props.seat_vehicle = vehicle
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_MantiniSquadAction(bpy.types.Operator):
    bl_idname = 'nwo.mantini_squad_action'
    description = classmethod(mantini_help.operator_description)
    bl_label = 'Test Mantini Squad'
    bl_options = {'INTERNAL'}
    action: bpy.props.EnumProperty(items=(('TEST', 'Test Squad', ''), ('STATUS', 'Check Squad', ''),
                                        ('TASK', 'Add Task for Squad', '')))

    def execute(self, context):
        from . import haloscript
        try:
            props = _props(context)
            if not 0 <= props.squad_index < len(props.squads): raise ValueError('Select a squad first')
            squad = props.squads[props.squad_index]
            if not squad.name or squad.name == 'User Squad' or sum(s.name == squad.name for s in props.squads) != 1:
                raise ValueError('Give this squad a unique name other than User Squad')
            try: session = haloscript._selected(context)
            except (OSError, ValueError): session = None
            if session and haloscript._busy(session.pid): raise ValueError('Stop playback before testing or editing squads')
            if self.action == 'TASK':
                if len(props.tasks) >= mantini_tasks.MAX_TASKS: raise ValueError('Task list is full')
                _set_task(props.tasks.add(), mantini_tasks.Task('WEAPON_UP', target=squad.name))
                props.task_index = len(props.tasks) - 1
                props.active_panel, props.action = 'TASKS', 'TASK_SET'
                return {'FINISHED'}
            session = _session(context)
            if self.action == 'TEST':
                if not squad.ready or not (squad.character or squad.inherit_user): raise ValueError('Choose this squad\'s character and enable Use This Setup before testing')
                if not props.character: raise ValueError('Choose the User Squad character in Preview first')
                refresh(context)
                spec = _spec(props, preview_squad=squad.name)
                future = remote_mantini.start(session, 'CREATE', spec=spec)
            else:
                future = remote_mantini.start(session, 'STATUS', target=squad.name)
            return track(context, session, future)
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


class NWO_OT_MantiniPresets(bpy.types.Operator):
    bl_idname = 'nwo.mantini_presets'
    description = classmethod(mantini_help.operator_description)
    bl_label = 'Mantini Task Sets'
    bl_options = {'INTERNAL'}
    action: bpy.props.EnumProperty(items=[(k, label, '') for k, label in
        (('REFRESH', 'Refresh Task Sets'), ('LOAD', 'Load Task Set'), ('SAVE', 'Save'), ('SAVE_AS', 'Save As'),
         ('NEW', 'New Task Set'), ('UPGRADE', 'Upgrade Legacy Steps'))])
    name: bpy.props.StringProperty(name='Name')
    captured_project: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    def invoke(self, context, event):
        if self.action == 'SAVE_AS':
            self.captured_project = str(Path(_project().project_path).resolve())
            self.name = _props(context).task_name
            return context.window_manager.invoke_props_dialog(self, width=360)
        return self.execute(context)

    def execute(self, context):
        try:
            props = _props(context)
            project = str(Path(_project().project_path).resolve())
            if self.captured_project and self.captured_project != project:
                raise ValueError('Project changed; choose Save As again')
            if self.action == 'NEW':
                _load_task_set(props, mantini_tasks.TaskSet('Untitled', 'Custom', (), main_count=props.main_count), project)
            elif self.action == 'UPGRADE':
                from ..mantini.mantini_legacy import upgrade
                item = replace(_task_set(props), source=props.preset_path)
                _load_task_set(props, upgrade(item), project)
            elif self.action == 'REFRESH':
                props.presets.clear()
                errors = 0
                ready_count = 0
                for path in mantini_tasks.catalog(project):
                    try:
                        info = mantini_tasks.read(path)
                    except (OSError, ValueError, TypeError):
                        errors += 1
                        continue
                    row = props.presets.add()
                    row.name, row.path, row.category = info.name, str(path), info.category
                    row.legacy = path.suffix.lower() == '.xml'
                    row.issues = len(mantini_tasks.task_issues(info))
                    ready_count += row.issues == 0
                props.catalog_project = project
                props.preset_index = 0
                props.catalog_message = (f'{len(props.presets)} task sets; {ready_count} pass dependency checks'
                                         + (f'; {errors} unreadable' if errors else ''))
            elif self.action == 'LOAD':
                if props.catalog_project != project or not 0 <= props.preset_index < len(props.presets):
                    raise ValueError('Refresh task sets for this project first')
                item = mantini_tasks.read(props.presets[props.preset_index].path)
                _load_task_set(props, item, project)
            else:
                if self.action == 'SAVE_AS':
                    props.task_name = self.name.strip() or props.task_name
                overwrite = None
                if self.action == 'SAVE':
                    if props.preset_project != project:
                        raise ValueError('Use Save As for this project')
                    overwrite = props.preset_path
                path = mantini_tasks.save(project, _task_set(props), overwrite=overwrite)
                props.preset_path, props.preset_project = str(path), project
                self.report({'INFO'}, f'Saved {path.name}')
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_UL_MantiniTasks(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index=0, flt_flag=0):
        layout.label(text=f'{index + 1}. ' + _task(item).label, icon='ERROR' if item.kind == 'UNSUPPORTED' else 'ANIM' if item.kind == 'ANIMATION' else 'TIME' if item.kind == 'WAIT' else 'PLAY')


class NWO_UL_MantiniPresets(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index=0, flt_flag=0):
        layout.label(text=item.name, icon='ERROR' if item.issues else 'LOCKED' if item.legacy else 'PRESET')
        if item.category:
            layout.label(text=item.category)
        if item.issues:
            layout.label(text=f'{item.issues} issues')

    def filter_items(self, context, data, propname):
        items = getattr(data, propname)
        needle = self.filter_name.casefold()
        return [self.bitflag_filter_item if needle in (i.name + ' ' + i.category).casefold() else 0 for i in items], []


class NWO_OT_MantiniImportPreset(bpy.types.Operator):
    bl_idname = 'nwo.mantini_import_preset'
    bl_label = 'Import Mantini Task Set'
    bl_description = 'Read a Foundry or legacy Mantini task set; unsupported tasks are marked for replacement'
    bl_options = {'INTERNAL'}
    filepath: bpy.props.StringProperty(description='File to load or save for this operation', subtype='FILE_PATH')
    filter_glob: bpy.props.StringProperty(default='*.xml;*.json', options={'HIDDEN'})
    project: bpy.props.StringProperty(options={'HIDDEN'})

    def invoke(self, context, event):
        self.project = str(Path(_project().project_path).resolve())
        self.filepath = str(Path(self.project) / 'user/all/mantini') + '\\'
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        try:
            project = str(Path(_project().project_path).resolve())
            if self.project and self.project != project:
                raise ValueError('Project changed; import the task set again')
            _load_task_set(_props(context), mantini_tasks.read(self.filepath), project)
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_MantiniRefresh(bpy.types.Operator):
    bl_idname = 'nwo.mantini_refresh'
    bl_label = 'Read Character Options'
    bl_description = 'Read the character, model variants and animation graph without changing tags'
    bl_options = {'INTERNAL'}

    def execute(self, context):
        try:
            refresh(context)
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_MantiniBrowse(bpy.types.Operator):
    bl_idname = 'nwo.mantini_browse'
    description = classmethod(mantini_help.operator_description)
    bl_label = 'Choose Mantini Tag'
    bl_options = {'INTERNAL'}
    kind: bpy.props.EnumProperty(items=(('character', 'Character', ''), ('weapon', 'Weapon', ''),
        ('secondary_weapon', 'Secondary Weapon', ''), ('vehicle', 'Vehicle', ''),
        ('objective_scenario', 'Objective Scenario', '')),
        options={'SKIP_SAVE'})
    squad_index: bpy.props.IntProperty(default=-1, options={'SKIP_SAVE'})
    squad_name: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    filepath: bpy.props.StringProperty(description='File to load or save for this operation', subtype='FILE_PATH', options={'SKIP_SAVE'})
    filter_glob: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    project_path: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    def invoke(self, context, event):
        try:
            self.project_path = str(Path(_project().project_path).resolve())
            if self.squad_index >= 0:
                self.squad_name = _props(context).squads[self.squad_index].name
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        self.filter_glob = '*.' + {'secondary_weapon': 'weapon', 'objective_scenario': 'scenario'}.get(self.kind, self.kind)
        self.filepath = str(Path(self.project_path) / 'tags') + '\\'
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        try:
            project = str(Path(_project().project_path).resolve())
            if self.project_path and self.project_path != project:
                raise ValueError('Project changed while choosing the tag; open the picker again')
            path = remote_mantini.tag_path(Path(project) / 'tags', self.filepath,
                                           {'secondary_weapon': 'weapon', 'objective_scenario': 'scenario'}.get(self.kind, self.kind))
            props = _props(context)
            target = props
            if self.squad_index >= 0:
                if self.squad_index >= len(props.squads) or props.squads[self.squad_index].name != self.squad_name:
                    raise ValueError('Squad changed while choosing a tag; open the picker again')
                target = props.squads[self.squad_index]
            setattr(target, self.kind, path)
            if self.kind == 'objective_scenario': _read_objectives(props, _project())
            if self.kind == 'character' and self.squad_index < 0:
                refresh(context)
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


def _read_objectives(props, project):
    props.objectives_source = ''
    props.objectives.clear()
    for name, tasks in remote_mantini.read_objectives(Path(project.project_path) / 'tags', props.objective_scenario, game=project.game).items():
        row = props.objectives.add()
        row.name = name
        for task in tasks: row.tasks.add().name = task
    props.objectives_source = str(Path(project.project_path).resolve()) + '|' + props.objective_scenario


class NWO_OT_MantiniReadObjectives(bpy.types.Operator):
    bl_idname = 'nwo.mantini_read_objectives'
    bl_label = 'Read Scenario Objectives'
    bl_description = 'Read objective and task names without changing the scenario'

    def execute(self, context):
        try:
            _read_objectives(_props(context), _project())
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_MantiniLoadMap(bpy.types.Operator):
    bl_idname = 'nwo.mantini_load_map'
    description = classmethod(mantini_help.operator_description)
    bl_label = 'Load Map'
    bl_options = {'INTERNAL'}
    filepath: bpy.props.StringProperty(description='File to load or save for this operation', subtype='FILE_PATH')
    filter_glob: bpy.props.StringProperty(default='*.scenario', options={'HIDDEN'})
    project: bpy.props.StringProperty(options={'HIDDEN'})
    pid: bpy.props.IntProperty(options={'HIDDEN'})

    def invoke(self, context, event):
        try:
            session = _session(context)
            self.project, self.pid = session.project_path, session.pid
            self.filepath = str(Path(self.project) / 'tags') + '\\'
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        try:
            session = _session(context)
            if session.pid != self.pid or session.project_path != self.project:
                raise ValueError('The selected tool changed; choose the map again')
            # Validate before stopping the current job.
            path = remote_mantini.tag_path(Path(self.project) / 'tags', self.filepath, 'scenario')
            if _props(context).auto_map:
                haloscript_mantini_live.follow_map(context, path)
            else:
                _props(context).spatial.scenario = path
                haloscript_mantini_spatial.sync(context)
            haloscript_mantini_live.invalidate_map(context)
            job = _jobs.pop(session.pid, None)
            if job:
                job.stop()
            return track(context, session, remote_mantini.control(session, 'LOAD_MAP', scenario=path))
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


def _text(layout, text, width=42):
    for line in textwrap.wrap(text, width):
        layout.label(text=line)


def _presets(layout, props):
    row = layout.row(align=True)
    row.label(text='Task Sets')
    row.operator('nwo.mantini_presets', text='', icon='FILE_REFRESH').action = 'REFRESH'
    layout.template_list('NWO_UL_MantiniPresets', '', props, 'presets', props, 'preset_index', rows=5)
    row = layout.row(align=True)
    row.operator('nwo.mantini_presets', text='New', icon='ADD').action = 'NEW'
    row.operator('nwo.mantini_presets', text='Load', icon='IMPORT').action = 'LOAD'
    row.operator('nwo.mantini_import_preset', text='', icon='FILE_FOLDER')
    if props.catalog_message:
        _text(layout, props.catalog_message)


def _tag_buttons(row, kind, squad_index=-1):
    search = row.operator('nwo.get_tags_list', text='', icon='VIEWZOOM')
    search.list_type = 'mantini_' + kind
    search.mantini_squad_index = squad_index
    browse = row.operator('nwo.mantini_browse', text='', icon='FILE_FOLDER')
    browse.kind, browse.squad_index = kind, squad_index


def _editor(layout, props, metadata=None):
    metadata = metadata if metadata is not None else layout
    metadata.prop(props, 'task_name')
    metadata.prop(props, 'category')
    row = metadata.row(align=True)
    save = row.row(align=True)
    save.enabled = _can_save(props)
    save.operator('nwo.mantini_presets', text='Save').action = 'SAVE'
    row.operator('nwo.mantini_presets', text='Save As').action = 'SAVE_AS'
    if props.preset_path.lower().endswith('.xml'):
        metadata.label(text='Legacy source · Save As to make a copy', icon='LOCKED')
    if any(t.kind == 'UNSUPPORTED' and t.legacy_xml for t in props.tasks):
        metadata.operator('nwo.mantini_presets', text='Upgrade Legacy Steps', icon='FILE_REFRESH').action = 'UPGRADE'
    if props.source_scenario:
        metadata.prop(props, 'source_scenario')
    if any(t.kind in {'SET_OBJECTIVE', 'SET_TASK'} for t in props.tasks):
        row = metadata.row(align=True)
        row.prop(props, 'objective_scenario')
        _tag_buttons(row, 'objective_scenario')
        row.operator('nwo.mantini_read_objectives', text='', icon='FILE_REFRESH')
    if props.task_description:
        _text(metadata, props.task_description)
    filters = json.loads(props.character_filter)
    if filters:
        _text(metadata, 'Original character filters: ' + ', '.join(filters))
    for note in json.loads(props.import_notes):
        _text(metadata, note)
    row = layout.row()
    row.template_list('NWO_UL_MantiniTasks', '', props, 'tasks', props, 'task_index', rows=7)
    col = row.column(align=True)
    col.operator('nwo.mantini_edit_task', text='', icon='TRIA_UP').action = 'UP'
    col.operator('nwo.mantini_edit_task', text='', icon='TRIA_DOWN').action = 'DOWN'
    row = layout.row(align=True)
    for action, label in (('ADD', 'Add'), ('INSERT', 'Insert'), ('COPY', 'Copy'), ('DELETE', 'Delete')):
        row.operator('nwo.mantini_edit_task', text=label).action = action
    if 0 <= props.task_index < len(props.tasks):
        task = props.tasks[props.task_index]
        box = layout.box()
        box.prop(task, 'kind')
        if task.kind not in {'WAIT', 'PRINT', 'UNSUPPORTED'}:
            box.prop_search(task, 'target', props, 'squad_names')
        if task.kind in mantini_tasks.ANIMATION_TASKS:
            if task.target == 'User Squad': box.prop_search(task, 'animation', props, 'animations')
            else: box.prop(task, 'animation')
            box.prop(task, 'graph')
        elif task.kind == 'WAIT':
            box.prop(task, 'ticks')
        elif task.kind == 'SCRIPT':
            box.prop(task, 'script')
            box.prop(task, 'script_each')
        elif task.kind == 'MOVEMENT_MODE':
            box.prop_search(task, 'value', props, 'movement_modes', text='Mode')
        elif task.kind == 'EQUIPMENT_PROFILE':
            box.prop(task, 'value', text='Scenario Starting Profile')
            box.prop(task, 'enabled', text='Reset Loadout')
        elif task.kind in {'SET_OBJECTIVE', 'SET_TASK'}:
            project = utils.get_project()
            source = str(Path(project.project_path).resolve()) + '|' + props.objective_scenario if project else ''
            valid = bool(source and props.objectives_source == source)
            if valid: box.prop_search(task, 'objective', props, 'objectives')
            else: box.prop(task, 'objective')
            if task.kind == 'SET_TASK':
                objective = props.objectives.get(task.objective) if valid else None
                if objective: box.prop_search(task, 'scenario_task', objective, 'tasks')
                else: box.prop(task, 'scenario_task')
        elif task.kind in mantini_tasks.BOOL_TASKS:
            box.prop(task, 'enabled', text=mantini_tasks.TASK_LABELS[task.kind])
        elif task.kind in mantini_tasks.POINT_TASKS:
            box.prop_search(task, 'point', props, 'task_points')
            if task.kind in {'GO_TO', 'FLY_TO', 'GO_TO_POSTURE', 'GO_TO_FACE', 'FLY_BY', 'FLY_TO_FACE'} | mantini_tasks.CHASE_TASKS:
                box.prop(task, 'tolerance')
            if task.kind in {'TELEPORT', 'GO_BY', 'GO_TO_FACE', 'FLY_TO_FACE'}:
                box.prop_search(task, 'facing', props, 'task_points', text='Plane Point' if task.kind == 'GO_BY' else 'Facing Point')
            if task.kind == 'GO_TO_POSTURE': box.prop(task, 'value', text='Posture')
        elif task.kind == 'MOVE_DIRECTION':
            box.prop(task, 'direction')
            box.prop(task, 'distance')
            box.prop(task, 'facing_angle')
        elif task.kind == 'STANCE' and task.target == 'User Squad':
            box.prop_search(task, 'value', props, 'stances', text='Stance')
        elif task.kind in mantini_tasks.TEXT_TASKS:
            box.prop(task, 'value', text={'TEAM': 'Team', 'POSTURE': 'Posture', 'ACTIVITY': 'Activity', 'PRINT': 'Message', 'STANCE': 'Stance'}[task.kind])
        elif task.kind in {'SHIELD', 'COMBAT_STATUS'}:
            box.prop(task, 'number')
        elif task.kind == 'UNSUPPORTED':
            _text(box, task.note)
            if 'vs_equipment' in task.legacy_xml:
                box.operator('nwo.mantini_script_text', text='Use Reach Targeted Deployment').action = 'EQUIPMENT'
        if task.kind in mantini_tasks.VEHICLE_ACTOR_TASKS:
            box.prop_search(task, 'vehicle', props, 'squad_names')
            box.prop(task, 'wait')
            if task.wait: box.prop(task, 'timeout_ticks')
        if task.kind in {'ACTION_POINT', 'ACTION_SQUAD', 'ACTION_PLAYER'}:
            box.prop_search(task, 'value', props, 'ai_actions', text='AI Action')
        if task.kind in {'GRENADE', 'MELEE', 'PLAYER_MELEE', 'SMASH', 'PAUSE_ACTOR', 'USE_EQUIPMENT', 'EQUIPMENT_POINT', 'JUMP', 'JUMP_VELOCITY'}:
            label = {'GRENADE': 'Throw Mode', 'MELEE': 'Direction', 'PLAYER_MELEE': 'Melee Type', 'SMASH': 'Direction',
                     'PAUSE_ACTOR': 'Seconds', 'USE_EQUIPMENT': 'Seconds', 'EQUIPMENT_POINT': 'Seconds', 'JUMP': 'Velocity', 'JUMP_VELOCITY': 'Vertical Velocity'}[task.kind]
            box.prop(task, 'number', text=label)
            if task.kind in {'JUMP', 'JUMP_VELOCITY'}:
                box.prop(task, 'direction', text='Angle' if task.kind == 'JUMP' else 'Horizontal Velocity')
        if task.kind == 'DEBUG_NAMES': box.prop(task, 'number', text='Names (0 Off / 1 On)')
        if task.kind in mantini_tasks.THREADED_TASKS:
            if task.kind != 'SCRIPT': box.prop(task, 'wait', text='Wait for Completion')
            box.prop(task, 'timeout_ticks')
        if task.kind == 'EQUIPMENT_TARGET':
            box.prop(task, 'number', text='Activation Seconds')
        box.prop(props, 'show_custom_scripts', icon='TRIA_DOWN' if props.show_custom_scripts else 'TRIA_RIGHT', emboss=False)
        if props.show_custom_scripts or task.kind == 'SCRIPT':
            scripts = box.box()
            scripts.prop(task, 'start_script')
            scripts.prop(task, 'end_script')
            scripts.prop(props, 'script_field')
            scripts.prop(props, 'script_text')
            row = scripts.row(align=True)
            row.operator('nwo.mantini_script_text', text='Copy to Text Editor').action = 'TO_TEXT'
            row.operator('nwo.mantini_script_text', text='Apply Text to Script').action = 'FROM_TEXT'
        if task.kind in mantini_tasks.SEAT_TASKS:
            row = box.row(align=True)
            if props.seat_vehicle and props.seat_vehicle == _seat_vehicle(props, task):
                row.prop_search(task, 'seat', props, 'vehicle_seats')
            else: row.prop(task, 'seat')
            row.operator('nwo.mantini_read_seats', text='', icon='FILE_REFRESH')
        if task.kind in {'SEE_SQUAD', 'SHOOT_SQUAD', 'ACTION_SQUAD'}:
            box.prop_search(task, 'other', props, 'squad_names')
        if task.kind != 'UNSUPPORTED':
            selected = _task_set(props)
            for issue in mantini_tasks.task_issues(selected, main_vehicle=props.vehicle):
                if not issue.startswith(f'Task {props.task_index + 1}: '):
                    continue
                _text(box, issue.removeprefix(f'Task {props.task_index + 1}: '))
        if task.legacy_xml:
            box.prop(props, 'show_legacy_details')
            if props.show_legacy_details:
                from ..mantini.mantini_legacy import xml_root
                try:
                    elements = xml_root(task.legacy_xml.encode('utf8')).iter()
                    next(elements)  # The root has no parameter value.
                except (ValueError, UnicodeError):
                    elements = ()
                    _text(box, 'Original XML is preserved but cannot be displayed.')
                for element in elements:
                    if not element.text or not element.text.strip(): continue
                    key = element.get('ArgumentIndex') or element.get('index')
                    value = element.text.strip()
                    if len(value) > 1024: value = value[:1024] + '… (full text retained in original XML)'
                    _text(box, f'{element.tag}{" " + key if key is not None else ""}: {value}')


def _task_points(layout, props):
    layout.prop(props, 'show_task_points', icon='TRIA_DOWN' if props.show_task_points else 'TRIA_RIGHT', emboss=False)
    if props.show_task_points:
        points = layout.box()
        points.template_list('UI_UL_list', 'mantini_points', props, 'task_points', props, 'point_index', rows=4)
        row = points.row(align=True)
        row.operator('nwo.mantini_edit_point', text='Add').action = 'ADD'
        row.operator('nwo.mantini_edit_point', text='Delete').action = 'DELETE'
        points.operator('nwo.mantini_edit_point', text='Add Missing Points').action = 'MISSING'
        row = points.row(align=True)
        row.operator('nwo.mantini_library_import', text='Import Point Set').kind = 'POINTS'
        row.operator('nwo.mantini_library_export', text='Save Point Set').kind = 'POINTS'
        row = points.row(align=True)
        row.prop(props, 'objective_scenario', text='Scenario')
        _tag_buttons(row, 'objective_scenario')
        points.operator('nwo.mantini_read_points')
        if 0 <= props.point_index < len(props.task_points):
            point = props.task_points[props.point_index]
            points.prop(point, 'name')
            points.prop(point, 'use_scenario')
            if not point.use_scenario: points.prop(point, 'from_camera')
            if not point.use_scenario and not point.from_camera: _point_space(points, point, 'TASK')
            for keys in (('x', 'y', 'z'), ('yaw', 'pitch', 'roll')):
                row = points.row(align=True)
                row.enabled = not point.use_scenario and (not point.from_camera or keys[0] == 'yaw')
                for key in keys: row.prop(point, key)
            if not point.use_scenario and not point.from_camera: points.prop(point, 'ready')
            if not point.use_scenario and not point.from_camera and point.space == 'WORLD': points.prop(point, 'use_xyz')
            if not point.use_scenario:
                row = points.row(align=True)
                haloscript_mantini_spatial.viewport_button(row, 'TASK')
                haloscript_mantini_spatial.pick_button(row, 'TASK')


def _squads(layout, props):
    squads = layout.box()
    squads.template_list('UI_UL_list', 'mantini_squads', props, 'squads', props, 'squad_index', rows=4)
    row = squads.row(align=True)
    row.operator('nwo.mantini_edit_squad', text='Add').action = 'ADD'
    row.operator('nwo.mantini_edit_squad', text='Delete').action = 'DELETE'
    squads.operator('nwo.mantini_edit_squad', text='Add Missing Squads').action = 'MISSING'
    row = squads.row(align=True)
    row.operator('nwo.mantini_library_import', text='Import Squads').kind = 'SQUADS'
    row.operator('nwo.mantini_library_export', text='Save Squads').kind = 'SQUADS'
    if 0 <= props.squad_index < len(props.squads):
        squad = props.squads[props.squad_index]
        squads.prop(squad, 'name')
        if squad.name in mantini_tasks.USER_SQUAD_COPIES or squad.inherit_user:
            squads.prop(squad, 'inherit_user')
        if squad.inherit_user:
            squads.prop(squad, 'auto_spawn')
            squads.prop(squad, 'ready')
            return
        squads.operator('nwo.mantini_edit_squad', text='Use Preview Character').action = 'COPY_PREVIEW'
        for key in ('character', 'weapon', 'secondary_weapon', 'vehicle'):
            row = squads.row(align=True)
            row.prop(squad, key)
            _tag_buttons(row, key, props.squad_index)
        for key in ('variant', 'vehicle_variant', 'team', 'count', 'from_camera'):
            squads.prop(squad, key)
        if not squad.from_camera:
            _point_space(squads, squad, 'SQUAD')
            row = squads.row(align=True)
            for key in ('x', 'y', 'z'): row.prop(squad, key)
            if squad.space == 'WORLD': squads.prop(squad, 'use_xyz')
        row = squads.row(align=True)
        for key in ('yaw', 'pitch', 'roll'): row.prop(squad, key)
        squads.prop(squad, 'auto_spawn')
        squads.prop(squad, 'ready')
        row = squads.row(align=True)
        haloscript_mantini_spatial.viewport_button(row, 'SQUAD')
        haloscript_mantini_spatial.pick_button(row, 'SQUAD')


def _point_space(layout, point, target):
    layout.prop(point, 'space')
    if point.space == 'OBJECT': layout.prop(point, 'object_name')
    if point.space in {'ACTOR', 'VEHICLE'}:
        layout.prop(point, 'object_name', text='Reference Squad')
        if point.space == 'ACTOR': layout.prop(point, 'actor_index')
    if point.space != 'WORLD':
        row = layout.row(align=True)
        row.prop(point, 'marker')
        row.operator('nwo.mantini_marker_browse', text='', icon='VIEWZOOM').target = target
        layout.prop(point, 'follow')


def draw(layout, context, session, busy):
    from . import haloscript_mantini_panels
    haloscript_mantini_panels.draw(layout, context, session, busy)


class NWO_OT_MantiniPanelSet(bpy.types.Operator):
    bl_idname = 'nwo.mantini_panel_set'
    bl_label = 'Switch Mantini Panel'
    bl_options = {'INTERNAL'}

    panel: bpy.props.EnumProperty(items=_PANEL_ITEMS, options={'SKIP_SAVE'})

    @classmethod
    def description(cls, context, properties):
        return next(item[2] for item in _PANEL_ITEMS if item[0] == properties.panel)

    def execute(self, context):
        _props(context).active_panel = self.panel
        return {'FINISHED'}


class NWO_PT_Mantini(bpy.types.Panel):
    bl_idname = 'NWO_PT_Mantini'
    bl_label = 'Mantini'
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'Mantini'

    @classmethod
    def poll(cls, context):
        project = utils.get_project()
        return bool(project and project.game in remote_mantini.EDITOR_GAMES
                    and hasattr(context.window_manager, 'nwo_mantini')
                    and hasattr(context.window_manager, 'nwo_haloscript'))

    def draw(self, context):
        from . import haloscript
        try:
            session = haloscript._selected(context)
        except (OSError, ValueError):
            session = None
        draw(self.layout, context, session, session is not None and haloscript._busy(session.pid))


property_classes = (*haloscript_performances.property_classes, *haloscript_mantini_spatial.property_classes, *haloscript_mantini_exchange.property_classes, NWO_MantiniName, NWO_MantiniObjective, NWO_MantiniPoint, NWO_MantiniTask, NWO_MantiniTaskPoint, NWO_MantiniSquad, NWO_MantiniPreset, NWO_MantiniPlaylistEntry, NWO_MantiniProperties)
operator_classes = (NWO_OT_MantiniRefresh, NWO_OT_MantiniBrowse, NWO_OT_MantiniRun, NWO_OT_MantiniStop,
                    NWO_OT_MantiniControl, NWO_OT_MantiniEditTask, NWO_OT_MantiniPresets, NWO_OT_MantiniLoadMap,
                    NWO_OT_MantiniImportPreset, NWO_OT_MantiniEditPoint, NWO_OT_MantiniEditSquad,
                    NWO_OT_MantiniReadSeats, NWO_OT_MantiniReadObjectives, NWO_UL_MantiniTasks, NWO_UL_MantiniPresets)
operator_classes += (NWO_OT_MantiniLibraryImport, NWO_OT_MantiniLibraryExport, NWO_OT_MantiniReadPoints, NWO_OT_MantiniPlaylist)
operator_classes += haloscript_performances.operator_classes
operator_classes += haloscript_mantini_spatial.operator_classes
operator_classes += haloscript_mantini_live.operator_classes
operator_classes += haloscript_mantini_exchange.operator_classes
operator_classes += haloscript_mantini_markers.operator_classes
operator_classes += (NWO_OT_MantiniQueueAnimation, NWO_UL_MantiniAnimations)
operator_classes += (NWO_OT_MantiniScriptText, NWO_OT_MantiniPanelSet, NWO_OT_MantiniSquadAction)
panel_classes = (NWO_PT_Mantini,)
