"""Initialize imposter nodes and carry their authored flags through Tool imports."""

from collections import Counter
from contextlib import contextmanager
from pathlib import Path
import re
import xml.etree.ElementTree as ET

import numpy as np

from .. import utils
from ..tags.animation_graph import AnimationGraphTag
from ..tags.animation_names import REACH_PLUS_GAMES
from ..tags.backend import TagDocument
from ..tags.model import ModelDocument
from ..tags.render_model import RenderModelMetadataTag


_GRAPH_SUFFIX = '.model_animation_graph'
_LIMB_ROLES = {'arm', 'upperarm', 'forearm', 'lowerarm', 'thigh', 'upperleg', 'calf', 'shin', 'lowerleg'}
_DETAIL_ROLES = re.compile(
    r'(?:hand)?(?:thumb|finger|index|middle|ring|pinky|little)'
    r'|(?:toe|eye|jaw|lip|cheek|brow|tongue)')


def _bone_role(name):
    name = re.sub(r'(?<=[a-z])(?=[A-Z])', '_', name.rsplit(':', 1)[-1])
    words = re.findall(r'[a-z0-9]+', utils.remove_node_prefix(name).casefold())
    if words and words[0] in {'l', 'r', 'left', 'right'}:
        words = words[1:]
    if words and words[-1] in {'l', 'r', 'left', 'right'}:
        words = words[:-1]
    return ''.join(words), set(words)


def guess_imposter_nodes(nodes, surface_area, total_area):
    roles = {node.name: _bone_role(node.name) for node in nodes}
    pelvis = {name for name, (role, _) in roles.items() if role in {'pelvis', 'hips'}}
    spine = [name for name, (role, _) in roles.items() if re.fullmatch(r'spine\d*', role)]
    limbs = {name for name, (role, _) in roles.items() if role in _LIMB_ROLES}
    biped = bool(pelvis and spine and limbs)

    important = {name for name, (role, _) in roles.items() if role in {'root', 'pedestal'}}
    if not important:
        important = {node.name for node in nodes if node.parent_index < 0}
    if biped:
        important.update(pelvis, spine[:1], limbs)

    # Estimate what will still read at a distance. Familiar bipeds already have
    # the major joints selected, so use a higher bar for extra joints and parts.
    minimum_area = total_area * (0.05 if biped else 0.03)
    for name, area in surface_area.items():
        role, words = roles[name]
        if not area or area < minimum_area or words & {'twist', 'fixup', 'helper', 'jiggle'}:
            continue
        if biped and (_DETAIL_ROLES.match(role) or role in {'hand', 'foot'}):
            continue
        important.add(name)
    return important


def _surface_area(render_model, graph_names):
    render_nodes = render_model.nodes()
    bindings = []
    for node in render_nodes:
        # Rigid pieces can have their own render-only node under the animated
        # bone. Attribute their surface to the nearest animation node.
        visited = set()
        while (node.name not in graph_names and node.index not in visited
               and 0 <= node.parent_index < len(render_nodes)):
            visited.add(node.index)
            node = render_nodes[node.parent_index]
        bindings.append(node.name if node.name in graph_names else None)

    area_by_node = np.zeros(len(bindings))
    total_area = 0.0
    for mesh in render_model.render_meshes():
        if not mesh.indices:
            continue
        triangles = np.asarray(mesh.indices).reshape(-1, 3)
        positions = np.asarray(mesh.positions)
        a, b, c = positions[triangles].transpose(1, 0, 2)
        area = np.linalg.norm(np.cross(b - a, c - a), axis=1) * 0.5
        mesh_area = area.sum()
        total_area += mesh_area
        if 0 <= mesh.rigid_node_index < len(bindings):
            area_by_node[mesh.rigid_node_index] += mesh_area
        elif mesh.node_indices and mesh.node_weights:
            vertex_area = np.bincount(triangles.ravel(), np.repeat(area / 3, 3),
                                      minlength=len(positions))
            indices = np.asarray(mesh.node_indices)
            weighted_area = np.asarray(mesh.node_weights) * vertex_area[:, None]
            valid = (indices >= 0) & (indices < len(bindings)) & (weighted_area > 0)
            area_by_node += np.bincount(indices[valid], weighted_area[valid],
                                       minlength=len(bindings))

    result = Counter()
    for name, area in zip(bindings, area_by_node):
        if name is not None and area > 0:
            result[name] += area
    return result, total_area


def _parents_by_name(nodes):
    return {node.name: nodes[node.parent_index].name if 0 <= node.parent_index < len(nodes) else None
            for node in nodes}


def _model_references(path, tags_dir, game):
    model_path = path.with_suffix('.model')
    if not (tags_dir / model_path).is_file():
        return None, None
    with ModelDocument(model_path, tags_root=tags_dir, game=game, must_exist=True) as model:
        root = model.tag.root()
        imposter = model.reference(root, 'imposter model') if root.field('imposter model') is not None else None
        return imposter, model.reference_render_model.Path


def _initial_flags(graph, template_path, original_imposter):
    nodes = graph.nodes()
    names = {node.name for node in nodes}
    if template_path and (graph.tags_root / template_path).is_file():
        with AnimationGraphTag(template_path) as template:
            if _parents_by_name(template.nodes()) == _parents_by_name(nodes):
                flags = template.imposter_node_flags()
                if flags:
                    return flags

    area, total_area = {}, 0.0
    try:
        imposter, render = _model_references(Path(graph.path), graph.tags_root, graph.game)
        imposter = imposter or original_imposter
        if imposter and Path(imposter.Filename).is_file():
            with TagDocument(imposter, tags_root=graph.tags_root, game=graph.game, must_exist=True) as tag:
                maps = tag.block(tag.tag.root(), 'node maps')
                mapped_names = {str(tag.value(entry, 'name')) for entry in maps}
                if mapped_names and mapped_names <= names:
                    return {name: name in mapped_names for name in names}
        render_path = Path(render.Filename) if render else None
        if render_path is None or not render_path.is_file():
            render_path = graph.system_path.with_suffix('.render_model')
        if render_path.is_file():
            with RenderModelMetadataTag(render_path) as model:
                area, total_area = _surface_area(model, names)
    except (OSError, RuntimeError, TypeError, ValueError, IndexError, KeyError) as error:
        utils.print_warning(f'{graph.path}: could not read imposter or render geometry ({error})')

    important = guess_imposter_nodes(nodes, area, total_area)
    return {name: name in important for name in names}


def _apply_flags(tags_dir, path, previous, template_path, original_imposter, *, initialize):
    if not (tags_dir / path).is_file():
        return
    with AnimationGraphTag(path) as graph:
        if previous:
            graph.set_imposter_node_flags(previous)
        elif initialize and graph.imposter_node_flags():
            flags = _initial_flags(graph, template_path, original_imposter)
            graph.set_imposter_node_flags(flags)


@contextmanager
def export_imposter_flags(tags_dir, game, sidecar, *, template_path=None):
    if game not in REACH_PLUS_GAMES or sidecar is None:
        yield
        return

    paths = set()
    for output in ET.parse(sidecar).findall(".//OutputTag[@Type='model_animation_graph']"):
        if output.text and (name := output.text.strip()):
            paths.add(Path(name if name.casefold().endswith(_GRAPH_SUFFIX) else name + _GRAPH_SUFFIX))

    previous_flags = {}
    original_imposters = {}
    for path in sorted(paths):
        previous = {}
        if (tags_dir / path).is_file():
            with AnimationGraphTag(path) as graph:
                previous = graph.imposter_node_flags()
        previous_flags[path] = previous
        if not previous:
            try:
                original_imposters[path], _ = _model_references(path, tags_dir, game)
            except (OSError, RuntimeError, TypeError, ValueError) as error:
                utils.print_warning(f'{path}: could not read the existing model ({error})')

    try:
        yield
    except Exception:
        # Tool and tag preprocessing can write to an existing graph before
        # reporting a failure. Recover the flags on any surviving nodes.
        for path, previous in previous_flags.items():
            if previous:
                try:
                    _apply_flags(tags_dir, path, previous, None, None, initialize=False)
                except Exception as error:
                    utils.print_warning(f'{path}: could not restore imposter flags ({error})')
        raise
    else:
        for path, previous in previous_flags.items():
            _apply_flags(tags_dir, path, previous, template_path, original_imposters.get(path),
                         initialize=True)
