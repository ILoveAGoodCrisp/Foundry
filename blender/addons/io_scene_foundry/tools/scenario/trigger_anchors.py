"""Keep trigger geometry editable in the coordinate system of a model node."""
from math import isfinite
from pathlib import Path

import bpy
from mathutils import Matrix

from ... import import_transform
from ...game.object_transform import key
from ...tags.backend import read_only_tags
from ...tags.scenario import ScenarioDocument
from ...tags.scenario_attachment_markers import Catalog
from ...tags.scenario_object_edits import read_placements
from ...tags.scenario_trigger_anchors import Anchor
from . import attachments, node_poses, objects


IDENTITY = (1,0,0,0, 0,1,0,0, 0,0,1,0, 0,0,0,1)


def unpack_matrix(values):
    return Matrix(tuple(values[i:i+4] for i in range(0,16,4)))


def anchor_of(ob):
    props = ob.nwo_trigger_box
    return Anchor(props.anchor_id, props.anchor_node) if props.anchor_id else None


def frame_of(ob, evaluated=None):
    props = ob.nwo_trigger_box
    target = ob if evaluated is None else evaluated
    if target.parent is not None:
        if target.parent.nwo.scenario_object_identifier != props.anchor_id:
            raise ValueError(f'{ob.name}: use Set Object Node to change the trigger anchor.')
        return target.parent.matrix_world @ target.matrix_parent_inverse
    return unpack_matrix(props.anchor_frame)


def local_matrix(ob, evaluated=None, *, world=None):
    target = ob if evaluated is None else evaluated
    frame = frame_of(ob, target)
    check_frame(frame)
    if target.parent is not None and not ob.constraints:
        return target.matrix_basis.copy()
    initial = unpack_matrix(ob.nwo_trigger_box.anchor_local)
    preview = frame @ initial
    if world is None:
        world = target.matrix_world
    inverse = frame.to_3x3().inverted()
    # Apply the small world-space displacement to the imported local pose.
    # Inverting a distant world translation would round even untouched shapes.
    if any(abs(preview[a][b]-world[a][b]) > 1e-6 for a in range(3) for b in range(3)):
        result = (inverse @ world.to_3x3()).to_4x4()
    else:
        result = initial.copy()
    result.translation = initial.translation + inverse @ (world.translation - preview.translation)
    return result


def marker_candidates(scene, path, root):
    key = path.relative_to(root).as_posix().casefold()
    def matches(source):
        file = Path(source.replace('\\', '/'))
        if file.is_absolute():
            return file == path
        return file.with_suffix('.scenario').as_posix().casefold() == key
    return {ob.name: ob for ob in scene.objects if ob.nwo.marker_type == objects.SCENARIO_OBJECT
            and ob.nwo.scenario_object_unique_name and ob.nwo.scenario_object_identifier
            and ob.nwo.scenario_object_source_scenario and matches(ob.nwo.scenario_object_source_scenario)}


def model_frame(scene, data, node, pose=None):
    names = data['node_names']
    if names.count(node) != 1:
        raise ValueError(f'Choose an unambiguous model node. {node!r} could not be resolved.')
    # Reach uses the model defaults when a stored override names a different
    # skeleton size, as does the geometry importer.
    if pose is not None and pose.node_count != len(names):
        pose = None
    matrix = attachments.node_matrix(data, names.index(node), pose)
    matrix.translation *= 100
    return import_transform.marker_matrix(matrix, scene.nwo)


def check_frame(frame):
    linear = frame.to_3x3()
    lengths = tuple(column.length for column in linear.col)
    if (not all(isfinite(value) for row in frame for value in row) or min(lengths) < 1e-6
            or max(lengths) - min(lengths) > 1e-4 or linear.determinant() <= 0):
        raise ValueError('Trigger anchors require positive uniform object scale.')
    basis = linear.normalized()
    if any(abs(basis.col[a].dot(basis.col[b])) > 1e-4 for a, b in ((0,1),(0,2),(1,2))):
        raise ValueError('Trigger anchors cannot use a sheared transform.')


def import_frames(context, path, root, shapes):
    anchors = {shape.anchor for shape in shapes if shape.anchor is not None}
    if not anchors:
        return {}
    scene = context.scene
    markers = {ob.nwo.scenario_object_identifier: ob for ob in marker_candidates(scene, path, root).values()}
    with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as document:
        catalog = Catalog(document)
        placements = read_placements(document)
        points = {point.identifier.encode(): (point, parent) for point, parent, _ in placements if point.identifier}
        named = {index: (point, parent) for point, parent, index in placements if point.unique_name}
        result = {}
        for anchor in anchors:
            try:
                point, parent = points[anchor.identifier]
                owner = markers.get(anchor.identifier)
                world = owner.matrix_world if owner is not None else objects.object_import_matrix(point, parent, named, 'reach')
                definition, pose = point.definition, point.node_orientations
                if owner is not None:
                    definition = node_poses.definition(owner.nwo)
                    if key(definition) != key(point.definition):
                        pose = None
                    staged = node_poses.staged(owner.nwo)
                    if staged is not None:
                        pose = staged if staged.node_count else None
                local = model_frame(scene, catalog.get(definition), anchor.node, pose)
                frame = world @ local
                check_frame(frame)
                result[anchor] = (owner, local, frame, point.name)
            except (KeyError, OSError, ValueError, RuntimeError):
                # Keep unresolved source rows when merging the editable draft.
                continue
    return result


def set_binding(ob, anchor, matrix, owner=None, local=None, frame=None, label='', *, preserve_basis=False):
    props = ob.nwo_trigger_box
    keep_pose = preserve_basis and owner is not None and ob.parent == owner
    if not keep_pose:
        ob.parent = owner
    ob.matrix_parent_inverse = local if owner is not None else Matrix.Identity(4)
    if not keep_pose:
        ob.matrix_basis = frame @ matrix if anchor is not None and owner is None else matrix
    props.anchor_id = anchor.identifier if anchor is not None else ''
    props.anchor_node = anchor.node if anchor is not None else ''
    props.anchor_label = owner.name if owner is not None else label
    props.anchor_frame = tuple(value for row in frame for value in row) if frame is not None else IDENTITY
    props.anchor_local = tuple(value for row in matrix for value in row) if anchor is not None else IDENTITY


def node_previews(context, path, owner, definition, pose=None):
    """Resolve the bound cages before applying a new model or placement pose."""
    from .trigger_volumes import volume_objects

    identity = owner.nwo.scenario_object_identifier
    bindings = [(ob, anchor) for ob in volume_objects(context.scene, path)
                if (anchor := anchor_of(ob)) is not None and anchor.identifier == identity]
    if not bindings:
        return ()
    data = attachments.catalog(context, owner).get(definition)
    result = []
    for ob, anchor in bindings:
        try:
            joint = model_frame(context.scene, data, anchor.node, pose)
            frame = owner.matrix_world @ joint
            check_frame(frame)
            result.append((ob, anchor, local_matrix(ob), owner, joint, frame))
        except ValueError as exc:
            raise ValueError(f'{ob.name}: {exc} Detach or retarget the trigger before changing its anchor.') from exc
    return result


def owner_context(context):
    from .trigger_volumes import source_path
    return source_path(context.object.nwo_trigger_box.source)


def search_objects(_self, context, _text):
    if context is None or context.object is None:
        return ()
    try:
        return tuple(sorted(marker_candidates(context.scene, *owner_context(context)), key=str.casefold))
    except (OSError, ValueError):
        return ()


def nodes_for(context, owner):
    return attachments.catalog(context, owner).get(owner.nwo.marker_game_instance_tag_name)


def search_nodes(self, context, _text):
    if context is None or not (owner := context.scene.objects.get(self.anchor)):
        return ()
    try:
        return tuple(nodes_for(context, owner)['node_names'])
    except (OSError, ValueError, RuntimeError):
        return ()


class NWO_OT_TriggerAnchor(bpy.types.Operator):
    bl_idname = 'nwo.trigger_anchor'
    bl_label = 'Set Trigger Object Node'
    bl_description = 'Bind a trigger volume to a named scenario object’s model node'
    bl_options = {'UNDO', 'INTERNAL'}

    detach: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})
    anchor: bpy.props.StringProperty(name='Scenario Object', search=search_objects, options={'SKIP_SAVE'})
    node: bpy.props.StringProperty(name='Model Node', search=search_nodes, options={'SKIP_SAVE'},
                                   description='Leave blank to use the model’s first node')
    keep_local: bpy.props.BoolProperty(name='Keep Local Transform', options={'SKIP_SAVE'},
        description='Keep the existing coordinates in the selected node’s frame, including the local vertical axis of a sector')

    @classmethod
    def poll(cls, context):
        ob = context.object
        return bool(context.mode == 'OBJECT' and ob and ob.nwo_trigger_box.source and not ob.nwo_trigger_box.restriction)

    def invoke(self, context, event):
        if self.detach:
            return self.execute(context)
        options = search_objects(self, context, '')
        if not options:
            self.report({'ERROR'}, 'Load and name a scenario object in Blender before attaching the trigger.')
            return {'CANCELLED'}
        current = context.object.nwo_trigger_box
        self.anchor = next((ob.name for ob in context.selected_objects if ob.name in options), current.anchor_label)
        self.node = current.anchor_node if self.anchor == current.anchor_label else ''
        return context.window_manager.invoke_props_dialog(self, title='Attach Trigger to Object Node')

    def draw(self, context):
        self.layout.prop(self, 'anchor')
        self.layout.prop(self, 'node')
        self.layout.prop(self, 'keep_local')

    def execute(self, context):
        from . import sectors, sector_preview, trigger_volumes
        ob = context.object
        try:
            old = anchor_of(ob)
            world = ob.matrix_world.copy()
            if self.detach:
                if old is None:
                    return {'CANCELLED'}
                new = owner = joint = frame = None
                matrix = world
            else:
                owner = marker_candidates(context.scene, *owner_context(context)).get(self.anchor)
                if owner is None:
                    raise ValueError('Choose a named scenario object from this scenario.')
                data = nodes_for(context, owner)
                node = self.node or next(iter(data['node_names']), '')
                new = Anchor(owner.nwo.scenario_object_identifier, node)
                new.validate()
                joint = model_frame(context.scene, data, node, node_poses.stored_pose(context.scene, owner))
                frame = owner.matrix_world @ joint
                check_frame(frame)
                previous = frame_of(ob) if old else None
                same_frame = previous is not None and all(abs(previous[a][b]-frame[a][b]) < 1e-6
                                                          for a in range(4) for b in range(4))
                if self.keep_local or (new == old and same_frame):
                    matrix = local_matrix(ob) if old else world
                else:
                    matrix = frame.inverted() @ world
            if ob.nwo_trigger_box.kind == 'SECTOR':
                sectors.outline_geometry(ob, matrix=matrix)
            set_binding(ob, new, matrix, owner, joint, frame)
            context.view_layer.update()
            trigger_volumes.changed(context=context)
            sector_preview.changed()
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


def draw(layout, ob):
    row = layout.row(align=True)
    row.operator('nwo.trigger_anchor', text='Set Object Node', icon='LINKED')
    if anchor := anchor_of(ob):
        row.operator('nwo.trigger_anchor', text='', icon='UNLINKED').detach = True
        owner = ob.parent.name if ob.parent else ob.nwo_trigger_box.anchor_label
        layout.label(text=f'{owner} · {anchor.node}' if owner else anchor.node)
