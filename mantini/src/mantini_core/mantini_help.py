"""Tooltip copy for Mantini's action buttons and task selector.

Shared operators need a description for the button's actual action, not just
the operator class name. Keep workflow guidance here instead of panel labels.
"""

OPERATOR_HELP = {
    'nwo.mantini_action': ('action', {
        'CREATE': 'Create or respawn the User Squad at its start point, replacing the current Mantini preview. Configure its character in Preview and its start in Map & Points. Test additional squads from Squads; Run Tasks creates squads referenced by the task set. Tags must be available in the loaded map zone',
        'PLAY': 'Play the selected animation on the User Squad, starting from its configured start point',
        'MOVE': 'Move the User Squad to Destination using AI pathfinding. Create the preview first; Check Actor reports progress',
        'RETURN': 'Move the User Squad back to its Start Point using AI pathfinding',
        'STOP': 'Cancel Mantini playback and remove its preview actors and vehicles; removal completes on the next game tick',
        'RELEASE_FOLLOW': 'Detach Mantini followers at their current positions. Later independent movement can then take control',
        'CHASE': 'Continuously chase the object-relative Destination. Movement updates as its reference moves; Stop Movement ends pursuit',
        'CANCEL_MOVEMENT': 'Cancel Mantini movement and chasing and release attachments, leaving preview actors in the map',
        'STATUS': 'Check User Squad living actors, movement progress, distances and animation time in the selected tool',
    }),
    'nwo.mantini_squad_action': ('action', {
        'TEST': 'Create the User Squad, selected squad and required reference squads without running the task list. Configure User Squad in Preview, choose this squad\'s character and start, and enable Use This Setup. Replaces the current Mantini preview; Spawn at Start is ignored for this test',
        'STATUS': 'Check the selected squad\'s living actors and movement in the current preview. Use Test Squad first, or run a task set that creates this squad',
        'TASK': 'Append a Weapon Up task targeting this squad and open Tasks. Choose the desired task there, then Run Tasks. Playback creates referenced squads; squads with Spawn at Start disabled need an earlier Spawn / Respawn Squad task',
    }),
    'nwo.mantini_run': ('source', {
        '': 'Create a preview and run the selected animation or task set in the selected Reach tool. Stop / Remove cancels playback and removes the preview',
        'CURRENT': 'Run the current playback choice, creating its preview actors first',
        'ANIMATION': 'Create or respawn the User Squad and play the selected animation, using the loop and reset options',
        'TASKS': 'Validate and run the current task list, creating the User Squad and referenced squads. Unreferenced squad definitions are not spawned. Changes in the editor are used without saving first',
    }),
    'nwo.mantini_stop': 'Cancel tasks, animations, movement and following, then remove all Mantini preview actors and vehicles. Scenario-owned actors are left alone. Resume the game if paused so deferred removals can finish',
    'nwo.mantini_control': ('action', {
        'SPEED': 'Apply Game Speed to the selected tool; zero pauses simulation',
        'PAUSE': 'Pause game simulation, including task sleeps and movement timeouts',
        'RESUME': 'Resume simulation using Game Speed, or normal speed when it is zero',
        'CAMERA': 'Apply the selected camera mode. Follow Character requires a created User Squad and follows its first actor',
        'DEBUG': 'Apply the displayed object debug and motion-blur settings to the selected tool',
        'ANIMATION_DEBUG': 'Apply the animation debug view and blend-screen input to the selected tool',
        'RESET_MAP': 'Restart the loaded map after confirmation. This ends the current preview; create or run it again afterward',
        'WEAPON_UP': 'Apply Weapon Up to the live User Squad',
        'STOP_MOVEMENT': 'Stop task playback, movement and chasing and release attachments. Keep the preview actors and vehicles in the map',
    }),
    'nwo.mantini_playlist': ('action', {
        'ADD': 'Add the currently saved task set to the playlist. Save editor changes first; playlist entries load the file on disk',
        'DELETE': 'Remove the selected playlist entry without deleting its saved task set',
        'UP': 'Move the selected playlist entry earlier', 'DOWN': 'Move the selected playlist entry later',
        'RUN': 'Run saved task sets in playlist order. Each entry\'s passes replace that set\'s saved loop setting',
        'SAVE': 'Save the playlist and its per-entry pass counts as JSON',
        'LOAD': 'Replace the current playlist with a saved playlist; this does not start playback',
    }),
    'nwo.mantini_queue_animation': ('action', {
        'ADD': 'Append the selected User Squad animation to the task list and open Tasks',
        'LOOP': 'Append the selected animation as a looping clip. Add Sleep and Stop Animation tasks to control its duration',
        'NEW': 'Start an empty animation task set, replacing the current task, point and additional-squad editors. Saved files are retained',
    }),
    'nwo.mantini_edit_task': ('action', {
        'ADD': 'Append a Sleep task; choose its Task type and Squad in the editor',
        'INSERT': 'Insert a Sleep task before the selected task',
        'COPY': 'Duplicate the selected task and its parameters immediately after it',
        'DELETE': 'Remove the selected task from this task set',
        'UP': 'Move the selected task earlier, preserving the loop-start boundary',
        'DOWN': 'Move the selected task later, preserving the loop-start boundary',
    }),
    'nwo.mantini_script_text': ('action', {
        'TO_TEXT': 'Copy the selected script field into a new Blender Text datablock for multiline editing',
        'FROM_TEXT': 'Replace the selected script field with the chosen Blender Text. Syntax is checked; the script runs only during playback',
        'EQUIPMENT': 'Replace the selected legacy equipment throw with targeted Reach deployment. Needs deployable equipment such as Drop Shield; this does not reproduce a Halo 3 throw arc',
    }),
    'nwo.mantini_edit_point': ('action', {
        'ADD': 'Add a named task point. Position it and enable Use These Coordinates before playback',
        'DELETE': 'Remove this point definition. Tasks referencing it need another point before playback',
        'MISSING': 'Add placeholders for points referenced by tasks or custom scripts. Set their coordinates before playback',
    }),
    'nwo.mantini_edit_squad': ('action', {
        'ADD': 'Add a squad definition. User Squad 2 through 7 inherit the main setup by default. Disable Use User Squad Setup to choose separate tags and a start, then Test Squad',
        'DELETE': 'Remove the selected squad definition from the editor. This does not remove existing live actors; use Stop / Remove',
        'MISSING': 'Add definitions for squads referenced by tasks, scripts or relative points. Bonobo User Squad 2 through 7 inherit the main setup; configure the other missing characters and starts before testing',
        'COPY_PREVIEW': 'Copy the User Squad character, variant and weapons into this squad. Its vehicle, team, count and start remain as configured',
    }),
    'nwo.mantini_library_import': ('kind', {
        'POINTS': 'Import point definitions from Mantini JSON or XML. Existing names are kept unless Replace Matching Names is enabled',
        'SQUADS': 'Import squad definitions from Mantini JSON or XML. Review their tags and starts for this map; importing does not spawn actors',
    }),
    'nwo.mantini_library_export': ('kind', {
        'POINTS': 'Save all task point definitions to a reusable Foundry JSON library',
        'SQUADS': 'Save all squad definitions to a reusable Foundry JSON library; this does not change tags or live actors',
    }),
    'nwo.mantini_presets': ('action', {
        'REFRESH': 'Scan this project\'s Mantini folders for Foundry and legacy task sets and check their dependencies',
        'LOAD': 'Replace the current task editor with the selected saved set, including its points and squads. Unsaved editor changes are replaced',
        'SAVE': 'Save edits to the current Foundry preset. Legacy XML sources require Save As',
        'SAVE_AS': 'Save a new Foundry JSON preset in the project\'s user/all/mantini/foundry folder, preserving the original source',
        'NEW': 'Clear the task, point and additional-squad editors and start an empty task set. Saved files are retained',
        'UPGRADE': 'Retry translation of unsupported legacy rows and restore inheritance for untouched numbered User Squad placeholders from older imports. Edited tasks and squad setups are preserved',
    }),
    'nwo.mantini_read_seats': 'Read seat labels from the vehicle selected by this task. Pick a seat after choosing the vehicle squad',
    'nwo.mantini_browse': ('kind', {
        'character': 'Choose a character tag in this project. The character and its resources must be available in the loaded map zone',
        'weapon': 'Choose an optional primary weapon tag for this preview squad',
        'secondary_weapon': 'Choose an optional secondary weapon tag for this preview squad',
        'vehicle': 'Choose the preview squad\'s vehicle tag. One vehicle is created per squad; use vehicle-entry tasks to assign its seats',
        'objective_scenario': 'Choose the scenario to read objective, task and point names from; this does not load the map',
    }),
    'nwo.mantini_load_map': 'Choose and load a scenario in the selected Reach tool after confirmation. The current preview ends; create or run it again after the map loads',
    'nwo.mantini_spatial_action': ('action', {
        'SAVE': 'Save Map Origin XY for the selected scenario profile',
        'LOAD': 'Replace Map Origin XY with the saved offset for this scenario',
        'ZERO': 'Reset the current origin offset to zero; save it to keep the change',
        'CAPTURE': 'Capture the selected tool\'s view for four-anchor calibration. Keep the game camera still during capture',
        'CAPTURE_3D': 'Capture a screenshot and its game camera for 3D picking. Keep the camera still; Game Collision uses the loaded map without imported geometry',
        'ANCHOR_POINT': 'Use the selected task point\'s absolute game XY and Z as this calibration anchor. All four anchors must share a level surface',
        'SAVE_CALIBRATION': 'Save this screenshot, camera and calibration in the project Mantini folder, updating the selected saved calibration',
        'COPY_CALIBRATION': 'Save a new copy of this screenshot and calibration',
        'LOAD_CALIBRATION': 'Load the selected saved screenshot and calibration for this scenario',
        'REFRESH_CALIBRATIONS': 'List saved screenshot calibrations for the current scenario',
    }),
    'nwo.mantini_spatial_file': ('scenario', {
        True: 'Choose the scenario whose map-origin and screenshot calibration profile you want to edit',
        False: 'Load a screenshot for four-anchor calibration. Loading an image clears the previous camera and calibration',
    }),
    'nwo.mantini_origin_search': 'Search project scenarios for the map-origin and screenshot calibration profile',
    'nwo.mantini_marker_select': 'Use this marker as the origin of the relative point; Object Root clears the marker',
    'nwo.mantini_bonobo_library': ('action', {
        'REFRESH': 'Refresh personal and shared Bonobo libraries of the selected type',
        'LOAD': 'Load the selected saved library entry. Task sets replace the editor; point and squad libraries can preserve existing matching names',
    }),
    'nwo.mantini_xml_write': ('action', {
        'PERSONAL': 'Save the current selection and its required resources as personal Bonobo XML. Foundry-only tasks require JSON; original Bonobo does not apply relative point frames or roll',
        'EXPORT': 'Export a Bonobo XML bundle including required points and squads. Foundry-only tasks require JSON; original Bonobo reads relative coordinates as world coordinates',
        'PUBLISH': 'Move the selected saved personal entry to the shared library and copy its dependencies. Unsaved editor changes are not included; source-control operations remain manual',
        'UNPUBLISH': 'Move the selected saved shared entry to the personal library, retaining source dependencies. Source-control operations remain manual',
    }),
    'nwo.mantini_settings_import': 'Import Mantini/Bonobo selections and settings into the editor. This does not load a map, run scripts or change the game',
    'nwo.mantini_performance_browse': ('target', {
        '': 'Choose a tag for the selected performance field',
        'SCENARIO': 'Choose the scenario containing the performances to edit; Open Scenario reads its data',
        'COPY': 'Save this edited scenario to a new tag. Scenarios with split resources are not supported by Save Scenario Copy',
        'CHARACTER': 'Choose the character tag for this performance role',
        'WEAPON': 'Choose the weapon tag for this performance role',
        'VEHICLE': 'Choose the vehicle tag for this performance role',
    }),
    'nwo.mantini_performance_edit': ('action', {
        'OPEN': 'Open the scenario performance data for editing. Changes stay in memory until Save Scenario',
        'DISCARD': 'Discard unsaved performance edits and reopen the scenario from disk',
        'BACK': 'Return to the containing performance block', 'HOME': 'Return to the performance list',
        'POINTS': 'Edit this scenario\'s scripting point sets', 'REFRESH': 'Refresh the displayed fields from the in-memory scenario',
        'ADD': 'Add a row to this scenario block; save the scenario to write it to disk',
        'DUPLICATE': 'Duplicate the selected row and its nested data',
        'DELETE': 'Delete this row from the in-memory scenario; Save Scenario makes the change permanent',
        'UP': 'Move this scenario row earlier', 'DOWN': 'Move this scenario row later',
        'SAVE': 'Write performance and point edits to the scenario with a backup. Reload the map before playing the edited definitions',
        'CAST': 'Refresh roles, character types and available scenario squads for the selected performance',
        'PREVIEW': 'Create the configured preview cast. Reach assigns roles by character type; existing scenario squads are not recreated',
        'PLAY': 'Play this performance with the configured preview cast. Save edits, reload the map and create the cast first',
        'STOP': 'Stop the performance started by this preview',
        'ACTIVATE': 'Activate the selected named performance in the loaded scenario, using its scenario cast',
        'STOP_SELECTED': 'Stop the selected named scenario performance',
        'SPAWN_SQUAD': 'Place the selected existing scenario squad in the game; this is not a Mantini-owned preview squad',
        'ERASE_SQUAD': 'Erase actors in the selected existing scenario squad from the game',
        'LOAD_MAP': 'Load the saved performance scenario in TagTest; save edits before loading',
        'RECOMPILE': 'Recompile scripts in the selected tool after saving and loading the scenario',
    }),
}


def operator_description(cls, context, properties):
    entry = OPERATOR_HELP[cls.bl_idname]
    if isinstance(entry, str): return entry
    field, choices = entry
    if cls.bl_idname == 'nwo.mantini_performance_edit' and properties.block:
        return f'Open the {properties.block} block of the selected scenario row'
    return choices.get(getattr(properties, field, ''), choices.get('', cls.bl_label))


TASK_HELP = {
    'GO_TO_VEHICLE': 'Approach and enter the selected seat using a cancellable Reach command script, matching Mantini2 Go To Vehicle. Wakes a braindead preview actor temporarily, restores that setting afterwards, and verifies actual seating. Native seat animations and pathfinding must exist',
    'BOARD_VEHICLE': 'Board the destination Seat. Optional Boarding Seat first approaches that seat when on foot; leave empty when already attached to the vehicle. Completion checks the destination seat and respects Timeout. Native boarding animations and seat links are required',
    'ENTER_VEHICLE': 'Order Squad to enter Vehicle using AI movement. Exit first if already in another seat. Enable Wait for Completion to verify seating; automatic AI seat choices and occupied seats can prevent entry',
    'ENTER_IMMEDIATE': 'Snap Squad into an available matching vehicle seat. Exit first if already seated elsewhere; enable Wait for Completion to verify entry',
    'LOAD_VEHICLE': 'Place actors directly into available matching seats. Combine with Reserve Vehicle to prevent automatic AI seat choices, and enable Wait for Completion to verify seating. Skips approach and entry animations',
    'RESERVE_VEHICLE': 'Prevent AI from entering this vehicle, including normal Enter Vehicle tasks. Load Vehicle can explicitly place actors in reserved seats; disable the reservation to resume AI entry',
    'ANIMATION': 'Play one animation from this squad\'s animation graph and wait for it to finish',
    'ANIMATION_LOOP': 'Loop a custom animation until another action stops it; add Sleep to control how long it plays',
    'WAIT': 'Wait in game ticks; pauses and game speed affect this wait',
    'SPAWN_SQUAD': 'Spawn or respawn every actor in Squad. Use this before other tasks when Spawn at Start is disabled',
    'EQUIPMENT_TARGET': 'Activate deployable equipment such as Drop Shield and place only its new object at Point. Zero Activation Seconds uses five seconds. No Halo 3 throw arc or throw animation; self-effects and holograms use Use Equipment',
    'EQUIPMENT_POINT': 'Face and aim at Point, then activate the current equipment for Seconds. Does not throw or place equipment at the point',
    'USE_EQUIPMENT': 'Activate the actor\'s current equipment for Seconds. Wait for Equipment Ready waits until the previous effect ends and energy fully recharges; Timeout includes that wait. Disable it to report unavailable equipment immediately',
    'EQUIPMENT_PROFILE': 'Apply a starting profile from the loaded scenario. Reset Loadout also resets health, shields and inventory',
    'MOVEMENT_MODE': 'Reach compatibility: patrol forces idle status; combat forces active status; berserk also forces berserking. Default clears both overrides. Walking is separate; these do not exactly reproduce Halo 3 movement modes',
    'GO_TO_POSTURE': 'Move to Point, then enter a posture supported by this character',
    'CHASE': 'Continuously pursue an object-relative point or marker. Wait ends at arrival; otherwise chase continues until Stop Chasing or another movement takes over',
    'FLY_CHASE': 'Continuously pursue an object-relative point using a flight-capable actor or vehicle',
    'FLY_TO': 'Fly to Point using a flight-capable actor or vehicle and a reachable point at flight height',
    'FLY_BY': 'Fly past Point without waiting to settle there',
    'FLY_TO_FACE': 'Fly to Point and face Facing Point',
    'GO_BY': 'Drive past Point across the plane defined by Point and Plane Point; the two points must differ',
    'MOVE_DIRECTION': 'Move Direction degrees for Distance game units while facing Facing degrees. Zero distance turns in place',
    'GRENADE': 'Throw a grenade towards Point. Throw Mode: 0 toss, 1 lob, 2 bounce',
    'MELEE': 'Melee Direction: 0 front, 1 back, 2 offhand, 3 tackle',
    'SHIELD': 'Set shield strength from zero to one and disable shield-stun recovery',
    'COMBAT_STATUS': 'Force combat status: 0 default, 1 idle, 2 alert, 3 active',
    'SCRIPT': 'Run custom HaloScript in a cancellable command thread. Bindings include %ai%, %ai_object%, %point:set/point%, %custom_squad:name% and %get_vehicle_variable:name%',
    'CLEANUP_EXTRAS': 'Remove additional Mantini squads and vehicles; keep User Squad',
    'UNSUPPORTED': 'This legacy command cannot run yet. Inspect its retained parameters, choose a supported replacement or remove the row',
}


def task_description(kind, label):
    return TASK_HELP.get(kind, label + ' for the selected Squad; all actors in that squad receive the task')
