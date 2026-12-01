"""Manage a separately rigged off-hand weapon for first-person posing."""

from pathlib import Path
import traceback

import bpy
from mathutils import Matrix

from ... import utils
from ..first_person_weapon import SOURCE_OBJECT, _character_name, first_person_weapon_mount, first_person_weapon_paths


OFFHAND_WEAPON = 'foundry_fp_offhand_weapon'
OFFHAND_COLLECTION = 'foundry_fp_offhand_collection'


def get_offhand_weapon(arm):
    weapon = arm.get(OFFHAND_WEAPON) if arm is not None else None
    if (isinstance(weapon, bpy.types.Object) and weapon.type == 'ARMATURE'
            and weapon.parent == arm and weapon.parent_type == 'BONE'):
        return weapon
    return None


def _gun_matrix(weapon):
    gun = first_person_weapon_mount(weapon)
    if gun is None:
        gun = next((bone for bone in weapon.pose.bones if bone.parent is None and bone.bone.use_deform), None)
    return gun, gun.matrix.copy() if gun is not None else Matrix.Identity(4)


def offhand_gun_offset(arm, wrist):
    """Return the attached weapon's evaluated gun transform in left wrist space."""
    weapon = get_offhand_weapon(arm)
    if weapon is None or weapon.parent_bone != wrist.name:
        return None
    _, gun = _gun_matrix(weapon)
    return wrist.matrix.inverted_safe() @ arm.matrix_world.inverted_safe() @ weapon.matrix_world @ gun


def _tags_root(arm):
    original = Path(arm.get(SOURCE_OBJECT, ''))
    return (utils.source_tags_root(original) if original.is_absolute() else None) or Path(utils.get_tags_path()).resolve()


def _attach(context, arm, weapon, character):
    from .first_person_poses import (
        DUAL_LEFT_GRIP, _arm_lengths, _deform_wrist, _hand_chains, _marker_offsets, _pose_game,
        _wrist_angles, _wrist_target,
    )

    context.view_layer.update()
    hands = _hand_chains(arm)
    wrist = _deform_wrist(arm, hands['L'][1])
    gun, gun_matrix = _gun_matrix(weapon)
    markers = _marker_offsets(arm, None, {'L': wrist})
    markers['weapon'] = _marker_offsets(weapon, gun, {})['weapon']
    scale = sum(_arm_lengths(hands).values()) / 1.30
    wrist_in_gun = _wrist_target(Matrix.Identity(4), markers, character.casefold(), 'L',
                                 DUAL_LEFT_GRIP, _wrist_angles('DUAL_WIELD', _pose_game(arm))[0], scale,
                                 weapon_side='R')
    # Blender positions bone-parented objects at the tail. Express the mounting
    # offset from that point so the imported weapon follows the wrist's pivot.
    weapon.parent = arm
    weapon.parent_type = 'BONE'
    weapon.parent_bone = wrist.name
    weapon.matrix_parent_inverse = (
        Matrix.Translation((0, -wrist.length, 0)) @ wrist_in_gun.inverted_safe() @ gun_matrix.inverted_safe())
    weapon.matrix_basis = Matrix.Identity(4)


def _remove_attachment(weapon):
    from ..importer import remove_orphan_object_data

    collection = weapon.get(OFFHAND_COLLECTION)
    objects = {weapon, *weapon.children_recursive}
    if collection is not None:
        objects.intersection_update(collection.all_objects)
        objects.add(weapon)
    data = {obj.data for obj in objects if obj.data is not None}
    bpy.data.batch_remove(objects)
    for item in data:
        remove_orphan_object_data(item)
    if collection is not None:
        for child in reversed(list(collection.children_recursive)):
            if not child.children and not child.objects:
                bpy.data.collections.remove(child)
        if not collection.children and not collection.objects:
            bpy.data.collections.remove(collection)


def set_offhand_weapon(context, arm, filepath):
    from ...tags.backend import read_only_tags
    from ...tags.detail_mip_fade import import_mips
    from ...tags.globals import FPARMS
    from ...tags.object_blender import ObjectTag
    from ..importer import (
        NWOImporter, make_imported_meshes_editable, remove_collection_hierarchy,
        set_imported_face_prop_colors, setup_materials,
    )

    path = Path(bpy.path.abspath(filepath)).resolve()
    if path.suffix.lower() != '.weapon' or not path.is_file():
        raise ValueError('Choose an existing .weapon tag')
    tags = _tags_root(arm)
    if not path.is_relative_to(tags):
        raise ValueError("Choose a weapon in the first-person rig's source tags directory")

    character = _character_name(arm) or 'SPARTAN'
    old = get_offhand_weapon(arm)
    selection = set(context.selected_objects)
    posed = arm.mode == 'POSE'
    collection = None
    try:
        if posed:
            bpy.ops.object.mode_set(mode='OBJECT')
        utils.deselect_all_objects()
        if tags == Path(utils.get_tags_path()).resolve() or utils.project_for_file(path) is not None:
            utils.set_import_context_from_filepath(path)
        else:
            utils.set_import_context_from_filepath(path, tags_root=tags)

        with read_only_tags(), import_mips(True):
            with ObjectTag(path=path) as tag:
                render, _ = first_person_weapon_paths(tag, FPARMS[character])
                if not render:
                    raise ValueError(f'{path.stem} has no first-person render model for {character.title()}')
                functions = tag.read_object_functions()
                magazine = tag.get_magazine_size(find_weapon=True)
            build_materials = any(slot.material and slot.material.nwo.uses_blender_nodes
                                  for ob in arm.children for slot in ob.material_slots)
            starting_materials, starting_meshes = set(bpy.data.materials), set(bpy.data.meshes)
            collection = bpy.data.collections.new(f'Off-Hand - {path.stem}')
            context.scene.collection.children.link(collection)
            importer = NWOImporter(context)
            importer.tag_render = importer.tag_markers = True
            objects, weapon = importer.import_render_model(render, collection, None, set(), allow_control_rig=False)
            if weapon is None or not any(ob.type == 'MESH' for ob in objects):
                raise ValueError(f'No first-person weapon geometry could be imported for {path.stem}')
            importer.obs_for_props.update({ob: functions for ob in objects if ob.type in {'ARMATURE', 'MESH'}})
            if magazine > 0:
                weapon['Ammo'] = magazine
                weapon.nwo['ammo_capacity'] = magazine
                weapon.id_properties_ui('Ammo').update(min=0, max=magazine)
            setup_materials(context, importer, starting_materials, objects, build_materials)
            make_imported_meshes_editable(starting_meshes)
            set_imported_face_prop_colors(starting_meshes)

        _attach(context, arm, weapon, character)
        weapon.nwo.cinematic_object = str(path.relative_to(tags))
        weapon.nwo.export_this = False
        weapon[SOURCE_OBJECT] = str(path)
        weapon[OFFHAND_COLLECTION] = collection
        collection.nwo.type = 'exclude'
        arm[OFFHAND_WEAPON] = weapon
    except Exception:
        if collection is not None:
            remove_collection_hierarchy(collection)
        raise
    finally:
        utils.clear_external_project()
        utils.deselect_all_objects()
        for ob in selection.intersection(context.view_layer.objects):
            ob.select_set(True)
        context.view_layer.objects.active = arm
        if posed:
            bpy.ops.object.mode_set(mode='POSE')
    if old is not None:
        _remove_attachment(old)
    context.view_layer.update()
    return weapon


class NWO_OT_SetFirstPersonOffhand(bpy.types.Operator):
    bl_idname = 'nwo.set_first_person_offhand'
    bl_label = 'Set Off-Hand Weapon'
    bl_description = 'Import a first-person weapon and attach it to the left wrist for posing'
    bl_options = {'REGISTER', 'UNDO'}

    filepath: bpy.props.StringProperty(subtype='FILE_PATH')
    filter_glob: bpy.props.StringProperty(default='*.weapon', options={'HIDDEN'})

    @classmethod
    def poll(cls, context):
        from .first_person_poses import first_person_pose_available

        return first_person_pose_available(context.object) and utils.poll_project(cls)

    def invoke(self, context, event):
        self.rig = context.object
        current = get_offhand_weapon(self.rig) or self.rig
        source = Path(current.get(SOURCE_OBJECT, ''))
        self.filepath = str(source.parent if source.is_absolute() else _tags_root(self.rig)) + '\\'
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        arm = getattr(self, 'rig', context.object)
        if arm != context.object or not self.poll(context):
            self.report({'ERROR'}, 'Select the original first-person rig')
            return {'CANCELLED'}
        try:
            weapon = set_offhand_weapon(context, arm, self.filepath)
        except (ValueError, OSError) as error:
            self.report({'ERROR'}, str(error))
            return {'CANCELLED'}
        except Exception as error:
            traceback.print_exc()
            self.report({'ERROR'}, f'Could not attach the off-hand weapon ({error})')
            return {'CANCELLED'}
        self.report({'INFO'}, f'Attached {Path(weapon[SOURCE_OBJECT]).stem} to the left wrist')
        return {'FINISHED'}


class NWO_OT_RemoveFirstPersonOffhand(bpy.types.Operator):
    bl_idname = 'nwo.remove_first_person_offhand'
    bl_label = 'Remove Off-Hand Weapon'
    bl_description = 'Remove the weapon imported for the left hand'
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return (context.mode in {'OBJECT', 'POSE'} and get_offhand_weapon(context.object) is not None)

    def execute(self, context):
        arm = context.object
        weapon = get_offhand_weapon(arm)
        del arm[OFFHAND_WEAPON]
        _remove_attachment(weapon)
        return {'FINISHED'}

