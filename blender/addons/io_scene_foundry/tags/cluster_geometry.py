"""Detached Reach BSP surfaces and portals for the cluster workspace."""
from dataclasses import dataclass
from math import isfinite
from pathlib import Path

import numpy as np

from .backend import TagDocument, read_only_tags
from .prefab import ScenarioStructureBspMetadataTag
from .scenario_volumes import fingerprint


class _BspDocument(ScenarioStructureBspMetadataTag):
    # The geometry worker has a fixed project and never reads Blender context.
    def __init__(self, path, tags_root):
        TagDocument.__init__(self, path, tags_root=tags_root, game='reach', must_exist=True)


@dataclass(frozen=True)
class Cluster:
    bounds: tuple
    sky: int
    positions: np.ndarray | None
    triangles: np.ndarray | None


@dataclass(frozen=True)
class Geometry:
    path: str
    stamp: str
    clusters: tuple
    portals: tuple
    surface_error: str
    checksum: int | None = None


def triangle_mesh(mesh):
    positions = np.asarray(mesh['positions'], dtype=np.float32).reshape(-1, 3)
    indices = np.asarray(mesh['indices'], dtype=np.int32).reshape(-1, 3)
    if not len(indices) or not len(positions):
        return None, None
    if indices.min() < 0 or indices.max() >= len(positions) or not np.isfinite(positions).all():
        raise ValueError('A compiled cluster mesh contains invalid vertices or triangle indices.')
    a, b, c = indices.T
    indices = indices[(a != b) & (b != c) & (a != c)]
    return (positions, indices) if len(indices) else (None, None)


def read(tags_root, relative_path):
    root = Path(tags_root).resolve()
    path = (root / relative_path).resolve()
    if not path.is_relative_to(root) or path.suffix.lower() != '.scenario_structure_bsp':
        raise ValueError('Choose a structure BSP in the current tags folder.')
    stamp = fingerprint(path)
    with read_only_tags(), _BspDocument(path, root) as document:
        rows = document.block(document.tag.root(), 'clusters')
        mesh_indices = document.cluster_mesh_indices()
        meshes = {}
        error = ''
        try:
            if any(index >= 0 for index in mesh_indices):
                decoded = document.decode_render_meshes()
                for index in set(mesh_indices):
                    if index < 0:
                        continue
                    if index >= len(decoded):
                        raise ValueError(f'Cluster mesh {index} is missing from the BSP.')
                    meshes[index] = triangle_mesh(decoded[index])
        except (OSError, ValueError, RuntimeError, TypeError) as exc:
            error = str(exc)
        clusters = []
        for row, mesh_index in zip(rows, mesh_indices):
            axes = [document.value(row, f'bounds {axis}') for axis in 'xyz']
            bounds = tuple(tuple(getattr(axis, edge) for axis in axes) for edge in ('lower', 'upper'))
            if any(not isfinite(x) for corner in bounds for x in corner) or any(a > b for a, b in zip(*bounds)):
                bounds = ()
            clusters.append(Cluster(bounds, int(document.value(row, 'scenario sky index')),
                                    *meshes.get(mesh_index, (None, None))))
        portals = tuple(document.portals())
        checksum = document.value(document.tag.root(), 'import info checksum')
    if fingerprint(path) != stamp:
        raise ValueError('The BSP changed while loading. Reload Cluster Data.')
    return Geometry(relative_path, stamp, tuple(clusters), portals, error, checksum)
