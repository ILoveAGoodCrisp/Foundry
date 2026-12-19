"""Export camera action tracks into a single-node Halo animation graph."""
from contextlib import nullcontext
from dataclasses import replace
from math import floor
import os
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from xml.etree import ElementTree as ET

import bpy

from .. import foundry_output, utils
from ..coordinate_system import CoordinateSystem
from ..exceptions import ExportCancelled
from ..granny_export.adapter import build_export_file, metadata, numeric_buffer, sampled_animation, vertex_data
from ..granny_export.backend import ExportBackend, backend_for_export
from ..granny_export.minimal import write_minimal_file
from ..granny_export.model import (
    Bone, ExportDataError, Material, MaterialGroup, Mesh, Model, Scalar, Skeleton, Topology,
)
from ..granny_export.rust_writer import write_rust_file
from ..legacy.halo1_skeleton import preserve_animation_graph
from ..legacy.jms_format import JMS
from ..tags.animation_graph import AnimationGraphTag
from ..tags.animation_names import animation_name_key, compiled_animation_name_key
from ..tags.backend import read_only_tags
from ..tools.asset_types import AssetType
from ..tools.camera_track_sync import camera_action_track
from .build_sidecar import Sidecar
from .cinematic import camera_position_axes, camera_rotation_from_axes
from .classic_cinematic import CAMERA_GRAPH_NODE, camera_skeleton, compile_classic_graph
from .cleanup import ANIMATION_EXTENSIONS, prune_intermediates
from .export_info import ExportInfo, MeshType, ObjectType
from .legacy import LegacyExportScene, ensure_asset_marker, filename, write_outputs
from .standalone import SettingsView

TIME_STEP = 1 / 30
IDENTITY_SCALE = (1, 0, 0, 0, 1, 0, 0, 0, 1)


def _clip_plans(context, nwo, settings, game, object_scope):
    scope = settings.export_animations
    animations = list(nwo.animations)
    if scope == 'ACTIVE':
        index = nwo.active_animation_index
        animations = animations[index:index + 1] if index >= 0 else []
    eligible = {ob for ob in context.view_layer.objects
                if ob.type == 'CAMERA' and ob.nwo.export_this and not ob.nwo.ignore_for_export}
    if object_scope is None:
        object_scope = utils.export_object_scope(context, nwo)
    if object_scope is not None:
        eligible.intersection_update(object_scope)

    plans = []
    names = set()
    for animation in animations:
        if not animation.export_this:
            continue
        track = camera_action_track(animation, object_scope=eligible, for_graph=True)
        if track is None:
            continue
        name = filename(' '.join(animation.name.replace(':', ' ').split()))
        if game == 'halo1' and len(name.encode('utf-8')) >= 32:
            raise ExportCancelled(f'{name}: Halo 1 animation names must be shorter than 32 bytes')
        key = animation_name_key(name)
        if key in names:
            raise ExportCancelled(f'Multiple camera animations export as {name}')
        if animation.frame_end < animation.frame_start:
            raise ExportCancelled(f'{name}: the end frame is before the start frame')
        names.add(key)
        plans.append((name, animation, track))
    if not plans:
        raise ExportCancelled('Add an enabled animation with a camera action track in the Animation Manager')
    return plans


def _sample_clip(context, name, animation, track, convention):
    scene, camera = context.scene, track.object
    action = track.action
    original_frame = scene.frame_current, scene.frame_subframe
    original_camera = scene.camera
    transform_properties = ('location', 'rotation_euler', 'rotation_quaternion', 'rotation_axis_angle',
                            'scale', 'delta_location', 'delta_rotation_euler', 'delta_rotation_quaternion', 'delta_scale')
    original_transform = {prop: tuple(getattr(camera, prop)) for prop in transform_properties}
    data = camera.animation_data
    old_binding = (data.action, data.action_slot, data.last_slot_identifier, data.use_nla) if data else None
    if data is not None and data.use_tweak_mode:
        raise ExportCancelled(f'{camera.name}: exit NLA Tweak Mode before exporting')
    try:
        data = camera.animation_data_create()
        data.use_nla = False
        data.action = action
        slots = tuple(data.action_suitable_slots)
        if slots:
            slot = next((slot for slot in slots if slot.name_display == camera.name), None)
            if old_binding is not None and old_binding[0] == action and old_binding[1] in slots:
                slot = old_binding[1]
            if slot is None:
                slot = action.slots.active if action.slots.active in slots else slots[0]
            data.action_slot = slot
        elif action.slots:
            raise ExportCancelled(f'{name}: {action.name} has no action slot for camera object transforms')

        positions, rotations = [], []
        previous_rotation = None
        fps = scene.render.fps / scene.render.fps_base
        count = 1 + round((animation.frame_end - animation.frame_start) / fps / TIME_STEP)
        for index in range(count):
            foundry_output._raise_if_cancel_requested()
            frame = animation.frame_start + index * TIME_STEP * fps
            if index == count - 1 and index > 0:
                frame = animation.frame_end
            integer = floor(frame)
            scene.frame_set(integer, subframe=frame - integer)
            evaluated = camera.evaluated_get(context.evaluated_depsgraph_get())
            pos, forward, up = camera_position_axes(evaluated, convention.to_world_scale,
                                                     convention.to_halo_rotation, label='Camera')
            rotation = camera_rotation_from_axes(forward, up)
            if previous_rotation is not None:
                rotation.make_compatible(previous_rotation)
            previous_rotation = rotation
            positions.extend(pos / convention.to_world_scale)
            rotations.extend((rotation.x, rotation.y, rotation.z, rotation.w))
        return SimpleNamespace(name=name, frame_count=count,
                               legacy_tracks=[(CAMERA_GRAPH_NODE, positions, rotations, IDENTITY_SCALE * count)])
    finally:
        if old_binding is None:
            camera.animation_data_clear()
        else:
            data.action, slot, identifier, data.use_nla = old_binding
            if data.action is not None:
                data.action_slot = slot
            data.last_slot_identifier = identifier
        for prop, value in original_transform.items():
            setattr(camera, prop, value)
        scene.frame_set(original_frame[0], subframe=original_frame[1])
        scene.camera = original_camera


def _legacy_export(context, nwo, settings, asset, data, graph, clips, *, write_tags):
    cwd = Path.cwd()
    try:
        export = LegacyExportScene(context, '', '', 'animation', asset.name, str(asset), False,
                                   settings, nwo, context.scene)
        export.virtual_scene = SimpleNamespace(time_step=TIME_STEP)
        source_dir = asset / 'animations'
        extension = '.jmw' if export.target_game == 'halo1' else '.jmm'
        skeleton_path, skeleton = camera_skeleton(export, asset)
        if clips is not None:
            for path in skeleton_path.parent.glob('*.jms'):
                try:
                    nodes = JMS.from_file(path).nodes
                except (OSError, ValueError) as error:
                    raise ExportCancelled(f'Cannot read the existing render source {path}') from error
                if [(node.name, node.parent) for node in nodes] != [(CAMERA_GRAPH_NODE, -1)]:
                    raise ExportCancelled(f'{path.name} uses a different skeleton. Export the camera graph to its own folder')
            node = skeleton.nodes[0]
            outputs = [(source_dir / (clip.name + extension),
                        export.cinematic_jma_text(clip, [node], {node.name: -1})) for clip in clips]
            write_outputs([*outputs, (skeleton_path, skeleton)], maya_order=settings.legacy_maya_order,
                          source_root=asset)
            ensure_asset_marker(asset, data, nwo)
            expected = {animation_name_key(path.stem) for path, _ in outputs}
            keep = {path for path, _ in outputs}
            if settings.export_animations == 'ACTIVE':
                keep.update(path for path in source_dir.iterdir() if animation_name_key(path.stem) not in expected)
            prune_intermediates(asset, keep, {source_dir: ANIMATION_EXTENSIONS})

        if write_tags:
            sources = sorted(source_dir.glob('*' + extension))
            if not sources or not skeleton_path.is_file():
                raise ExportCancelled('Camera graph sources are missing. Run Full Export first')
            if export.target_game != 'halo1':
                from ..legacy.halo2_animation import validate_existing_sources
                validate_existing_sources(asset, game=export.target_game)
            foundry_output.operation_stage('Compiling camera graph', 0.60, 0.98)
            compile_classic_graph(export, graph, {path.stem for path in sources}, [CAMERA_GRAPH_NODE],
                                  label='camera animation graph')
    finally:
        os.chdir(cwd)


def _camera_networks(sidecar):
    """Find the camera inputs already exported into the asset's graph sidecar."""
    if not sidecar.is_file():
        return []
    try:
        content = ET.parse(sidecar).find(".//ContentObject[@Type='model_animation_graph']")
    except ET.ParseError as error:
        raise ExportCancelled(f'Cannot read {sidecar.name}. Run Full Export to rebuild the sidecar') from error
    if content is None:
        return []
    return [network for network in content.findall('ContentNetwork')
            if Path(network.findtext('IntermediateFile') or '').parent.name == 'camera_animations']


def _gr2_camera_skeleton():
    world = Bone('world', -1, metadata=metadata({
        'bungie_frame_world': 1, 'bungie_frame_ID1': 8078, 'bungie_frame_ID2': 378163771,
        'bungie_object_type': ObjectType.frame.value,
    }))
    camera = Bone(CAMERA_GRAPH_NODE, 0, metadata=metadata({
        'bungie_frame_ID1': 1, 'bungie_frame_ID2': 0, 'bungie_object_animates': 1,
        'bungie_object_type': ObjectType.frame.value,
    }))
    return Skeleton('world', (world, camera))


def _gr2_render_stub(export_file, corinth):
    # Tool expects render geometry when compiling a new model animation graph.
    source = SimpleNamespace(
        positions=((0., 0., 0.), (1., 0., 0.), (0., 1., 0.)),
        normals=((0., 0., 1.),) * 3,
        texcoords=(((0., 0., 0.), (1., 0., 0.), (0., 1., 0.)),),
    )
    vertices = vertex_data(source, corinth=corinth)
    topology = Topology(numeric_buffer((0, 1, 2), Scalar.INT32), (MaterialGroup(0, 0, 1),))
    material = Material('invalid', metadata({
        'bungie_shader_path': r'shaders\invalid', 'bungie_shader_type': 'material' if corinth else 'shader',
    }))
    mesh = Mesh('default_render', vertices, topology, (material,), (CAMERA_GRAPH_NODE,), metadata({
        'bungie_object_type': ObjectType.mesh.value, 'bungie_mesh_type': MeshType.default.value,
        'bungie_mesh_region': 'default',
    }))
    model = replace(export_file.models[0], meshes=(mesh,))
    return replace(export_file, models=(model, *export_file.models[1:]), vertex_data=(vertices,),
                   topologies=(topology,), materials=(material,), meshes=(mesh,))


def _modern_export(context, nwo, settings, project, convention, asset, data, tags, graph, clips, *, write_tags):
    sidecar_path = asset / (asset.name + '.sidecar.xml')
    existing = _camera_networks(sidecar_path) if clips is None or settings.export_animations == 'ACTIVE' else []
    names = [network.get('Name') for network in existing]
    if clips is not None:
        # Camera curves use the prepared-data writer directly because they have
        # no Blender skeleton or virtual geometry to hand to the Granny DLL.
        try:
            backend = backend_for_export(False, settings)
            writer = write_rust_file if backend is ExportBackend.RUST else write_minimal_file
            scene_settings = SettingsView(nwo, animations=(), animation_copies=())
            relative = sidecar_path.relative_to(data)
            sidecar = Sidecar(sidecar_path, relative, asset, asset.name, AssetType.ANIMATION,
                              scene_settings, project.corinth, context, tags)
            source_dir = asset / 'export' / 'camera_animations'
            skeleton = _gr2_camera_skeleton()
            source_scene = SimpleNamespace(models={}, corinth=project.corinth, mirror=settings.granny_mirror)
            export_info = ExportInfo(None, None).create_info()
            skeleton_path = source_dir.parent / 'models' / (asset.name + '_camera_skeleton.gr2')
            export_file = build_export_file(source_scene, {}, export_info=export_info,
                                            file_name=bpy.data.filepath or str(skeleton_path),
                                            art_tool_version=bpy.app.version, exporter_version=utils.get_version(),
                                            scale=convention.from_halo_scale)
            export_file = replace(export_file, skeletons=(*export_file.skeletons, skeleton),
                                  models=(Model('world', skeleton), *export_file.models))
            writer(export_file, skeleton_path)
            sidecar.add_file_data('skeleton', 'default', 'default', skeleton_path, bpy.data.filepath)
            render_path = skeleton_path.with_name(asset.name + '_camera_render.gr2')
            writer(_gr2_render_stub(export_file, project.corinth), render_path)
            sidecar.add_file_data('render', 'default', 'default', render_path, bpy.data.filepath)
            for clip in clips:
                path = source_dir / (clip.name + '.gr2')
                # Tool uses an exclusive endpoint for sampled GR2 curves.
                tracks = [(node, pos + pos[-3:], rot + rot[-4:], scale + scale[-9:])
                          for node, pos, rot, scale in clip.legacy_tracks]
                prepared = sampled_animation(clip.name, TIME_STEP, clip.frame_count + 1, tracks)
                writer(replace(export_file, track_groups=prepared.track_groups, animations=(prepared,)), path)
                sidecar.add_animation_file_data(path, bpy.data.filepath, clip.name, 'Uncompressed',
                                                'base', 'none', 'object', False, False)
                print(f'--- {path.relative_to(asset)}')
            new_keys = {animation_name_key(clip.name) for clip in clips}
            sidecar.child_animation_elements.extend(network for network in existing
                                                    if animation_name_key(network.get('Name')) not in new_keys)
            names = [clip.name for clip in clips] + [network.get('Name') for network in sidecar.child_animation_elements]
            sidecar.build()
            nwo.sidecar_path = str(relative)
            prune_intermediates(asset, {source_dir / (name + '.gr2') for name in names},
                                {source_dir: {'.gr2'}})
        except (ExportDataError, OSError) as error:
            raise ExportCancelled(f'Could not write camera graph sources: {error}') from error

    if write_tags:
        if not names or (clips is None and any(not (data / net.findtext('IntermediateFile')).is_file()
                                               for net in existing)):
            raise ExportCancelled('Camera graph sources are missing. Run Full Export first')
        foundry_output.operation_stage('Compiling camera graph', 0.60, 0.98)
        _compile_modern_graph(project, settings, data, tags, sidecar_path, graph, names)


def _compile_modern_graph(project, settings, data, tags, sidecar, graph, names):
    destination = tags / graph
    support_tags = [destination.with_suffix(suffix) for suffix in ('.model', '.render_model', '.scenery')]
    # The sidecar compiler needs temporary model tags to build the graph.
    # Preserve any of those tags that belonged to the project before this export.
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix='foundry_camera_', dir=destination.parent) as temporary:
        backups = {}
        for path in support_tags:
            if path.is_file():
                backups[path] = Path(temporary, path.name)
                copyfile(path, backups[path])
        cwd = Path.cwd()
        try:
            flags = ['preserve_namespaces', 'render', 'animation'] if project.corinth else ['draft']
            failed, message = utils.run_tool_sidecar(['import', sidecar.relative_to(data), *flags],
                                                     settings.event_level)
        finally:
            os.chdir(cwd)
            for path in support_tags:
                if path in backups:
                    backups[path].replace(path)
                else:
                    path.unlink(missing_ok=True)
    if failed or not destination.is_file():
        raise ExportCancelled(message or f'Tool did not create the camera animation graph: {graph}')
    with read_only_tags(), AnimationGraphTag(path=graph) as tag:
        if tag.get_nodes() != [CAMERA_GRAPH_NODE]:
            raise ExportCancelled(f'{graph}: compiled skeleton does not match the camera source')
        compiled = {compiled_animation_name_key(name, project.game) for name in tag.animation_names()}
        missing = {name for name in names if compiled_animation_name_key(name, project.game) not in compiled}
        if missing:
            raise ExportCancelled(f'{graph}: Tool did not compile {", ".join(sorted(missing))}')


def export_camera_graph(context, project, asset_path, nwo, settings, *, object_scope=None):
    if nwo.is_child_asset:
        raise ExportCancelled('A camera graph needs its own asset folder')
    if settings.export_animations == 'NONE':
        return
    data = Path(project.data_directory).resolve()
    tags = Path(project.tags_directory).resolve()
    asset = Path(asset_path).resolve()
    if asset == data or not asset.is_relative_to(data):
        raise ExportCancelled('Camera graphs must be exported into an asset folder inside the project data directory')
    extension = '.model_animations' if project.game == 'halo1' else '.model_animation_graph'
    graph = asset.relative_to(data) / (asset.name + extension)
    if (tags / graph).is_file():
        with read_only_tags(), AnimationGraphTag(path=graph) as existing:
            if existing.get_nodes() != [CAMERA_GRAPH_NODE]:
                raise ExportCancelled(f'{graph} has a different skeleton. Choose a separate asset folder for the camera graph')

    convention = CoordinateSystem.from_scene(nwo)
    write_tags = settings.export_mode in {'FULL', 'TAGS'}
    clips = None
    if settings.export_mode in {'FULL', 'GRANNY'}:
        foundry_output.operation_stage('Sampling camera animations', 0.05, 0.45)
        plans = _clip_plans(context, nwo, settings, project.game, object_scope)
        clips = []
        for index, (name, animation, track) in enumerate(plans, 1):
            clips.append(_sample_clip(context, name, animation, track, convention))
            utils.update_job_count('--- Sampling Camera Animations', name, index, len(plans))
        foundry_output.operation_stage('Writing camera animation sources', 0.45, 0.60 if write_tags else 0.98)

    with preserve_animation_graph(tags / graph) if write_tags else nullcontext():
        if utils.uses_legacy_export(nwo.scene_project):
            _legacy_export(context, nwo, settings, asset, data, graph, clips, write_tags=write_tags)
        else:
            _modern_export(context, nwo, settings, project, convention, asset, data, tags, graph, clips,
                           write_tags=write_tags)
