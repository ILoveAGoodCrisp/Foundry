"""Sample one authored animation and invoke only the graph compiler."""
from contextlib import contextmanager
import os
from pathlib import Path
from xml.etree import ElementTree as ET

import bpy

from .. import utils
from ..exceptions import ExportCancelled
from ..game_capabilities import validate_legacy_animation
from ..tags.animation import AnimationTag
from ..tags.animation_graph import AnimationGraphTag
from ..tags.animation_names import animation_name_key, compiled_animation_name_key
from ..tags.backend import read_only_tags
from ..tags.frame_event_list import dump_frame_animation_events
from .cleanup import ANIMATION_EXTENSIONS
from .legacy import LegacyExportScene, filename
from .process import ExportScene
from .standalone import SettingsView


@contextmanager
def _restore_files_on_error(paths):
    saved = {path: path.read_bytes() if path.is_file() else None for path in paths}
    try:
        yield
    except BaseException:
        for path, original in saved.items():
            if path.is_file() and path.read_bytes() == original:
                continue
            if original is None:
                path.unlink(missing_ok=True)
            else:
                path.write_bytes(original)
        raise


def _graph_contents(path, game):
    if not path.is_file():
        return set(), ()
    with read_only_tags(), AnimationTag(path=path) as graph:
        names = {compiled_animation_name_key(clip.name.tag_name, game)
                 for clip in graph.get_animations() if clip.name.tag_name}
        return names, tuple(graph.get_nodes())


def _check_result(graph, name, previous_names, previous_nodes, game):
    key = compiled_animation_name_key(name, game)
    if not graph.is_file():
        raise ExportCancelled(f'Tool did not create {graph.name}')
    with read_only_tags(), AnimationTag(path=graph) as tag:
        clips = {compiled_animation_name_key(clip.name.tag_name, game): clip
                 for clip in tag.get_animations() if clip.name.tag_name}
        if previous_names - clips.keys():
            raise ExportCancelled('Tool dropped existing animations. Compile from the asset with its original animation sources.')
        if previous_nodes and tuple(tag.get_nodes()) != previous_nodes:
            raise ExportCancelled('The compiled skeleton differs from the existing graph. Check the armature and its node order.')
        if key not in clips or not clips[key].has_preview_frames:
            raise ExportCancelled(f'Tool did not compile playable frames for {name}')


@contextmanager
def _sample(export, animation, armature, previous_nodes):
    from ..tools.animation.preview import PlaybackState

    context = export.context
    rigs = [armature, *(
        ob for ob in context.view_layer.objects
        if ob != armature and ob.type == 'ARMATURE' and utils.ultimate_armature_parent(ob) == armature
        and ob.nwo.export_this
    )]
    snapshots = {rig: PlaybackState(context.scene, rig) for rig in rigs}
    export.new_scene('animation_preview')
    try:
        utils.set_object_mode(context)
        export.main_armature = armature
        export.support_armatures = rigs[1:]
        export.export_objects = [armature]
        export.collection_map = utils.create_parent_mapping(context)
        export.armature_poses = {rig.data: rig.data.pose_position for rig in rigs}
        for data in export.armature_poses:
            data.pose_position = 'REST'
        context.view_layer.update()
        export.depsgraph = context.evaluated_depsgraph_get()
        export._initialize_virtual_scene()
        export.map_halo_properties()
        if previous_nodes:
            export.virtual_scene.template_node_order = {node: i for i, node in enumerate(previous_nodes)}
        else:
            export.set_template_node_order()
        export.create_virtual_tree()
        if export.virtual_scene.skeleton_node is None:
            raise ExportCancelled('The animation armature has no exportable skeleton')

        for data in export.armature_poses:
            data.pose_position = 'POSE'
        for track in animation.action_tracks:
            if track.object in snapshots and track.action is not None and not track.is_shape_key_action:
                data = track.object.animation_data_create()
                if data.action != track.action:
                    slots = track.action.slots
                    slot = next((slot for slot in slots if slot.identifier == data.last_slot_identifier), slots.active)
                    if slot is not None:
                        data.last_slot_identifier = slot.identifier
                    data.action = track.action
        utils.restore_animation_pose(animation, context)
        controls, vector_events = export.create_event_objects(animation)
        export.virtual_scene.add_animation(animation, controls=controls, vector_events=vector_events)
        yield export.virtual_scene.animations[0]
    finally:
        export.restore_scene(restore_animation=False)
        for rig, state in snapshots.items():
            state.restore(context.scene, rig)


def _write_animation_metadata(export, graph, animation, clip):
    legacy = export.legacy_export
    authored_settings = animation.author_type == 'BLENDER' and export.project_game != 'halo2'
    write_events = legacy or export.scene_settings.frame_events_from_blender
    world = export.project_game == 'reach' and clip.movement == 'world'
    if not (authored_settings or write_events or world):
        return
    with AnimationGraphTag(graph) as tag:
        if authored_settings:
            tag.set_animation_settings([animation])
        if write_events:
            tag.events_from_blender({animation.name.replace(':', ' '): animation})
        if world:
            tag.set_world_animations({animation.name.replace(' ', ':')})


def _legacy_compile(export, animation, clip, graph, previous_names, previous_nodes):
    from ..legacy.halo3_animation_bounds import TemplateNodeBounds
    from ..legacy.halo3_animation_ik import TemplateIk

    folder = export.asset_path / 'animations'
    source = folder / (filename(clip.name.replace(':', ' ')) + export.animation_extension(clip))
    old_formats = [path for path in folder.glob('*')
                   if path != source and path.suffix.lower() in ANIMATION_EXTENSIONS
                   and animation_name_key(path.stem) == animation_name_key(source.stem)]
    game = export.target_game
    export.prepare_legacy_skeleton()
    jma = export.jma_text(clip)
    ik = TemplateIk.capture(graph, '', export.tags_dir, game)
    bounds = TemplateNodeBounds.capture(graph, '', export.tags_dir, game, export.asset_path)
    with _restore_files_on_error([graph, source, *old_formats]):
        folder.mkdir(parents=True, exist_ok=True)
        for path in old_formats:
            path.unlink()
        source.write_text(jma, encoding='utf-8')
        if old_formats and game in {'halo3', 'halo3odst'} and graph.is_file():
            from ..legacy.halo3_animation_cache import invalidate_replacement_formats

            with AnimationGraphTag(graph) as tag:
                invalidate_replacement_formats(tag, folder, source=source)
        if game != 'halo1' and graph.is_file():
            with AnimationGraphTag(graph) as tag:
                tag.set_compression([animation], export.scene_settings.forced_animation_compression)
        command = 'animations' if game == 'halo1' else 'model-animations'
        # The result is checked before committing the write, including H1's
        # prompt to save a graph after removing missing source animations.
        options = {'input_data': b'y\n'} if game == 'halo1' else {}
        export._run_import_tool([command, export.asset_path_relative],
                                event_level=export.export_settings.event_level, **options)
        _check_result(graph, animation.name, previous_names, previous_nodes, game)
        if ik is not None:
            ik.restore()
        if bounds is not None:
            bounds.restore()
        _write_animation_metadata(export, graph, animation, clip)


def _reuse_animation_sources(export, graph, name, previous_names):
    # Reuse previously exported sources for other clips that are already compiled.
    # The preview sidecar records clips that have yet to appear in the asset sidecar.
    stems = dict.fromkeys((graph.stem, export.asset_path.name, f'{graph.stem}.animation_preview'))
    paths = [export.asset_path / f'{stem}.sidecar.xml' for stem in stems]
    paths = sorted((path for path in paths if path.is_file()), key=lambda path: path.stat().st_mtime, reverse=True)
    known = {compiled_animation_name_key(name, export.project_game)}
    graph_path = graph.relative_to(export.tags_dir).with_suffix('')
    for path in paths:
        for content in ET.parse(path).getroot().findall(".//ContentObject[@Type='model_animation_graph']"):
            output = content.find("OutputTagCollection/OutputTag[@Type='model_animation_graph']")
            if output is None or not output.text or Path(output.text.strip()) != graph_path:
                continue
            for network in content.findall('ContentNetwork'):
                key = compiled_animation_name_key(network.get('Name'), export.project_game)
                if key in known or key not in previous_names:
                    continue
                intermediate = network.findtext('IntermediateFile')
                if intermediate and not (export.data_dir / intermediate).is_file():
                    continue
                export.sidecar.child_animation_elements.append(network)
                known.add(key)


def _modern_compile(export, animation, clip, graph, previous_names, previous_nodes):
    gr2 = export.animations_export_dir / (filename(clip.name.replace(':', ' ')) + '.gr2')
    events = gr2.with_suffix('.json')
    sidecar = Path(export.sidecar.sidecar_path_full)
    outputs = [graph, graph.with_suffix('.frame_event_list')]
    if export.corinth:
        outputs.append(graph.with_suffix('.pca_animation'))
    with _restore_files_on_error([gr2, events, sidecar, *outputs]):
        gr2.parent.mkdir(parents=True, exist_ok=True)
        skeleton = export.virtual_scene.skeleton_node
        export._export_granny_file(gr2, {node.ob: node for node in [*clip.nodes, skeleton]}, clip)
        dump_frame_animation_events(animation.animation_events, events)
        export.sidecar.add_animation_file_data(
            gr2, bpy.data.filepath, clip.name, clip.compression, clip.animation_type, clip.movement,
            clip.space, clip.pose_overlay, clip.is_pca,
        )
        _reuse_animation_sources(export, graph, clip.name, previous_names)
        export.sidecar.build(graph_only=True)
        failed, message = utils.run_tool_sidecar(
            ['import', export.sidecar_path], export.export_settings.event_level,
            tool_patches=export._memory_tool_patches(),
        )
        if failed:
            raise ExportCancelled(message or 'Tool failed to import the preview animation')
        _check_result(graph, animation.name, previous_names, previous_nodes, export.project_game)
        _write_animation_metadata(export, graph, animation, clip)


def compile_preview_animation(context, armature, animation, graph):
    nwo = context.scene.nwo
    project = utils.get_project(nwo.scene_project, use_external=False)
    if project is None or not getattr(project, 'available', True):
        raise ExportCancelled('Select an available Foundry project to compile this animation')
    tags = Path(project.tags_directory).resolve()
    if not graph.is_relative_to(tags):
        raise ExportCancelled('The animation graph must be inside the active project to compile this animation')
    game = project.game
    legacy = utils.uses_legacy_export(nwo.scene_project)
    ext = '.model_animations' if game == 'halo1' else '.model_animation_graph'
    if graph.suffix.lower() != ext:
        raise ExportCancelled(f'This project compiles animations into {ext} tags')
    if animation.animation_type == 'composite' or animation.external:
        raise ExportCancelled('Select an authored animation with action tracks to compile for preview')
    if getattr(animation, 'has_pca', False) or any(track.is_shape_key_action for track in animation.action_tracks):
        raise ExportCancelled('Compile this shape key animation with the asset exporter before previewing it')
    if not any(track.object == armature and track.action is not None for track in animation.action_tracks):
        raise ExportCancelled('There is no action track for the preview armature')
    filename(animation.name.replace(':', ' '))
    if game == 'halo1' and len(animation.name) >= 32:
        raise ExportCancelled('Halo 1 animation names must be shorter than 32 characters')
    relative = graph.relative_to(tags)
    if legacy:
        validate_legacy_animation(animation, game, animation.name)
        if relative.parent.name != graph.stem:
            raise ExportCancelled('The legacy animation compiler requires the graph and its asset folder to have the same name')

    previous_names, previous_nodes = _graph_contents(graph, game)
    data = Path(project.data_directory)
    asset = data / relative.parent
    sidecar = asset / f'{graph.stem}.animation_preview.sidecar.xml'
    scene_settings = SettingsView(nwo, animations=(), active_animation_index=-1, animation_copies=(),
                                  is_child_asset=False)
    export_settings = SettingsView(
        context.scene.nwo_export, granny_open=False, granny_animations_mesh=False, granny_mirror=False,
        export_structure=False, export_animations='ACTIVE',
    )
    scene_type = LegacyExportScene if legacy else ExportScene
    cwd = Path.cwd()
    try:
        export = scene_type(context, sidecar, str(sidecar.relative_to(data)), 'animation', graph.stem, asset,
                            project.corinth, export_settings, scene_settings, context.scene)
        with _sample(export, animation, armature, previous_nodes) as clip:
            if legacy:
                _legacy_compile(export, animation, clip, graph, previous_names, previous_nodes)
            else:
                _modern_compile(export, animation, clip, graph, previous_names, previous_nodes)
    finally:
        os.chdir(cwd)
