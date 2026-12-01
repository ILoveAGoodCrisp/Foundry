"""Add or replace the primary weapon on a first-person armature."""

from pathlib import Path, PureWindowsPath
import re
import traceback

import bpy
from bpy.props import BoolProperty, StringProperty
from mathutils import Matrix

from .. import import_transform, utils
from ..tags.function_driver import OBJECT_FUNCTIONS_PROPERTY
from .rigging import (
    bind_gun_control, ensure_control_bone, free_deform_collection_name, gun_control_name,
    gun_copy_transforms_constraint_name, misc_control_collection_name, place_gun_control,
    settings_control_name, stable_armature_rest_aabb,
)
from .rigging.apply_transforms import _action_bindings, _channelbags


CHARACTER = 'foundry_fp_character'
WEAPON_COLLECTION = 'foundry_fp_weapon_collection'
ARM_NODES = 'foundry_fp_arm_nodes'
WEAPON_NODES = 'foundry_fp_weapon_nodes'
WEAPON_RENDER = 'foundry_fp_weapon_render'
SOURCE_OBJECT = 'foundry_source_object_tag'
BONE_PATH = re.compile(r'pose\.bones\["(?:\\.|[^"\\])*"\]')


def _node(name):
    return utils.remove_node_prefix(name).lower()


def _nodes(names):
    return {_node(name) for name in names}


def first_person_weapon_mount(arm):
    return utils.get_pose_bone(arm, 'gun') or utils.get_pose_bone(arm, 'handle')


def first_person_weapon_paths(weapon, character):
    index = character.value - 1
    model = weapon.get_fp_model(index)
    graph = weapon.get_fp_animation(index)
    return tuple(ref.Filename if ref is not None and Path(ref.Filename).is_file() else ''
                 for ref in (model, graph))


def record_first_person_weapon(arm, character, collection, render, arm_names, weapon_names):
    _store_weapon(arm, character, collection, render, _nodes(arm_names), _nodes(weapon_names))


def _store_weapon(arm, character, collection, render, arm_nodes, weapon_nodes):
    arm[CHARACTER] = character.name
    arm[WEAPON_COLLECTION] = collection
    arm[WEAPON_RENDER] = render
    arm[ARM_NODES] = '\n'.join(sorted(arm_nodes))
    arm[WEAPON_NODES] = '\n'.join(sorted(weapon_nodes))


def _legacy_arms_collection(arm):
    for collection in arm.users_collection:
        if match := re.fullmatch(r'FP Arms - (Spartan|Elite)(?:\.\d+)?', collection.name):
            return collection, match[1].upper()
    return None, ''


def _character_name(arm):
    if arm is None or arm.type != 'ARMATURE':
        return ''
    if character := arm.get(CHARACTER):
        return character
    _, character = _legacy_arms_collection(arm)
    if character:
        return character
    # Standalone render-model imports have the arm source path but no weapon metadata.
    model = PureWindowsPath(arm.nwo.node_order_source.casefold())
    fp_parts = {'fp', 'first_person', 'fp_arms'}
    if 'characters' in model.parts and (fp_parts.intersection((*model.parts, model.stem))
                                        or model.stem.endswith(('_fp', '_fp_arms', '_first_person'))):
        elite = any(token in part for part in model.parts for token in ('elite', 'dervish', 'sangheili', 'arbiter'))
        return 'ELITE' if elite else 'SPARTAN'
    return ''


def has_first_person_weapon(arm):
    if collection := arm.get(WEAPON_COLLECTION):
        return any(ob.type == 'MESH' and utils.ultimate_armature_parent(ob) == arm for ob in collection.all_objects)
    if ARM_NODES in arm or Path(arm.get(SOURCE_OBJECT, arm.nwo.cinematic_object)).suffix.lower() != '.weapon':
        return False
    arms_collection, _ = _legacy_arms_collection(arm)
    return arms_collection is not None and any(
        ob.type == 'MESH' and ob.name not in arms_collection.all_objects for ob in arm.children_recursive)


def _old_weapon(arm, character, tags, descendants):
    from ..tags.globals import GlobalsTag
    from ..tags.object_blender import ObjectTag
    from ..tags.render_model_blender import RenderModelTag

    if ARM_NODES in arm:
        return (arm.get(WEAPON_COLLECTION), arm.get(WEAPON_RENDER, ''), set(arm[ARM_NODES].splitlines()),
                set(arm.get(WEAPON_NODES, '').splitlines()))
    if not has_first_person_weapon(arm):
        return None, '', _nodes(bone.name for bone in arm.data.bones if bone.use_deform), set()

    old_path = tags / arm.get(SOURCE_OBJECT, arm.nwo.cinematic_object)
    with ObjectTag(path=old_path) as old:
        render, _ = first_person_weapon_paths(old, character)
        model_path = old.get_model_tag_path_full()
    with GlobalsTag(path=tags / 'globals/globals.globals') as globals_tag:
        arms = globals_tag.get_fp_arms_path(character)
    if not render or not arms:
        raise ValueError("Couldn't identify the original first-person models")
    # Require ownership by this rig as well as the original model collection name.
    model_name = Path(model_path or old_path).stem
    candidates = [coll for coll in bpy.data.collections
                  if re.sub(r'\.\d+$', '', coll.name).split(' [', 1)[0] == model_name
                  and descendants.intersection(coll.all_objects)]
    if len(candidates) != 1:
        raise ValueError("Couldn't identify the collection containing this rig's original weapon")
    with RenderModelTag(path=arms[0]) as tag:
        arm_nodes = _nodes(node.name for node in tag.nodes())
    with RenderModelTag(path=render) as tag:
        weapon_nodes = _nodes(node.name for node in tag.nodes())
    return candidates[0], render, arm_nodes, weapon_nodes


def _weapon_bones(weapon_nodes, arm_nodes):
    return (weapon_nodes - arm_nodes - {'camera_control'}) | (weapon_nodes & {'gun'})


def _weapon_curves(action, slot, paths):
    for bag in _channelbags(action, slot):
        for curve in bag.fcurves:
            match = BONE_PATH.match(curve.data_path)
            if match and match[0] in paths:
                yield bag, curve


def _update_actions(bindings, paths):
    by_action = {}
    for assignment, action, slot in bindings:
        by_action.setdefault(action, []).append((assignment, slot))
    dropped = 0
    for action, assignments in by_action.items():
        slots = {slot for _, slot in assignments}
        affected = {slot for slot in slots if next(_weapon_curves(action, slot, paths), None)}
        if not affected:
            continue
        # Another rig can use the same action and even the same slot.
        bound = sum(assignment is not None for assignment, _ in assignments)
        private = action
        if action.users - int(action.use_fake_user) > bound:
            if not bound:
                continue
            private = action.copy()
            if active := action.slots.active:
                private.slots.active = private.slots[active.identifier]
            for assignment, slot in assignments:
                if assignment is not None:
                    assignment.action = private
                    if hasattr(assignment, 'action_slot'):
                        assignment.action_slot = private.slots[slot.identifier]
        for slot in affected:
            for bag, curve in list(_weapon_curves(private, private.slots[slot.identifier], paths)):
                bag.fcurves.remove(curve)
                dropped += 1
    return dropped


def _replace_bones(arm, source, old_weapon_nodes, arm_nodes, graph_parents):
    source_bones = {_node(bone.name): bone for bone in source.data.bones}
    new_weapon_nodes = _weapon_bones(source_bones.keys(), arm_nodes)
    if 'camera_control' in source_bones and utils.get_pose_bone(arm, 'camera_control') is None:
        new_weapon_nodes.add('camera_control')
    retired = old_weapon_nodes - new_weapon_nodes - arm_nodes
    new_pose = {}
    if arm.data.users > 1:
        arm.data = arm.data.copy()
    bpy.ops.object.mode_set(mode='EDIT')
    edit = arm.data.edit_bones
    bones = {_node(b.name): b for b in edit}
    old_parents = {name: _node(bone.parent.name) if bone.parent else None for name, bone in bones.items()}
    for name in retired:
        bone = bones.pop(name, None)
        if bone is not None:
            for child in bone.children:
                child.use_connect = False
                child.parent = bone.parent
            edit.remove(bone)
    for name, source_bone in source_bones.items():
        if name not in new_weapon_nodes:
            continue
        bone = bones.get(name)
        if bone is None:
            bone = bones[name] = edit.new(source_bone.name)
            bone.tail = (0, source_bone.length, 0)
            bone.use_deform = source_bone.use_deform
            new_pose[bone.name] = source.pose.bones[source_bone.name].rotation_mode
        bone.use_connect = False
        bone.matrix = source_bone.matrix_local
        bone.length = source_bone.length
    # The FP graph can supply a camera node that neither render model contains.
    if 'camera_control' in graph_parents and 'camera_control' not in bones:
        camera_bone = edit.new('camera_control')
        camera_bone.tail = (0, import_transform.scale_factor(), 0)
        if parent := bones.get(graph_parents['camera_control']):
            camera_bone.matrix = parent.matrix.copy()
            camera_bone.parent = parent
        bones['camera_control'] = camera_bone
        new_pose[camera_bone.name] = 'QUATERNION'
    for name in new_weapon_nodes:
        bone = bones[name]
        source_parent = source_bones[name].parent
        render_parent = _node(source_parent.name) if source_parent else None
        parent = next((bones[key] for key in (graph_parents.get(name), render_parent, old_parents.get(name))
                       if key in bones and bones[key] != bone), None)
        if parent is None and name == 'gun' and 'gun' not in graph_parents:
            parent = next((b for b in edit if b.parent is None and b != bone and _node(b.name) in arm_nodes), None)
        bone.parent = parent
    gun_control = edit.get(gun_control_name)
    if gun_control is not None and 'gun' in new_weapon_nodes:
        gun_control.matrix = bones['gun'].matrix
        gun_control.length = bones['gun'].length
    names = {bone.name: bones[name].name for name, bone in source_bones.items() if name in bones}
    bpy.ops.object.mode_set(mode='OBJECT')
    free_deform = arm.data.collections.get(free_deform_collection_name)
    for name, mode in new_pose.items():
        bone = arm.pose.bones[name]
        bone.rotation_mode = mode
        if free_deform is not None and bone.bone.use_deform:
            free_deform.assign(bone)
    return names


def _ensure_gun_control(arm):
    gun = utils.get_pose_bone(arm, 'gun')
    settings = arm.pose.bones.get(settings_control_name)
    if arm.nwo.invert_control_rig or gun is None or settings is None:
        return
    control = arm.pose.bones.get(gun_control_name)
    shape_scale = None
    if control is None:
        gun_name = gun.name
        bpy.ops.object.mode_set(mode='EDIT')
        try:
            edit = arm.data.edit_bones
            control = ensure_control_bone(edit, gun_control_name)
            place_gun_control(control, edit[gun_name], edit[0])
        finally:
            bpy.ops.object.mode_set(mode='OBJECT')
        gun = arm.pose.bones[gun_name]
        settings = arm.pose.bones[settings_control_name]
        control = arm.pose.bones[gun_control_name]
        minimum, maximum = stable_armature_rest_aabb(arm)
        shape_scale = (maximum - minimum).length * .1 or 1.
        if collection := arm.data.collections.get(misc_control_collection_name):
            collection.assign(control)

    if gun_copy_transforms_constraint_name not in gun.constraints:
        bind_gun_control(arm, gun, control, settings, shape_scale)
    for bone in arm.pose.bones:
        if bone.name.startswith('CTRL_MCH_weapon_'):
            constraint = bone.constraints.get('Foundry Space Target')
            if constraint is not None and constraint.target == arm:
                constraint.subtarget = control.name


def _bone_parent_matrix(bone):
    return bone.matrix_local @ Matrix.Translation((0, bone.length, 0))


def _bind_weapon(arm, source, names):
    for ob in source.children:
        if ob.parent_type == 'BONE':
            original = source.data.bones[ob.parent_bone]
            target = arm.data.bones[names[ob.parent_bone]]
            ob.parent_bone = target.name
            ob.matrix_parent_inverse = (_bone_parent_matrix(target).inverted_safe()
                                        @ _bone_parent_matrix(original) @ ob.matrix_parent_inverse)
        for group in ob.vertex_groups:
            name = names.get(group.name)
            if name is not None and name != group.name:
                group.name = name
    # Move armature modifiers, bone parents and shader driver targets together.
    utils.unlink(source)
    source.user_remap(arm)
    data = source.data
    bpy.data.objects.remove(source)
    if not data.users:
        bpy.data.armatures.remove(data)


def change_first_person_weapon(context, arm, filepath, transfer):
    from ..tags.backend import read_only_tags
    from ..tags.animation_graph import AnimationGraphTag
    from ..tags.detail_mip_fade import import_mips
    from ..tags.globals import FPARMS
    from ..tags.object_blender import ObjectTag
    from .importer import NWOImporter, make_imported_meshes_editable, set_imported_face_prop_colors, setup_materials

    path = Path(bpy.path.abspath(filepath)).resolve()
    if path.suffix.lower() != '.weapon' or not path.is_file():
        raise ValueError('Choose an existing .weapon tag')
    original = Path(arm.get(SOURCE_OBJECT, arm.nwo.cinematic_object))
    tags = utils.source_tags_root(original) if original.is_absolute() else None
    project_tags = Path(utils.get_tags_path()).resolve()
    tags = tags or project_tags
    if not path.is_relative_to(tags):
        raise ValueError("Choose a weapon in the first-person rig's source tags directory")
    character = FPARMS[_character_name(arm)]
    descendants = set(arm.children_recursive)
    starting_objects, starting_collections = set(bpy.data.objects), set(bpy.data.collections)
    starting_materials, starting_meshes = set(bpy.data.materials), set(bpy.data.meshes)
    selection = {ob for ob in context.view_layer.objects if ob.select_get()}
    was_posing = arm.mode == 'POSE'
    committed = False
    detached = []
    try:
        if was_posing:
            bpy.ops.object.mode_set(mode='OBJECT')
        utils.deselect_all_objects()
        if utils.project_for_file(path) is None and tags != project_tags:
            utils.set_import_context_from_filepath(path, tags_root=tags)
        else:
            utils.set_import_context_from_filepath(path)
        with read_only_tags(), import_mips(True):
            old_collection, old_render, arm_nodes, old_nodes = _old_weapon(arm, character, tags, descendants)
            old_objects = descendants.intersection(old_collection.all_objects) if old_collection is not None else set()
            with ObjectTag(path=path) as weapon:
                render, graph_path = first_person_weapon_paths(weapon, character)
                if not render:
                    raise ValueError(f'{path.stem} has no first-person render model for {character.name.title()}')
                functions = weapon.read_object_functions()
                magazine = weapon.get_magazine_size(find_weapon=True)
                tether = weapon.get_uses_tether(find_weapon=True)
            graph_parents = {}
            if graph_path:
                with AnimationGraphTag(path=graph_path) as graph:
                    nodes = graph.nodes()
                graph_parents = {_node(node.name): _node(nodes[node.parent_index].name)
                                 if 0 <= node.parent_index < len(nodes) else None for node in nodes}
            collection = bpy.data.collections.new(path.stem)
            context.scene.collection.children.link(collection)
            importer = NWOImporter(context)
            importer.tag_render = True
            importer.tag_markers = not old_objects or any(ob.type == 'EMPTY' for ob in old_objects)
            objects, source = importer.import_render_model(render, collection, None, set(), allow_control_rig=False)
            if source is None or not any(ob.type == 'MESH' for ob in objects):
                raise ValueError(f'No first-person weapon geometry could be imported for {path.stem}')
            importer.obs_for_props.update({ob: functions for ob in objects if ob.type in {'ARMATURE', 'MESH'}})
            if magazine > 0:
                source['Ammo'] = magazine
                source.nwo['ammo_capacity'] = magazine
                source.id_properties_ui('Ammo').update(min=0, max=magazine)
            if tether:
                source['Tether Distance'] = 0
                source.id_properties_ui('Tether Distance').update(min=0, max=999)
            build_materials = any(slot.material and slot.material.nwo.uses_blender_nodes
                                  for ob in old_objects or descendants for slot in ob.material_slots)
            setup_materials(context, importer, starting_materials, objects, build_materials)
            make_imported_meshes_editable(starting_meshes)
            set_imported_face_prop_colors(starting_meshes)

        source_nodes = _nodes(source.data.bones.keys())
        old_weapon_nodes = _weapon_bones(old_nodes, arm_nodes)
        new_weapon_nodes = _weapon_bones(source_nodes, arm_nodes)
        weapon_bones = {bone.name: _node(bone.name) for bone in arm.pose.bones
                        if _node(bone.name) in old_weapon_nodes}
        if gun_control_name in arm.pose.bones and 'gun' in old_weapon_nodes:
            weapon_bones[gun_control_name] = 'gun'
        clear_names = {name for name, node in weapon_bones.items() if not transfer or node not in new_weapon_nodes}
        paths = {arm.pose.bones[name].path_from_id() for name in clear_names}
        bindings = _action_bindings(arm) if paths else ()

        utils.deselect_all_objects()
        arm.select_set(True)
        context.view_layer.objects.active = arm
        retired = old_weapon_nodes - new_weapon_nodes - arm_nodes
        for ob in old_objects:
            if ob.parent == arm and ob.parent_type == 'BONE' and _node(ob.parent_bone) in retired:
                detached.append(ob)
                ob.parent_type = 'OBJECT'
        names = _replace_bones(arm, source, old_weapon_nodes, arm_nodes, graph_parents)
        if definitions := source.get(OBJECT_FUNCTIONS_PROPERTY):
            existing = set(arm.get(OBJECT_FUNCTIONS_PROPERTY, '').split(',')) - {''}
            arm[OBJECT_FUNCTIONS_PROPERTY] = ','.join(sorted(existing.union(definitions.split(','))))
        for name, value in source.items():
            if name != 'nwo' and name not in arm:
                arm[name] = value
                arm.id_properties_ui(name).update_from(source.id_properties_ui(name))
        if magazine > 0:
            arm.nwo['ammo_capacity'] = magazine
            arm.id_properties_ui('Ammo').update(min=0, max=magazine)
        elif 'ammo_capacity' in arm.nwo:
            del arm.nwo['ammo_capacity']
        _bind_weapon(arm, source, names)
        _ensure_gun_control(arm)
        dropped = _update_actions(bindings, paths)
        for name in clear_names:
            if bone := arm.pose.bones.get(name):
                bone.matrix_basis = Matrix.Identity(4)
        arm[SOURCE_OBJECT] = str(path)
        arm.nwo.cinematic_object = str(path.relative_to(tags))
        if old_render and arm.nwo.node_order_source and tags / arm.nwo.node_order_source == Path(old_render):
            arm.nwo.node_order_source = str(Path(render).relative_to(tags))
        _store_weapon(arm, character, collection, render, arm_nodes, source_nodes)
        if old_collection is not None:
            parents = [parent for parent in (*bpy.data.collections, *(scene.collection for scene in bpy.data.scenes))
                       if old_collection.name in parent.children]
            collection.hide_render = old_collection.hide_render
            collection.hide_viewport = old_collection.hide_viewport
            collection.hide_select = old_collection.hide_select
            collection.nwo.type = old_collection.nwo.type
            for parent in parents:
                if parent != context.scene.collection:
                    parent.children.link(collection)
            if parents and context.scene.collection not in parents:
                context.scene.collection.children.unlink(collection)
        committed = True
        if old_collection is not None:
            bpy.data.batch_remove(old_objects)
            for child in reversed(list(old_collection.children_recursive)):
                if not child.objects and not child.children:
                    bpy.data.collections.remove(child)
            if not old_collection.objects and not old_collection.children:
                bpy.data.collections.remove(old_collection)
        return dropped
    finally:
        utils.clear_external_project()
        if not committed:
            for ob in detached:
                ob.parent_type = 'BONE'
            bpy.data.batch_remove((set(bpy.data.objects) - starting_objects)
                                  | (set(bpy.data.collections) - starting_collections))
        utils.deselect_all_objects()
        for ob in selection & set(context.view_layer.objects):
            ob.select_set(True)
        context.view_layer.objects.active = arm
        if was_posing:
            bpy.ops.object.mode_set(mode='POSE')


class _FirstPersonWeaponBrowser:
    bl_options = {'REGISTER', 'UNDO'}

    filepath: StringProperty(subtype='FILE_PATH')
    filter_glob: StringProperty(default='*.weapon', options={'HIDDEN'})

    @classmethod
    def poll(cls, context):
        arm = context.object
        if context.mode not in {'OBJECT', 'POSE'} or not _character_name(arm):
            return False
        if has_first_person_weapon(arm) != cls.replacing:
            return False
        if arm.animation_data and arm.animation_data.use_tweak_mode:
            cls.poll_message_set('Exit NLA Tweak Mode before editing the weapon')
            return False
        return utils.poll_project(cls)

    def invoke(self, context, event):
        arm = context.object
        if self.replacing:
            source = Path(arm.get(SOURCE_OBJECT, arm.nwo.cinematic_object))
            if not source.is_absolute():
                source = Path(utils.get_tags_path()) / source
            directory = source.parent
        else:
            directory = Path(utils.get_tags_path())
        self.filepath = str(directory) + '\\'
        self.rig = arm
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        arm = getattr(self, 'rig', context.object)
        if arm is None or arm != context.object or not self.poll(context):
            self.report({'ERROR'}, 'Select the original first-person rig in Object or Pose Mode')
            return {'CANCELLED'}
        transfer = getattr(self, 'transfer_keyframes', True)
        try:
            dropped = change_first_person_weapon(context, arm, self.filepath, transfer)
        except (ValueError, OSError) as error:
            self.report({'ERROR'}, str(error))
            return {'CANCELLED'}
        except Exception as error:
            traceback.print_exc()
            action = 'change' if self.replacing else 'add'
            self.report({'ERROR'}, f'Could not {action} the first-person weapon ({error})')
            return {'CANCELLED'}
        action = 'Changed weapon to' if self.replacing else 'Added'
        message = f'{action} {Path(self.filepath).stem}'
        if transfer and dropped:
            self.report({'WARNING'}, f'{message}. {dropped} animation curves had no matching weapon bone')
        else:
            self.report({'INFO'}, message)
        return {'FINISHED'}


class NWO_OT_AddFirstPersonWeapon(_FirstPersonWeaponBrowser, bpy.types.Operator):
    bl_idname = 'nwo.add_first_person_weapon'
    bl_label = 'Add Weapon'
    bl_description = 'Attach a primary weapon to these first-person arms'
    replacing = False


class NWO_OT_ChangeFirstPersonWeapon(_FirstPersonWeaponBrowser, bpy.types.Operator):
    bl_idname = 'nwo.change_first_person_weapon'
    bl_label = 'Change Weapon'
    bl_description = 'Replace the weapon on this first-person rig'
    replacing = True

    transfer_keyframes: BoolProperty(
        name='Transfer Weapon Keyframes',
        description='Keep the existing local keyframes on matching weapon bones and the gun control',
        default=True,
    )

    def draw(self, context):
        self.layout.prop(self, 'transfer_keyframes')
