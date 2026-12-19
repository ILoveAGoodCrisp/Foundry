"""Animation sources and scripted playback for Halo 1 and Halo 2 cinematics."""
from collections import defaultdict
from contextlib import ExitStack
from hashlib import blake2s, file_digest
import json
from math import degrees, radians
from pathlib import Path
import re
from types import SimpleNamespace

from mathutils import Euler, Matrix, Quaternion, Vector

from .. import utils
from ..coordinate_system import placement_matrix
from ..exceptions import ExportCancelled
from ..game.camera_fov import (
    HALO1_CINEMATIC_OBSERVER_HFOV, HALO2_CINEMATIC_ASPECT, HALO2_SCRIPT_FOV_RANGE,
    cinematic_render_aspect, halo1_camera_point_hfov, halo1_cinematic_render_hfov, halo2_cinematic_render_hfov,
    halo2_cinematic_script_hfov,
)
from ..legacy import jms_format as jms
from ..legacy.mirror import mirror_rotation, mirror_vector
from ..tags.animation_graph import AnimationGraphTag
from ..tags.animation_names import compiled_animation_name_key
from ..tags.backend import TagDocument, read_only_tags
from ..tags.cinematic_cues import (
    CUE_PROPERTIES, HALO1_SCREEN_TYPES, HALO1_SHOT_TREATMENT_FIELDS, HALO2_RENDER_TYPES, REFLECTION_RESETS,
    environment_script, halo1_shot_treatment, move_attached_objects_script, screen_treatment_script,
)
from ..tags.cinematic_lighting_profile import active_assignment, halo2_light_commands
from ..tags.cinematic_script import custom_cinematic_script, script_from_text
from ..tags.cinematic_weapon import player_weapon_clone_markers, player_weapon_clone_script
from ..tags.model import ModelDocument
from ..tags.object import ObjectDocument
from ..tags.scenario import ScenarioCameraPoint, ScenarioDocument, ScenarioMarkerPlacement
from ..tags.scenario_markers import block_definition
from ..tags.scenario_objects import name_metadata, native_object_type, object_identifier, object_types, placement_path
from .cinematic import camera_rotation_from_axes
from .halo1_camera_points import CameraSample, fit_camera_points

H2_ANCHOR = r'scenarios\objects\cinematics\cinematic_anchor\cinematic_anchor.scenery'
SCRIPT_NAME_LIMIT = 31
OBJECT_NAME_LIMIT = 31
CAMERA_GRAPH_NODE = 'camera01'
SCENARIO_ACTOR_SOURCES = {'USE', 'CREATE_ANEW'}
PLAYER_ACTOR_SLOTS = {'PLAYER_1': 0, 'PLAYER_2': 1}
PLACEMENTS = {'.biped': ('bipeds', 'biped palette'), '.vehicle': ('vehicles', 'vehicle palette'),
              '.scenery': ('scenery', 'scenery palette')}
COMMON_SCRIPT_EVENTS = {'CUSTOM', 'DESTROY', 'DAMAGE_OBJECT', 'SET_PERMUTATION', 'FADE_IN', 'FADE_OUT',
                        'SET_TITLE', 'SHOW_HUD', 'HIDE_HUD', 'PLAY_SOUND', 'SOUND_CLASS_GAIN', 'SET_GRAVITY'}
HALO2_SCRIPT_EVENTS = {'HIDE', 'UNHIDE', 'OBJECT_CANNOT_DIE', 'OBJECT_CAN_DIE', 'SET_VARIANT', 'SET_REGION_STATE',
                       'SOUND_ENABLE_DUCKER', 'SOUND_DISABLE_DUCKER', 'WEAPON_TRIGGER_START', 'WEAPON_TRIGGER_STOP'}
OBJECT_SCRIPT_EVENTS = {'DESTROY', 'DAMAGE_OBJECT', 'SET_VARIANT', 'SET_PERMUTATION', 'SET_REGION_STATE',
                        'HIDE', 'UNHIDE', 'OBJECT_CANNOT_DIE', 'OBJECT_CAN_DIE', 'PLAY_SOUND',
                        'WEAPON_TRIGGER_START', 'WEAPON_TRIGGER_STOP'}


def _placement_blocks(game):
    return {'.' + extension: (block, palette) for block, palette, extension, _ in object_types(game)}


def anchor_pose(export, scene):
    if scene.anchor is None:
        return Matrix.Identity(4)
    # The anchor moves the level geometry in Blender. Invert it to place the
    # authored camera and actors back into the unshifted level in game.
    return placement_matrix(scene.anchor.matrix_world.inverted(), 1, export.rotation_correction, marker=True)


def camera_anchor_matrix(placement):
    position, (yaw, pitch, roll) = placement
    matrix = Euler((roll, -pitch, yaw), 'XYZ').to_matrix().to_4x4()
    matrix.translation = Vector(position) * 100
    return matrix


def transform_animation_roots(animation, parents, matrix):
    tracks = []
    rotation = matrix.to_quaternion()
    for name, positions, rotations, scales in animation.legacy_tracks:
        if parents[name] == -1:
            positions = [value for index in range(0, len(positions), 3)
                         for value in matrix @ Vector(positions[index:index + 3])]
            relative = []
            for index in range(0, len(rotations), 4):
                x, y, z, w = rotations[index:index + 4]
                result = rotation @ Quaternion((w, x, y, z))
                relative.extend((result.x, result.y, result.z, result.w))
            rotations = relative
        tracks.append((name, positions, rotations, scales))
    animation.legacy_tracks = tracks


def actor_end_hold(game, tag_path):
    if game != 'halo1':
        return 0
    extension = Path(tag_path).suffix.lower()
    if extension == '.scenery':
        # Scenery stops on the penultimate compiled sample. Repeat the final pose.
        return 1
    # Halo 1 unit animations report frame_count - frame_index - 2 ticks
    # remaining. Keep the final pose available through the camera cut.
    return 2 if extension in {'.biped', '.vehicle'} else 0


def check_source_frames(path, expected, *, end_hold=0):
    """Reject stale sources before compiling a changed shot from Tags Only."""
    try:
        with path.open(encoding='utf-8-sig') as stream:
            version = int(stream.readline())
            if version >= 16394:
                stream.readline()  # Node checksum precedes the frame count.
            count = int(stream.readline())
            fps = int(stream.readline())
    except (OSError, ValueError) as exc:
        raise ExportCancelled(f'Cannot read cinematic animation source {path}') from exc
    if fps != 30 or count != expected + 1 + end_hold:
        raise ExportCancelled(f'{path.name}: cinematic source no longer matches the shot. Run Full Export')


def _halo1_camera_world_pose(export, position, rotation):
    position = position * export.halo_transform_scale
    if export.mirror:
        position = Vector(mirror_vector(position))
        x, y, z, w = mirror_rotation((rotation.x, rotation.y, rotation.z, rotation.w))
        rotation = Quaternion((w, x, y, z))
    return position, rotation


def _camera_frame_pose(frame, world_scale, anchor, anchor_rotation):
    """Return the camera pose in authoring units, with the level anchor applied."""
    position = Vector(frame.position) / world_scale
    rotation = camera_rotation_from_axes(frame.forward, frame.up)
    if anchor is not None:
        position = anchor @ position
        rotation = anchor_rotation @ rotation
    return position, rotation


def camera_skeleton(export, directory):
    folder = 'models' if export.target_game == 'halo1' else 'render'
    path = directory / folder / (directory.name + '.jms')
    skeleton = jms.JMS(name=directory.name, version=export.jms_version)
    skeleton.nodes = [jms.Node(CAMERA_GRAPH_NODE, -1, jms.Transform((0, 0, 0, 1), (0, 0, 0)))]
    skeleton.checksum = export.legacy_node_checksum(skeleton.nodes)
    return path, skeleton


def camera_sources(export, write, outputs, inventories):
    scene = export.cinematic_scene
    directory = Path(export.asset_path, 'camera', scene.scene_settings.name)
    halo1 = export.target_game == 'halo1'
    extension = '.jmw' if halo1 else '.jmm'
    skeleton_path, skeleton = camera_skeleton(export, directory)
    node = skeleton.nodes[0]
    names = set()
    needs_graph = False
    pose = anchor_pose(export, scene) if halo1 else None
    pose_rotation = pose.to_quaternion() if halo1 else None
    previous = next((item['shots'] for item in (export.classic_previous or {}).get('scenes', ())
                     if item['id'] == scene.scene_settings.name), ())
    for shot in scene.shots:
        if halo1:
            use_points = (shot.camera.nwo.cinematic_halo1_camera_mode == 'POINTS' if shot.in_scope else
                          shot.index < len(previous) and bool(previous[shot.index].get('camera_points')))
            if use_points:
                if shot.in_scope and export.classic_playback is None and export.export_settings.export_mode != 'GRANNY':
                    raise ExportCancelled('Link a cinematic scenario to export Halo 1 camera points')
                continue
        name = f'shot_{shot.index + 1:02d}'
        path = directory / 'animations' / (name + extension)
        inventories[directory].add(path)
        names.add(name)
        if not shot.in_scope:
            continue
        needs_graph = True
        if not write:
            if not path.is_file() or not skeleton_path.is_file():
                raise ExportCancelled(f'No cinematic camera source for {scene.name}, {name}. Run Full Export first')
            check_source_frames(path, shot.frame_count)
            continue
        positions, rotations, scales = [], [], []
        for index, frame in enumerate(shot.frames):
            position, rotation = _camera_frame_pose(frame, export.halo_transform_scale, pose, pose_rotation)
            if halo1 and shot.index == 0 and index == 0:
                export.cinematic_camera_openings[scene.scene_settings.name] = _halo1_camera_world_pose(export, position, rotation)
            positions.extend(position)
            rotations.extend((rotation.x, rotation.y, rotation.z, rotation.w))
            scales.extend((1, 0, 0, 0, 1, 0, 0, 0, 1))
        animation = SimpleNamespace(frame_count=shot.frame_count,
                                    legacy_tracks=[(node.name, positions, rotations, scales)])
        parents = {node.name: -1}
        outputs.append((path, export.cinematic_jma_text(animation, [node], parents)))
    if needs_graph:
        if write:
            outputs.append((skeleton_path, skeleton))
        export.cinematic_camera_graphs[directory] = names


def _set_cinematic_compression(graph, clips):
    if graph.game == 'halo1':
        graph.set_halo1_compression(compress_all=False, force_idle=False)
    else:
        graph.set_compression((SimpleNamespace(name=clip, compression='Uncompressed') for clip in clips), 'none')
    return graph.tag_has_changes


def compile_classic_graph(export, path, clips, nodes, *, label='cinematic animation graph'):
    halo1 = export.target_game == 'halo1'
    destination = export.tags_dir / path
    verb = 'animations' if halo1 else 'model-animations'
    options = {'input_data': b'y\n'} if halo1 else {}
    event_level = export.export_settings.event_level
    keys = {compiled_animation_name_key(clip, export.target_game): clip for clip in clips}

    def configure(graph, *, verify=False):
        names = {compiled_animation_name_key(name, export.target_game): name
                 for name in graph.animation_names()}
        if verify:
            missing = sorted(clip for key, clip in keys.items() if key not in names)
            if missing:
                raise ExportCancelled(f'{path}: Tool did not compile {", ".join(missing)}')
            if nodes is not None and graph.get_nodes() != nodes:
                raise ExportCancelled(f'{path}: compiled skeleton does not match the source')
        return _set_cinematic_compression(graph, [names[key] for key in keys if key in names])

    if destination.is_file():
        with AnimationGraphTag(path=path) as graph:
            configure(graph)
    print(f'--- Compiling {label}: {path}')
    export._run_import_tool([verb, path.parent], event_level=event_level, **options)
    if not destination.is_file():
        raise ExportCancelled(f'Tool did not create the {label}: {path}')
    with AnimationGraphTag(path=path) as graph:
        compression_changed = configure(graph, verify=True)
    if compression_changed:
        # New clips only acquire desired compression fields on the first import.
        export._run_import_tool([verb, path.parent], event_level=event_level, **options)


def _write_graph_tags(export):
    halo1 = export.target_game == 'halo1'
    suffix = '.model_animations' if halo1 else '.model_animation_graph'
    jobs = {path.relative_to(export.data_dir) / (path.name + suffix): (clips, [CAMERA_GRAPH_NODE])
            for path, clips in export.cinematic_camera_graphs.items()}
    for path, actor in export.cinematic_graph_actors.items():
        clips = {anim.name for scene in export.cinematic_scenes
                 for anim in scene.actor_animations.get(actor, ())}
        jobs[Path(path)] = clips, None if halo1 else list(actor.node_order)
    for path, (clips, nodes) in jobs.items():
        compile_classic_graph(export, path, clips, nodes)
        if halo1:
            # Tool sets the flag for JMW. Older actor JMM sources may still
            # be present when recompiling tags or exporting a single shot.
            sources = export.data_dir / path.parent / 'animations'
            legacy_clips = {clip for clip in clips if (sources / (clip + '.jmm')).is_file()
                            and not (sources / (clip + '.jmw')).is_file()}
            if legacy_clips:
                with AnimationGraphTag(path=path) as graph:
                    graph.set_world_animations(legacy_clips)


def write_tags(export, pending_sources=()):
    def write_animations():
        for outputs, inventories in pending_sources:
            export.write_cinematic_sources(outputs, inventories)
        _write_graph_tags(export)

    if export.target_game == 'halo1' and export.classic_playback is not None:
        write_playback(export, write_animations=write_animations)
    else:
        write_animations()
        if export.classic_playback is not None:
            write_playback(export)


def playback_file(asset):
    asset = Path(asset)
    return asset / (asset.name + '.cinematic.json')


def read_playback(path):
    with Path(path).open(encoding='utf-8') as stream:
        record = json.load(stream)
    if (not isinstance(record, dict) or record.get('version') not in {1, 2, 3} or record.get('game') not in {'halo1', 'halo2'}
            or not isinstance(record.get('scenes'), list)):
        raise ValueError(f'{path}: unsupported Foundry cinematic data')
    return record


def prepare_playback(export, selected, scenes):
    settings = export.export_settings
    link = export.scene_settings.cinematic_scenario.strip()
    export.classic_playback = None
    export.classic_previous = None
    export.classic_scenario_actors = None
    if settings.export_mode == 'GRANNY':
        return
    if not link:
        print('Link a scenario to generate cinematic playback and import data')
        return
    resolved = (export.tags_dir / link).resolve()
    if (not resolved.is_relative_to(export.tags_dir.resolve())
            or resolved.suffix.lower() != '.scenario' or not resolved.is_file()):
        raise ExportCancelled(f'Cinematic scenario does not exist in the tags directory: {link}')
    relative = resolved.relative_to(export.tags_dir.resolve())
    asset = export.asset_path_relative
    prefix = playback_prefix(asset)
    scene_names = [scene_prefix(prefix, item.name) for item in scenes]
    reserved = {prefix + '_' + key for key in (
        'reset_hud', 'begin', 'end', 'scenes', 'play', 'start', 'debug', 'revision')}
    if len(scene_names) != len(set(scene_names)) or reserved.intersection(scene_names):
        raise ExportCancelled('Cinematic scene IDs must produce distinct HaloScript names')
    source = export.data_dir / _script_path(relative, prefix)
    if source.is_file() and _source_owner(source) != _ownership_header(asset):
        raise ExportCancelled(f'A script already uses {source.name}. Rename this cinematic asset')
    if export.target_game == 'halo2' and not (export.tags_dir / H2_ANCHOR).is_file():
        raise ExportCancelled(f'Halo 2 cinematic anchor scenery is missing: {H2_ANCHOR}')
    scenario = relative.as_posix()
    path = playback_file(export.asset_path)
    previous = None
    if path.is_file():
        try:
            previous = read_playback(path)
        except (OSError, ValueError) as exc:
            raise ExportCancelled(f'Cannot read cinematic export data: {exc}') from exc
        if (previous['game'] != export.target_game or previous['asset'].casefold() != Path(asset).as_posix().casefold()
                or previous['scenario'].casefold() != scenario.casefold()):
            previous = None
    export.classic_previous = previous
    full = (settings.cinematic_scope == 'BOTH' and not export.current_shot_only
            and not settings.selected_cinematic_objects_only)
    nwo = export.scene_settings
    version = 3 if export.target_game == 'halo1' else 2
    if previous is not None and previous['version'] < version:
        if not full or len(selected) != len(scenes) or settings.export_mode != 'FULL':
            raise ExportCancelled('Run a Full Export of all scenes to update the cinematic anchor and actor animations')
    if not full or len(selected) != len(scenes):
        if previous is None:
            raise ExportCancelled('Run a Full Export of all scenes and shots before using a limited export')
        expected = [item.name for item in scenes]
        if [scene['id'] for scene in previous['scenes']] != expected:
            raise ExportCancelled('The cinematic scene list changed. Export all scenes to update playback')
        if (previous['scale'], previous['forward']) != (nwo.scale, nwo.forward_direction):
            raise ExportCancelled('The cinematic coordinate system changed. Export all scenes to update playback')
    export.classic_playback = {
        'version': version, 'game': export.target_game, 'asset': Path(asset).as_posix(),
        'scenario': scenario, 'scale': nwo.scale, 'forward': nwo.forward_direction,
        'debug_bsp': nwo.cinematic_bsp.strip().replace('\\', '/'),
        'letterbox': not nwo.cinematic_disable_letterbox,
        'header': _script_body(nwo, 'cinematic_header'),
        'footer': _script_body(nwo, 'cinematic_footer'),
        'skip': _script_body(nwo, 'cinematic_skip_footer'),
        'scenes': list(previous['scenes']) if previous is not None else [],
    }
    export.classic_scene_order = [item.name for item in scenes]
    export.classic_subtitle_ids = set()
    with ScenarioDocument(relative, tags_root=export.tags_dir, game=export.target_game, must_exist=True) as parent:
        export.classic_object_names = _scenario_object_names(parent, export.classic_playback['scenes'])
        if export.target_game == 'halo2':
            export.classic_subtitle_ids = _subtitle_ids(parent)
    if previous is not None and not full:
        for field in ('scale', 'forward', 'letterbox', 'header', 'footer', 'skip'):
            export.classic_playback[field] = previous[field]


def _linear_keys(values, tolerance):
    """Keep endpoints and the samples needed to follow the original curve."""
    if not values:
        return []
    if max(values) - min(values) <= tolerance:
        return [(0, values[0])]
    keep = {0, len(values) - 1}
    spans = [(0, len(values) - 1)]
    while spans:
        first, last = spans.pop()
        start, end = values[first], values[last]
        error, sample = max(((abs(values[index] - (start + (end - start) * (index - first) / (last - first))), index)
                             for index in range(first + 1, last)), default=(0., first))
        if error > tolerance:
            keep.add(sample)
            spans.extend(((first, sample), (sample, last)))
    return [(index, values[index]) for index in sorted(keep)]


def _halo2_fov_keys(shot, aspect, label):
    authored = [frame.horizontal_fov for frame in shot.frames]
    native = [degrees(halo2_cinematic_script_hfov(radians(angle), aspect)) for angle in authored]
    minimum, maximum = (degrees(halo2_cinematic_render_hfov(limit, aspect)) for limit in HALO2_SCRIPT_FOV_RANGE)
    if authored and (min(authored) < minimum or max(authored) > maximum):
        utils.print_warning(f'{label}: Halo 2 can match horizontal FOVs from {minimum:.2f} to {maximum:.2f} degrees. '
                            'Playback uses the nearest supported angle.')
    # Halo 2 interpolates the script angle. Choose key times in that space
    # while retaining the Blender angles in the playback manifest.
    return [(index, authored[index]) for index, _ in _linear_keys(native, .025)]


def _halo2_dof_keys(frames):
    # Halo 2 has one near/far separation, with one amount on either side.
    # Keep the Blender sharp band clear by blurring one side per shot.
    # Prefer the background when the shot can resolve background blur.
    background = any(frame.classic_dof[3] > 0 for frame in frames)
    keys = []
    last = None
    for offset, frame in enumerate(frames):
        near_distance, far_distance, near_blur, far_blur = frame.classic_dof
        if background:
            sample = (far_distance, 0, far_blur) if far_blur > 0 else None
        else:
            sample = (near_distance, near_blur, 0) if near_blur > 0 else None
        if sample is None or last is None:
            changed = sample != last
        else:
            # Separation has no in-engine interpolation. Keep step changes
            # down to 3 mm or half a percent of the available blur range.
            changed = (abs(sample[0] - last[0]) >= .001 or
                       abs(sample[1] - last[1]) + abs(sample[2] - last[2]) >= .005)
        if changed:
            keys.append((offset, sample))
            last = sample
    return keys


def _halo2_focus_keys(frames):
    if not any(frame.classic_focus[2] for frame in frames):
        return {}
    enabled = [(offset, frame.classic_focus[2]) for offset, frame in enumerate(frames)
               if offset == 0 or frame.classic_focus[2] != frames[offset - 1].classic_focus[2]]
    return {
        'distance': _linear_keys([frame.classic_focus[0] for frame in frames], .0001),
        'aperture': _linear_keys([frame.classic_focus[1] for frame in frames], .001),
        'enabled': enabled,
    }


def _halo2_shot_lighting(scene, cue_actors, shot_index):
    commands = []
    subjects = {}
    for actor, name in cue_actors.items():
        if actor.nwo.cinematic_lighting != 'AUTHORED':
            continue
        assignment = active_assignment(actor, scene.scene, shot_index + 1)
        subjects[name] = assignment is not None
        if assignment is None:
            continue
        lighting = halo2_light_commands(json.loads(assignment.settings))
        if commands and commands != lighting:
            raise ExportCancelled(f'{scene.name}, shot {shot_index + 1}: '
                                  'Halo 2 cinematic actors must share one lighting setup')
        commands = lighting
    return {'commands': commands, 'subjects': subjects}


def _scenario_actor_name(ob):
    return ob.nwo.classic_actor_scenario_name.strip() or ob.name


def _scenario_actor_tags(export):
    link = export.scene_settings.cinematic_scenario.strip()
    if not link:
        raise ExportCancelled('Link a scenario before exporting actors that use a scenario object')
    tags = defaultdict(list)
    visited = set()
    pending = [link]
    while pending:
        path = pending.pop()
        key = str(Path(path)).casefold()
        if key in visited:
            continue
        visited.add(key)
        with ScenarioDocument(path, tags_root=export.tags_dir, game=export.project_game, must_exist=True) as doc:
            root = doc.tag.root()
            names = [doc.value(row, 'name') for row in doc.block(root, 'object names')]
            for block, palette_block in PLACEMENTS.values():
                palette = [doc.reference(row, 'name') for row in doc.block(root, palette_block)]
                for row in doc.block(root, block):
                    name_index = doc.value(row, 'name')
                    tag_index = doc.value(row, 'type')
                    if not 0 <= name_index < len(names) or not 0 <= tag_index < len(palette):
                        continue
                    name, reference = names[name_index], palette[tag_index]
                    if name and reference is not None:
                        tags[name.casefold()].append(reference.RelativePathWithExtension)
            if export.project_game == 'halo1':
                for row in doc.block(doc.tag.root(), 'child scenarios'):
                    reference = doc.reference(row, 'child scenario')
                    if reference is not None and doc.path_exists(reference):
                        pending.append(reference.RelativePathWithExtension)
    return tags


def classic_actor_object_path(export, ob):
    source = ob.nwo.classic_actor_source
    if source == 'CREATE':
        return None
    if source in PLAYER_ACTOR_SLOTS:
        tag = utils.relative_path(ob.nwo.cinematic_object)
        if Path(tag).suffix.lower() != '.biped' or not (export.tags_dir / tag).is_file():
            raise ExportCancelled(f'{ob.name}: select a biped tag matching the player rig')
        return tag

    if export.classic_scenario_actors is None:
        export.classic_scenario_actors = _scenario_actor_tags(export)
    name = _scenario_actor_name(ob)
    if any(key.casefold() == name.casefold() for scene in (export.classic_previous or {}).get('scenes', ())
           for key in _definitions(scene)):
        raise ExportCancelled(f'{ob.name}: {name!r} is owned by this cinematic. Choose an independently placed scenario object')
    definitions = export.classic_scenario_actors.get(name.casefold(), ())
    if len(definitions) != 1:
        raise ExportCancelled(f'{ob.name}: choose a uniquely named placement in the linked scenario. Found {len(definitions)} for {name!r}')
    tag = definitions[0]
    if Path(tag).suffix.lower() not in PLACEMENTS or not (export.tags_dir / tag).is_file():
        raise ExportCancelled(f'{ob.name}: {name!r} must reference an existing biped, vehicle or scenery tag')
    try:
        _quoted(name)
    except ValueError as exc:
        raise ExportCancelled(f'{ob.name}: {exc}') from exc
    return tag


def finish_scene_playback(export):
    record = export.classic_playback
    if record is None:
        return
    scene = export.cinematic_scene
    settings = export.export_settings
    halo1 = export.target_game == 'halo1'
    scene_id = scene.scene_settings.name
    active = {entry.actor for shot in scene.shots for entry in shot.actor_animation
              if not entry.actor.scenario_only}
    for actor in sorted(active, key=lambda value: value.name):
        if not actor.original_tag or Path(actor.original_tag).suffix.lower() not in PLACEMENTS:
            raise ExportCancelled(f'{actor.name}: use a biped, vehicle or scenery tag for this cinematic')
    placement_name = _placement_prefix(legacy_playback_prefix(export.asset_path_relative), scene_id)
    pose = anchor_pose(export, scene)
    angles = pose.to_euler('XYZ')
    if not halo1 and abs(angles.x) > 1e-4:
        raise ExportCancelled(f'{scene.name}: Halo 2 cutscene flags require an anchor without roll')
    anchor_placement = [list(pose.translation * export.halo_transform_scale), [angles.z, -angles.y, angles.x]]
    spawn = [anchor_placement[0], [angles.z, 0.0, 0.0]] if halo1 else anchor_placement
    anchor = [list(row) for row in scene.anchor.matrix_world] if scene.anchor is not None else None
    other_scenes = {item['id']: item for item in record['scenes']}
    previous_scene = other_scenes.get(scene_id, {})
    previous_actors = {actor['name']: (name, actor) for name, actor in previous_scene.get('actors', {}).items()}
    limited = settings.cinematic_scope != 'BOTH' or settings.selected_cinematic_objects_only or export.current_shot_only
    names = export.classic_object_names

    def object_name(base, previous='', *, ending='', limit=OBJECT_NAME_LIMIT):
        # Scoped exports keep the existing names so untouched shot cues still resolve.
        if (previous and (limited or not previous.startswith(placement_name + '_'))
                and names.get(previous.casefold()) == scene_id):
            name = previous
        else:
            number = 1
            while True:
                suffix = (f'_{number}' if number > 1 else '') + ending
                name = base[:limit - len(suffix)].rstrip('_') + suffix
                if name.casefold() not in names:
                    break
                number += 1
        names[name.casefold()] = None
        return name

    openings = {}
    for shot in scene.shots:
        for entry in shot.actor_animation:
            openings.setdefault(entry.actor, entry.spawn_matrix)
    actors = {}
    by_actor = {}
    for actor in sorted(scene.actors, key=lambda item: item.name):
        if actor not in active:
            continue
        settings_actor = actor.ob.nwo
        source = settings_actor.classic_actor_source
        base = f'fnd_{actor.name.lower()}'
        previous_name, previous = previous_actors.get(actor.name, ('', None))
        if source != 'CREATE':
            prefix = scene_prefix(playback_prefix(export.asset_path_relative), scene_id)
            base = f'fnd_{prefix}_{_script_token(actor.name) or "actor"}'
        if (source == 'CREATE') != ((previous or {}).get('source', 'CREATE') == 'CREATE'):
            previous_name = ''
        name = object_name(base, previous_name)
        by_actor[actor.ob] = name
        actor_spawn = spawn
        if settings_actor.effect_object:
            world = anchor_pose(export, scene) @ placement_matrix(actor.ob.matrix_world, 1, export.rotation_correction)
            rotation = world.to_euler('XYZ')
            actor_spawn = [list(world.translation * export.halo_transform_scale),
                           [rotation.z, -rotation.y, rotation.x]]
        else:
            # Animation positions are authored independently of the scenario
            # placement where the engine first creates the physical object.
            opening = openings.get(actor)
            if opening is not None and (settings.export_mode != 'TAGS' or previous is None):
                world = pose @ placement_matrix(opening, 1, export.rotation_correction)
                actor_spawn = [list(world.translation * export.halo_transform_scale), [world.to_euler('XYZ').z, 0.0, 0.0]]
            elif previous is not None:
                actor_spawn = previous['spawn']
        attachments = []
        supported = _placement_blocks(export.target_game)
        for index, attachment in enumerate(settings_actor.attachments):
            if not attachment.attachment_type.strip():
                continue
            tag = utils.relative_path(attachment.attachment_type)
            if Path(tag).suffix.lower() not in supported:
                raise ExportCancelled(f'{actor.name}: unsupported cinematic attachment {tag}')
            if not (export.tags_dir / tag).is_file():
                raise ExportCancelled(f'{actor.name}: missing cinematic attachment {tag}')
            previous_attachment = next((item['name'] for item in (previous or {}).get('attachments', ())
                                        if item['index'] == index
                                        and (limited or Path(item['tag']).stem.casefold() == Path(tag).stem.casefold())), '')
            tag_name = utils.clean_text(Path(tag).stem).lower()
            ending = f'_{tag_name[:OBJECT_NAME_LIMIT // 2]}_{index + 1}'
            attachments.append({'name': object_name(base, previous_attachment, ending=ending), 'tag': tag,
                                'index': index, 'marker': attachment.marker_name,
                                'attachment_marker': attachment.attachment_marker_name,
                                'hidden': attachment.invisible})
        appearance = ({'permutation': settings_actor.cinematic_permutation_selection if source == 'CREATE' else ''}
                      if halo1 else {'variant': actor.variant})
        actors[name] = {'name': actor.name, 'tag': actor.original_tag, 'source': source,
                        **({'scenario_object': _scenario_actor_name(actor.ob)} if source in SCENARIO_ACTOR_SOURCES else {}),
                        'graph': '' if settings_actor.effect_object else actor.graph.replace('\\', '/'),
                        **appearance, 'spawn': actor_spawn, 'attachments': attachments,
                        'effect_object': settings_actor.effect_object,
                        'shadowless': settings_actor.no_lightmap_shadow,
                        'players': [count for count in (1, 2) if getattr(settings_actor, f'override_{count}_player')],
                        'condition': _script_body(settings_actor, 'override_script')}
        if not halo1 and source in {'CREATE', 'CREATE_ANEW'} and (markers := player_weapon_clone_markers(actor)) is not None:
            actors[name]['clone_player_weapon'] = markers
        if not halo1 and settings_actor.cinematic_lighting == 'AUTHORED':
            actors[name]['lighting_profiles'] = [
                {'shot': item.shot, 'persist': item.persist, 'marker': item.marker,
                 'settings': json.loads(item.settings)}
                for item in settings_actor.cinematic_authored_lighting if item.scene == scene.scene
            ]
    render = scene.scene.render
    data = {
        'render': [render.resolution_x, render.resolution_y, render.pixel_aspect_x, render.pixel_aspect_y],
        'id': scene_id, 'name': scene.name, 'placement': placement_name, 'anchor': anchor,
        'anchor_placement': anchor_placement,
        'header': _script_body(scene.scene_settings, 'header'), 'footer': _script_body(scene.scene_settings, 'footer'),
        'actors': actors, 'shots': [],
    }
    if not halo1:
        previous_anchor = _anchor_name(previous_scene) if previous_scene else ''
        base = 'fnd_' + scene_prefix(playback_prefix(export.asset_path_relative), scene_id)
        data['anchor_name'] = object_name(base, previous_anchor, ending='_anchor', limit=OBJECT_NAME_LIMIT - 2)
    aspect = cinematic_render_aspect(*data['render'])
    halo1_fov = degrees(halo1_cinematic_render_hfov(aspect)) if halo1 else None
    prediction_camera = None if halo1 else (
        tag_literal(Path(export.asset_path_relative, 'camera', scene_id, scene_id + '.model_animation_graph')),
        data['anchor_name'] + '_f',
    )
    for shot in scene.shots:
        if not 1 <= shot.frame_count <= 32767:
            raise ExportCancelled(f'{scene.name}: shot {shot.index + 1} must be between 1 and 32767 frames')
        cue_actors = {entry.actor.ob: by_actor[entry.actor.ob] for entry in shot.actor_animation
                      if entry.actor.ob in by_actor}
        camera = shot.camera.data
        camera_settings = shot.camera.nwo
        label = f'{scene.name}, shot {shot.index + 1}'
        sources = set()
        for name in cue_actors.values():
            actor = actors[name]
            if actor['source'] == 'CREATE':
                continue
            identity = actor.get('scenario_object', actor['source'])
            key = (bool(actor.get('scenario_object')), identity.casefold())
            if key in sources:
                raise ExportCancelled(f'{label}: multiple cinematic actors use {identity!r}')
            sources.add(key)
        points = []
        camera_points = []
        if halo1 and camera_settings.cinematic_halo1_camera_mode == 'POINTS':
            if shot.in_scope and settings.cinematic_scope != 'OBJECT':
                samples = []
                pose_rotation = pose.to_quaternion()
                for frame in shot.frames:
                    position, rotation = _camera_frame_pose(frame, export.halo_transform_scale, pose, pose_rotation)
                    # The graph writer applies the JMS unit conversion. Scenario
                    # camera points store world units directly.
                    position, rotation = _halo1_camera_world_pose(export, position, rotation)
                    fov = halo1_camera_point_hfov(radians(frame.horizontal_fov), aspect)
                    samples.append(CameraSample(position, rotation, fov))
                camera_points = fit_camera_points(samples, camera_settings.cinematic_camera_point_reduction)
                print(f'--- {label}: fitted {len(camera_points)} camera points to {shot.frame_count} frames')
        elif halo1:
            if any(abs(frame.horizontal_fov - halo1_fov) > .05 for frame in shot.frames):
                utils.print_warning(f'{label}: Halo 1 plays at {halo1_fov:.2f} degrees horizontally for this aspect. '
                                    'Use Match Halo 1 FOV in the camera shot properties to preview its framing.')
        else:
            points = _halo2_fov_keys(shot, aspect, label)
        lens_keys = _linear_keys([frame.classic_lens for frame in shot.frames], .001)
        if not lens_keys:
            lens_keys = [(0, camera.lens)]
        near = camera.clip_start * export.halo_transform_scale if camera_settings.cinematic_override_near_clip else None
        far = camera.clip_end * export.halo_transform_scale if not halo1 and camera_settings.cinematic_override_far_clip else None
        if near is not None and far is not None and near >= far:
            raise ExportCancelled(f'{label}: the far clip must be greater than the near clip')
        render_overrides = set()
        cues = scene_events(scene, cue_actors, shot, export.target_game, export.classic_subtitle_ids,
                            actors, export.tags_dir, prediction_camera=prediction_camera,
                            render_overrides=render_overrides) if shot.in_scope else {}
        treatment = {}
        if halo1:
            screen = camera_settings.halo1_screen_treatment
            if any(getattr(screen, name) for name in HALO1_SHOT_TREATMENT_FIELDS[:5]):
                for name in HALO1_SHOT_TREATMENT_FIELDS:
                    value = getattr(screen, name)
                    treatment[name] = list(value) if hasattr(value, '__len__') else value
        data['shots'].append({
            'start': shot.frame_start, 'count': shot.frame_count, 'name': shot.camera.name,
            'lens': lens_keys[0][1], 'lens_keys': lens_keys, 'fov': points,
            **({'camera_points': camera_points,
                'camera_point_reduction': camera_settings.cinematic_camera_point_reduction,
                'screen_treatment': treatment} if halo1 else {}),
            'dof_keys': [] if halo1 else _halo2_dof_keys(shot.frames),
            'focus_keys': {} if halo1 else _halo2_focus_keys(shot.frames),
            'crossfade': (0, 1) if halo1 else
                         (camera_settings.cinematic_crossfade_duration, camera_settings.cinematic_crossfade_exponent),
            'clipping': [camera.clip_start, camera.clip_end],
            'playback_clip': [near, far],
            'render_overrides': sorted(render_overrides),
            'high_res': [name for ob, name in cue_actors.items() if not halo1 and
                         next((entry.high_res == 'ON' for entry in shot.camera.nwo.actors
                               if entry.actor == ob and entry.high_res in {'ON', 'OFF'}),
                              shot.camera.nwo.use_high_res)],
            'sensor': [camera.sensor_fit, camera.sensor_width, camera.sensor_height],
            'actors': list(cue_actors.values()),
            **({'lighting': _halo2_shot_lighting(scene, cue_actors, shot.index)}
               if not halo1 and shot.in_scope and settings.cinematic_scope != 'CAMERA' else {}),
            'header': _script_body(shot.camera.nwo, 'header'), 'footer': _script_body(shot.camera.nwo, 'footer'),
            'cues': sorted(cues.items()),
            'events': authored_events(scene, by_actor, shot) if shot.in_scope else [],
        })
    if limited:
        old = other_scenes[scene_id]
        if old.get('render', data['render']) != data['render']:
            raise ExportCancelled(f'{scene.name}: the render aspect changed. Export the complete scene')
        appearance_key = 'permutation' if halo1 else 'variant'
        def actor_layout(actors):
            return {name: (a['tag'], a.get(appearance_key) or '', a['graph'],
                           a.get('source', 'CREATE'), a.get('scenario_object')) for name, a in actors.items()}

        old_actors = actor_layout(old['actors'])
        new_actors = actor_layout(actors)
        layout = lambda item: [(s['start'], s['count'], frozenset(s['actors'])) for s in item['shots']]
        if (old_actors != new_actors or _definitions(old) != _definitions(data)
                or layout(old) != layout(data) or old['anchor'] != anchor):
            raise ExportCancelled(f'{scene.name}: the shots, actors or anchor changed. Export the complete scene')
        if settings.cinematic_scope != 'CAMERA':
            for name, actor in actors.items():
                if not actor['effect_object']:
                    old['actors'][name]['spawn'] = actor['spawn']
                if not export.current_shot_only:
                    if 'lighting_profiles' in actor:
                        old['actors'][name]['lighting_profiles'] = actor['lighting_profiles']
                    else:
                        old['actors'][name].pop('lighting_profiles', None)
        for index, shot in enumerate(scene.shots):
            if shot.in_scope and (settings.cinematic_scope == 'BOTH' and not settings.selected_cinematic_objects_only):
                old['shots'][index] = data['shots'][index]
            elif shot.in_scope and settings.cinematic_scope == 'CAMERA':
                optics = ('name', 'lens', 'lens_keys', 'fov', 'sensor', 'dof_keys', 'focus_keys', 'crossfade', 'clipping',
                          'playback_clip')
                previous_shot = old['shots'][index]
                previous_shot.pop('dof', None)
                previous_shot.pop('dof_aperture', None)
                if halo1:
                    optics += ('camera_points', 'camera_point_reduction', 'screen_treatment')
                previous_shot.update({key: data['shots'][index][key] for key in optics})
            elif shot.in_scope and 'lighting' in data['shots'][index]:
                old['shots'][index]['lighting'] = data['shots'][index]['lighting']
    else:
        other_scenes[scene_id] = data
    record['scenes'] = list(other_scenes.values())


def _script_token(name):
    return re.sub(r'[^a-z0-9]+', '_', name.lower()).strip('_')


def playback_prefix(asset_path):
    name = _script_token(Path(asset_path).name)
    if not name:
        raise ExportCancelled('The cinematic asset name needs at least one ASCII letter or digit')
    return name[:SCRIPT_NAME_LIMIT - len('_next_scene')].rstrip('_')


def scene_prefix(prefix, scene_id):
    name = _script_token(scene_id)
    if not name:
        raise ExportCancelled('The cinematic scene ID needs at least one ASCII letter or digit')
    # Reserve space for two-digit shot numbers and the preview entry point.
    available = SCRIPT_NAME_LIMIT - len('_sh64_start') - len(name) - 1
    if available < 1:
        raise ExportCancelled(f'Cinematic scene ID is too long: {scene_id!r}')
    return f'{prefix[:available].rstrip("_")}_{name}'


def legacy_playback_prefix(asset_path):
    key = Path(asset_path).as_posix().casefold().encode()
    return 'fnd_' + blake2s(key, digest_size=5).hexdigest()


def _placement_prefix(prefix, scene_id):
    # Retain the old placement key for exports and actor names that used it.
    key = blake2s(scene_id.casefold().encode(), digest_size=3).hexdigest()
    return f'{prefix}_{key}'


def _script_path(scenario, prefix):
    return Path(scenario).parent / 'scripts' / (prefix + '.hsc')


def _ownership_header(asset_path):
    return '; Foundry cinematic asset: ' + Path(asset_path).as_posix().casefold()


def _source_owner(source):
    with source.open(encoding='utf-8-sig') as stream:
        return stream.readline().rstrip()


def _legacy_source(source, prefix):
    # The first exporter used a path-derived filename and this fixed first line.
    return source.is_file() and _source_owner(source) == f'(global boolean {prefix}_run false)'


def playback_entry(data_root, scenario, asset_path, *, scene_id=None, shot=None):
    """Resolve a callable entry point from the actual exported script."""
    prefix = playback_prefix(asset_path)
    source = Path(data_root) / _script_path(scenario, prefix)
    if not source.is_file() or _source_owner(source) != _ownership_header(asset_path):
        legacy = legacy_playback_prefix(asset_path)
        old_source = Path(data_root) / _script_path(scenario, legacy)
        if not _legacy_source(old_source, legacy):
            raise ExportCancelled('Run a Full Export to generate the cinematic playback script')
        if scene_id is not None:
            raise ExportCancelled('Run a Full Export to enable scene and shot playback for this cinematic')
        return legacy + '_start'

    entry = scene_prefix(prefix, scene_id) if scene_id is not None else prefix
    if shot is not None:
        entry += f'_sh{shot}'
    declarations = source.read_text(encoding='utf-8-sig').splitlines()
    if scene_id is None and shot is None and f'(script static void {entry}_debug' in declarations:
        return entry + '_debug'
    entry += '_start'
    if f'(script static void {entry}' not in declarations:
        raise ExportCancelled('This playback target has not been exported. Run a Full Export and reload the scenario')
    return entry


def tag_literal(path):
    text = str(Path(path).with_suffix('')).replace('/', '\\')
    if '"' in text:
        raise ExportCancelled(f'Invalid cinematic script tag path: {path}')
    return f'"{text}"'


def set_placement(doc, name, path, pose, *, variant=''):
    extension = Path(path).suffix.lower()
    block, palette_name = _placement_blocks(doc.game)[extension]
    root = doc.tag.root()
    objects = doc.block(root, block)
    names = doc.block(root, 'object names')
    name_index = next((i for i, row in enumerate(names) if doc.value(row, 'name') == name), None)
    index = None
    if name_index is not None:
        type_field, index_field = name_metadata(names[name_index], doc.game)
        kind = type_field.options().current if type_field.options() is not None else type_field.value
        index = index_field.value
        if index == -1 and kind == -1:
            index = None
        elif kind != native_object_type(doc.game, block) or not 0 <= index < len(objects):
            raise ExportCancelled(f'{doc.path}: Cinematic actor name {name} is already in use')
    palette = doc.block(root, palette_name)
    ref = doc.reference_from_path(path)
    type_index = next((i for i, row in enumerate(palette) if doc.reference(row, 'name') == ref), None)
    if type_index is None:
        if len(palette) >= block_definition(doc.game, palette_name)['max_count']:
            raise ExportCancelled(f'{doc.path}: {palette_name} is full')
        type_index = palette.add()
        doc.set_reference(palette[type_index], 'name', path)
    if index is None:
        if (len(objects) >= block_definition(doc.game, block)['max_count']
                or (name_index is None and len(names) >= block_definition(doc.game, 'object names')['max_count'])):
            raise ExportCancelled(f'{doc.path}: cannot add cinematic actor {name}, scenario block is full')
        index = objects.add()
        if name_index is None:
            name_index = names.add()
        name_row = names[name_index]
        doc._set_value(name_row, 'name', name)
        type_field, index_field = name_metadata(name_row, doc.game)
        type_field.set(native_object_type(doc.game, block))
        index_field.set(index)
        if doc.game == 'halo2':
            identities = {identity.uid for category, _, _, _ in object_types(doc.game)
                          for row in doc.block(root, category)
                          if (identity := object_identifier(row)) is not None}
            identity = int.from_bytes(blake2s(name.encode(), digest_size=4).digest(), 'little') & 0x7fffffff
            while identity in identities:
                identity = (identity + 1) & 0x7fffffff
            owner = objects[index].field('object data').as_struct().field('object id').as_struct()
            for field, value in (('unique id', identity), ('type', native_object_type(doc.game, block)),
                                 ('source', 1), ('origin bsp index', -1)):
                doc._set_value(owner, field, value)
    row = objects[index]
    doc._set_value(row, 'name', name_index)
    doc._set_value(row, 'type', type_index)
    owner = row
    for name in placement_path(doc.game, block):
        owner = owner.field(name).as_struct()
    for field_name, value in zip(('position', 'rotation'), pose):
        field = owner.field(field_name)
        field.set(type(field.value)(*value))
    if doc.game == 'halo1':
        owner.field('not placed').set_flag('automatically', True)
        # Clear settings left on placements by older cinematic exports.
        doc._set_value(owner, 'desired permutation', 0)
    else:
        owner.field('placement flags').set_flag('not automatically', True)
        doc._set_value(owner, 'scale', 1.0)
        permutation = row.field('permutation data')
        if permutation is not None:
            data = permutation.as_struct()
            doc._set_value(data, 'variant name', variant)


def script_event_supported(game, name):
    return (name in COMMON_SCRIPT_EVENTS or
            (game == 'halo1' and name in HALO1_SCREEN_TYPES) or
            (game == 'halo2' and (name in HALO2_SCRIPT_EVENTS or name in HALO2_RENDER_TYPES or name == 'MOVE_ATTACHMENTS')))


def _script_lines(text):
    lines = text.strip().splitlines()
    return lines if any(line.strip() and not line.lstrip().startswith(';') for line in lines) else []


def _script_body(settings, field):
    return _script_lines(script_from_text(False, getattr(settings, field), getattr(settings, field + '_text'),
                                         getattr(settings, field + '_use_text')))


def _guard(condition, commands):
    return f'(if {condition} (begin\n        ' + '\n        '.join(commands) + '\n    ))'


def _quoted(value):
    if any(char in value for char in '"\r\n'):
        raise ValueError('HaloScript arguments cannot contain quotation marks or line breaks')
    return f'"{value}"'


def _duration(seconds):
    ticks = round(seconds * 30)
    if not 0 <= ticks <= 32767:
        raise ValueError('duration must fit in 32767 ticks')
    return ticks


def _halo1_permutation_commands(name, path, selection, tags_root):
    try:
        with read_only_tags(), ObjectDocument(path, tags_root=tags_root, game='halo1', must_exist=True) as obj:
            if isinstance(selection, str):
                names = {value.casefold(): value for value in obj.get_model_permutations()}
                if selection.casefold() not in names:
                    raise ValueError(f'Permutation {selection!r} does not exist on the actor model')
                permutations = [('', names[selection.casefold()])]
            else:
                model_path = obj.get_model_tag_path_full()
                if not model_path:
                    raise ValueError('The actor has no model tag')
                with ModelDocument(model_path, tags_root=tags_root, game='halo1', must_exist=True) as model:
                    permutations = sorted(model.get_halo1_numbered_permutations(selection))
        return [f'(object_set_permutation {name} {_quoted(region)} {_quoted(value)})'
                for region, value in permutations]
    except (OSError, ValueError) as exc:
        raise ExportCancelled(f'{name} ({path}): {exc}') from exc


def _variant_commands(target, path, variant, tags_root):
    if not variant:
        raise ValueError('select a variant')
    with read_only_tags():
        try:
            with ObjectDocument(path, tags_root=tags_root, game='halo2', must_exist=True) as obj:
                model_path = obj.reference_model.Path
            if model_path is None:
                raise ValueError(f'{path}: no model tag for variant {variant!r}')
            with ModelDocument(model_path, tags_root=tags_root, game='halo2', must_exist=True) as model:
                permutations = model.get_halo2_variant_permutations(variant)
        except OSError as exc:
            raise ValueError(f'{path}: cannot read the model for variant {variant!r}: {exc}') from exc
    return [f'(object_set_permutation {target} {_quoted(region)} {_quoted(permutation)})'
            for region, permutation in permutations.items()]


def _script_event(event, actors, game, actor_data, tags_root):
    kind = event.script_type
    if not script_event_supported(game, kind):
        raise ValueError(f'{kind} is unavailable in this game')
    if kind == 'CUSTOM':
        script = custom_cinematic_script(False, event.script, event.text, event.script_use_text,
                                         actor_name=actors.get(event.actor, ''), classic=True)
        return _script_lines(script)

    target = actors.get(event.actor)
    if kind in HALO1_SCREEN_TYPES:
        return [screen_treatment_script(event)]
    if kind in HALO2_RENDER_TYPES and kind != 'CAMERA_PREDICT':
        return [environment_script(event, tags_root, tag_literal)]
    if kind == 'MOVE_ATTACHMENTS':
        return [move_attached_objects_script(event, target)]
    target_data = actor_data.get(target)
    if kind in OBJECT_SCRIPT_EVENTS:
        if target is None and (event.actor is not None or kind != 'PLAY_SOUND'):
            raise ValueError('the selected actor needs to be active in this shot')
        attachment = None
        if event.script_attachment not in {'', 'NONE'}:
            from ..props.scene import script_attachment_matches
            attachment = next((item for item in (target_data or {}).get('attachments', ())
                               if script_attachment_matches(event.script_attachment,
                                                            event.actor.nwo.attachments[item['index']],
                                                            item['index'])), None)
            if not attachment:
                raise ValueError('the selected attachment needs a supported object tag')
            target = attachment['name']
            target_data = attachment
        if kind in {'WEAPON_TRIGGER_START', 'WEAPON_TRIGGER_STOP'}:
            if attachment is None or Path(attachment['tag']).suffix.lower() != '.weapon':
                raise ValueError('select a weapon attachment')
            value = str(kind == 'WEAPON_TRIGGER_START').lower()
            return [f'(weapon_hold_trigger {target} {int(event.script_weapon_barrel)} {value})']

    match kind:
        case 'DAMAGE_OBJECT':
            path = event.script_damage_tag.strip()
            if not path:
                raise ValueError('select a damage effect tag')
            if not utils.project_file_exists(path):
                raise ValueError(f'damage effect tag {path!r} does not exist')
            return [f'(damage_object {tag_literal(path)} {target})']
        case 'DESTROY':
            return [f'(object_destroy {target})']
        case 'SET_VARIANT':
            return _variant_commands(target, target_data['tag'], event.script_variant.strip(), tags_root)
        case 'SET_PERMUTATION':
            if not event.script_permutation.strip():
                raise ValueError('select a permutation')
            return [f'(object_set_permutation {target} {_quoted(event.script_region)} {_quoted(event.script_permutation)})']
        case 'SET_REGION_STATE':
            state = ('default', 'minor_damage', 'medium_damage', 'major_damage', 'destroyed')[int(event.script_state)]
            return [f'(object_set_region_state {target} {_quoted(event.script_region)} {state})']
        case 'HIDE' | 'UNHIDE':
            return [f'(object_hide {target} {"true" if kind == "HIDE" else "false"})']
        case 'OBJECT_CANNOT_DIE' | 'OBJECT_CAN_DIE':
            return [f'(object_cannot_die {target} {"true" if kind == "OBJECT_CANNOT_DIE" else "false"})']
        case 'FADE_IN' | 'FADE_OUT':
            color = ' '.join(f'{channel:g}' for channel in event.script_color)
            return [f'({kind.lower()} {color} {_duration(event.script_seconds)})']
        case 'SET_TITLE':
            if not event.script_text.strip():
                raise ValueError('select a scenario cutscene title')
            return [f'(cinematic_set_title {_quoted(event.script_text)})']
        case 'SHOW_HUD' | 'HIDE_HUD':
            return [f'(show_hud {"true" if kind == "SHOW_HUD" else "false"})']
        case 'PLAY_SOUND':
            if not event.sound_tag.strip():
                raise ValueError('select a sound tag')
            return [f'(sound_impulse_start {tag_literal(event.sound_tag)} {target or "none"} {event.script_factor:g})']
        case 'SOUND_CLASS_GAIN':
            command = 'sound_class_set_gain' if game == 'halo1' else 'sound_class_set_gain_db'
            gain = 10 ** (event.script_float / 20) if game == 'halo1' else event.script_float
            return [f'({command} {_quoted(event.script_text)} {gain:g} {_duration(event.script_seconds)})']
        case 'SOUND_ENABLE_DUCKER' | 'SOUND_DISABLE_DUCKER':
            return [f'(sound_class_enable_ducker {_quoted(event.script_text)} '
                    f'{str(kind == "SOUND_ENABLE_DUCKER").lower()})']
        case 'SET_GRAVITY':
            return [f'(physics_set_gravity {event.script_float:g})']


def _subtitle_ids(scenario):
    path = scenario.reference(scenario.tag.root(), 'subtitles', skip_unsupported=True)
    if not scenario.path_exists(path):
        return set()
    with TagDocument(path, tags_root=scenario.tags_root, game=scenario.game, must_exist=True) as subtitles:
        return {subtitles.value(row, 'string id').casefold()
                for row in subtitles.block(subtitles.tag.root(), 'string references')}


EVENT_PROPERTIES = {
    'DIALOGUE': ('sound_tag', 'female_sound_tag', 'sound_scale', 'subtitle'),
    'EFFECT': ('effect', 'effect_state'),
    'MUSIC': ('music', 'stop'),
    'FUNCTION': ('function_name', 'clear_function', 'value', 'interpolation_time'),
    'SCRIPT': ('script_type', 'script_variant', 'script_region', 'script_permutation', 'script_bool',
               'script_seconds', 'script_float', 'script_factor', 'script_text', 'sound_tag'),
}


def scene_event_frame(scene, event):
    editor = scene.sequence_editor
    if event.type == 'DIALOGUE' and event.sound_strip and editor:
        strip = editor.strips_all.get(event.sound_strip)
        if strip is not None and strip.type == 'SOUND':
            return int(strip.frame_final_start)
    return event.frame


def authored_events(scene, actors, shot):
    results = []
    for event in scene.scene.nwo.cinematic_events:
        frame = scene_event_frame(scene.scene, event)
        if not shot.frame_start <= frame <= shot.frame_end or event.type not in EVENT_PROPERTIES:
            continue
        info = {name: getattr(event, name) for name in EVENT_PROPERTIES[event.type]}
        info.update(type=event.type, frame=frame)
        if event.type == 'EFFECT':
            marker = ob = event.marker
            while ob is not None and ob not in actors:
                ob = ob.parent
            if ob is not None:
                info['marker'] = actors[ob]
            info['marker_name'] = marker.nwo.marker_model_group if marker is not None and marker.type == 'EMPTY' else event.marker_name
        elif event.actor in actors:
            info['actor'] = actors[event.actor]
        if event.type == 'DIALOGUE' and event.default_sound_effect:
            info['default_sound_effect'] = event.default_sound_effect
        if event.type == 'SCRIPT':
            info['script_state'] = event.script_state
            info['script_attachment'] = event.script_attachment
            info['script_weapon_barrel'] = event.script_weapon_barrel
            if event.script_type == 'DAMAGE_OBJECT':
                info['script_damage_tag'] = event.script_damage_tag
            info['script'] = script_from_text(False, event.script, event.text, event.script_use_text)
            info['script_color'] = list(event.script_color)
            for name in CUE_PROPERTIES.get(event.script_type, ()):
                value = getattr(event, name)
                info[name] = value if isinstance(value, (str, bool, int, float)) else list(value)
        results.append(info)
    return results


def _camera_prediction(event, shots, graph, anchor):
    shot_number = event.script_predict_shot
    if not 1 <= shot_number <= len(shots):
        raise ValueError('the camera prediction target shot does not exist in this scene')
    frame = event.script_predict_frame
    if not 1 <= frame <= shots[shot_number - 1].frame_count:
        raise ValueError('the camera prediction target frame is outside that shot')
    return f'(camera_predict_resources_at_frame {graph} "shot_{shot_number:02d}" none {_quoted(anchor)} {frame - 1})'


def scene_events(scene, actors, shot, game, subtitle_ids, actor_data, tags_root, *,
                 prediction_camera=None, render_overrides=None):
    events = defaultdict(list)
    bindings = {actor for actor in actors.values() if actor_data[actor].get('source', 'CREATE') != 'CREATE'}

    def guarded(target, commands):
        return [_guard(_actor_present(target), commands)] if target in bindings else commands

    screen_active = False
    for event in sorted(scene.scene.nwo.cinematic_events, key=lambda event: scene_event_frame(scene.scene, event)):
        frame = scene_event_frame(scene.scene, event)
        if not shot.frame_start <= frame <= shot.frame_end:
            continue
        offset = frame - shot.frame_start
        cue_actor = actors.get(event.actor)
        try:
            match event.type:
                case 'SCRIPT':
                    kind = event.script_type
                    if kind == 'CAMERA_PREDICT' and game == 'halo2':
                        if prediction_camera is None:
                            raise ValueError('the camera prediction needs an exported scene camera')
                        commands = [_camera_prediction(event, scene.shots, *prediction_camera)]
                    else:
                        commands = _script_event(event, actors, game, actor_data, tags_root)
                    if commands:
                        if kind in HALO1_SCREEN_TYPES:
                            if not screen_active and kind != 'SCREEN_CLEAR':
                                events[offset].append('(cinematic_screen_effect_start true)')
                            screen_active = kind != 'SCREEN_CLEAR'
                        if render_overrides is not None and kind in REFLECTION_RESETS:
                            render_overrides.add(kind)
                        uses_actor = kind in OBJECT_SCRIPT_EVENTS or kind == 'MOVE_ATTACHMENTS'
                        if cue_actor and kind == 'CUSTOM':
                            uses_actor = any(re.search(rf'\b{re.escape(cue_actor)}\b', command) for command in commands)
                        target = cue_actor if uses_actor else None
                        events[offset].extend(guarded(target, commands))
                        if kind == 'WEAPON_TRIGGER_START' and not event.script_bool and offset + 1 < shot.frame_count:
                            release = commands[0].removesuffix('true)') + 'false)'
                            events[offset + 1].extend(guarded(cue_actor, [release]))
                case 'EFFECT' if event.effect:
                    if event.effect_state != '0':
                        raise ValueError('only starting an effect is supported')
                    marker = event.marker
                    actor = marker
                    while actor is not None and actor not in actors:
                        actor = actor.parent
                    if actor is None:
                        raise ExportCancelled(f'{scene.name}: effect on frame {frame} needs a marker on an actor active in this shot')
                    marker_name = marker.nwo.marker_model_group if marker.type == 'EMPTY' else event.marker_name
                    target = actors[actor]
                    command = f'(effect_new_on_object_marker {tag_literal(event.effect)} {target} {_quoted(marker_name)})'
                    events[offset].extend(guarded(target, [command]))
                case 'DIALOGUE':
                    sound_tag = event.sound_tag or event.female_sound_tag
                    if sound_tag:
                        sound = tag_literal(sound_tag)
                        target = cue_actor or 'none'
                        if game == 'halo2' and event.default_sound_effect.strip():
                            play = f'(sound_impulse_start_effect {sound} {target} {event.sound_scale:g} {_quoted(event.default_sound_effect)})'
                        else:
                            play = f'(sound_impulse_start {sound} {target} {event.sound_scale:g})'
                        commands = [play]
                        if game == 'halo2' and (subtitle := event.subtitle.strip()):
                            if subtitle.casefold() not in subtitle_ids:
                                raise ValueError(f'subtitle {subtitle!r} is missing from the linked scenario subtitle list')
                            commands.append(f'(cinematic_subtitle {_quoted(subtitle)} (/ (sound_impulse_time {sound}) 30.0))')
                        events[offset].extend(guarded(cue_actor, commands))
                case 'MUSIC' if event.music:
                    sound = tag_literal(event.music)
                    kind = 'sound_looping' if Path(event.music).suffix.lower() == '.sound_looping' else 'sound_impulse'
                    command = f'({kind}_stop {sound})' if event.stop else f'({kind}_start {sound} none 1.0)'
                    events[offset].append(command)
                case 'FUNCTION':
                    if game != 'halo2':
                        raise ValueError('object function cues are unavailable in Halo 1')
                    target = actors.get(event.actor)
                    if not target or not event.function_name.strip():
                        raise ValueError('choose a function on an actor active in this shot')
                    name = _quoted(event.function_name)
                    if event.clear_function:
                        command = f'(object_clear_function_variable {target} {name})'
                    else:
                        ticks = event.interpolation_time * 30
                        command = f'(object_set_function_variable {target} {name} {event.value:g} {ticks:g})'
                    events[offset].extend(guarded(target, [command]))
        except (ValueError, OverflowError) as exc:
            utils.print_warning(f'{scene.name}, {event.type.title()} cue at frame {frame}: {exc}')
    if screen_active:
        events[shot.frame_count].append('(cinematic_screen_effect_stop)')
    return events


def _retire_placements(doc, old, current):
    """Remove owned placement rows while preserving scenario object-name slots."""
    names = doc.block(doc.tag.root(), 'object names')
    by_name = {doc.value(row, 'name'): index for index, row in enumerate(names)}
    for name, old_tag in old.items():
        if (name in current and Path(current[name]).suffix.lower() == Path(old_tag).suffix.lower()) or name not in by_name:
            continue
        name_index = by_name[name]
        row = names[name_index]
        type_field, index_field = name_metadata(row, doc.game)
        kind = type_field.options().current if type_field.options() is not None else type_field.value
        block, palette = _placement_blocks(doc.game)[Path(old_tag).suffix.lower()]
        kind_expected = native_object_type(doc.game, block)
        index = index_field.value
        objects = doc.block(doc.tag.root(), block)
        palette_rows = doc.block(doc.tag.root(), palette)
        if kind != kind_expected or not 0 <= index < len(objects):
            continue
        tag_index = doc.value(objects[index], 'type')
        if (doc.value(objects[index], 'name') != name_index or not 0 <= tag_index < len(palette_rows)
                or doc.reference(palette_rows[tag_index], 'name') != doc.reference_from_path(old_tag)):
            continue
        objects.delete(index)
        # Indices stored in the name block refer to placements in this category.
        # Other scenario data and compiled object operands use the name index.
        for name_row in names:
            name_type, name_object = name_metadata(name_row, doc.game)
            value = name_type.options().current if name_type.options() is not None else name_type.value
            if value == kind_expected and name_object.value > index:
                name_object.set(name_object.value - 1)
        index_field.set(-1)
        type_field.set(-1)
        doc.tag_has_changes = True


def _definitions(scene):
    definitions = {name: actor['tag'] for name, actor in scene['actors'].items()
                   if actor.get('source', 'CREATE') == 'CREATE'}
    definitions.update((item['name'], item['tag']) for actor in scene['actors'].values()
                       for item in actor.get('attachments', ()))
    return definitions


def _anchor_name(scene):
    return scene.get('anchor_name', scene['placement'] + '_anchor')


def _scenario_object_names(parent, scenes):
    # Object names are shared by every scene linked into the same level,
    # including the child scenarios merged by Halo 1.
    owners = {}
    names = {}
    anchors = set()
    parent_path = Path(parent.path)
    for scene in scenes:
        path = parent_path
        definitions = _definitions(scene)
        for name in scene['actors']:
            names[name.casefold()] = scene['id']
        if parent.game == 'halo1':
            path = parent_path.with_name(scene['placement'] + '.scenario')
        else:
            anchor = _anchor_name(scene)
            anchors.add(anchor.casefold())
            definitions[anchor] = H2_ANCHOR
        for name in definitions:
            key = name.casefold()
            names[key] = scene['id']
            owners[key] = str(path).casefold()

    def reserve(document):
        path = document.path.casefold()
        for row in document.block(document.tag.root(), 'object names'):
            name = document.value(row, 'name').casefold()
            if name and owners.get(name) != path:
                names[name] = None

    reserve(parent)
    if parent.game == 'halo1':
        for row in parent.block(parent.tag.root(), 'child scenarios'):
            reference = parent.reference(row, 'child scenario')
            if reference is not None and parent.path_exists(reference):
                with ScenarioDocument(reference.RelativePathWithExtension, tags_root=parent.tags_root,
                                      game=parent.game, must_exist=True) as child:
                    reserve(child)
    else:
        for row in parent.block(parent.tag.root(), 'cutscene flags'):
            flag = parent.value(row, 'name').casefold()
            if flag.endswith('_f') and flag[:-2] not in anchors:
                names[flag[:-2]] = None
    return names


def _actor_binding_type(actor):
    return 'scenery' if Path(actor['tag']).suffix.lower() == '.scenery' else 'unit'


def _actor_present(name):
    return f'(not (= {name} none))'


def _actor_bind(name, actor):
    source = actor['source']
    if source in PLAYER_ACTOR_SLOTS:
        return [f'(set {name} (unit (list_get (players) {PLAYER_ACTOR_SLOTS[source]})))']
    scenario_name = _quoted(actor['scenario_object'])
    commands = [f'(object_create_anew {scenario_name})'] if source == 'CREATE_ANEW' else []
    commands.append(f'(set {name} {scenario_name})')
    if markers := actor.get('clone_player_weapon'):
        commands.append(_guard(_actor_present(name), [player_weapon_clone_script(name, markers)]))
    return commands


def _actor_condition(actor, halo1):
    players = actor.get('players', [1, 2])
    if not players:
        return 'false'
    second_player = actor.get('source') == 'PLAYER_2'
    parts = []
    if halo1:
        if second_player and 2 not in players:
            return 'false'
        if second_player or players == [2]:
            parts.append('(game_is_cooperative)')
        elif players == [1]:
            parts.append('(not (game_is_cooperative))')
    else:
        if second_player:
            parts.append('(> (list_count (players)) 1)')
        if players != [1, 2]:
            parts.append(f'(= (list_count (players)) {players[0]})')
    if condition := actor.get('condition'):
        parts.append('(begin\n        ' + '\n        '.join(condition) + '\n    )')
    if not parts:
        return ''
    return parts[0] if len(parts) == 1 else '(and ' + ' '.join(parts) + ')'


def _actor_cleanup(name, actor, halo1):
    commands = [f'(object_destroy {item["name"]})' for item in actor.get('attachments', ())]
    source = actor.get('source', 'CREATE')
    if source == 'CREATE':
        return [*commands, f'(object_destroy {name})']
    if source == 'CREATE_ANEW':
        commands.append(f'(object_destroy {name})')
    else:
        extension = Path(actor['tag']).suffix.lower()
        if actor['graph']:
            if extension != '.scenery':
                commands.append(f'(unit_stop_custom_animation {name})')
                if extension == '.biped':
                    commands.append(f'(unit_suspended {name} false)')
                    if halo1:
                        commands.append(f'(object_beautify {name} false)')
            elif not halo1:
                commands.append(f'(scenery_animation_idle {name})')
        if not halo1:
            if actor.get('shadowless'):
                commands.append(f'(object_set_shadowless {name} false)')
            if 'lighting_profiles' in actor:
                commands.append(f'(object_uses_cinematic_lighting {name} false)')
            commands.append(f'(object_cinematic_lod {name} false)')
    commands.append(f'(set {name} none)')
    return [_guard(_actor_present(name), commands)]


def _name_child_scenarios(parent, relative_path, prefix, legacy, scenes, previous):
    children = parent.block(parent.tag.root(), 'child scenarios')
    linked = {reference.RelativePathWithExtension.casefold(): index for index, row in enumerate(children)
              if (reference := parent.reference(row, 'child scenario')) is not None}
    occupied = {path.stem.casefold() for path in parent.system_path.parent.glob('*.scenario')}
    occupied.update(Path(path).stem for path in linked if Path(path).parent == relative_path.parent)
    occupied.update(scene['placement'].casefold() for scene in previous.values())
    for scene in scenes:
        scene_id = scene['id']
        old_name = previous.get(scene_id, {}).get('placement')
        name = old_name
        if not name or name == _placement_prefix(legacy, scene_id):
            base = scene_prefix(prefix, scene_id)
            name = base
            number = 2
            while name.casefold() in occupied:
                name = f'{base}_{number}'
                number += 1
        occupied.add(name.casefold())
        scene['placement'] = name
        if old_name and old_name != name:
            old_path = relative_path.with_name(old_name + '.scenario')
            if (index := linked.get(str(old_path).casefold())) is not None:
                parent.set_reference(children[index], 'child scenario', relative_path.with_name(name + '.scenario'))


def reconcile_placements(parent, relative_path, previous, current):
    keep = {scene['placement']: scene for scene in current}
    if parent.game == 'halo1':
        obsolete = {str(relative_path.with_name(scene['placement'] + '.scenario')).casefold()
                    for scene in previous if scene['placement'] not in keep}
        children = parent.block(parent.tag.root(), 'child scenarios')
        for index in reversed(range(len(children))):
            reference = parent.reference(children[index], 'child scenario')
            if reference is not None and str(Path(reference.RelativePathWithExtension)).casefold() in obsolete:
                children.delete(index)
                parent.tag_has_changes = True
        return
    flags = parent.block(parent.tag.root(), 'cutscene flags')
    for scene in previous:
        old = _definitions(scene)
        anchor = _anchor_name(scene)
        updated = keep.get(scene['placement'])
        current_definitions = _definitions(updated) if updated is not None else {}
        if updated is not None and anchor == _anchor_name(updated):
            _retire_placements(parent, old, current_definitions)
            continue
        old[anchor] = H2_ANCHOR
        _retire_placements(parent, old, current_definitions)
        for row in flags:
            if parent.value(row, 'name') == anchor + '_f':
                parent._set_value(row, 'name', '')
                break


CAMERA_POINT_BLOCK = 'cutscene camera points'


def _camera_capacity_error(parent, parent_count, child_count=0, *, generated=None):
    maximum = block_definition('halo1', CAMERA_POINT_BLOCK)['max_count']
    if child_count:
        detail = (f'After merging child scenarios, {parent.path} would use {parent_count + child_count} camera point slots '
                  f'({parent_count} in the parent and {child_count} in child scenarios).')
    elif generated is None:
        detail = f'{parent.path} would use {parent_count} camera point slots.'
    else:
        detail = (f'{parent.path} would use {parent_count} camera point slots '
                  f'({parent_count - generated} existing and {generated} from this cinematic, including preview).')
    return ExportCancelled(
        f'{detail} Halo 1 allows {maximum}. Increase Point Reduction, switch one or more shots to Animation Graph, '
        'or remove unused camera points from the scenario or its children.')


def _scenario_key(path):
    return str(path).replace('\\', '/').casefold()


def _child_camera_point_count(parent, staged_children):
    """Count each child once, matching Tool's recursive scenario merge."""
    visited = {_scenario_key(parent.path)}

    def count(document):
        total = 0
        for row in document.block(document.tag.root(), 'child scenarios'):
            ref = document.reference(row, 'child scenario')
            if ref is None:
                continue
            key = _scenario_key(ref.RelativePathWithExtension)
            if key in visited:
                continue
            visited.add(key)
            child = staged_children.get(key)
            if child is not None:
                total += len(child.block(child.tag.root(), CAMERA_POINT_BLOCK)) + count(child)
            elif document.path_exists(ref):
                with ScenarioDocument(ref.RelativePathWithExtension, tags_root=parent.tags_root,
                                      game='halo1', must_exist=True) as child:
                    total += len(child.block(child.tag.root(), CAMERA_POINT_BLOCK)) + count(child)
        return total

    return count(parent)


def _write_halo1_camera_points(parent, record, previous, prefix, *, debug_point=None, previous_camera=None):
    """Update only this asset's camera points and return the names used by each shot."""
    rows = parent.block(parent.tag.root(), CAMERA_POINT_BLOCK)
    old_names = {name.casefold() for name in (previous or {}).get('camera_point_names', ())}
    slots = {parent.value(row, 'name').casefold(): index for index, row in enumerate(rows)
             if parent.value(row, 'name')}
    taken = set(slots) - old_names
    points = []
    if debug_point is not None:
        # A renamed preview point keeps its existing row. A new preview point
        # can use a retired cinematic row or a blank row like any shot point.
        previous_index = slots.pop(previous_camera.casefold(), None) if previous_camera else None
        if previous_index is not None:
            slots[debug_point.name] = previous_index
        taken.add(debug_point.name)
        points.append(debug_point)
    names = {}
    for scene in record['scenes']:
        base = 'fnd_' + scene_prefix(prefix, scene['id'])
        for index, shot in enumerate(scene['shots'], 1):
            shot_names = []
            for ordinal, (_, _, position, angles, fov) in enumerate(shot.get('camera_points', ()), 1):
                ending = f'_{index}_{ordinal}'
                name = base[:SCRIPT_NAME_LIMIT-len(ending)] + ending
                suffix = 2
                while name in taken:
                    collision = f'_{suffix}'
                    name = base[:SCRIPT_NAME_LIMIT-len(ending)-len(collision)] + ending + collision
                    suffix += 1
                taken.add(name)
                shot_names.append(name)
                points.append(ScenarioCameraPoint(name, tuple(position), tuple(angles), fov))
            names[scene['id'], index] = shot_names

    current_names = {point.name for point in points}
    retired = {slots[name] for name in old_names - current_names if name in slots}
    if points or retired:
        limit = block_definition('halo1', CAMERA_POINT_BLOCK)['max_count']
        reusable = retired | {index for index, row in enumerate(rows) if not parent.value(row, 'name')}
        added = sum(point.name not in slots for point in points)
        total = len(rows) + max(0, added - len(reusable))
        if total > limit:
            raise _camera_capacity_error(parent, total, generated=len(points))
        fields = parent._validate_camera_points(points)
        for point in points:
            if point.name in slots:
                index = slots[point.name]
            elif reusable:
                index = min(reusable)
                reusable.remove(index)
                retired.discard(index)
            else:
                index = rows.add()
            parent._write_camera_point(rows[index], point, fields)
        # Keep indices used by other scenario scripts stable.
        while len(rows) - 1 in retired:
            index = len(rows) - 1
            rows.delete(index)
            retired.remove(index)
            parent.tag_has_changes = True
        for index in retired:
            parent._set_value(rows[index], 'name', '')
    names_in_shots = [name for shot_names in names.values() for name in shot_names]
    if names_in_shots:
        record['camera_point_names'] = names_in_shots
    else:
        record.pop('camera_point_names', None)
    return names


def _debug_camera_point(parent, export, scene, name, previous_name):
    from ..legacy.jma import JMA

    halo1 = parent.game == 'halo1'
    ext = '.jmw' if halo1 else '.jmm'
    source = Path(export.asset_path, 'camera', scene['id'], 'animations', 'shot_01' + ext)
    if keys := scene['shots'][0].get('camera_points'):
        _, _, position, orientation, fov = keys[0]
    else:
        opening = getattr(export, 'cinematic_camera_openings', {}).get(scene['id'])
        if opening is not None:
            position, rotation = opening
            yaw_pitch_roll = rotation.to_euler('ZYX')
        elif source.is_file():
            clip = JMA()
            clip.from_file(source)
            matrix = clip.transforms[0][clip.nodes[0]]
            if not halo1:
                matrix = camera_anchor_matrix(scene['anchor_placement']) @ matrix
            position = matrix.translation / 100
            yaw_pitch_roll = matrix.to_euler('ZYX')
        else:
            return None
        orientation = (yaw_pitch_roll.z, -yaw_pitch_roll.y, yaw_pitch_roll.x)
        fov = HALO1_CINEMATIC_OBSERVER_HFOV
    rows = parent.block(parent.tag.root(), CAMERA_POINT_BLOCK)
    names = {parent.value(row, 'name').casefold() for row in rows}
    if previous_name:
        names.discard(previous_name.casefold())
    base = name
    number = 2
    while name in names:
        suffix = f'_{number}'
        name = base[:SCRIPT_NAME_LIMIT - len(suffix)] + suffix
        number += 1
    return ScenarioCameraPoint(name, tuple(position), tuple(orientation), fov)


def _camera_animation(graph, clip, anchor=None):
    if anchor is not None:
        return f'(camera_set_animation_relative {graph} "{clip}" none "{anchor}_f")'
    return f'(camera_set_animation {graph} "{clip}")'


def _halo2_fov_command(angle, ticks, scene):
    render = scene.get('render')
    aspect = cinematic_render_aspect(*render) if render else HALO2_CINEMATIC_ASPECT
    native = degrees(halo2_cinematic_script_hfov(radians(angle), aspect))
    return f'(camera_set_field_of_view {native:.5f} {ticks})'


def _halo1_camera_digest(graph, tags_root):
    # Tool rewrites permutation weights and indices on a repeat import. Camera
    # scripts play clips by name, so fingerprint the data that drives each clip.
    metadata = {'name', 'type', 'flags', 'frame count', 'frame size', 'frame info type',
                'node count', 'loop frame index', 'offset to compressed data',
                'node transform flag data', 'node rotation flag data', 'node scale flag data'}
    digest = blake2s()
    with TagDocument(graph, tags_root=tags_root, game='halo1', must_exist=True) as tag:
        for clip in tag.block(tag.tag.root(), 'animations'):
            fields = [(field.name, field.value) for field in clip.fields() if field.name in metadata]
            digest.update(json.dumps(fields).encode('utf-8'))
            for name in ('frame info', 'default data', 'frame data'):
                digest.update(blake2s(clip.field(name).value).digest())
    return digest.digest()


def _playback_revision(text, export, scenes):
    # HaloScript references camera tags and points by name. Their contents
    # can change while the scripts remain byte-for-byte identical.
    digest = blake2s(text.encode('utf-8'), digest_size=4)
    halo1 = export.target_game == 'halo1'
    suffix = '.model_animations' if halo1 else '.model_animation_graph'
    for scene in scenes:
        points = [shot.get('camera_points') for shot in scene['shots']]
        if not halo1:
            digest.update(json.dumps(scene['anchor_placement']).encode('utf-8'))
        if any(points):
            digest.update(json.dumps(points).encode('utf-8'))
        if not all(points):
            scene_id = scene['id']
            graph = export.tags_dir / export.asset_path_relative / 'camera' / scene_id / (scene_id + suffix)
            if not graph.is_file():
                continue
            if halo1:
                digest.update(_halo1_camera_digest(graph, export.tags_dir))
            else:
                with graph.open('rb') as stream:
                    digest.update(file_digest(stream, blake2s).digest())
    return int.from_bytes(digest.digest(), 'big') & 0x7fffffff


def write_playback(export, *, write_animations=None):
    from .legacy import write_outputs

    record = export.classic_playback
    scenes = {item['id']: item for item in record['scenes']}
    record['scenes'] = [dict(scenes[name]) for name in export.classic_scene_order]
    relative_path = Path(record['scenario'])
    asset_path = export.asset_path_relative
    prefix = playback_prefix(asset_path)
    legacy = legacy_playback_prefix(asset_path)
    relative_source = _script_path(relative_path, prefix)
    source = export.data_dir / relative_source
    old_source = export.data_dir / _script_path(relative_path, legacy)
    owner = _ownership_header(asset_path)
    if source.is_file() and _source_owner(source) != owner:
        raise ExportCancelled(f'A script already uses {source.name}. Rename this cinematic asset')
    replace_legacy = _legacy_source(old_source, legacy)
    halo1 = export.target_game == 'halo1'
    definitions = []
    names = set()
    for scene in record['scenes']:
        for name, actor in scene['actors'].items():
            if actor.get('source', 'CREATE') != 'CREATE':
                definitions.append(f'(global {_actor_binding_type(actor)} {name} none)')
                names.add(name)
    reset_hud = f'{prefix}_reset_hud' if any(
        '(show_hud false)' in events for scene in record['scenes']
        for shot in scene['shots'] for _, events in shot['cues']) else None
    if reset_hud:
        names.add(reset_hud)
        definitions.append(f'(global boolean {reset_hud} false)')
    previous_camera = (export.classic_previous or {}).get('debug_camera')
    if not previous_camera and source.is_file():
        # Older exports only recorded their generated point in the debug script.
        legacy_camera = legacy + '_camera'
        declaration = (rf'(?m)^\(script static void {prefix}_debug\n'
                       r'(?:    \(if [^\n]+\n)?'
                       rf' +\({prefix}_begin\)\n +\(camera_set "{legacy_camera}" 0\)$')
        if re.search(declaration, source.read_text(encoding='utf-8-sig')):
            previous_camera = legacy_camera
    scene_calls = []
    header, footer = record['header'], record['footer']
    letterbox = str(record['letterbox']).lower()

    def script(name, body):
        if name in names:
            raise ExportCancelled(f'Duplicate cinematic script name {name}. Rename the asset or scene ID')
        names.add(name)
        definitions.append(f'(script static void {name}\n    ' + '\n    '.join(body) + '\n)')
        return f'({name})'

    start = ['(camera_control true)', '(cinematic_start)', f'(cinematic_show_letterbox {letterbox})']
    if not halo1:
        start.insert(0, '(director_debug_camera false)')
    final_shot = record['scenes'][-1]['shots'][-1]
    shared_screen_effects = not halo1 and any(
        shot is not final_shot and shot.get('crossfade', (0, 1))[0] > 0
        for scene in record['scenes'] for shot in scene['shots']
    )
    finish = ['(cinematic_show_letterbox false)', '(cinematic_stop)', '(camera_control false)']
    if shared_screen_effects:
        # Clearing or stopping the pass at a cut would discard its crossfade.
        start.append('(cinematic_screen_effect_start true)')
        finish.insert(0, '(cinematic_screen_effect_stop)')
    begin_call = script(prefix + '_begin', start)
    if reset_hud:
        finish.append(_guard(reset_hud, ['(show_hud true)', f'(set {reset_hud} false)']))
    end_call = script(prefix + '_end', finish)

    # HaloScript resolves static calls in declaration order.
    def entry(name, body, *, shots=(), setup=(), preview=(), asset_footer=()):
        overrides = {kind for shot in shots for kind in shot.get('render_overrides', ())}
        resets = [command for kind, command in REFLECTION_RESETS.items() if kind in overrides]
        script(name, [*setup, begin_call, *preview, *body, *resets, end_call, *asset_footer])

    with ExitStack() as staged:
        parent = staged.enter_context(ScenarioDocument(relative_path, tags_root=export.tags_dir,
                                                       game=export.target_game, must_exist=True))
        debug_setup = []
        if bsp := record.get('debug_bsp'):
            matches = [(index, reference) for index, reference in parent.structure_bsp_references().items()
                       if reference.RelativePathWithExtension.replace('\\', '/').casefold() == bsp.casefold()]
            if len(matches) != 1:
                raise ExportCancelled(f'{bsp}: choose a BSP from the linked cinematic scenario')
            index, reference = matches[0]
            switch = (f'(switch_bsp {index})' if halo1 else
                      f'(switch_bsp_by_name {tag_literal(reference.RelativePathWithExtension)})')
            ready = f'(= (structure_bsp_index) {index})'
            debug_setup.append(f'(if (not {ready}) (begin {switch} (sleep_until {ready} 1)))')
        if halo1 and export.classic_previous:
            # Retire camera points owned by the temporary relative-camera export.
            owned_points = {name.casefold() for name in export.classic_previous.get('halo1_relative_camera_points', ())}
            if owned_points:
                rows = parent.block(parent.tag.root(), 'cutscene camera points')
                for index in reversed(range(len(rows))):
                    if parent.value(rows[index], 'name').casefold() in owned_points:
                        rows.delete(index)
                        parent.tag_has_changes = True
        first_scene = record['scenes'][0]
        rows = parent.block(parent.tag.root(), CAMERA_POINT_BLOCK)
        old_debug_row = next((row for row in rows if previous_camera and
                              parent.value(row, 'name').casefold() == previous_camera.casefold()), None)
        try:
            debug_point = _debug_camera_point(parent, export, first_scene, prefix + '_camera', previous_camera)
            debug_camera = debug_point.name if debug_point else (
                parent.value(old_debug_row, 'name') if old_debug_row is not None else None)
            if halo1:
                camera_point_names = _write_halo1_camera_points(parent, record, export.classic_previous, prefix,
                                                                debug_point=debug_point, previous_camera=previous_camera)
            elif debug_point is not None:
                if old_debug_row is not None:
                    parent._set_value(old_debug_row, 'name', debug_point.name)
                parent.upsert_camera_point(debug_point)
        except ExportCancelled:
            raise
        except ValueError as exc:
            raise ExportCancelled(f'{parent.path}: {exc}') from exc
        if debug_camera or previous_camera:
            record['debug_camera'] = debug_camera or previous_camera
        previous = {scene['id']: scene for scene in (export.classic_previous or {}).get('scenes', ())}
        if halo1:
            _name_child_scenarios(parent, relative_path, prefix, legacy, record['scenes'], previous)
        if previous:
            reconcile_placements(parent, relative_path, previous.values(), record['scenes'])
        staged_children = {}
        for scene in record['scenes']:
            scene_id = scene['id']
            scene_name = scene_prefix(prefix, scene_id)
            placement_name = scene['placement']
            anchor = None if halo1 else _anchor_name(scene)
            start_pose = scene['anchor_placement']
            actors = scene['actors']
            if halo1:
                child_path = relative_path.with_name(f'{placement_name}.scenario')
                source_path = child_path
                previous_scene = previous.get(scene_id)
                if previous_scene:
                    old_path = relative_path.with_name(previous_scene['placement'] + '.scenario')
                    if (parent.tags_root / old_path).is_file():
                        source_path = old_path
                child = staged.enter_context(ScenarioDocument(source_path, tags_root=parent.tags_root, game='halo1'))
                ref = parent.reference_from_path(child_path)
                if source_path != child_path:
                    # Save the edited copy under the new name and keep the old tag on disk.
                    child.system_path = Path(ref.Filename)
                    child.path = ref.RelativePathWithExtension
                    child.tag_has_changes = True
                staged_children[_scenario_key(child.path)] = child
                if previous_scene:
                    previous_objects = _definitions(previous_scene)
                    if camera_rig := previous_scene.get('camera_rig'):
                        previous_objects[camera_rig['name']] = camera_rig['tag']
                    _retire_placements(child, previous_objects, _definitions(scene))
                scene.pop('camera_rig', None)
                for shot in scene['shots']:
                    shot.pop('halo1_camera_keys', None)
                children = parent.block(parent.tag.root(), 'child scenarios')
                if not any(parent.reference(row, 'child scenario') == ref for row in children):
                    if len(children) >= block_definition('halo1', 'child scenarios')['max_count']:
                        raise ExportCancelled(f'{parent.path}: too many child scenarios')
                    parent.set_reference(children[children.add()], 'child scenario', child_path)
            else:
                child = None

            destination = child if halo1 else parent
            actor_permutations = {}
            for name, actor in actors.items():
                if actor.get('source', 'CREATE') == 'CREATE':
                    set_placement(destination, name, actor['tag'], actor['spawn'], variant=actor.get('variant', ''))
                    if halo1 and (selection := actor.get('permutation')):
                        actor_permutations[name] = _halo1_permutation_commands(name, actor['tag'], selection, export.tags_dir)
                for attachment in actor.get('attachments', ()):
                    set_placement(destination, attachment['name'], attachment['tag'], actor['spawn'])
            if not halo1:
                set_placement(parent, anchor, H2_ANCHOR, start_pose)
                flag = ScenarioMarkerPlacement(anchor + '_f', *start_pose, {})
                parent.write_marker_placements('cutscene flags', [flag])

            shot_calls = []
            moving_actors = {event.get('actor') for shot in scene['shots'] for event in shot.get('events', ())
                             if event.get('script_type') == 'MOVE_ATTACHMENTS'}
            camera_graph = Path(asset_path, 'camera', scene_id, scene_id + '.model_animation_graph')
            graph = tag_literal(camera_graph)
            for shot_index, shot in enumerate(scene['shots'], 1):
                shot_name = f'{scene_name}_sh{shot_index}'
                shot_calls.append(shot_name)
                commands = [command for name, actor in actors.items() if name not in shot['actors']
                            for command in _actor_cleanup(name, actor, halo1)]
                if not halo1:
                    commands.append(f'(object_create_anew {anchor})')
                lighting = shot.get('lighting', {})
                commands.extend(lighting.get('commands', ()))
                camera_clip = f'shot_{shot_index:02d}'
                point_keys = shot.get('camera_points', ()) if halo1 else ()
                camera_moves = defaultdict(list)
                if point_keys:
                    for (offset, ticks, *_), name in zip(point_keys, camera_point_names[scene_id, shot_index], strict=True):
                        camera_moves[offset].append(f'(camera_set "{name}" {ticks})')
                    playback = camera_moves.pop(0)
                else:
                    playback = [_camera_animation(graph, camera_clip, None if halo1 else anchor)]
                for name in shot['actors']:
                    actor = actors[name]
                    condition = _actor_condition(actor, halo1)
                    bound = actor.get('source', 'CREATE') != 'CREATE'
                    setup = []
                    if not bound:
                        creation = [f'(object_create_anew {name})', *actor_permutations.get(name, ())]
                        markers = actor.get('clone_player_weapon') if not halo1 else None
                        if markers:
                            creation.append(player_weapon_clone_script(name, markers))
                        if markers or (not halo1 and name in moving_actors):
                            # Preserve moved attachments and cloned weapons across cuts.
                            setup.append(_guard(f'(= (object_get_health {name}) -1)', creation))
                        else:
                            setup.extend(creation)
                    if actor['graph'] and Path(actor['tag']).suffix.lower() == '.biped':
                        setup.append(f'(unit_suspended {name} true)')
                        if halo1:
                            setup.append(f'(object_beautify {name} true)')
                    animate = []
                    for item in actor.get('attachments', ()):
                        attachment = item['name']
                        attach = f'(objects_attach {name} {_quoted(item["marker"])} {attachment} {_quoted(item["attachment_marker"])})'
                        if not halo1 and name in moving_actors:
                            setup.append(_guard(f'(= (object_get_health {attachment}) -1)',
                                                [f'(object_create_anew {attachment})', attach]))
                        else:
                            setup.extend([f'(object_create_anew {attachment})', attach])
                        if not halo1 and item['hidden']:
                            setup.append(f'(object_hide {attachment} true)')
                    if not halo1:
                        subjects = lighting.get('subjects', {})
                        if name in subjects:
                            enabled = str(subjects[name]).lower()
                            for subject in [name, *(item['name'] for item in actor.get('attachments', ()))]:
                                setup.append(f'(object_uses_cinematic_lighting {subject} {enabled})')
                        if actor.get('shadowless'):
                            setup.append(f'(object_set_shadowless {name} true)')
                        if 'high_res' in shot:
                            setup.append(f'(object_cinematic_lod {name} {str(name in shot["high_res"]).lower()})')
                    if actor['graph']:
                        tag = tag_literal(actor['graph'])
                        unit = Path(actor['tag']).suffix.lower() != '.scenery'
                        cmd = 'custom_animation' if unit else 'scenery_animation_start'
                        relative = f' {anchor}' if not halo1 else ''
                        blend = ' false' if unit else ''
                        animate.append(f'({cmd + ("_relative" if relative else "")} {name} {tag} "{camera_clip}"{blend}{relative})')
                    if bound:
                        acquire = [_guard(f'(= {name} none)', _actor_bind(name, actor))]
                        if setup or animate:
                            acquire.append(_guard(_actor_present(name), setup + animate))
                        setup, animate = acquire, []
                    if condition:
                        playback.append(f'(if {condition} (begin ' + ' '.join(setup + animate) + ') '
                                        '(begin ' + ' '.join(_actor_cleanup(name, actor, halo1)) + '))')
                    elif bound:
                        playback.extend(setup)
                    else:
                        commands.extend(setup)
                        playback.extend(animate)
                frame_count = shot['count']
                cues = {offset: list(events) for offset, events in shot['cues'] if offset != frame_count}
                screen_cleanup = [command for offset, events in shot['cues'] if offset == frame_count
                                  for command in events]
                for offset, moves in camera_moves.items():
                    cues[offset] = moves + cues.get(offset, [])
                if fov := shot.get('fov'):
                    playback.insert(1, _halo2_fov_command(fov[0][1], 0, scene))
                    for (first, _), (last, angle) in zip(fov, fov[1:]):
                        cues.setdefault(first, []).insert(0, _halo2_fov_command(angle, last - first, scene))

                dof_keys = shot.get('dof_keys', ())
                if 'dof_keys' not in shot and shot.get('dof'):
                    dof_keys = [(0, shot['dof'])]
                for index, (offset, sample) in enumerate(dof_keys):
                    target = playback if offset == 0 else cues.setdefault(offset, [])
                    if index == 0 and not shared_screen_effects:
                        target.append('(cinematic_screen_effect_start true)')
                    distance, near, far = sample or (0, 0, 0)
                    target.append(f'(cinematic_screen_effect_set_depth_of_field {distance:g} {near:g} {near:g} 0 {far:g} {far:g} 0)')

                crossfade_duration, crossfade_exponent = shot.get('crossfade', (0, 1))
                crossfade = shared_screen_effects and shot is not final_shot and crossfade_duration > 0
                if crossfade:
                    # Capture the outgoing camera just before advancing the shot.
                    command = (f'(cinematic_screen_effect_set_crossfade {crossfade_duration:g})'
                               if crossfade_exponent == 1 else
                               f'(cinematic_screen_effect_set_crossfade2 {crossfade_duration:g} {crossfade_exponent:g})')
                    cues.setdefault(frame_count - 1, []).append(command)

                treatment = shot.get('screen_treatment')
                shot_screen_active = False
                if halo1 and treatment:
                    screen = SimpleNamespace(**treatment)
                    screen_start, shot_screen_active = halo1_shot_treatment(screen)
                    playback.extend(screen_start)
                    if screen.script_value:
                        screen_cleanup.append(f'(script_screen_effect_set_value {screen.value_index} 0)')
                tick = 0
                for offset, events in sorted(cues.items()):
                    if offset > tick:
                        playback.append(f'(sleep {offset - tick})')
                        tick = offset
                    for command in events:
                        if shot_screen_active:
                            if command == '(cinematic_screen_effect_start true)':
                                continue
                            if command == '(cinematic_screen_effect_stop)':
                                shot_screen_active = False
                        playback.append(command)
                        if reset_hud and command in {'(show_hud false)', '(show_hud true)'}:
                            hide = str(command == '(show_hud false)').lower()
                            playback.append(f'(set {reset_hud} {hide})')
                if shot_screen_active and '(cinematic_screen_effect_stop)' not in screen_cleanup:
                    screen_cleanup.insert(0, '(cinematic_screen_effect_stop)')
                if tick < frame_count:
                    playback.append(f'(sleep {frame_count - tick})')
                if dof_keys:
                    if shared_screen_effects:
                        playback.append('(cinematic_screen_effect_set_depth_of_field 0 0 0 0 0 0 0)')
                    else:
                        playback.append('(cinematic_screen_effect_stop)')
                clip_start, clip_end = [], []
                for plane, distance in zip(('near', 'far'), shot.get('playback_clip', (None, None)), strict=True):
                    if distance is not None:
                        function = f'cinematic_set_{plane}_clip_distance'
                        clip_start.append(f'({function} {distance:.8g})')
                        default = '0' if halo1 else f'rasterizer_{plane}_clip_distance'
                        clip_end.append(f'({function} {default})')
                script(shot_name, [*commands, *shot['header'], *clip_start, *playback, *screen_cleanup,
                                   *shot['footer'], *clip_end])
            cleanup = [command for name, actor in actors.items() for command in _actor_cleanup(name, actor, halo1)]
            if not halo1:
                cleanup.append(f'(object_destroy {anchor})')
            cleanup_call = []
            if cleanup:
                cleanup_call = [script(scene_name + '_cleanup', cleanup)]
            scene_header = [script(scene_name + '_header', scene['header'])] if scene['header'] else []
            scene_footer = [script(scene_name + '_footer', scene['footer'])] if scene['footer'] else []

            def scene_body(shots):
                return [*scene_header, *(f'({name})' for name in shots), *scene_footer, *cleanup_call]

            script(scene_name, scene_body(shot_calls))
            entry(scene_name + '_start', [f'({scene_name})'], shots=scene['shots'])
            for shot_name, shot in zip(shot_calls, scene['shots'], strict=True):
                entry(shot_name + '_start', scene_body([shot_name]), shots=(shot,))
            scene_calls.append(f'({scene_name})')

        if debug_camera:
            first_camera = f'(camera_set "{debug_camera}" 0)'
        else:
            # A scoped actor/scene export can reuse compiled camera tags after sources were archived.
            first_id = first_scene['id']
            first_graph = tag_literal(Path(asset_path, 'camera', first_id, first_id + '.model_animation_graph'))
            first_anchor = None if halo1 else _anchor_name(first_scene)
            first_camera = _camera_animation(first_graph, 'shot_01', first_anchor)
        preview = [first_camera]
        debug_body = [f'({prefix}_scenes)']
        if halo1 and debug_camera:
            # Halo 1 updates actors within the active visibility clusters. The
            # debug camera can be in a different room or BSP from the player.
            preview.append(f'(object_pvs_set_camera "{debug_camera}")')
            debug_body.append('(object_pvs_clear)')
        preview.append('(fade_in 0 0 0 0)')
        if not halo1:
            preview.append(f'(cinematic_show_letterbox_immediate {letterbox})')
            fov = first_scene['shots'][0].get('fov')
            if fov:
                preview.append(_halo2_fov_command(fov[0][1], 0, first_scene))
        script(prefix + '_scenes', [*header, *scene_calls])
        all_shots = [shot for scene in record['scenes'] for shot in scene['shots']]
        entry(prefix + '_play', [f'({prefix}_scenes)'], shots=all_shots, asset_footer=footer)
        script(prefix + '_start', [f'({prefix}_play)'])
        entry(prefix + '_debug', debug_body, shots=all_shots, setup=debug_setup, preview=preview, asset_footer=footer)
        text = owner + '\n\n' + '\n\n'.join(definitions) + '\n'
        if halo1:
            parent_count = len(parent.block(parent.tag.root(), CAMERA_POINT_BLOCK))
            child_count = _child_camera_point_count(parent, staged_children)
            if parent_count + child_count > block_definition('halo1', CAMERA_POINT_BLOCK)['max_count']:
                raise _camera_capacity_error(parent, parent_count, child_count)
        if write_animations is not None:
            write_animations()
        revision = _playback_revision(text, export, record['scenes'])
        revision_script = prefix + '_revision'
        text += f'\n(script static long {revision_script} {revision})\n'
        if not halo1:
            source_tag = relative_source.with_suffix('.scenario_hs_source_file')
            document = staged.enter_context(TagDocument(source_tag, tags_root=export.tags_dir, game=export.target_game))
            root = document.tag.root()
            if not document.tag_is_new:
                existing = bytes(root.field('source').value).decode('utf-8-sig', errors='replace').splitlines()
                if not existing or existing[0].rstrip() != owner:
                    raise ExportCancelled(f'A script source tag already uses {source_tag.name}. Rename this cinematic asset')
            root.field('name').set(prefix)
            root.field('source').set(text.encode('utf-8'))
            document.tag_has_changes = True
            resources = parent.block(parent.tag.root(), 'scenario resources')
            if not len(resources):
                resources.add()
            sources = parent.block(resources[0], 'script source')
            reference = parent.reference_from_path(source_tag)
            old_tag = parent.reference_from_path(_script_path(relative_path, legacy).with_suffix('.scenario_hs_source_file'))
            for index in reversed(range(len(sources))):
                if replace_legacy and parent.reference(sources[index], 'reference') == old_tag:
                    sources.delete(index)
                    parent.tag_has_changes = True
            if not any(parent.reference(row, 'reference') == reference for row in sources):
                parent.set_reference(sources[sources.add()], 'reference', source_tag)
        write_outputs([], auxiliary_outputs=[(source, text),
                                              (playback_file(export.asset_path), json.dumps(record, indent=2) + '\n')])
    if replace_legacy:
        old_source.unlink()
    print(f'--- Wrote {source.relative_to(export.data_dir)}')

    from ..game.remote_cinematic import refresh_classic_tag_tests

    project = utils.get_project(export.scene_settings.scene_project)
    if project is not None:
        refresh_classic_tag_tests(project.project_path, export.tags_dir, export.target_game,
                                  relative_path.as_posix(), revision_script, revision)
