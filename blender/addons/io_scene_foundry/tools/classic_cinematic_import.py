"""Restore Blender scenes from a Foundry Halo 1 or Halo 2 cinematic export."""

from collections import defaultdict
from pathlib import Path

import bpy
from mathutils import Matrix

from .. import utils
from ..coordinate_system import CoordinateSystem
from ..export.classic_cinematic import EVENT_PROPERTIES, PLACEMENTS, actor_end_hold, camera_anchor_matrix, read_playback
from ..export.halo1_camera_points import sample_camera_points
from ..legacy.jma import JMA
from ..tags.cinematic_import import apply_cinematic_actor_settings

# Halo cameras look along local X. Blender cameras look along local -Z.
BLENDER_CAMERA_AXES = Matrix(((0, 0, -1, 0), (-1, 0, 0, 0),
                              (0, 1, 0, 0), (0, 0, 0, 1)))


def _project_file(root, value, suffix):
    path = Path(str(value).replace('\\', '/'))
    resolved = (root / path).resolve()
    if path.is_absolute() or not resolved.is_relative_to(root) or resolved.suffix.lower() != suffix:
        raise ValueError(f'Invalid cinematic file path: {value}')
    if not resolved.is_file():
        raise FileNotFoundError(resolved)
    return resolved


def _source_paths(record, path, data, tags):
    asset = Path(record['asset'])
    if asset.is_absolute() or (data / asset).resolve() != path.parent or not path.parent.is_relative_to(data):
        raise ValueError('Open the cinematic export from its asset folder in the current project data directory')
    _project_file(tags, record['scenario'], '.scenario')
    extension = '.jmw' if record['game'] == 'halo1' else '.jmm'
    graph_suffix = '.model_animations' if record['game'] == 'halo1' else '.model_animation_graph'
    seen = set()
    result = []
    for scene in record['scenes']:
        scene_id = scene['id']
        if scene_id.casefold() in seen or not scene['shots']:
            raise ValueError(f'{scene_id}: duplicate or empty cinematic scene')
        seen.add(scene_id.casefold())
        for actor in scene['actors'].values():
            tag_name = actor['tag']
            suffix = Path(tag_name).suffix.lower()
            if suffix not in PLACEMENTS:
                raise ValueError(f'Unsupported cinematic actor tag: {tag_name}')
            _project_file(tags, tag_name, suffix)
        shots = []
        next_frame = scene['shots'][0]['start']
        for index, shot in enumerate(scene['shots'], 1):
            if shot['start'] != next_frame or not 1 <= shot['count'] <= 32767:
                raise ValueError(f'{scene_id}: invalid shot timing for shot {index}')
            next_frame += shot['count']
            clip = f'shot_{index:02d}' + extension
            camera = None
            if record['game'] != 'halo1' or not shot.get('camera_points'):
                camera = _project_file(data, asset / 'camera' / scene_id / 'animations' / clip, extension)
            actors = {}
            for name in shot['actors']:
                graph_name = scene['actors'][name]['graph']
                if not graph_name:
                    continue
                graph = Path(graph_name)
                if graph.suffix != graph_suffix:
                    raise ValueError(f'Invalid animation graph path: {graph}')
                actor_clip = graph.parent / 'animations' / Path(clip).with_suffix('.jmm')
                try:
                    actors[name] = _project_file(data, actor_clip, '.jmm')
                except FileNotFoundError:
                    if record['game'] != 'halo1' or record['version'] == 2:
                        raise
                    # Earlier Halo 1 exports used JMW for actor clips.
                    actors[name] = _project_file(data, actor_clip.with_suffix('.jmw'), '.jmw')
            shots.append((camera, actors))
        result.append(shots)
    if not result:
        raise ValueError('The cinematic export does not contain any scenes')
    return result


def _clip(path, frames, *, end_hold=0):
    data = JMA()
    data.from_file(path)
    if data.fps != 30 or data.frame_count not in {frames, frames + 1, frames + 1 + end_hold}:
        raise ValueError(f'{path.name}: exported animation does not match the shot timing')
    return data.nodes, data.transforms[:frames]


def _curves(ob, name, id_type='OBJECT'):
    action = bpy.data.actions.new(name)
    slot = action.slots.new(id_type, ob.name)
    animation = ob.animation_data_create()
    animation.action = action
    animation.action_slot = slot
    return utils.get_fcurves(action, slot)


def _keyframes(curve, evaluated, interpolation='LINEAR'):
    if len(evaluated) == 1 or all(value == evaluated[0][1] for _, value in evaluated):
        curve.keyframe_points.insert(*evaluated[0])
    else:
        curve.keyframe_points.add(len(evaluated))
        curve.keyframe_points.foreach_set('co', [value for point in evaluated for value in point])
        for keyframe in curve.keyframe_points:
            keyframe.interpolation = interpolation
        curve.update()


def _write_transform_curves(curves, path, samples, *, with_scale=True):
    for prop, values in zip(('location', 'rotation_quaternion', 'scale'), zip(*samples)):
        if prop == 'scale' and not with_scale:
            break
        for index in range(len(values[0][1])):
            fcurve = curves.new(path + prop, index=index)
            _keyframes(fcurve, [(frame, value[index]) for frame, value in values])


def _frame_components(frame, matrix, previous):
    location, rotation, scale = matrix.decompose()
    if previous is not None:
        rotation.make_compatible(previous)
    return ((frame, location), (frame, rotation), (frame, scale))


def _new_camera(scene, shot, source, convention, native_anchor, *, legacy):
    data = bpy.data.cameras.new(shot['name'])
    camera = bpy.data.objects.new(data.name, data)
    scene.collection.objects.link(camera)
    if legacy:
        camera.parent = scene.nwo.cinematic_anchor
    to_local = camera.parent.matrix_world.inverted_safe() if camera.parent is not None else Matrix.Identity(4)
    camera.rotation_mode = 'QUATERNION'
    data.lens = shot['lens']
    if clipping := shot.get('clipping'):
        data.clip_start, data.clip_end = clipping
    if sensor := shot.get('sensor'):
        data.sensor_fit, data.sensor_width, data.sensor_height = sensor
    optics = [('lens', shot.get('lens_keys', ()), 'LINEAR')]
    if focus := shot.get('focus_keys'):
        distances = [(frame, convention.distance(value, world_units=True))
                     for frame, value in focus['distance']]
        optics.extend((('dof.focus_distance', distances, 'LINEAR'),
                       ('dof.aperture_fstop', focus['aperture'], 'LINEAR'),
                       ('dof.use_dof', focus['enabled'], 'CONSTANT')))
        for prop, keys, _ in optics[1:]:
            setattr(data.dof, prop.removeprefix('dof.'), keys[0][1])
    elif dof := shot.get('dof'):
        data.dof.use_dof = True
        data.dof.focus_distance = convention.distance(dof[0], world_units=True)
        data.dof.aperture_fstop = shot.get('dof_aperture', data.dof.aperture_fstop)
    animated_optics = [(prop, keys, interpolation) for prop, keys, interpolation in optics if len(keys) > 1]
    if animated_optics:
        curves = _curves(data, camera.name + ' Optics', 'CAMERA')
        for prop, keys, interpolation in animated_optics:
            _keyframes(curves.new(prop), [(shot['start'] + frame, value) for frame, value in keys], interpolation)
    camera.nwo.header = '\n'.join(shot['header'])
    camera.nwo.footer = '\n'.join(shot['footer'])
    for name, value in shot.get('screen_treatment', {}).items():
        setattr(camera.nwo.halo1_screen_treatment, name, value)
    near, far = shot.get('playback_clip', (None, None))
    camera.nwo.cinematic_override_near_clip = near is not None
    camera.nwo.cinematic_override_far_clip = far is not None
    if crossfade := shot.get('crossfade'):
        camera.nwo.cinematic_crossfade_duration, camera.nwo.cinematic_crossfade_exponent = crossfade
    marker = scene.timeline_markers.new(camera.name, frame=shot['start'])
    marker.camera = camera
    if source is None:
        camera.nwo.cinematic_halo1_camera_mode = 'POINTS'
        camera.nwo.cinematic_camera_point_reduction = shot.get('camera_point_reduction', .5)
        transforms = (Matrix.LocRotScale(sample.position * 100, sample.rotation, (1, 1, 1))
                      for sample in sample_camera_points(shot['camera_points'], shot['count']))
    else:
        nodes, frames = _clip(source, shot['count'])
        if len(nodes) != 1:
            raise ValueError(f'{source.name}: the cinematic camera graph needs one node')
        transforms = (sample[nodes[0]] for sample in frames)
    samples = []
    for frame, transform in enumerate(transforms, shot['start']):
        matrix = to_local @ convention.placement(native_anchor @ transform) @ BLENDER_CAMERA_AXES
        samples.append(_frame_components(frame, matrix, samples[-1][1][1] if samples else None))
    _write_transform_curves(_curves(camera, camera.name), '', samples, with_scale=False)
    return camera


def _import_actor(context, entry, collection):
    from .importer import NWOImporter

    importer = NWOImporter(context, existing_scene=True)
    importer.for_cinematic = True
    importer.tag_render = True
    importer.tag_markers = True
    importer.tag_variant = entry.get('variant', '')
    permutation = entry.get('permutation', '')
    if isinstance(permutation, int):
        importer.halo1_permutation_index = permutation
    else:
        importer.tag_permutation = permutation
    path = str(importer.tags_path / entry['tag'])
    _, armature, _, _ = importer.import_object([path], None, return_cin_stuff=True,
                                               parent_collection=collection, defer_variant_child_parenting=False)
    return armature


def _animate_actor(armature, sources, convention, native_anchor, *, end_hold=0):
    root_inverse = armature.matrix_world.inverted_safe()
    bones = armature.data.bones
    rest_inverse = {bone.name: (bone.parent.matrix_local.inverted_safe() @ bone.matrix_local
                                if bone.parent else bone.matrix_local).inverted_safe() for bone in bones}
    tracks = defaultdict(list)
    for shot, path in sources:
        nodes, transforms = _clip(path, shot['count'], end_hold=end_hold)
        for node in nodes:
            bone = bones.get(node.name)
            if bone is None:
                raise ValueError(f'{armature.name}: animation node {node.name} is missing from the actor')
            samples = tracks[bone.name]
            armature.pose.bones[bone.name].rotation_mode = 'QUATERNION'
            for frame, sample in enumerate(transforms, shot['start']):
                local = sample[node]
                if node.parent is None:
                    local = root_inverse @ convention.placement(native_anchor @ local)
                    if bone.parent is not None:
                        local = bone.parent.matrix_local.inverted_safe() @ local
                else:
                    local = convention.placement(local, root=False)
                delta = rest_inverse[bone.name] @ local
                samples.append(_frame_components(frame, delta, samples[-1][1][1] if samples else None))
    curves = _curves(armature, armature.name + ' Cinematic')
    for name, samples in tracks.items():
        path = armature.pose.bones[name].path_from_id() + '.'
        _write_transform_curves(curves, path, samples)


def _restore_events(settings, shot, actors):
    from ..tags.cinematic_cues import CUE_PROPERTIES
    for entry in shot['events']:
        kind = entry['type']
        if kind not in EVENT_PROPERTIES:
            continue
        event = settings.cinematic_events.add()
        event.type = kind
        event.frame = entry['frame']
        if 'actor' in entry:
            event.actor = actors.get(entry['actor'])
        if kind == 'DIALOGUE' and 'default_sound_effect' in entry:
            event.default_sound_effect = entry['default_sound_effect']
        if kind == 'EFFECT':
            event.marker = actors.get(entry.get('marker'))
            event.marker_name = entry['marker_name']
        elif kind == 'SCRIPT':
            event.script = entry['script']
            event.script_color = entry['script_color']
            event.script_state = entry.get('script_state', '0')
            event.script_attachment = entry.get('script_attachment') or 'NONE'
            event.script_weapon_barrel = entry.get('script_weapon_barrel', '0')
            if 'script_damage_tag' in entry:
                event.script_damage_tag = entry['script_damage_tag']
            for name in CUE_PROPERTIES.get(entry['script_type'], ()):
                if name in entry:
                    setattr(event, name, entry[name])
        for key in EVENT_PROPERTIES[kind]:
            setattr(event, key, entry[key])


def import_playback(context, path):
    """Import generated animation sources and authored cues into new Blender scenes."""
    path = Path(path).resolve()
    record = read_playback(path)
    project = utils.get_project()
    if not project or project.game != record['game']:
        raise ValueError(f'Select the {record["game"]} editing kit used for this cinematic')
    data = Path(project.data_directory).resolve()
    tags = Path(project.tags_directory).resolve()
    source_paths = _source_paths(record, path, data, tags)
    main = utils.get_scene_props()
    if main.sidecar_path or main.cinematic_scenes:
        raise ValueError('Open a new Blender file to restore this exported cinematic')
    convention = CoordinateSystem(record['scale'], record['forward'])
    settings = {
        'asset_type': 'cinematic', 'is_main_scene': True, 'scale': convention.scale,
        'forward_direction': convention.forward, 'cinematic_scenario': record['scenario'],
        'cinematic_bsp': record.get('debug_bsp', ''),
        'cinematic_disable_letterbox': not record['letterbox'],
        'cinematic_header': '\n'.join(record['header']), 'cinematic_footer': '\n'.join(record['footer']),
        'cinematic_skip_footer': '\n'.join(record['skip']),
    }
    previous = {key: getattr(main, key) for key in settings}
    original = context.window.scene
    imported = []
    datablocks = (bpy.data.objects, bpy.data.actions, bpy.data.cameras, bpy.data.armatures,
                  bpy.data.meshes, bpy.data.lights, bpy.data.collections)
    existing = [set(group) for group in datablocks]
    try:
        for key, value in settings.items():
            setattr(main, key, value)
        for info, files in zip(record['scenes'], source_paths, strict=True):
            scene = bpy.data.scenes.new(info['name'])
            imported.append(scene)
            context.window.scene = scene
            scene.nwo.scale = convention.scale
            scene.nwo.forward_direction = convention.forward
            scene.render.fps, scene.render.fps_base = 30, 1.0
            if render := info.get('render'):
                scene.render.resolution_x, scene.render.resolution_y = render[:2]
                scene.render.pixel_aspect_x, scene.render.pixel_aspect_y = render[2:]
            scene.frame_start = info['shots'][0]['start']
            last = info['shots'][-1]
            scene.frame_end = last['start'] + last['count'] - 1
            if info['anchor'] is not None:
                anchor = bpy.data.objects.new(scene.name + ' Anchor', None)
                scene.collection.objects.link(anchor)
                anchor.matrix_world = Matrix(info['anchor'])
                scene.nwo.cinematic_anchor = anchor
            legacy = record['version'] == 1
            halo1 = record['game'] == 'halo1'
            native_anchor = camera_anchor_matrix(info['anchor_placement'])
            camera_basis = Matrix.Identity(4)
            if halo1 and not legacy:
                camera_basis = native_anchor.inverted()
            elif legacy and not halo1:
                camera_basis = native_anchor
            actors = {}
            actor_sources = defaultdict(list)
            collection = bpy.data.collections.new(scene.name + ' Actors')
            scene.collection.children.link(collection)
            for key, entry in info['actors'].items():
                armature = _import_actor(context, entry, collection)
                if armature is None:
                    raise ValueError(f'{entry["name"]}: the object tag has no armature')
                if legacy:
                    armature.parent = scene.nwo.cinematic_anchor
                armature.name = entry['name']
                armature.nwo.cinematic_object = entry['tag']
                armature.nwo.classic_actor_source = entry.get('source', 'CREATE')
                armature.nwo.classic_actor_scenario_name = entry.get('scenario_object', '')
                if not halo1:
                    armature.nwo.cinematic_variant = entry.get('variant', '')
                    if markers := entry.get('clone_player_weapon'):
                        armature.nwo.cinematic_clone_player_weapon = True
                        armature.nwo.cinematic_player_weapon_marker, armature.nwo.cinematic_player_weapon_child_marker = markers
                armature.nwo.no_lightmap_shadow = entry.get('shadowless', False)
                armature.nwo.effect_object = entry.get('effect_object', False)
                if armature.nwo.effect_object:
                    local = native_anchor.inverted() @ camera_anchor_matrix(entry['spawn'])
                    armature.matrix_world = convention.placement(local)
                for count in (1, 2):
                    setattr(armature.nwo, f'override_{count}_player', count in entry.get('players', (1, 2)))
                armature.nwo.override_script = '\n'.join(entry.get('condition', ()))
                for item in entry.get('attachments', ()):
                    attachment = armature.nwo.attachments.add()
                    attachment.attachment_type = item['tag']
                    attachment.marker_name = item['marker']
                    attachment.attachment_marker_name = item['attachment_marker']
                    attachment.invisible = item['hidden']
                actors[key] = armature
            for shot, (camera_file, actor_files) in zip(info['shots'], files, strict=True):
                camera = _new_camera(scene, shot, camera_file, convention, camera_basis, legacy=legacy)
                active = [actors[key] for key in shot['actors']]
                apply_cinematic_actor_settings(camera, active, actors.values())
                if 'high_res' in shot and not halo1:
                    high_res = {actors[key] for key in shot['high_res']}
                    camera.nwo.use_high_res = high_res == set(active)
                    if high_res and high_res != set(active):
                        camera.nwo.actors.clear()
                        camera.nwo.actors_type = 'include'
                        for actor in active:
                            choice = camera.nwo.actors.add()
                            choice.actor = actor
                            choice.high_res = 'ON' if actor in high_res else 'OFF'
                for key, source_file in actor_files.items():
                    actor_sources[key].append((shot, source_file))
                _restore_events(scene.nwo, shot, actors)
            context.view_layer.update()
            for key, armature in actors.items():
                if not actor_sources[key]:
                    continue
                basis = camera_basis
                if halo1 and record['version'] == 2:
                    basis = camera_basis @ camera_anchor_matrix(info['actors'][key]['spawn'])
                end_hold = actor_end_hold(record['game'], info['actors'][key]['tag'])
                _animate_actor(armature, actor_sources[key], convention, basis, end_hold=end_hold)
            scene.frame_set(scene.frame_start)
            for key, armature in actors.items():
                profiles = info['actors'][key].get('lighting_profiles', ())
                if not halo1 and profiles:
                    from ..ui.panel.cinematic_lighting import restore_actor_lighting
                    restore_actor_lighting(context, armature, profiles, record['game'])
        for info, scene in zip(record['scenes'], imported, strict=True):
            item = main.cinematic_scenes.add()
            item.name, item.scene = info['id'], scene
            item.header, item.footer = '\n'.join(info['header']), '\n'.join(info['footer'])
        for table in (main.regions_table, main.permutations_table):
            if not table:
                row = table.add()
                row.old = row.name = 'default'
        main.sidecar_path = str(Path(record['asset'], Path(record['asset']).name + '.sidecar.xml'))
        context.window.scene = imported[0]
        return imported
    except Exception:
        context.window.scene = original
        main.cinematic_scenes.clear()
        for scene in imported:
            bpy.data.scenes.remove(scene)
        for group, previous_blocks in zip(datablocks, existing, strict=True):
            for block in set(group) - previous_blocks:
                group.remove(block, do_unlink=True)
        for key, value in previous.items():
            setattr(main, key, value)
        raise
