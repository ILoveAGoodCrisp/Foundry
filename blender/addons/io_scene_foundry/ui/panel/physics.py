"""Shared constraint controls for the asset and its isolated physics preview."""

from ...constraint_frames import (
    body_binding, constraint_child, marker_parent_body, physical_parent_body, physics_child_bones, uses_marker_armature,
    uses_child_frame, uses_cone_minimum,
)
from ...tools.physics_preview import (
    INITIAL_SETTINGS, PREVIEW_ENDPOINTS, PREVIEW_GAME, joint_changes, joint_kind, preview_joints, validate_limits,
)


def draw_constraint(col, marker, game, context):
    nwo = marker.nwo
    col.operator('nwo.preview_physics', icon='PHYSICS')
    inherited = marker_parent_body(marker)
    if inherited:
        parent, bone = inherited
        if parent.type == 'ARMATURE':
            col.label(text=f'Parent Bone: {bone}', icon='BONE_DATA')
        else:
            col.label(text=f'Parent Mesh: {parent.name}', icon='MESH_DATA')
    else:
        parent, bone = nwo.physics_constraint_parent, nwo.physics_constraint_parent_bone
        group = col.column(align=True)
        group.prop(nwo, 'physics_constraint_parent', text='Parent')
        if parent is None:
            if nwo.physics_constraint_child_is_world:
                col.label(text='Choose a parent physics body', icon='ERROR')
            elif game in {'halo2', 'halo3', 'halo3odst'}:
                col.label(text='JMS requires a parent bone', icon='ERROR')
            else:
                col.label(text='Anchored to world', icon='WORLD')
        elif parent.type == 'ARMATURE':
            group.prop_search(nwo, 'physics_constraint_parent_bone', parent.data, 'bones', text='Bone')

    group = col.column(align=True)
    group.prop(nwo, 'physics_constraint_child_is_world')
    if game == 'reach' and nwo.physics_constraint_child_is_world:
        group.prop(nwo, 'physics_constraint_is_physical_child')
        if nwo.physics_constraint_is_physical_child:
            host = physical_parent_body(nwo)
            if host:
                group.label(text=f'{host[0].name} / {host[1]}', icon='CONSTRAINT')
            else:
                group.label(text='No physical parent attached', icon='INFO')
    if not nwo.physics_constraint_child_is_world and not uses_marker_armature(nwo):
        group.prop(nwo, 'physics_constraint_child', text='Child')
    child, child_bone = constraint_child(nwo)
    if child and child.type == 'ARMATURE':
        row = group.split(factor=0.35, align=True)
        row.label(text='Child Bone')
        row.prop(nwo, 'physics_constraint_child_bone', text='', icon='BONE_DATA')
    if child and body_binding(parent, bone) == body_binding(child, child_bone):
        col.label(text='Choose two different rigid bodies', icon='ERROR')
    elif child and child.type == 'ARMATURE':
        choices = physics_child_bones(nwo, context)
        if child_bone and child_bone not in choices:
            col.label(text='Child has no exportable physics mesh', icon='ERROR')
        elif not choices:
            col.label(text='No other bones with physics meshes', icon='INFO')
    if uses_child_frame(game, nwo.physics_constraint_child_is_world):
        row = group.split(factor=0.35, align=True)
        if nwo.physics_constraint_child_is_world:
            row.label(text='Frame B' if nwo.physics_constraint_is_physical_child else 'World Frame')
        else:
            row.label(text='Child Frame')
        row.prop(nwo, 'physics_constraint_child_frame', text='')
        if nwo.physics_constraint_child_frame:
            col.label(text='Frame used on export', icon='INFO')
    draw_joint_settings(col, marker, game)


def draw_joint_settings(col, marker, game, *, preview=False):
    nwo = marker.nwo
    corinth = game in {'halo4', 'halo2a'}
    kind = joint_kind(nwo, corinth)
    try:
        validate_limits(marker, kind, game)
    except ValueError:
        col.label(text='Check minimum and maximum limits', icon='ERROR')
    if corinth:
        col.row().prop(nwo, 'rigid_body_type', expand=True)
    if corinth and nwo.rigid_body_type == 'HAVOK':
        col.prop(nwo, 'havok_constraint_type')
        match nwo.havok_constraint_type:
            case 'hkNodeBallAndSocketConstraint' | 'hkNodeStiffSpringConstraint':
                spring = nwo.havok_constraint_type == 'hkNodeStiffSpringConstraint'
                if not spring:
                    col.prop(nwo, 'point_change_rest_length')
                if not preview:
                    row = col.row()
                    row.enabled = spring or nwo.point_change_rest_length
                    row.prop(nwo, 'point_rest_length')
                elif spring or nwo.point_change_rest_length:
                    col.label(text='Springs cannot be previewed', icon='ERROR')
                return
            case 'hkNodePrismaticConstraint':
                for side in ('min', 'max'):
                    col.prop(nwo, 'prismatic_change_' + side)
                    row = col.row()
                    row.enabled = getattr(nwo, 'prismatic_change_' + side)
                    row.prop(nwo, 'prismatic_limit_' + side)
                if not preview:
                    col.prop(nwo, 'prismatic_limit_friction')
                return
    else:
        col.row().prop(nwo, 'physics_constraint_type', expand=True)

    col.prop(nwo, 'physics_constraint_uses_limits', text='Uses Limits')
    if not nwo.physics_constraint_uses_limits:
        return
    if kind == 'HINGE':
        col.prop(nwo, 'hinge_constraint_minimum', text='Minimum')
        col.prop(nwo, 'hinge_constraint_maximum', text='Maximum')
    else:
        col.prop(nwo, 'twist_constraint_start', text='Twist Start')
        col.prop(nwo, 'twist_constraint_end', text='Twist End')
        col.separator()
        separate_minimum = uses_cone_minimum(game, nwo)
        if separate_minimum:
            col.prop(nwo, 'cone_angle_minimum')
        col.prop(nwo, 'cone_angle', text='Cone Maximum' if separate_minimum else 'Cone Angle')
        col.separator()
        col.prop(nwo, 'plane_constraint_minimum', text='Plane Minimum')
        col.prop(nwo, 'plane_constraint_maximum', text='Plane Maximum')
        if preview:
            col.label(text='Blender approximates socket limits', icon='INFO')


def draw_physics_preview(layout, context):
    scene = context.scene
    box = layout.box()
    box.label(text='Physics Preview', icon='PHYSICS')
    world = scene.rigidbody_world
    if world and world.constraints and world.constraints.objects:
        box.prop_search(context.view_layer.objects, 'active', world.constraints, 'objects', text='Joint')
        ob = context.object
        if ob and INITIAL_SETTINGS in ob:
            box.label(text=ob[PREVIEW_ENDPOINTS], icon='CONSTRAINT')
            draw_joint_settings(box.column(), ob, scene[PREVIEW_GAME], preview=True)
            if joint_changes(ob):
                box.operator('nwo.reset_physics_joint', icon='LOOP_BACK')
        else:
            box.label(text='Select a joint to edit its settings')
    if PREVIEW_GAME in scene:
        box.operator('nwo.restart_physics_preview', icon='PLAY')
    changed = sum(bool(joint_changes(ob)) for ob in preview_joints(scene))
    if changed:
        box.label(text='1 edited constraint' if changed == 1 else f'{changed} edited constraints')
        box.operator('nwo.clear_physics_preview', text='Apply and Return', icon='CHECKMARK').apply_changes = True
        box.operator('nwo.clear_physics_preview', text='Discard and Return', icon='LOOP_BACK').apply_changes = False
    else:
        box.operator('nwo.clear_physics_preview', icon='LOOP_BACK')
