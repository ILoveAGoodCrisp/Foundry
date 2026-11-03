# Mantini standalone app

## Authored H3/ODST squads — 0.10.0

H3 and ODST now spawn prepared scenario squads with `ai_place`, following Mantini2. No `drop_ai` hook or workflow is included. Choose a scenario in **Map Setup**, then **Scenario Squad → Select** in Simple or Advanced mode. Selecting a squad reads its character animation catalog. The scenario supplies its character, loadout, variant, team and spawn positions; Reach retains its dynamic preview controls.

**Create / Respawn** creates the requested User Squad count (1–8). **Run Tasks** supports animation sequences and loops, game-tick Sleep, Weapon Up, invulnerability, braindead, teams, shields, authored-point teleports, named starting profiles and objective/task assignment. Other task targets bind to scenario squads with the same names. The adapter rejects unsupported task kinds before spawning. Use an empty squad with Initially Placed off: Mantini refuses to take over actors already in the selected squad. Salted actor handles and map checks guard subsequent operations and cleanup.

For Teleport to Start / loop Reset Position, select an authored origin in Map Setup or provide `ps_reference/ai_spawn`. Teleport to Destination defaults to `ps_mantini_test/destination`. Other teleport tasks use complete authored `point_set/point` names. Arbitrary XYZ/runtime point creation is not yet available on H3/ODST.

The focused real-game check is `tests/scenario_live.py --kit <kit> --game halo3|halo3odst --report <file>`. It uses a disposable copy of box with character/weapon palette entries referenced by authored squads, plus scripting points. It needs no dummy placed bipeds or Mantini globals. It exercises multiple actors/squads, animation, teleport, pause/stop, occupied-squad refusal and cleanup while preserving unrelated AI. Original scenario bytes are checked unchanged.

Still to port on H3/ODST: movement and cancellable command scripts, vehicle control/boarding, equipment activation/throws, timed squad-spawn tasks, arbitrary points, full debug/camera readback, Follow Character, playlists, performances and follower recovery. H2 retains map controls only; H4/H2AMP remain offline-only.

### Previous milestones

Launch `dist/Mantini/Mantini.exe`; keep the entire `dist/Mantini` folder together. It runs without Blender or a separate Python installation. This build adds verified TagTest launch and map controls for Halo 2, Halo 3 and ODST. Actor spawning and task playback remain Reach-only. The movement, boarding-seat and equipment-recharge improvements from 0.8.0 remain available. The original Simple animation actions, contextual resource selectors, marker browsing and playlists remain available. Screenshot calibration, 3D picking, live camera/debug readback, the blend-screen control, performance editing/casting and library exchange remain available.

The Simple view's Action dropdown now provides all three original Mantini2 modes. **Play Predefined Task Set** runs the loaded job. **Play Animations** reads the chosen character's graph and lets you add animations to an ordered sequence, with Up/Down/Remove controls. **Loop Single Animation** loops a selected animation for the chosen duration (0.1–600 game seconds), then stops it. The **Loop** checkbox repeats the sequence or timed segment; **Reset Position** resets between passes. Pause/game speed affect the timer. Switching actions preserves the loaded task editor. Character/project changes clear animation selections, and Refresh rereads the graph. Action choice and loop duration are remembered between sessions.

In Blender, use **Mantini** beside Tag Test in Foundry's toolbar, or search **Launch Mantini** with F3. The checkout build is found automatically. For an installed copy, set **Foundry Preferences → Halo Tools → Mantini Path** to the executable. The launcher passes the selected editing kit, game and custom tags/data directories. Restart Blender/reload Foundry after installing the updated add-on. The old Mantini N panel remains disabled.

**View → Light Mode / Dark Mode** switches themes. Both themes use the same layout. The theme, view, geometry and User Squad setup are saved to `%APPDATA%/Foundry/Mantini/settings.json`; logs go beside that file. Existing Foundry project configurations are imported read-only. Use Project Setup to add or change a Mantini configuration.

Available in this milestone:

- 56 Blender-independent source modules extracted into `src/mantini_core` and `src/foundry_runtime`, including the legacy readers, runtime, native build profiles, tag readers, screenshot capture, shared map discovery and background/mouse/snapshot launch fixes. Originals remain intact.
- Mantini2-style Simple mode and Bonobo-style Job Creator, with the original six horizontal tabs. Performance now provides Definition and Cast pages for Reach.
- Project selection for H2, H3, ODST, Reach, H4 and H2AMP; custom tags/data roots and searchable tag selection.
- Legacy Mantini2/Bonobo and Foundry preset browsing and opening; task types, arguments, reorder, duplicate, remove and loop start; undo/redo; JSON Save/Save As. Imports retain unknown task XML, squad/point dependencies and metadata.
- Editable squad and point definitions, XML/JSON library import, character variants and animation-list reads, and adding an animation to a job.
- Launch a verified Reach TagTest, load/reset the chosen map, wait for live map readiness and reconnect without replaying tasks. The game continues running while Mantini has focus. Mouse capture starts unlocked; use Ctrl+M in TagTest to toggle it.
- Create/Respawn the main User Squad (up to eight actors), Test Squad with required references, run the current job or a selected animation, and display task/pass progress. Runtime validation checks character/animation, points, squads and seats before running.
- World XY, exact XYZ, game-camera capture and authored scenario-point origins/destinations. Map Setup and origin dialogs keep explanations in tooltips.
- Shared screenshot picker for User Squad origin/destination, manual task points, squad starts and scenario position fields. Four-anchor calibration, recorded-camera height planes and live Reach collision picking produce exact XYZ. Zoom/pan, saved per-scenario views, screenshot fingerprint checks and live object/marker-relative conversion are included.
- Stop Tasks retains the preview; Remove Preview deletes Mantini-owned actors/vehicles and confirms deletion on a subsequent game tick. Pause/resume and speed use game ticks, so paused task waits do not advance.
- Free/follow/player camera controls, actor status and live camera/speed/debug readback. Auto Refresh preserves unapplied edits; Refresh From Tool explicitly replaces them. Debug flags include the Preview Character Only filter. Unknown camera modes and blend channels are reported without inventing a selection.
- Collapsible Animation / Blend controls with five diagnostic views, graph channel selection or typed channel names, numeric inputs and Bonobo's draggable blend pad. Live drags coalesce to the latest position at up to ten writes per second, with matching axes and snapping; both themes and Simple/Advanced views share the same settings.
- **Game / Debug → AI Ignore Player** defaults to on, making all AI disregard players while preserving their relationships with other squads. Toggle it to apply immediately to a ready map; the choice is remembered and reapplied after Mantini map loads/resets and reconnection. This control does not need **Apply Debug**.
- Personal XML saves and dependency-aware XML bundle export for task sets, squads and point sets. Publish/Unpublish moves saved XML between personal and shared libraries; subscribed group libraries are browsable. Conflicting replacements require opt-in and create backups.
- Mantini2 `m2settings.xml` and Bonobo `MantiniPlugin.dat` settings import, with selectable actor/weapon/vehicle choices, per-map origin profiles and optional Mantini2 view/scenario selections. Custom tag roots are respected. Imported origins apply to the next preview/job and are editable in Map Setup.
- Scenario performance definitions, roles/palettes, lines, nested animations/dialogue/sounds/script actions and map point sets. Edits stay in memory until Save Scenario; original indices and unknown native fields are preserved. Backups, external-change checks and embedded-scenario Save Copy are available.
- Performance preview casting (up to 16 created actors), existing scenario squad bindings, Play/Stop, Activate Existing Cast, named performance stop, scenario squad spawn/erase and script recompilation. Live control requires loading the saved scenario through the Performance tab.
- Clear unavailable controls and detailed tooltips. Browsing/editing never launches a game or executes preset scripts; playback is explicit.

### Halo 2, Halo 3 and ODST

Select the project, choose a scenario in **Map Setup**, then **Launch TagTest**. These games now support load/reset, automatic loaded-map detection, pause/resume/game speed, free/player camera commands, AI Ignore Player and live speed readback. Only the TagTest launched by this window is controlled. Reconnection does not replay tasks. **Help → Game Support** explains the selected game's capabilities; unavailable controls keep their explanations in tooltips.

H3/ODST actor creation and task playback use authored squads as described above. H2 actor playback remains disabled. Playlist playback, Follow Character, performance casting, full camera/debug readback, blend controls and live 3D picking remain unavailable on these three games. Offline presets, tags, animation catalogs and calibrated-image picking remain available. Live sessions currently require the kit's own tags/data directories, including H2; custom directories remain available for offline editing. H4 and H2AMP remain offline-only in the standalone app.

#### Port investigation

The installed `hs_doc.txt` files and exact supported TagTest builds were compared with Mantini2's `MantiniTaskMaster.cs` / `TagInfo/MapInfo.cs` and Bonobo's `MantiniCreator.cs`. The key differences are:

| Feature | H2 | H3 / ODST | Reach |
| --- | --- | --- | --- |
| Verified remote commands and loaded-map lookup | Available | Available | Available |
| Bonobo `mantini_create_runtime_squad` / point creation | Absent from installed command list | Absent from installed command list | Available |
| Movement addressing | `cs_*` within an actor command script | `vs_*` explicit actor, plus `cs_*` | Explicit-actor `cs_*` overloads |
| Legacy movement modes | `cs_movement_mode` | `vs_movement_mode` | Compatibility translation |
| Equipment throws | No H3 equipment system | Native `vs_equipment` / `cs_equipment` | Ability use; targeted deployment fallback |
| Standalone actor/vehicle/point backend | Not ported | Authored actors and points; vehicles pending | Implemented |

The original Mantini2 prepares authored squads, vehicle/character palettes and scripting point sets, then places and controls those squads. Bonobo's later creator instead calls the runtime-creation functions. A verified command connection alone does not supply that missing creation layer.

Recommended next steps:

1. Use the user's prepared scenarios and named squads. Extend saved per-scenario bindings where legacy preset aliases differ from authored names; no automatic scenario-copy generation is required for normal use.
2. Extend the H3/ODST task adapter with a cancellable movement runner. Preserve native `vs_equipment` throws and `vs_movement_mode`; validate seat mappings and per-game overloads before porting recovery.
3. Add H2 preparation and an actor command-script runner using its own `cs_*` signatures. H3 equipment tasks must remain unavailable. Its 32-bit runtime and scenario structures need their own implementation.
4. Port native point picking, arbitrary runtime points, camera readback and follower recovery independently, with exact build profiles. Keep capability checks until each feature works on that game.

### Reach workflow

1. Select a Reach project. In **Map Setup**, choose an existing scenario and configure **Edit Origin** if needed. Camera capture requires aiming TagTest's camera at a solid surface; XY/XYZ and scenario points avoid that requirement.
2. Press **Launch TagTest** and wait for **Map ready**. The app selects an exact verified build in the kit root or `original tools`; it does not patch executables on disk or replace `bonobo_init.txt`.
3. Select the User Squad character, variant and optional weapon/vehicle. **Refresh** reads its tags; **Create / Respawn** tests the main setup. **Squads → Test Squad** tests a named squad and its references.
4. Double-click a legacy preset or press **Load Selected**, then **Run Tasks / Run Job**. Simple mode shows the currently loaded job. Editing a running job affects the next run; execution uses the captured task set. Unsupported tasks and unresolved dependencies stop preflight with an explanation.
5. **Stop Tasks** cancels playback while retaining actors. **Remove Preview** schedules owned object deletion; resume simulation if paused so it can finish. **Close TagTest** closes only the process launched by this Mantini window. Closing Mantini instead cleans up and disconnects, leaving TagTest open (a pause set in Mantini is released so cleanup can finish).

The chosen map must already include the character, weapon, vehicle and equipment assets in its active zone. Mantini does not silently edit the scenario or inject missing asset references. Legacy presets that require another scenario are rejected until its map is loaded or their map setup is deliberately changed. Reach live sessions use the kit's own `tags`/`data` directories; custom directory configurations remain available for offline editing.

### Movement, equipment and vehicle tasks

**Move to Point** and **Drive By** retain the legacy script's optional **Near-goal Throttle**, separate from **Tolerance** (arrival distance). Leave throttle empty for the engine default. Ground point movement finishes with a short final approach to satisfy the chosen arrival distance; unreachable points stop at Timeout. Movement, facing and posture orders use the same cancellable command runner.

**Go To Vehicle (Command Script)** now matches Mantini2/Bonobo's yielding approach and animated entry. **Enter Vehicle** remains an ordinary AI request. Enable **Wait for Completion** to keep the next task from starting before the actor reaches the requested seat. Both validate actual seating. A vehicle squad normally spawns with its own driver: use **Exit Vehicle** on that squad and allow the exit to finish before testing entry into its driver seat. An occupied or reserved seat can prevent entry.

**Board Vehicle Seat** has a searchable optional **Boarding Seat** and a **Destination Seat**. For example, an actor with Warthog boarding animations can approach `warthog_b_d` and board `warthog_d`. Leave Boarding Seat empty for an actor already attached to the vehicle. Repeating boarding after reaching the destination does nothing. Use Exit Vehicle before approaching from another seat. Bonobo imports preserve both seat arguments. The vehicle's seat links, occupants and the actor's boarding animations still determine whether native boarding succeeds; the stock Marine graph lacks Warthog boarding animations. Boarding that removes an occupant also requires that occupant to be vulnerable.

**Use Equipment**, **Use Equipment Facing Point** and **Deploy Equipment at Point (Reach)** expose **Wait for Equipment Ready**, on by default. They wait for the current effect to end and for full recharge before activating again. Timeout includes recharge and activation; Stop Tasks cancels a pending activation. Disable the option to report unavailable equipment immediately. Apply Starting Profile can supply equipment from the loaded scenario. The actor also needs its activation animations: the Elite supports Drop Shield, while the stock Marine graph lacks those clips. Targeted deployment still requires spawnable equipment such as Drop Shield and places only the new object; it does not reproduce Halo 3's ballistic throw animation. Self-effects and holograms use Use Equipment.

JSON retains all these options. Unchanged legacy XML rows round-trip; newly authored command entry exports as Bonobo `goToVehicle`. Custom throttle and an edited automatic boarding approach require JSON when Bonobo has no equivalent editable field.

### Live settings and blend screens

**Game / Debug → Auto Refresh** reads camera mode, simulation speed, debug flags and animation/blend settings about every three seconds. It also detects changes made in TagTest. Checkbox and animation-field edits remain local until **Apply Debug** or **Apply Animation Debug**; automatic reads preserve those edits. **Refresh From Tool** explicitly replaces pending choices with actual game values. Camera selections, speed and AI Ignore Player apply immediately. Optional readback failures appear in the status tooltip and do not stop task playback. Native camera detection requires a verified Reach build.

Expand **Animation / Blend** and use the User Squad **Refresh** button to read available channels from its character graph. Choose a **Blend Screen**, or type its name, then drag the pad to apply it live. Left/right is -1/+1 and top/bottom is -1/+1, matching Bonobo. Inputs round to hundredths and snap within 0.03 of a tenth. **Center Blend** applies zero; releasing the mouse or pressing Esc retains the applied value. Numeric inputs and the five diagnostic views use **Apply Animation Debug**. Selecting **None** and applying clears the override. An unknown live channel disables dragging until a channel is selected. Changing maps or reconnecting discards pending drag positions.

Follow Character now uses Bonobo's debug-director transition before selecting the orbit camera. This fixes Reach restoring the player target on the next frame after apparently successful camera commands.

### Screenshot calibration and 3D points

Open **Edit Origin / Destination → Pick Position…**, **Point Sets / Squads → Edit → Pick Position…**, or **Performance → Definition → Pick Position…** beside a position field. Choose a scenario in Map Setup first. Scenario positions use the performance document's own scenario. Picking changes only the open draft: use **Use Point**, confirm the enclosing editor, then Create / Respawn or Run Tasks. Scenario edits still need Apply Fields / Save Scenario and a map reload.

- **Capture + Camera** records the current Reach view and camera together. Use Free Camera, let the view settle, then capture. If it moves during capture, the image remains available for calibration but its camera is discarded. **Game Collision** lets you click a surface and resolve its exact XYZ in the loaded game, without importing geometry into Blender. **Height Plane** intersects that same camera ray with an absolute World Z. Collision uses the current game geometry, so recapture after objects move or the scene changes.
- **Open Image… → Four Anchors** works offline. Enter four known absolute world XY pairs on one horizontal surface and its **World Z**. Use **Click Action → Mark Anchor A–D** to mark their matching image positions, then choose **Pick Point**. A confirmed exact task point can supply an anchor's coordinates with **Use for Anchor**. Anchors must surround the usable area; collinear anchors and picks outside their boundary are rejected.
- Wheel zooms, middle-drag pans and **Fit** restores the full image. **Use Point** is enabled only for a successful selection. A collision miss never becomes an invented ground point. Map/connection changes invalidate pending live results. Camera-based modes require a recorded camera; an ordinary image is not assigned a guessed camera.
- **Save View / Save Copy** stores the calibration, camera, placement mode and a fingerprinted copy of the screenshot under `user/all/mantini/foundry/calibrations`. **Saved View → Load** restores it after reopening the app. Profiles are scoped to their scenario and use the same format as the retained Blender tools. Unsaved views remain available in this Mantini session. Captures remain in the editing kit's screenshot location; saved views own their own image copy.
- Manual world positions subtract Map Origin XY once when copied into the draft. Scenario positions stay absolute. Object-relative points use the selected live object, preview actor/vehicle or marker frame. Origins/destinations expose **Object Relative XYZ** and **Follow Reference**; referenced actors must already exist. Picking a task point confirms it and enables exact XYZ. Inherited squads require disabling Inherit User before giving them a separate position; authored scenario points are edited in Performance.

Calibrated images and saved camera height planes work offline for all project types. Live capture, collision and relative conversion currently require a verified Reach TagTest owned by Mantini. There is no standalone mesh viewport or Blender-geometry raycast; this picker operates directly on screenshots and game collision.

### Bonobo libraries and settings

- **Job Creator → Personal XML…** saves the current edited job to `user/profiles/<Windows user>/mantini`, together with referenced point sets, squads and their parents. Select that saved personal entry and use **Publish** to move it into `user/all/mantini`. **Unpublish** moves the selected saved shared XML back to personal. Moves retain the original XML bytes and leave source dependencies in place. Unsaved editor changes are not included in a move; save Personal XML first. JSON remains the editable save format for tasks without a native Bonobo equivalent.
- **File → Bonobo Libraries…** browses task sets, squads and point sets by personal/shared/subscribed-group scope, with Load Selected and Publish/Unpublish. Squads and Point Sets tabs also provide Personal XML, Export XML and library browsing. Definition import includes reference-only parent squads, and can replace matching definitions explicitly.
- **Export XML…** chooses a folder and previews all output files. Keep the generated `task_sets`, `point_sets` and `squads` folders together. Existing different files are preserved until **Replace Matching Files** is enabled. Replacements and moves create backups under the destination’s `foundry/backups`; read-only source-control files require manual checkout. Bonobo ignores Foundry-only metadata and cannot interpret object-relative coordinate frames. Unsupported native conversions, including custom start/end scripts, fail before writing; use JSON to retain those features.
- **File → Import Mantini Settings…** reviews incoming settings before applying selected groups. Mantini2 display names resolve only when they uniquely identify a tag. Origin profiles preserve existing values by default; explicit replacement backs up the old profile file. Optional camera/action/scenario import changes editor choices only: it neither loads a map nor executes scripts. **Map Setup → Map Origin XY** edits the saved per-scenario offset used for manual points and squad starts; camera/scenario/object-relative coordinates retain their own frames.

### Scenario performance workflow

1. Select a Reach project and open **Performance → Scenario → Open / Reload**. The scenario may use the configured custom tag directory for offline editing. The preset job and scenario draft are separate documents.
2. Use **Definition** to select a performance, edit its fields, or open **Actors**, **Lines** and their nested action lists. **Assign Tag** adds or reuses a character/weapon/vehicle palette entry for a role. **Map Point Sets** edits authored scripting points. **Apply Fields**, navigation and saving commit visible fields into the draft; only **Save Scenario** writes tags. File Save/Ctrl+S saves the scenario while Performance is active; task-set undo/redo is disabled in this tab until performance draft history is implemented. Closing, replacing the draft or switching projects checks unsaved edits. Existing performance and point indices remain fixed because compiled scripts can reference them; role moves remap visible role references.
3. **Save Scenario** backs up the original scenario/resources and rejects saving over external edits. **Save Copy** writes a new embedded scenario without changing the open draft; split-resource Save Copy remains unavailable. Then press **Load Saved Scenario**. It launches an owned Reach TagTest if needed, or reloads the scenario in the current one. Casting checks the scenario/resource fingerprints captured by this load, so saved edits require another load before playback.
4. On **Cast**, choose preview character/weapon/vehicle overrides per role or **Use Scenario Squad**. **Create Preview Cast** replaces Mantini’s current preview; **Play Performance** casts those actors plus selected scenario squads. Reach assigns roles by character type, rather than by list order. Scenario squads must already be spawned; use **Spawn Selected Squad** explicitly if needed. With **Spawn Cast at Game Camera** unchecked, role debug spawn points take precedence over the performance’s XYZ origin/facing. All actor assets must be in the loaded map’s active zone.
5. **Stop Preview Performance** retains its actors; **Remove Preview** removes Mantini’s cast. **Activate Existing Cast** uses the performance’s authored placement rules and scenario actors. **Stop Selected Performance by Name** stops that named performance, while **Erase Selected Squad** explicitly removes the selected scenario squad, including actors not created by Mantini. Global **Stop Tasks** also stops a performance owned by the current preview. **Recompile Scripts** operates on the saved, loaded scenario.

### Contextual task and reference selection

In **Job Creator → Arguments**, choose or type squad, vehicle, point, animation, seat, objective and scenario-task values. The search button reads resources for the current target: a named squad uses its own character or vehicle, while inherited numbered User Squads use the main setup. Teams, movement modes and AI actions have built-in choices; stance and starting-profile search reads tags. Unknown imported values remain editable. Choosing an animation through search also assigns its character graph; choosing an authored scenario point adds its reference to the task set in the same undoable edit. Changing a parent leaves dependent values visible so they can be reviewed instead of silently replaced.

Squad dialogs now have tag browse/search buttons and **Refresh Variants**. Relative point and squad dialogs can search their object/squad reference. Beside **Marker**, browse the configured actor/vehicle model with **Read Tags**, or read the actual model with **Read Live** after spawning. Live lookup supports numbered preview actors, vehicles, players and named scenario objects. Select **Object Root** to clear the marker. Live results are invalidated when the map or connection changes; a catalog name still needs to exist on the actual runtime variant for placement to succeed.

### Playlist workflow

1. Open **Advanced → Job**. Select a library preset and **Add Selected**, use **Add Files** for saved XML/JSON jobs, or **Add Current** after saving the task editor. **Edit Entry** opens its source in Job Creator; save that source before running again.
2. Order, duplicate or remove entries, set **Entry Repeats**, and optionally enable **Loop Playlist**. Playlist undo/redo and save controls are separate from task-set history. File Save/Ctrl+S saves the playlist while Job is active. Removing entries retains their source files.
3. Save the playlist as its own JSON. Entry paths inside the kit are stored relative to the project. Existing Foundry version-1 playlists still open; their default is not to loop. **Check Files** checks saved sources and their map requirements without touching TagTest.
4. Load the required map, configure User Squad and press **Run Playlist**. Task and scenario checks run for every entry before the first preview is replaced. All entries must use that map; playback does not switch maps. Engine-loaded assets are still checked when each preview is created and must be present in the active zone. Each entry retains its actor count, squads, points and Loop Start/Reset Position rules; its playlist repeat count replaces the source job's loop/pass count. The main character/origin come from the current User Squad setup.
5. Playback captures the saved jobs at Run, so edits take effect on the next run. Progress shows entry, task and pass. **Stop Tasks** retains the preview; **Remove Preview** deletes Mantini's owned actors. Reconnecting never resumes a playlist automatically.

**Remaining:** exact Halo 3 movement-mode and ballistic equipment-throw behaviour; broader actor/vehicle combinations for boarding, directional/flying/posture movement, equipment and relative-following recovery; and actor/task playback beyond Reach. Performance follow-ups include split-resource Save Copy, draft undo/redo, and broader mixed/scenario-only cast and nested-action verification. Some advanced task values, including activities/postures and custom scripts, still use typed fields. Source-control integration and subscribed-group management remain external. Extracted runtime code is not a claim that every legacy preset has been validated in the standalone app. H2/H3/ODST now have live map controls; actor playback remains Reach-only. H4/H2AMP support offline preset editing and Blender handoff. Mantini cannot attach to a TagTest owned by Blender or recover ownership after restarting the app.

### Develop and build

Use Windows x64 with Python 3.13. The first build uses PySide6 Essentials 6.12.0, PyInstaller 6.22.3 and Foundry's `blam_tags` 0.1.11 ABI3 wheel. Qt and build dependencies are installed into the local `.venv`.

```powershell
cd G:\Halo\Modding\Foundry\mantini
.\build.ps1
.\run.ps1 --project G:\Halo\Modding\Main\HREK --game reach
```

The build requires the wheel and tag definitions already staged by Foundry's `blender/build_blam_tags.py`. It bundles the definitions, native dependency and their provenance in `dist/Mantini/build-manifest.json`. Generated environments, build products, schemas and test output are ignored by Git.

`packaging/extract.py` copies the dependency closure and rewrites only Python imports. `packaging/source-manifest.json` pins source/output hashes. Packaging uses `--check-staged` to verify that exact snapshot; concurrent changes to Blender's source do not silently change a tested standalone build. Use `--check` to audit upstream drift, then run extraction explicitly and review the diff when adopting shared-runtime changes. During this initial migration, change shared backend behaviour in the original Foundry module rather than independently editing native patch profiles in both trees. A later migration will stage one canonical runtime for both Foundry and Mantini.

For an isolated packaged smoke check:

```powershell
.\dist\Mantini\Mantini.exe --project G:\Halo\Modding\Main\HREK --game reach --smoke-test G:\Halo\Modding\Foundry\mantini\output\smoke\report.json
```

This checks actual widgets, both themes/views, preset round trips, undo/redo, native tag loading and absence of Blender imports. It writes reports/screenshots/settings only under the specified output folder and exits. `tests/test_blender_launcher.py` checks registration, all six argument handoffs and the actual executable launched through Blender's operator; run it in background Blender with `BLENDER_USER_RESOURCES` set inside `mantini/output`.

The targeted live check is `.venv/Scripts/python tests/reach_live.py --exe --kit G:/Halo/Modding/Main/HREK`. It creates a temporary copy of `box.scenario` containing a marine reference, runs the actual executable through launch, two-actor spawning, animation/tasks, pause/stop/removal and map reset, then closes its own TagTest and removes the temporary scenario. It verifies the original scenario and init file remain unchanged. It is opt-in, never run by normal startup.

The focused exchange check is `.venv/Scripts/python tests/check_exchange.py`. It exercises the actual async write/import dialogs in a temporary project: XML dependencies and round trips, publish/unpublish, conflict replacement/backups, settings resolution against custom tag roots, and origin-profile merges. It does not launch a game or write to an installed editing kit.

The focused performance check is `.venv/Scripts/python tests/check_performance.py`: it edits a temporary scenario through the real UI/worker/native tag path, checks role remapping, save/copy/backups, external-change protection and a two-role cast plan. Add `--performances` to `tests/reach_live.py --exe --kit ...` for the opt-in actual Reach preview-cast/play/stop/removal check; its temporary scenario and owned process are cleaned up.

Add `--debug` to `tests/reach_live.py --exe --kit ...` for the focused live camera/debug/blend check. It changes free/player/follow cameras, changes a debug flag externally, verifies draft-preserving automatic refresh and explicit refresh, then sends actual Qt drag events and reads back the final blend inputs. It saves both-theme screenshots and uses the same temporary-scenario and owned-process cleanup.

The 0.5.0 packaged build passed this live Reach check, including unknown-channel handling and a 100-move drag coalesced into one game write. Its packaged startup check loaded 234 presets without errors, imported 56 runtime/native modules without Blender and rendered both themes in both views. These checks do not establish live compatibility with the other games or every preset.

The focused screenshot check is `.venv/Scripts/python tests/check_spatial.py`. It uses a temporary workspace project for an actual Qt image click, four-anchor calibration, map-origin conversion, saved-profile reload, height-plane picking and both themes. Add `--spatial` to `tests/reach_live.py --exe --kit ...` for a real camera/screenshot capture, an image click resolved by Reach collision and a preview actor spawned at the resulting XYZ. The original scenario and init file remain unchanged; the temporary scenario and the check's own TagTest are cleaned up.

The 0.6.0 executable passed that live screenshot/picking/placement check and the offline calibration check passed. Packaged startup also loaded all 234 presets without errors and imported 57 runtime/native modules without Blender. Relative-frame picking and every scenario-position variant have not yet received broader live coverage.

The focused selector/playlist check is `.venv/Scripts/python tests/check_resources_playlist.py --kit G:/Halo/Modding/Main/HREK`. It reads real character/vehicle tags, checks contextual catalogs, point-reference undo, marker filtering and playlist edits/repeats/save/reload, and captures both themes. Writes stay under workspace output. Add `--playlist` to `tests/reach_live.py --exe --kit ...` for live marker browsing of User Squad actor 2, later-entry preflight, entry repeats, changing actor counts, whole-playlist looping and stop/removal. It uses the same temporary-scenario and owned-process cleanup.

The 0.7.0 executable passed that live workflow, including cleanup after a later entry's CREATE fails and after manually respawning a completed playlist's preview. The focused offline selector/playlist check passed. Final packaged startup loaded 234 presets without errors, imported 57 runtime/native modules without Blender and rendered both themes/views. These checks cover the new workflow, not every legacy preset or game.

The Simple-view check is `.venv/Scripts/python tests/check_simple.py --kit G:/Halo/Modding/Main/HREK`. It checks real catalog loading, all three action choices, sequence editing, correct playback dispatch, loaded-job preservation and both themes. Add `--simple` to `tests/reach_live.py --exe --kit ...` to exercise an actual two-animation sequence, a timed native animation loop, repeat, stop and removal in the packaged app.

The 0.7.1 executable passed that Simple-view Reach workflow and packaged startup; the offline Simple UI check also passed. Both animation actions retain the loaded task set. Startup still reads 234 presets without errors and imports 57 runtime/native modules without Blender.

Add `--legacy` to `tests/reach_live.py --exe --kit ...` for the focused movement, vehicle and equipment workflow. Its disposable scenario includes Marine, Elite, Warthog and Drop Shield references plus a starting profile. The check runs precise ground movement, animated driver entry, occupied-seat boarding with an Elite, and two targeted Drop Shield activations separated by automatic recharge waiting. It removes the preview, closes its own TagTest and deletes the temporary scenario; the original scenario and init file are checked unchanged.

The 0.8.0 source and packaged executable passed that workflow. Focused checks also passed legacy command/throttle import, command-entry XML export, new field selection and JSON round-trip. Packaged startup loaded 234 presets without errors, imported 57 runtime/native modules without Blender and rendered both themes/views. These checks cover the described actor/vehicle/equipment combination, not every legacy preset.

The 0.9.0 source and packaged app passed live map/control checks in H2 (`H2EKHalo`, `scenarios/test/lightmap/lightmap`), H3 and ODST (their `levels/test/box/box` scenarios). Checks cover connection, native map detection, advancing ticks, AI Ignore Player, free/player camera command acceptance, speed readback, pause/resume, reset and process cleanup. These checks do not claim camera-mode readback or actor playback on those games. H2 required canonical backslash tag paths for `game_start`; its first forward-slash load did not become ready.

The packaged Reach regression also passed two-actor spawning, animation/sleep/weapon/teleport tasks, pause/stop/removal and reset; the temporary scenario was removed and the original scenario/init file remained unchanged. Packaged startup still loaded all 234 presets without errors and rendered both themes/views. Six-game UI checks confirm launch availability and separate actor/debug/follow capability gates.

For an opt-in older-game check, launch with `--project <kit> --game halo2|halo3|halo3odst --preset <job.json> --game-check <report.json>`. The preset supplies an existing scenario; this check does not execute its tasks or edit its tags. Settings and reports go beside the requested report, and only the check's own TagTest is closed. The implementation is `src/mantini_app/game_check.py`.

## Design proposal and remaining roadmap

Build a standalone Windows application named **Mantini.exe**, with all new application source under `G:\Halo\Modding\Foundry\mantini`. Reuse Foundry's existing Python task, preset and runtime implementation. Match Mantini2 and Bonobo Mantini's original interface organization, terminology and workflows as closely as possible, making targeted usability improvements where they help.

The old Blender Mantini panel, playback operators, property registration and background polling do not start with Foundry. All existing implementation files remain in place. The standalone launch operator is available. The sections below describe the full design target; the milestone above records what currently works.

## Technology choice

Use **Python with PySide6 and Qt Widgets**. PySide6 is Qt's official Python binding. The important project-specific advantage is retaining the existing Python engine code, including its verified native operations and legacy-format readers. Qt provides the desktop controls needed for resizable panes, task lists, parameter forms and custom picking widgets. [Qt for Python documentation](https://doc.qt.io/qtforpython-6/).

Package a Windows x64 application with **PyInstaller**, initially as a portable folder containing `Mantini.exe`, its Python runtime, native libraries and resources. Users would not need Blender or a separate Python installation. PyInstaller supports this self-contained distribution; its single-file mode extracts bundled support files at startup, so the folder build is preferable for the first releases and native-dependency troubleshooting. Select and pin the Python, Qt and packaging versions after checking compatibility with the `blam_tags` wheel. [PyInstaller packaging documentation](https://pyinstaller.org/en/stable/operating-mode.html).

| Alternative | Assessment |
| --- | --- |
| Python and PySide6 | Recommended: keeps the existing backend in the same language and process as the interface. |
| C# and WPF | Fits Windows and the original Bonobo interface, but requires porting the Python backend or managing a separate Python worker and communication protocol. The repository's existing Foundry launcher uses .NET Framework 4.8; that does not require the new Mantini app to use it. |
| Web interface in a desktop wrapper | Feasible, but adds a frontend/backend boundary without a clear benefit for these desktop editing controls. |

WPF remains a reasonable alternative if matching the existing C# application stack becomes the overriding priority. [Microsoft WPF overview](https://learn.microsoft.com/en-us/dotnet/desktop/wpf/overview/).

## Interface and workflow

Use Mantini2 as the reference for the compact Simple view, and Bonobo Mantini as the reference for the expanded editor and later features. Preserve familiar control names, grouping, placement and selection behaviour. Use the supplied screenshots alongside the original WinForms and XAML definitions as the layout specification.

**Compact Simple view:** keep Character, Variant, Weapon and Weapon Up together at the upper left. Place Action, category/preset selection, Loop, Reset Position and the prominent Run Tasks control beneath them, followed by Load Map and Reset Map. Keep game speed, pause, camera, preview removal, debug toggles and status in the right-hand panel. Preserve Show Debug Panel and access to the expanded editor. Switching views must preserve the selected setup and unsaved work.

**Expanded editor:** follow Bonobo's horizontal tabs in their original order:

| Tab | Layout and behaviour to preserve |
| --- | --- |
| Play Animations | Squad setup, job options and spawn controls on the left; animation selection/set in the centre; Play and Clear beside the set; debug controls on the right. |
| Job | User Squad setup, job options and Mantini Origin on the left; task-set selection and Run Job in the centre; debug controls on the right. |
| Job Creator | The same left setup and right debug areas. Task-set selection and management occupy the upper centre; task types, ordered tasks and arguments occupy three adjacent columns below. Keep New, Duplicate, Remove, Publish and Unpublish with the task-set selection. |
| Squads | Named squad selection and its editable setup, retaining the User Squad terminology and relationships used by task arguments. |
| Point Sets | Point-set and point selection with position/facing editing and access to screenshot selection. |
| Performance | Scenario performance selection, editing and casting. Keep this distinct from task-set jobs. |

Preserve explicit task buttons such as Duplicate, Remove, Up, Down and Set Loop Start. Add drag-and-drop and shortcuts as supplementary interactions. Retain category/character filtering, the distinction between personal and published sets, and contextual argument editors. Preserve the original prominence of playback controls and the visible loop boundary.

Keep map setup, settings and library exchange accessible through compact menus and the relevant editors. Add project and tool selection in a compact strip above the original layout. Keep speed, camera, animation debug, the two-dimensional blend control and live map/status information beside the work they affect.

Usability improvements should retain those relationships:

- Resizable panes, remembered window geometry, readable DPI scaling and keyboard focus.
- Searchable tag, animation, preset and argument selectors, with browse/search buttons where applicable.
- Undo/redo for editor changes, an unsaved-change indicator and recoverable drafts.
- Clear missing-resource and unsupported-feature feedback, task progress and responsive cancellation.
- Consistent tooltips and field descriptions, keeping instructional paragraphs out of the main interface.

Use familiar desktop controls and restrained styling. Match the original density and visual hierarchy while accommodating modern displays. Change labels where the platform or behaviour requires it: for example, Xbox Status becomes Tool Status, and preview removal must identify its scope. Keep pause, task cancellation and preview deletion distinguishable without moving them away from the original playback area.

Before connecting the new interface to the runtime, build the Simple view and Job Creator layout with representative presets and compare their control placement and workflows against the originals. Repeat that comparison as each remaining tab is added. UI completion includes matching those workflows as well as exposing the underlying features.

The principal local references are [Mantini2 SimpleForm](G:/Halo/Modding/Digsite/SourceTools/reach_tools_source/Mantini2/Mantini2/Forms/SimpleForm.designer.cs), [Bonobo MantiniPanel](G:/Halo/Modding/OtherProjects/Bonobo-Midnight/LibrarianPlugin/Mantini/MantiniPanel.xaml) and [Bonobo JobCreatorPanel](G:/Halo/Modding/OtherProjects/Bonobo-Midnight/LibrarianPlugin/Mantini/JobCreatorPanel.xaml). These define the compact controls, tab structure and expanded task-editing layout respectively.

The first complete workflow should be: select an editing kit and scenario, launch TagTest, select a character or legacy preset, resolve missing tags/points/squads, create the preview, run the tasks, inspect the result, and remove only Mantini's objects. A preset should identify missing map resources before execution. Do not silently choose a presumed universal Mantini scenario.

Use a Qt canvas for screenshot calibration, point picking and the draggable blend pad. Reuse the existing coordinate calculations, camera capture and engine collision picking. Blender viewport and imported-geometry picking need a replacement or an optional later Blender bridge; they cannot simply be carried into the executable. A separate 3D scene renderer is outside the first release.

## Source layout and reuse

Proposed layout inside this folder:

```text
mantini/
  README.md
  pyproject.toml
  src/
    mantini_app/        # Desktop windows, widgets and application services
    mantini_core/       # Tasks, squads, presets, playback and editor state
    foundry_runtime/    # Shared sessions, verified process patches and tag access
  tests/
  packaging/           # Mantini.spec, resource manifest and build scripts
  resources/           # Application icons and bundled metadata
```

| Existing implementation | Migration approach |
| --- | --- |
| `mantini_tasks`, `mantini_commands`, `remote_mantini`, playlist and recovery modules | Retain behaviour and move to the standalone core; separate task data from runtime dispatch where necessary. |
| Legacy XML, library, exchange and settings modules | Reuse readers, exporters and validation; preserve original files and existing JSON formats. |
| Spatial, pose, references, camera and live-state modules | Reuse calculations and native operations; replace Blender timers and display code with application services. |
| `reach_remote`, protocol modules, process patches and build profiles | Extract a shared runtime used by the executable and Foundry's HaloScript integration. Preserve build verification, request ordering and cancellation. |
| Tag backend and metadata readers | Package the needed `blam_tags` wheel, schemas and reader dependency closure. Respect configured tags/data directories, including H2 configurations. |
| `haloscript_mantini*`, performance UI and `mantini_help` | Rebuild the UI with Qt models and widgets; reuse the field descriptions and task terminology. |

Keep the current Blender files intact during initial extraction. Establish one canonical shared runtime under `mantini/src/foundry_runtime`, then have the build stage that package for both applications. Keep compatibility modules at the old import locations when needed. Avoid maintaining two independently edited sets of native patch profiles.

The executable must not import `io_scene_foundry.__init__`, which imports Blender, or depend on an installed add-on through `sys.path`. Audit transitive imports as part of extraction. A normal Python process must be able to import the core, read a preset and inspect tags without `bpy`, `gpu` or `mathutils`.

## Runtime and project ownership

Use one desktop application process with the existing queued session workers. Keep the Qt thread responsible for UI updates; perform tag reads and game requests off that thread. Replace the current Blender timer responsibilities with services for job progression, map/debug refresh, recovery and capture. Preserve bounded requests and the rule that reconnecting never replays an uncertain command.

Initially launch tools from Mantini itself. Foundry's current session registry lives inside its Blender process, so an executable cannot automatically take over a session launched there. Cross-application session sharing needs an explicit bridge and single-controller ownership; defer that until the standalone workflow is reliable.

Import existing Foundry project records without silently changing their configuration. Store Mantini window layout, recent projects, logs and recovery drafts in its own application-data directory. Continue to read legacy project libraries such as `user/all/mantini`; support existing personal/shared libraries and explicit saves. Confirm unsaved editor changes when closing, clean up Mantini-owned preview resources where possible, then detach. Leave TagTest open unless the user explicitly closes it.

## Support across games

Keep project browsing and preset editing available for H2, H3, ODST, Reach, H4 and H2AMP. Reuse the existing HaloScript transport support only for its verified tool builds. **Live Mantini actor playback currently exists only for Reach**, and some native features require specific Reach builds.

Represent capabilities by game, executable build and feature: basic commands, runtime squads, movement, equipment, performances, map/camera readback and native point picking. A missing capability should explain why its control is unavailable. A successful connection alone must not enable all task types.

For actor playback, prioritize H3 and ODST, then H2 as requested; H4 and H2AMP follow. Confirm each game's command signatures, team values and native requirements before enabling its operations. Reaching the same task behaviour in another engine is a port, separate from building the desktop interface.

## Development order

| Phase | Deliverable and completion check |
| --- | --- |
| 1. Extract and package | Create the source packages and project model. Build the original-style Simple and Job Creator layouts with representative data, checking them against Mantini2/Bonobo before wiring playback. Produce a portable executable that starts without Blender, reads a legacy preset and inspects a tag. Verify packaged native dependencies early. |
| 2. Reach workflow | Implement project/map selection, owned tool launch, connection status, Simple mode, create/respawn, run/stop and cleanup. Complete one installed preset from launch through removal. |
| 3. Advanced editing | Port the task list and parameters, multiple squads, vehicles, equipment, custom scripts, playlists and JSON/XML save/load. Re-run representative legacy presets. |
| 4. Bonobo tools | Add library publishing/settings import, performance editing, map/debug readback, origin offsets, screenshot calibration, point selection and blend control. Carry forward supported recovery features. |
| 5. Release and game ports | Check shutdown, disconnect and reconnect behaviour; package a release that runs outside the development checkout. Add other games through the capability model, with focused live checks for each newly enabled feature. |

Test the boundaries affected by migration: packaged startup, imports without Blender, preset round-trips, the UI-to-worker handoff, process ownership and cleanup. Reuse the existing runtime regressions. The first usable milestone should deliver an executable that can complete a small Reach workflow before expanding into every editor feature.

Remaining parity work carries forward: exact legacy movement modes and ballistic equipment throws, broader animated vehicle entry/boarding coverage, Bonobo source-control/group subscriptions, split-resource scenario Save As, and broader live verification. The standalone migration should not promise to resolve those merely by relocating the interface.
