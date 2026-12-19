"""Preserve external joint data that Reach Tool derives from a single GR2 marker."""
from math import degrees, isfinite
import xml.etree.ElementTree as ET

from ..exceptions import ExportCancelled
from ..granny.mirror import mirror_matrix
from ..tags.physics import PhysicsDocument


FRAME_FIELDS = ('forward', 'left', 'up', 'position')


def _tool_name(value):
    return value.strip().lower().replace(' ', '_')


def world_constraints(scene):
    for node in scene.nodes.values():
        if node.tag_type != 'markers' or not node.ob.nwo.physics_constraint_child_is_world:
            continue
        parent = node.props.get('bungie_physics_constraint_parent')
        if not parent:
            continue
        nwo = node.ob.nwo
        # Tool creates node B = -1 without setting the physical child flag.
        fields = {'physicalChild': 'true' if nwo.physics_constraint_is_physical_child else 'false'}
        frame = nwo.physics_constraint_child_frame
        if frame is not None:
            if frame not in scene.context.scene.objects.values():
                raise ExportCancelled(f'{node.name}: world frame is missing from the exported scene')
            matrix = scene.rotation_matrix @ frame.evaluated_get(scene.depsgraph).matrix_world
            if scene.mirror:
                matrix = mirror_matrix(matrix)
            rotation = matrix.to_quaternion().to_matrix()
            vectors = (*rotation.col, matrix.translation * scene.halo_transform_scale)
            for name, vector in zip(FRAME_FIELDS, vectors):
                fields[name] = ' '.join(map(str, vector))
        if nwo.physics_constraint_type.endswith('socket_constraint') and nwo.physics_constraint_uses_limits:
            # Blender stores angles as 32-bit radians, including the +/- pi endpoints.
            fields['minCone'] = str(max(-180., degrees(nwo.cone_angle_minimum)))
            fields['maxCone'] = str(min(180., degrees(nwo.cone_angle)))
        yield dict(name=node.name, parent=parent, **fields)


def apply_world_constraints(path, tags_root, sidecar):
    """Only update uniquely matched, already external constraints from this export."""
    tree = ET.parse(sidecar)
    entries = tree.findall('./FoundryWorldConstraints/Constraint')
    if not entries or not path.is_file():
        return
    with PhysicsDocument(path, tags_root=tags_root, game='reach', must_exist=True) as doc:
        external = [c for c in doc.constraints() if c.node_b_index == -1]
        edges = doc.external_constraint_edges()
        for item in entries:
            name, parent = _tool_name(item.get('name', '')), _tool_name(item.get('parent', ''))
            matches = [c for c in external if c.name == name and c.bone_parent == parent]
            if len(matches) != 1:
                raise ExportCancelled(f'{name}: cannot identify the compiled world constraint on {parent}')
            record = matches[0]
            external.remove(record)
            if 'physicalChild' in item.attrib:
                physical_child = item.get('physicalChild') == 'true'
                if record.is_physical_child != physical_child:
                    edge = edges.get((record.kind, record.index, record.node_a_index))
                    if edge is None:
                        raise ExportCancelled(f'{name}: no node edge for the physical child constraint')
                    doc.required_field(edge, 'flags').set_flag('is physical child', physical_child)
            entry = doc.block(doc.tag.root(), record.kind)[record.index]
            if 'position' in item.attrib:
                body = doc.required_field(entry, 'constraint bodies').as_struct()
                for key in FRAME_FIELDS:
                    vector = tuple(map(float, item.get(key, '').split()))
                    if len(vector) != 3 or not all(map(isfinite, vector)):
                        raise ExportCancelled(f'{name}: invalid world frame in sidecar')
                    field = doc.required_field(body, 'b ' + key)
                    field.set(type(field.value)(*vector))
            if 'minCone' in item.attrib:
                low, high = float(item.get('minCone')), float(item.get('maxCone'))
                if record.kind != 'ragdoll constraints' or not -180 <= low <= high <= 180:
                    raise ExportCancelled(f'{name}: invalid world socket limits')
                doc.required_field(entry, 'min cone').set(low)
                doc.required_field(entry, 'max cone').set(high)
            doc.tag_has_changes = True
