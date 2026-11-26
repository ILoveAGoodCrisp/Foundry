"""Compile a held second sample for a one-frame cinematic PCA group."""
from bisect import bisect_left
from collections import defaultdict
from copy import deepcopy
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from uuid import uuid4
import xml.etree.ElementTree as ET

from ..exceptions import ExportCancelled
from ..tags.animation_graph import AnimationGraphTag
from ..tags.backend import read_only_tags
from ..tags.pca import PCAAnimationDocument
from .pca import cinematic_actor_graphs


def _add_held_clips(actors, directory, data_dir, holds):
    held_names = defaultdict(dict)
    for _, actor, graph_path in actors:
        clips = holds.get(graph_path, {})
        for network in actor.findall("ContentNetwork[@PCA='True']"):
            name = network.get('Name').casefold()
            if name not in clips:
                continue
            held = deepcopy(network)
            held_name = f'foundry_pca_hold_{uuid4().hex[:12]}'
            held.set('Name', held_name)
            intermediate = held.find('IntermediateFile')
            if intermediate is None or not intermediate.text:
                raise ExportCancelled(f'No GR2 found for cinematic PCA clip [{name}]')
            held_path = directory / f'{held_name}.gr2'
            shutil.copyfile(data_dir / intermediate.text, held_path)
            intermediate.text = str(held_path.relative_to(data_dir))
            actor.insert(list(actor).index(network) + 1, held)
            held_names[graph_path][name] = held_name
    return held_names


def _assign_held_clips(graph_path, clips, held_names):
    named = {name: held_names[name] for name, group in clips.items() if group != 'default'}
    if not named:
        return
    with AnimationGraphTag(graph_path) as graph:
        animations = graph.block(graph._definitions(), 'animations')
        indices = {str(graph.value(row, 'name')).casefold(): index for index, row in enumerate(animations)}
        for name, held_name in sorted(named.items(), key=lambda item: indices[item[0]], reverse=True):
            # Tool reads the group assignment from a valid existing animation.
            # Keep that clip's resource binding during the temporary import.
            row = animations[animations.duplicate(indices[name])]
            row.field('name').set(held_name)
        graph.tag_has_changes = True


def _remove_held_pca_frames(graph_path, held_names, tags_dir):
    with read_only_tags(), AnimationGraphTag(graph_path) as graph:
        game = graph.game
        definitions = graph._definitions()
        if any(str(graph.value(row, 'name')).casefold() in held_names
               for row in graph.block(definitions, 'animations')):
            raise ExportCancelled(f'Tool retained a temporary PCA clip in [{graph_path.name}]')
        settings = definitions.field('pca data').as_struct()
        path = graph.reference(settings, 'pca animation')
        count = graph.value(settings, 'PCA Animation Count')
        checksum = graph.value(settings, 'PCA Checksum')
    if path is None:
        raise ExportCancelled(f'Tool did not link a PCA tag for [{graph_path.name}]')

    with PCAAnimationDocument(path, tags_root=tags_dir, game=game, must_exist=True) as pca:
        root = pca.tag.root()
        discarded = set()
        meshes = []
        seen = set()
        for mesh in pca.mesh_data():
            records = []
            for row in pca.block(mesh, 'animations'):
                name = str(pca.value(row, 'Name')).casefold()
                offset, length = pca.value(row, 'Offset'), pca.value(row, 'Count')
                records.append((name, offset, length))
                if name in held_names:
                    discarded.update(range(offset, offset + length))
                    seen.add(name)
            meshes.append(records)

        if seen != held_names:
            raise ExportCancelled(f'Tool did not compile every held PCA sample for [{graph_path.name}]')
        discarded = sorted(discarded)
        frames = pca.block(root, 'frame data')
        if not discarded or discarded[0] < 0 or discarded[-1] >= len(frames):
            raise ExportCancelled(f'Tool returned an invalid PCA frame range for [{graph_path.name}]')
        for mesh_index, records in enumerate(meshes):
            rows = pca.block(pca.mesh_data()[mesh_index], 'animations')
            for index, (name, offset, length) in reversed(list(enumerate(records))):
                if name in held_names:
                    rows.delete(index)
                else:
                    before = bisect_left(discarded, offset)
                    if before < len(discarded) and discarded[before] < offset + length:
                        raise ExportCancelled(f'Tool shared a held PCA frame with [{name}]')
                    rows[index].field('Offset').set(offset - before)
        frames = pca.block(pca.tag.root(), 'frame data')
        for index in reversed(discarded):
            frames.delete(index)
        root = pca.tag.root()
        root.field('PCA Animation Count').set(count)
        root.field('PCA Checksum').set(checksum)
        pca.tag_has_changes = True


def compile_with_held_pca_samples(sidecar, data_dir, tags_dir, holds, flags, run_import):
    """Keep the extra samples out of the authored sidecar and published tags."""
    data_dir, tags_dir = Path(data_dir).resolve(), Path(tags_dir).resolve()
    tree = ET.parse(sidecar)
    actors = list(cinematic_actor_graphs(tree, tags_dir))
    outputs = set()
    for _, _, graph in actors:
        outputs.update(graph.with_suffix(extension) for extension in
                       ('.model_animation_graph', '.frame_event_list', '.pca_animation'))
        if graph.is_file():
            with read_only_tags(), AnimationGraphTag(graph) as tag:
                pca = tag.pca_import_data().path
                if pca is not None:
                    outputs.add(Path(pca.Filename))

    with TemporaryDirectory(prefix='pca_', dir=sidecar.parent) as directory:
        directory = Path(directory)
        names = _add_held_clips(actors, directory, data_dir, holds)
        if any(names[graph].keys() != clips.keys() for graph, clips in holds.items()):
            raise ExportCancelled('A one-frame PCA clip is missing from the cinematic sidecar')
        padded_sidecar = directory / sidecar.name
        tree.write(padded_sidecar, encoding='utf-8', xml_declaration=True)
        backups = {path: path.read_bytes() if path.is_file() else None for path in outputs}
        complete = False
        try:
            for graph, held_names in names.items():
                _assign_held_clips(graph, holds[graph], held_names)
            failed, error = run_import(padded_sidecar.relative_to(data_dir), flags)
            if failed:
                return failed, error
            # Tool rebuilds the authored graph and remaps its animation
            # resources. Reuse the basis from the padded import.
            failed, error = run_import(sidecar.relative_to(data_dir), [*flags, 'no_pca'])
            if failed:
                return failed, error
            for graph, held_names in names.items():
                _remove_held_pca_frames(graph, set(held_names.values()), tags_dir)
            complete = True
            return False, ''
        finally:
            if not complete:
                for path, original in backups.items():
                    if original is None:
                        path.unlink(missing_ok=True)
                    else:
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_bytes(original)
