"""Resolve instance lighting before writing export properties."""
import numpy as np

from .export_info import PoopLighting


# Reach's legacy structure_scene.cpp, fixup_poop_definition_scales, uses this
# origin-relative radius cutoff. Its GR2 importer and Halo 4's granny_map.cpp
# instead map lighting 'none' to Single Probe; neither exposes Automatic.
AUTOMATIC_LIGHTING_RADIUS_WU = 8.0


def instance_lighting_policy(ob, policy, *, game, legacy_export, world_unit_scale):
    """Return a Tool lighting value without changing the authored policy.

    Keep ASS's unmarked automatic choice, including unsupported Single Probe
    lighting in Halo 2. For GR2 (Reach/H4/H2AMP), apply the
    legacy cutoff to each evaluated instance, including its placement scale.
    Translation must not affect radius; the mesh origin remains its center,
    matching the legacy heuristic rather than a bounding-box approximation.
    """
    if game == 'halo2' and policy == 'single_probe':
        policy = 'automatic'
    if policy != 'automatic':
        return PoopLighting[policy].value
    if legacy_export:
        return PoopLighting.none.value

    evaluated = ob.eval_ob
    mesh = evaluated.to_mesh() if evaluated is not None else ob.data
    try:
        positions = np.empty((len(mesh.vertices), 3), dtype=np.float32)
        mesh.vertices.foreach_get('co', positions.ravel())
        positions = positions.astype(np.float64)
        if ob.transform is not None:
            transform = np.asarray(ob.transform, dtype=np.float64)
            positions = positions @ transform[:3, :3].T + transform[:3, 3]
        linear = np.asarray(ob.matrix_world.to_3x3(), dtype=np.float64)
        positions = (positions @ linear.T) * world_unit_scale
        radius_squared = np.max(np.einsum('ij,ij->i', positions, positions), initial=0.)
    finally:
        if evaluated is not None:
            evaluated.to_mesh_clear()

    return (PoopLighting.single_probe if radius_squared < AUTOMATIC_LIGHTING_RADIUS_WU ** 2
            else PoopLighting.per_pixel).value
