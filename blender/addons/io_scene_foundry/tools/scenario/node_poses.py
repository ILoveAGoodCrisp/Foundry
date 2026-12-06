"""Author placement node overrides using a private rig in Blender Pose Mode."""
import json
from pathlib import Path

import bpy
from mathutils import Matrix, Quaternion, Vector

from ... import utils
from ...coordinate_system import CoordinateSystem, axis_rotation
from ...game.object_transform import key
from ...scenario_object_identity import ObjectIdentifier
from ...tags.backend import read_only_tags
from ...tags.model import ModelDocument
from ...tags.object import ObjectDocument
from ...tags.render_model import RenderModelMetadataTag
from ...tags.scenario import ScenarioDocument
from ...tags.scenario_node_orientations import MAX_NODES, ScenarioNodeOrientations, canonical, read_node_orientations
from ...tags.scenario_objects import object_types, placement_identifier
from . import save_history


POSE = 'foundry_scenario_node_pose'
SAVED_POSE = 'foundry_scenario_saved_node_pose'
EDITING = 'foundry_scenario_node_edit'
CLEAR = ScenarioNodeOrientations((), ())


def definition(nwo):
    return utils.relative_path(nwo.marker_game_instance_tag_name.strip())


def read_pose(nwo, property_name):
    if data := nwo.get(property_name):
        reference, rotations, translations = json.loads(data)
        if key(reference) == key(definition(nwo)):
            return ScenarioNodeOrientations(tuple(tuple(v) if v is not None else None for v in rotations),
                                            tuple(tuple(v) if v is not None else None for v in translations))


def staged(nwo):
    return read_pose(nwo, POSE)


def remember_saved(nwo, pose):
    nwo[SAVED_POSE] = json.dumps((definition(nwo), pose.rotations, pose.translations)) if pose else ''


def preview_pose(scene, marker):
    pose = staged(marker.nwo)
    if pose is not None:
        return canonical(pose)
    if SAVED_POSE in marker.nwo:
        return read_pose(marker.nwo, SAVED_POSE)
    return stored_pose(scene, marker)


def marker_for(ob):
    from .objects import SCENARIO_OBJECT
    while ob is not None:
        if ob.type == 'EMPTY' and ob.nwo.marker_type == SCENARIO_OBJECT and not ob.nwo.get('runtime_read_only'):
            return ob
        ob = ob.parent


def nodes_for(nwo):
    root = Path(utils.get_tags_path()).resolve()
    with read_only_tags():
        with ObjectDocument(definition(nwo), tags_root=root, game='reach', must_exist=True) as obj:
            model = obj.get_model_tag_path()
        if not model:
            raise ValueError('This object has no model tag.')
        with ModelDocument(model, tags_root=root, game='reach', must_exist=True) as doc:
            render = doc.reference_render_model.Path
        if render is None:
            raise ValueError('This object has no render model.')
        with RenderModelMetadataTag(path=render.RelativePathWithExtension) as doc:
            nodes = doc.nodes()
    if not nodes:
        raise ValueError('This render model has no nodes.')
    if len(nodes) > MAX_NODES:
        raise ValueError(f'Scenario node poses support at most {MAX_NODES} render-model nodes.')
    if len({node.name for node in nodes}) != len(nodes) or any(
            not -1 <= node.parent_index < i for i, node in enumerate(nodes)):
        raise ValueError('This render model does not have a unique parent-first skeleton.')
    return nodes


def compatible(arm, nodes):
    for node in nodes:
        bone = arm.pose.bones.get(node.name)
        parent = nodes[node.parent_index].name if node.parent_index >= 0 else None
        if bone is None or (bone.parent.name if bone.parent else None) != parent:
            return False
    return True


def armature_for(marker, nodes):
    rigs = [ob for ob in marker.children_recursive if ob.type == 'ARMATURE'
            and marker_for(ob) == marker and compatible(ob, nodes)]
    if len(rigs) != 1:
        raise ValueError('This placement needs one local rig matching its render model.')
    arm = rigs[0]
    animation = arm.animation_data
    if (arm.library or arm.override_library or arm.data.library or arm.data.override_library
            or animation and (animation.action or animation.nla_tracks or animation.drivers)
            or any(arm.pose.bones[node.name].constraints for node in nodes)):
        raise ValueError('Use an unanimated local rig without pose constraints.')
    return arm


def stored_pose(scene, marker):
    pose = staged(marker.nwo)
    if pose is not None:
        return canonical(pose)
    source = marker.nwo.scenario_object_source_scenario
    identity = ObjectIdentifier.decode(marker.nwo.scenario_object_identifier)
    if not source or identity is None:
        return None
    from ...tags.scenario_save_history import transaction
    root = Path(utils.get_tags_path()).resolve()
    path = (root / source).resolve()
    with transaction(save_history.floor_reads(scene, path)), read_only_tags(), \
            ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as doc:
        block = marker.nwo.scenario_object_type
        palette = next(p for name, p, *_ in object_types('reach') if name == block)
        native = doc.tag.root()
        for index, row in enumerate(doc.block(native, block)):
            if placement_identifier('reach', block, index, row) != identity:
                continue
            slot = doc.value(row, 'type')
            if slot < 0:
                return None
            reference = doc.reference(doc.block(native, palette)[slot], 'name')
            if reference and key(reference.RelativePathWithExtension) == key(definition(marker.nwo)):
                return read_node_orientations(row.field('object data').as_struct())


def apply_pose(arm, nodes, pose):
    from ..importer import _apply_scenario_node_orientations
    default = (None,) * len(nodes)
    if pose and pose.node_count != len(nodes):
        raise ValueError('The saved node pose does not match this render model.')
    _apply_scenario_node_orientations(arm, pose or ScenarioNodeOrientations(default, default), nodes,
                                      preserve_rotation_mode=True)


def same_rotation(a, b):
    sign = -1. if a.dot(b) < 0. else 1.
    return max(abs(x - sign * y) for x, y in zip(a, b)) <= 2e-5


def capture(arm, nodes, coordinate, before=None):
    to_halo = axis_rotation(coordinate.to_halo_rotation)
    rotations, translations = [], []
    for i, node in enumerate(nodes):
        bone = arm.pose.bones[node.name]
        local = (bone.parent.matrix.inverted() @ bone.matrix if bone.parent
                 else to_halo @ bone.matrix)
        position, rotation, scale = local.decompose()
        axes = rotation.to_matrix()
        if max(abs(v - 1.) for v in scale) > 1e-4 or any(
                abs(local[row][col] - axes[row][col]) > 1e-4
                for row in range(3) for col in range(3)):
            raise ValueError(f'{node.name}: scenario nodes can store rotation and translation.')
        position *= coordinate.to_world_scale
        default_q = Quaternion((node.rotation[3], *node.rotation[:3])).normalized()
        if rotation.dot(default_q) < 0:
            rotation.negate()
        old_rotation = before.rotations[i] if before else None
        old_translation = before.translations[i] if before else None
        old_q = Quaternion((old_rotation[3], *old_rotation[:3])).normalized() if old_rotation else default_q
        if same_rotation(rotation, old_q):
            rotations.append(old_rotation)
        else:
            rotations.append(None if same_rotation(rotation, default_q) else (*rotation[1:], rotation.w))
        equal = lambda a: max(abs(x - y) for x, y in zip(position, a)) <= 15 / (2 * 32767)
        if equal(old_translation or node.translation):
            translations.append(old_translation)
        else:
            translations.append(None if equal(node.translation) else tuple(position))
    return canonical(ScenarioNodeOrientations(tuple(rotations), tuple(translations)))


def select(context, ob):
    for selected in context.selected_objects:
        selected.select_set(False)
    ob.select_set(True)
    context.view_layer.objects.active = ob


def restore_selection(context, marker, saved):
    layer = context.view_layer
    active = layer.objects.get(saved.get('active_object', ''))
    if (active is None or marker_for(active) != marker or active.hide_select
            or not active.visible_get(view_layer=layer)):
        active = marker
    if active.hide_select or not active.visible_get(view_layer=layer):
        return
    select(context, active)
    for name in saved.get('selected_objects', ()):
        ob = layer.objects.get(name)
        if ob is not None and not ob.hide_select and ob.visible_get(view_layer=layer):
            ob.select_set(True, view_layer=layer)


def active_edit(marker):
    return next((ob for ob in marker.children_recursive if ob.type == 'ARMATURE'
                 and ob.get(EDITING) is not None and marker_for(ob) == marker), None)


def pose_channels(arm):
    return [(bone.name, bone.rotation_mode, tuple(bone.location), tuple(bone.rotation_euler),
             tuple(bone.rotation_quaternion), tuple(bone.rotation_axis_angle), tuple(bone.scale))
            for bone in arm.pose.bones]


def restore_channels(arm, saved, selected=None):
    if 'channels' in saved:
        for name, mode, location, euler, quaternion, axis_angle, scale in saved['channels']:
            if (selected is None or name in selected) and (bone := arm.pose.bones.get(name)) is not None:
                bone.rotation_mode = mode
                bone.location = location
                bone.rotation_euler = euler
                bone.rotation_quaternion = quaternion
                bone.rotation_axis_angle = axis_angle
                bone.scale = scale
    else:
        # Older .blend files may have been saved during an open edit.
        for name, mode, basis in saved['bones']:
            if (selected is None or name in selected) and (bone := arm.pose.bones.get(name)) is not None:
                bone.rotation_mode, bone.matrix_basis = mode, Matrix(basis)


def import_rig(context, marker, nodes, pose):
    from ..importer import NWOImporter, setup_materials, import_mips
    before_objects, before_collections = set(bpy.data.objects), set(bpy.data.collections)
    before_materials = set(bpy.data.materials)
    try:
        with read_only_tags(), import_mips(True):
            importer = NWOImporter(context)
            importer.build_control_rig = False
            default = (None,) * len(nodes)
            collection = importer.import_object(marker, None, pose=pose or ScenarioNodeOrientations(default, default),
                make_non_export=True, parent_collection=marker.users_collection[0])
            if collection is None:
                raise ValueError('The object model could not be imported.')
            members = set(collection.all_objects)
            for ob in members:
                if ob.parent not in members:
                    local = ob.matrix_world.copy()
                    ob.parent = marker
                    ob.matrix_parent_inverse = Matrix.Identity(4)
                    ob.matrix_basis = local
                ob.nwo.export_this = False
            setup_materials(context, importer, before_materials, collection.all_objects, True)
            context.view_layer.update()
            arm = armature_for(marker, nodes)
    except Exception:
        bpy.data.batch_remove((set(bpy.data.objects) - before_objects) | (set(bpy.data.collections) - before_collections))
        raise
    marker.instance_collection = None
    marker.instance_type = 'NONE'
    marker.nwo.marker_instance = False
    return arm


class NWO_OT_ScenarioNodePose(bpy.types.Operator):
    bl_idname = 'nwo.scenario_node_pose'
    bl_label = 'Edit Placement Nodes'
    bl_options = {'UNDO'}

    action: bpy.props.EnumProperty(items=(('IMPORT', 'Import Editable Rig', ''), ('EDIT', 'Edit Nodes', ''),
        ('APPLY', 'Apply Node Pose', ''), ('CANCEL', 'Cancel Node Edit', ''), ('CLEAR', 'Clear Node Pose', ''),
        ('REVERT_SELECTED', 'Revert Selected Nodes', 'Restore selected bones to the pose at the start of this edit')))

    @classmethod
    def description(cls, context, properties):
        return {
            'REVERT_SELECTED': 'Restore the selected model nodes to the start of this edit and continue posing',
            'IMPORT': 'Import a local rig and model for this placement',
            'EDIT': ('Edit the rig’s current pose with Blender’s bone rotation and move tools. Bone scale is locked during the edit. '
                     'Sapien Live View shows the Blender model until you apply or cancel'),
            'APPLY': ('Apply this pose to the placement. Sapien recreates the active object, '
                      'resetting its current animation and physics state. Game animation can override the pose'),
            'CANCEL': 'Restore the rig, selection and editor mode from before this edit',
            'CLEAR': 'Remove this placement’s node overrides and restore the model defaults',
        }.get(properties.action, cls.bl_label)

    @classmethod
    def poll(cls, context):
        return context.mode in {'OBJECT', 'POSE'} and marker_for(context.object) is not None and utils.get_game() == 'reach'

    def execute(self, context):
        marker = marker_for(context.object)
        try:
            if marker.library or marker.override_library:
                raise ValueError('Make this scenario placement local before editing nodes.')
            if self.action in {'CANCEL', 'REVERT_SELECTED'}:
                arm = active_edit(marker)
                if arm is None:
                    raise ValueError('This rig has no active node edit.')
                saved = json.loads(arm[EDITING])
                if self.action == 'REVERT_SELECTED':
                    if context.mode != 'POSE' or context.object != arm:
                        raise ValueError('Select the bones to revert in this rig’s Pose Mode.')
                    if key(saved['definition']) != key(definition(marker.nwo)):
                        raise ValueError('The placement model changed. Cancel the node edit and open the new model.')
                    names = {bone.name for bone in context.selected_pose_bones or ()}
                    model_nodes = saved.get('scale_locks')
                    if model_nodes is None:
                        model_nodes = [node.name for node in nodes_for(marker.nwo)]
                    names.intersection_update(model_nodes)
                    if not names:
                        raise ValueError('Select at least one model node to revert.')
                    restore_channels(arm, saved, names)
                    return {'FINISHED'}
                restore_channels(arm, saved)
                self.finish(context, marker, arm, saved)
                return {'FINISHED'}

            nodes = nodes_for(marker.nwo)
            if self.action == 'IMPORT':
                if any(ob.type == 'ARMATURE' and marker_for(ob) == marker for ob in marker.children_recursive):
                    raise ValueError('This scenario placement already has a rig.')
                import_rig(context, marker, nodes, stored_pose(context.scene, marker))
                select(context, marker)
                return {'FINISHED'}
            arm = armature_for(marker, nodes)
            if self.action in {'EDIT', 'APPLY'} and arm.data.pose_position != 'POSE':
                raise ValueError('Set the armature to Pose Position before editing or applying nodes.')
            if self.action == 'EDIT':
                if arm.get(EDITING):
                    raise ValueError('Finish the current node edit before starting another.')
                was_in_pose = context.mode == 'POSE'
                if was_in_pose and tuple(context.objects_in_mode) != (arm,):
                    raise ValueError('Enter Pose Mode with only this placement rig selected.')
                if (context.view_layer.objects.get(arm.name) != arm
                        or not arm.visible_get(view_layer=context.view_layer) or arm.hide_select):
                    raise ValueError('Make the placement rig visible and selectable in this view layer.')
                saved = {'definition': definition(marker.nwo), 'in_front': arm.show_in_front,
                         'channels': pose_channels(arm), 'was_in_pose': was_in_pose,
                         'scale_locks': {node.name: list(arm.pose.bones[node.name].lock_scale) for node in nodes}}
                if not was_in_pose:
                    saved['active_object'] = context.object.name
                    saved['selected_objects'] = [ob.name for ob in context.selected_objects]
                    select(context, arm)
                    try:
                        if 'FINISHED' not in bpy.ops.object.mode_set(mode='POSE'):
                            raise RuntimeError('Blender could not enter Pose Mode for this rig.')
                    except RuntimeError:
                        restore_selection(context, marker, saved)
                        raise
                for name in saved['scale_locks']:
                    arm.pose.bones[name].lock_scale = (True, True, True)
                arm.show_in_front = True
                arm[EDITING] = json.dumps(saved)
                from ..game_view import refresh_node_pose_preview
                refresh_node_pose_preview(context)
                return {'FINISHED'}
            before = stored_pose(context.scene, marker)
            if self.action == 'APPLY':
                saved = json.loads(arm.get(EDITING, 'null'))
                if not saved or key(saved['definition']) != key(definition(marker.nwo)):
                    raise ValueError('Start Edit Nodes for this model first.')
                context.view_layer.update()
                pose = capture(arm, nodes, CoordinateSystem.from_scene(context.scene.nwo), before)
            else:
                if arm.get(EDITING):
                    raise ValueError('Finish the current node edit before clearing overrides.')
                pose = None
            from . import attachments, trigger_anchors, trigger_volumes
            bindings = ()
            attachment_previews = ()
            path = None
            source = marker.nwo.scenario_object_source_scenario
            if pose != before:
                attachment_previews = attachments.node_previews(context, marker, pose)
                if source:
                    path, _ = trigger_volumes.source_path(source)
                    bindings = trigger_anchors.node_previews(context, path, marker, definition(marker.nwo), pose)
            if self.action == 'APPLY':
                self.finish(context, marker, arm, saved)
            apply_pose(arm, nodes, pose)
            if pose != before:
                pose = pose or CLEAR
                marker.nwo[POSE] = json.dumps((definition(marker.nwo), pose.rotations, pose.translations))
                for binding in bindings:
                    trigger_anchors.set_binding(*binding, preserve_basis=True)
                for child, local in attachment_previews:
                    attachments.manage(child, local)
                if attachment_previews:
                    context.view_layer.update()
                from . import ai_frame_preview
                ai_frame_preview.pose_changed(context, path)
                from ..game_view_sapien_objects import changed
                changed(context=context)
        except (OSError, ValueError, RuntimeError, IndexError, KeyError, TypeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}

    def finish(self, context, marker, arm, saved):
        if context.mode == 'POSE' and context.object == arm and not saved.get('was_in_pose', False):
            bpy.ops.object.mode_set(mode='OBJECT')
        for name, locks in saved.get('scale_locks', {}).items():
            if (bone := arm.pose.bones.get(name)) is not None:
                bone.lock_scale = locks
        arm.show_in_front = saved['in_front']
        del arm[EDITING]
        if context.mode == 'OBJECT':
            restore_selection(context, marker, saved)
        from ..game_view import refresh_node_pose_preview
        refresh_node_pose_preview(context)


def draw(layout, context):
    marker = marker_for(context.object)
    if marker is None or context.mode not in {'OBJECT', 'POSE'} or utils.get_game() != 'reach':
        return
    row = layout.row(align=True)
    def button(action, text, icon):
        row.operator('nwo.scenario_node_pose', text=text, icon=icon).action = action
    if active_edit(marker) is not None:
        button('APPLY', 'Apply Node Pose', 'CHECKMARK')
        button('CANCEL', 'Cancel', 'X')
        if context.mode == 'POSE':
            layout.operator('nwo.scenario_node_pose', text='Revert Selected Nodes', icon='LOOP_BACK').action = 'REVERT_SELECTED'
    elif any(child.type == 'ARMATURE' and marker_for(child) == marker for child in marker.children_recursive):
        button('EDIT', 'Edit Nodes', 'POSE_HLT')
        if context.mode == 'OBJECT':
            button('CLEAR', 'Clear Node Pose', 'LOOP_BACK')
    elif context.mode == 'OBJECT':
        button('IMPORT', 'Import Editable Rig', 'ARMATURE_DATA')


class NWO_PT_ScenarioNodePose(bpy.types.Panel):
    bl_label = 'Placement Node Pose'
    bl_space_type = 'PROPERTIES'
    bl_region_type = 'WINDOW'
    bl_context = 'object'

    @classmethod
    def poll(cls, context):
        return NWO_OT_ScenarioNodePose.poll(context)

    def draw(self, context):
        draw(self.layout, context)
