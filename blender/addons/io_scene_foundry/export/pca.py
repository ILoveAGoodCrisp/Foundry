"""Prepare Tool's PCA compile settings and external solver for H4+ blend shapes."""
import os
from collections import Counter, defaultdict
from contextlib import ExitStack, contextmanager
from pathlib import Path
import shutil
import tempfile
import xml.etree.ElementTree as ET


DEFAULT_PCA_SHAPES = 16


def cinematic_actor_graphs(tree, tags_dir):
    for scene in tree.iterfind(".//Content[@Type='scene']"):
        for actor in scene.findall("ContentObject[@Type='model_animation_graph']"):
            output = actor.find("OutputTagCollection/OutputTag[@Type='model_animation_graph']")
            if output is None or not output.text:
                continue
            path = (tags_dir / output.text.strip()).with_suffix('.model_animation_graph').resolve()
            if path.is_relative_to(tags_dir):
                yield scene, actor, path


def _cinematic_pca_frames(sidecar, tags_dir):
    graphs = defaultdict(dict)
    for scene, actor, path in cinematic_actor_graphs(ET.parse(sidecar), tags_dir):
        shots = {row.get('Name'): int(row.get('EndFrame')) - int(row.get('StartFrame')) + 1
                 for row in scene.findall("ContentObject[@Type='cinematic_shots']/ContentNetwork")
                 if 'StartFrame' in row.attrib and 'EndFrame' in row.attrib}
        clips = actor.findall("ContentNetwork[@PCA='True']")
        if all(shots.get(clip.get('ShotId'), 0) >= 1 for clip in clips):
            graphs[path].update((clip.get('Name').casefold(), shots[clip.get('ShotId')]) for clip in clips)
    return graphs


def _limit_graph_pca_groups(graph, frames):
    definitions = graph._definitions()
    settings = definitions.field('pca data').as_struct()
    groups = graph.block(settings, 'PCA Groups')
    assignments = {str(graph.value(row, 'name')).casefold(): str(graph.value(row, 'pca group name')) or 'default'
                   for row in graph.block(definitions, 'animations')}
    clip_groups = {name: assignments.get(name, 'default') for name in frames}
    frame_counts = Counter()
    for name, count in frames.items():
        frame_counts[clip_groups[name]] += count

    indices = {str(graph.value(row, 'Group Name')): index for index, row in enumerate(groups)}
    stored_counts = {name: int(graph.value(groups[index], 'Desired Mesh Count')) for name, index in indices.items()}
    # Tool removes the group rows when all of an actor's facial tracks are
    # cleared. Keep explicit zero preferences even for an inactive group.
    previous_counts = {name: count for name, count in stored_counts.items() if count == 0}
    for name, count in frame_counts.items():
        previous = stored_counts.get(name)
        requested = DEFAULT_PCA_SHAPES if previous is None else previous
        compile_count = min(requested if requested > 0 else DEFAULT_PCA_SHAPES, count)
        if compile_count == requested:
            continue
        index = indices.get(name)
        if index is None:
            index = groups.add()
            groups[index].field('Group Name').set(name)
        groups[index].field('Desired Mesh Count').set(compile_count)
        previous_counts[name] = previous
        graph.tag_has_changes = True
    held_clips = {name: group for name, group in clip_groups.items() if frame_counts[group] == 1}
    return previous_counts, held_clips


def _restore_graph_pca_groups(graph, previous_counts, existed):
    groups = graph.block(graph._definitions().field('pca data').as_struct(), 'PCA Groups')
    remaining = previous_counts.copy()
    for index in range(len(groups) - 1, -1, -1):
        row = groups[index]
        name = str(graph.value(row, 'Group Name'))
        if name not in remaining:
            continue
        previous = remaining.pop(name)
        if previous is None and existed:
            groups.delete(index)
        else:
            # The graph records the requested size. The PCA tag records the
            # actual basis size and frame range for each compiled clip.
            restored = DEFAULT_PCA_SHAPES if previous is None else previous
            if graph.value(row, 'Desired Mesh Count') == restored:
                continue
            row.field('Desired Mesh Count').set(restored)
        graph.tag_has_changes = True
    for name, previous in remaining.items():
        if previous != 0:
            continue
        row = groups[groups.add()]
        row.field('Group Name').set(name)
        row.field('Desired Mesh Count').set(0)
        graph.tag_has_changes = True


@contextmanager
def cinematic_pca_compile_limits(sidecar, tags_dir, import_succeeded):
    """Keep Tool's requested basis within the number of samples it solves."""
    from ..tags.animation_graph import AnimationGraphTag

    succeeded = False
    holds = {}

    def restore(path, previous_counts, existed):
        if not existed and not succeeded:
            path.unlink(missing_ok=True)
        elif path.is_file():
            with AnimationGraphTag(path) as graph:
                _restore_graph_pca_groups(graph, previous_counts, existed)

    with ExitStack() as cleanup:
        for path, frames in _cinematic_pca_frames(sidecar, Path(tags_dir).resolve()).items():
            existed = path.is_file()
            if not existed and (not frames or sum(frames.values()) >= DEFAULT_PCA_SHAPES):
                continue
            with AnimationGraphTag(path, tag_must_exist=existed) as graph:
                previous_counts, held_clips = _limit_graph_pca_groups(graph, frames)
                if previous_counts:
                    cleanup.callback(restore, path, previous_counts, existed)
                if held_clips:
                    holds[path] = held_clips
        yield holds
        succeeded = import_succeeded()


def ensure_pcatool(project_root):
    """Copy the bundled solver only if the kit has none; preserve custom tools."""
    destination = Path(project_root) / 'bin/pcatool.exe'
    if destination.is_file():
        return destination
    source = Path(__file__).resolve().parents[1] / 'resources/pcatool.exe'
    if not source.is_file():
        raise FileNotFoundError(
            'Foundry is missing resources/pcatool.exe. Reinstall the complete Foundry '
            'extension, or build it with blender/build_pcatool.py before exporting blend shapes.')
    destination.parent.mkdir(parents=True, exist_ok=True)
    # Publish only the complete file. Windows rename will not replace an
    # existing destination, including one installed by a concurrent export.
    fd, temporary = tempfile.mkstemp(prefix='pcatool-', suffix='.tmp', dir=destination.parent)
    try:
        with os.fdopen(fd, 'wb') as output, source.open('rb') as input_file:
            shutil.copyfileobj(input_file, output)
        try:
            os.rename(temporary, destination)
        except FileExistsError:
            if not destination.is_file():
                raise
    finally:
        Path(temporary).unlink(missing_ok=True)
    return destination
