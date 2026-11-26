"""Compile H2A cinematic actor clips without invoking Tool's cinematic scene parser."""

from copy import deepcopy
from pathlib import Path
from shutil import copyfile
from struct import pack
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from xml.etree import ElementTree as ET

from mathutils import Matrix

from ..exceptions import ExportCancelled
from ..granny.importer import read_gr2
from ..tags.animation import AnimationTag
from ..tags.animation_graph import AnimationGraphTag
from ..tags.animation_resource import AnimationCodecType
from ..tags.backend import read_only_tags
from ..tags.pca import PCAAnimationDocument
from .pca import cinematic_actor_graphs


def _data_path(data_dir, relative):
    path = (data_dir / relative).resolve()
    if not path.is_relative_to(data_dir) or not path.is_file():
        raise ExportCancelled(f'Missing cinematic animation input [{relative}]. Run a Full export to rebuild it.')
    return path


def _skeleton_path(actor, data_dir):
    anchor = Path(actor.attrib['Sidecar'])
    return _data_path(data_dir, anchor.with_name(anchor.name + '_skeleton.gr2'))


def _pca_render_model(actor, data_dir, tags_dir):
    sidecar = _data_path(data_dir, Path(actor.attrib['Sidecar'] + '.sidecar.xml'))
    reference = ET.parse(sidecar).findtext(
        ".//ContentObject[@Type='render_model']/OutputTagCollection/OutputTag[@Type='render_model']", '')
    path = (tags_dir / (reference + '.render_model')).resolve()
    if not reference or not path.is_relative_to(tags_dir) or not path.is_file():
        raise ExportCancelled(f'Cinematic facial PCA requires a compiled render model for [{actor.attrib["Name"]}]')
    return path


def _actor_sidecar(header, actor, graph, scratch_tag, data_dir, tags_dir):
    sidecar = ET.Element('Metadata')
    header = deepcopy(header)
    header.find('AnimationOnly').text = 'True'
    blend = header.findtext('SourceBlend', '')
    sidecar.append(header)
    asset = ET.SubElement(sidecar, 'Asset', Name=graph.stem, Type='model')
    outputs = ET.SubElement(asset, 'OutputTagCollection')
    scratch_path = str(scratch_tag.relative_to(tags_dir))
    for kind in ('model', 'scenery'):
        ET.SubElement(outputs, 'OutputTag', Type=kind).text = scratch_path
    ET.SubElement(sidecar, 'FaceCollections')
    content = ET.SubElement(ET.SubElement(sidecar, 'Contents'), 'Content',
                            Name=graph.stem, Type='model')

    skeleton = _skeleton_path(actor, data_dir)
    # Tool requires a model asset and a render-model network. The exported
    # skeleton carries the same nodes and bind poses, without scene geometry.
    for kind in ('render_model', 'skeleton'):
        block = ET.SubElement(content, 'ContentObject', Name='', Type=kind)
        network = ET.SubElement(block, 'ContentNetwork', Name='default', Type='')
        ET.SubElement(network, 'InputFile').text = blend
        ET.SubElement(network, 'IntermediateFile').text = str(skeleton.relative_to(data_dir))
        outputs = ET.SubElement(block, 'OutputTagCollection')
        if kind == 'render_model':
            ET.SubElement(outputs, 'OutputTag', Type=kind).text = scratch_path

    block = ET.SubElement(content, 'ContentObject', Name='', Type='model_animation_graph')
    for source in actor.findall('ContentNetwork'):
        network = deepcopy(source)
        network.attrib.pop('ShotId', None)
        if network.get('PCA') == 'False':
            network.attrib.pop('PCA')
        _data_path(data_dir, network.findtext('IntermediateFile', ''))
        if network.find('InputFile') is None:
            ET.SubElement(network, 'InputFile').text = blend
        block.append(network)
    ET.SubElement(ET.SubElement(block, 'OutputTagCollection'), 'OutputTag',
                  Type='model_animation_graph').text = str(graph.relative_to(tags_dir).with_suffix(''))
    return ET.ElementTree(sidecar)


def _write_static_pose(graph, clip, gr2_path, node_names):
    groups = graph.tag.root().field('tag resource groups').as_block()
    if not 0 <= clip.resource_group < len(groups) or clip.resource_group_member < 0:
        return
    resource = groups[clip.resource_group].field('tag_resource').as_resource().as_struct()
    member = resource.field('group_members').as_block()[clip.resource_group_member]
    sizes = member.field('data sizes').as_struct().fields()
    field = member.field('animation_data')
    blob = bytes(field.value)
    # The four positional sections are the static codec, animated codec,
    # static masks and animated masks. H2A retains their old field names.
    static_size, animated_size, static_flags, animated_flags = [f.value for f in sizes[:4]]
    flag_width = (len(node_names) + 31) // 32 * 4
    masks_offset = static_size + animated_size
    tail = masks_offset + static_flags
    if (not node_names or static_flags != flag_width * 3 or tail + animated_flags > len(blob)
            or any(blob[tail:tail + animated_flags])):
        return
    options = SimpleNamespace(game='halo2a', gr2_convert_scale=True)
    animation, = read_gr2(options, gr2_path, animations=True)['animations']
    tracks = {track['name'].casefold(): track for group in animation['groups'] for track in group['tracks']}
    rotations, translations, scales = [], [], []
    for name in node_names:
        track = tracks.get(name.casefold())
        if track is None:
            raise ExportCancelled(f'Missing node [{name}] in cinematic pose [{clip.name.tag_name}]')
        positions, orientations, shears = (track[key][:clip.frame_count]
                                           for key in ('positions', 'orientations', 'scales'))
        if any(any(sample != samples[0] for sample in samples[1:])
               for samples in (positions, orientations, shears)):
            return
        rotations.append(pack('<4h', *(round(max(-1., min(1., x)) * 32767) for x in orientations[0])))
        translations.append(pack('<3f', *(x / 100.0 for x in positions[0])))
        scales.append(pack('<f', shears[0][0]))
    count = len(node_names)
    translation_offset = 32 + 8 * count
    scale_offset = translation_offset + 12 * count
    codec = pack('<BBBBff5I', AnimationCodecType.UNCOMPRESSED_STATIC, count, count, count,
                 0., 0., translation_offset, scale_offset, 8, 12, 4)
    codec += b''.join(rotations + translations + scales)
    mask = ((1 << count) - 1).to_bytes(flag_width, 'little')
    compressed_size = sizes[-1]
    if compressed_size.name != 'compressed_static_pose':
        raise ExportCancelled('Unexpected Halo 2 Anniversary cinematic animation resource layout')
    compressed_start = sum(size.value for size in sizes[:-1])
    if compressed_start < tail + animated_flags or compressed_start + compressed_size.value != len(blob):
        raise ExportCancelled(f'Invalid Halo 2 Anniversary animation resource for [{clip.name.tag_name}]')
    field.set(codec + blob[static_size:masks_offset] + mask * 3 + blob[tail:compressed_start])
    sizes[0].set(len(codec))
    compressed_size.set(0)
    graph.tag_has_changes = True


def _write_bind_defaults(graph, node_names, skeleton_path):
    # The model importer normalizes the render root. The cinematic animations
    # use the authored root and Tool omits source channels that match the bind
    # pose. Give the graph the same world-space defaults as those source clips.
    options = SimpleNamespace(game='halo2a', gr2_convert_scale=True)
    skeletons = read_gr2(options, skeleton_path)['skeletons']
    bones = next((s['bones'] for s in skeletons.values() if s['name'] == 'world'), None)
    if not bones:
        raise ExportCancelled(f'Missing cinematic bind skeleton in [{skeleton_path.name}]')
    world = []
    poses = {}
    for bone in bones:
        local = Matrix(bone['matrix'])
        parent = bone['parent']
        transform = world[parent] @ local if parent >= 0 else local
        world.append(transform)
        poses[bone['name'].casefold()] = transform
    defaults = graph.block(graph.tag.root(), 'additional node data')
    while len(defaults) < len(node_names):
        defaults.add()
    for index, name in enumerate(node_names):
        transform = poses.get(name.casefold())
        if transform is None:
            raise ExportCancelled(f'Missing bind transform for cinematic node [{name}]')
        row = defaults[index]
        translation, rotation, scale = transform.decompose()
        graph.required_field(row, 'node name').set(name)
        graph.required_field(row, 'default scale').set(scale.x)
        for label, values in (('default translation', [v / 100.0 for v in translation]),
                              ('default rotation', (rotation.x, rotation.y, rotation.z, rotation.w))):
            field = graph.required_field(row, label)
            field.set(type(field.value)(*values))
    graph.tag_has_changes = True


def _finalize_graph(graph, scene, actor, data_dir, tags_dir, render_model=None):
    frames = {shot.get('Name'): int(shot.get('EndFrame')) - int(shot.get('StartFrame')) + 1
              for shot in scene.findall("ContentObject[@Type='cinematic_shots']/ContentNetwork")}
    if not graph.is_file():
        raise ExportCancelled(f'Tool did not create cinematic actor graph [{graph.name}]')
    with AnimationTag(path=graph) as tag:
        clips = {clip.name.tag_name.casefold(): clip for clip in tag.get_animations()}
        nodes = tag.block(tag.tag.root().field('definitions').as_struct(), 'skeleton nodes')
        node_names = [str(tag.value(node, 'name')) for node in nodes]
        _write_bind_defaults(tag, node_names, _skeleton_path(actor, data_dir))
        for network in actor.findall('ContentNetwork'):
            name = network.attrib['Name']
            clip = clips.get(name.casefold())
            if clip is None or clip.frame_count != frames[network.attrib['ShotId']]:
                raise ExportCancelled(f'Tool did not compile the expected frame count for [{name}]. '
                                      'Run a Full export to rebuild the actor animation inputs.')
            # Tool can omit channels of a held pose. Rebuild the static
            # channels from the actor GR2 while keeping its exact duration.
            _write_static_pose(tag, clip, _data_path(data_dir, network.findtext('IntermediateFile', '')), node_names)
    if render_model is None:
        return
    with read_only_tags(), AnimationGraphTag(path=graph) as tag:
        path = tag.pca_import_data().path
    if path is None or not Path(path.Filename).is_file():
        raise ExportCancelled(f'Tool did not create facial PCA for [{graph.name}]')
    with PCAAnimationDocument(path.Filename, tags_root=tags_dir, game='halo2a', must_exist=True) as pca:
        expected = {net.attrib['Name'].casefold(): frames[net.attrib['ShotId']]
                    for net in actor.findall("ContentNetwork[@PCA='True']")}
        actual = set()
        for mesh in pca.mesh_data():
            for animation in pca.block(mesh, 'animations'):
                name = str(pca.value(animation, 'Name')).casefold()
                if name in expected:
                    if pca.value(animation, 'Count') != expected[name]:
                        raise ExportCancelled(f'Tool did not compile the expected facial frame count for [{name}]')
                    actual.add(name)
        if missing := sorted(expected.keys() - actual):
            raise ExportCancelled(f'Tool did not compile facial PCA for [{", ".join(missing)}]')
        pca.set_reference(pca.tag.root(), 'RenderModel', render_model)


def compile_actor_graphs(sidecar, data_dir, tags_dir, flags, run_import):
    data_dir, tags_dir = Path(data_dir).resolve(), Path(tags_dir).resolve()
    tree = ET.parse(data_dir / sidecar)
    actors = [(scene, actor, graph) for scene, actor, graph in cinematic_actor_graphs(tree, tags_dir)
              if actor.find('ContentNetwork') is not None]
    if not actors:
        return False, ''
    paths = {graph.with_suffix(extension) for _, _, graph in actors
             for extension in ('.model_animation_graph', '.frame_event_list', '.pca_animation')}
    for _, _, graph in actors:
        if graph.is_file():
            with read_only_tags(), AnimationGraphTag(path=graph) as tag:
                pca = tag.pca_import_data().path
            if pca is not None and (path := Path(pca.Filename).resolve()).is_relative_to(tags_dir):
                paths.add(path)
    originals = {path: path.read_bytes() if path.is_file() else None for path in paths}
    complete = False
    try:
        with (TemporaryDirectory(prefix='foundry_h2a_actor_', dir=data_dir) as data_scratch,
              TemporaryDirectory(prefix='foundry_h2a_actor_', dir=tags_dir) as tag_scratch):
            for index, (scene, actor, graph) in enumerate(actors):
                scratch_tag = Path(tag_scratch, str(index), graph.stem)
                compile_sidecar = Path(data_scratch, f'{index}.sidecar.xml')
                pca_enabled = actor.find("ContentNetwork[@PCA='True']") is not None and 'no_pca' not in flags
                render_model = None
                if pca_enabled:
                    render_model = _pca_render_model(actor, data_dir, tags_dir)
                    scratch_tag.parent.mkdir()
                    copyfile(render_model, scratch_tag.with_suffix('.render_model'))
                _actor_sidecar(tree.find('Header'), actor, graph, scratch_tag, data_dir, tags_dir).write(
                    compile_sidecar, encoding='utf-8', xml_declaration=True)
                failed, error = run_import(compile_sidecar.relative_to(data_dir),
                                           [*flags, 'animations'] if pca_enabled else flags)
                if failed:
                    return failed, error
                _finalize_graph(graph, scene, actor, data_dir, tags_dir, render_model)
        complete = True
        return False, ''
    finally:
        if not complete:
            for path, original in originals.items():
                if original is None:
                    path.unlink(missing_ok=True)
                elif not path.is_file() or path.read_bytes() != original:
                    path.write_bytes(original)
