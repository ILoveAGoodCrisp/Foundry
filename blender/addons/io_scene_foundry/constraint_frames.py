"""Physics constraint endpoints and independent joint frames."""

from . import utils


PHYSICS = '_connected_geometry_mesh_type_physics'


def uses_child_frame(game, external):
    return game in {'halo3', 'halo3odst'} or (external and game in {'halo2', 'reach'})


def uses_cone_minimum(game, nwo):
    return game in {'halo2', 'halo3', 'halo3odst'} or (game == 'reach' and nwo.physics_constraint_child_is_world)


def is_physics_body(ob):
    return utils.is_mesh(ob) and ob.nwo.mesh_type == PHYSICS and not ob.nwo.ignore_for_export


def uses_marker_armature(nwo):
    """Keep converted joints and explicit mesh or cross-rig targets editable."""
    marker = nwo.id_data
    return (marker.parent_type == 'BONE' and marker.parent is not None
            and marker.parent.type == 'ARMATURE' and marker.rigid_body_constraint is None
            and nwo.physics_constraint_child in (None, marker.parent))


def constraint_child(nwo):
    # An explicitly external endpoint is distinct from an incomplete bone selection.
    if nwo.physics_constraint_child_is_world:
        return None, ''
    target = nwo.id_data.parent if uses_marker_armature(nwo) else nwo.physics_constraint_child
    return target, nwo.physics_constraint_child_bone


def body_binding(target, bone=''):
    """Shapes attached to the same bone constitute one rigid body."""
    if target is None:
        return None
    if target.type == 'ARMATURE':
        return target, bone
    if (target.parent and target.parent.type == 'ARMATURE' and target.parent_type == 'BONE'
            and target.parent_bone in target.parent.data.bones):
        return target.parent, target.parent_bone
    return target, ''


def marker_parent_body(marker):
    """Return the parent endpoint when it can be inferred from the hierarchy."""
    parent = marker.parent
    # Converted Blender joints store object1 independently of the empty's hierarchy.
    if parent is None or marker.rigid_body_constraint is not None:
        return None
    if parent.type == 'ARMATURE' and marker.parent_type == 'BONE':
        endpoint = parent, marker.parent_bone
    elif parent.nwo.mesh_type == PHYSICS:
        endpoint = parent, ''
    else:
        return None

    # Havok can store the frame on the child. In that case the hierarchy only
    # identifies the child, so the opposite endpoint still needs a binding.
    nwo = marker.nwo
    if body_binding(*endpoint) == body_binding(*constraint_child(nwo)):
        return None
    return endpoint


def constraint_parent(nwo):
    """Resolve the same source object and bone for preview and both export paths."""
    return marker_parent_body(nwo.id_data) or (nwo.physics_constraint_parent, nwo.physics_constraint_parent_bone)


def physical_parent_body(nwo):
    """Follow the variant attachment built by NWOImporter.import_child_object.

    The child rig (or its attachment empty) copies a marker on the parent rig.
    Both rigs can use the very same bone and marker names.
    """
    binding = body_binding(*constraint_parent(nwo))
    if not binding or binding[0].type != 'ARMATURE':
        return None
    rig = binding[0]
    anchor = rig.parent if rig.parent and rig.parent.type == 'EMPTY' else rig
    host = anchor.parent
    if not host or host.type != 'ARMATURE' or host == rig:
        return None
    if anchor.parent_type == 'BONE':
        return host, anchor.parent_bone
    targets = {c.target for c in anchor.constraints
               if c.type == 'COPY_TRANSFORMS' and not c.mute and c.influence > 0 and c.target}
    if len(targets) == 1:
        marker = targets.pop()
        if marker.parent == host and marker.parent_type == 'BONE':
            return host, marker.parent_bone
    return None


def physics_child_bones(nwo, context):
    """Only offer distinct child bodies that the active view layer can simulate."""
    armature, _ = constraint_child(nwo)
    if armature is None or armature.type != 'ARMATURE':
        return set()
    parent = body_binding(*constraint_parent(nwo))
    return {ob.parent_bone for ob in armature.children
            if ob.parent_type == 'BONE' and ob.parent_bone in armature.data.bones
            and (armature, ob.parent_bone) != parent and ob.name in context.view_layer.objects
            and is_physics_body(ob)}


def configure_child_frame(marker, frame):
    frame.empty_display_type = 'ARROWS'
    frame.empty_display_size = marker.empty_display_size * .75
    # An authoring frame is referenced by its constraint, never emitted as a
    # skeleton node or an ordinary game marker.
    frame.nwo.is_frame = True
    frame.nwo.export_this = False
    marker.nwo.physics_constraint_child_frame = frame
    return frame
