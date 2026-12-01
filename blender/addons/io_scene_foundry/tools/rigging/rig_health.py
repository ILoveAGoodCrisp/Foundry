"""Control-rig diagnostics and comparisons against retained source channels."""
from math import degrees
import re

from mathutils import Matrix

from . import is_control_bone_name, settings_control_name
from .enhancements import RIG_VERSION, SPACE_CONSTRAINT, space_property
from . import create_rig as rig
from ... import utils


def inspect_rig(arm):
    issues = []
    def issue(message, bone=''):
        issues.append({'message':message, 'bone':bone})
    version = int(arm.get('foundry_control_rig_version',0))
    if version < RIG_VERSION:
        issue(f'Rig version {version}; update available ({RIG_VERSION})')
    if arm.pose.bones.get(settings_control_name) is None:
        issue('Missing CTRL_settings')
    for pb in arm.pose.bones:
        if (pb.bone.get('foundry_mechanism') or pb.bone.get('foundry_foot_roll')) and pb.bone.use_deform:
            issue('Generated helper is marked for export as a deform bone',pb.name)
        seen = set()
        for con in pb.constraints:
            if not con.name.startswith('Foundry '):
                continue
            identity = (re.sub(r'\.\d+$','',con.name),con.type,getattr(con,'subtarget',''))
            if identity in seen:
                issue('Duplicate '+identity[0],pb.name)
            seen.add(identity)
            if con.type == 'ARMATURE':
                targets = [(target.target,target.subtarget) for target in con.targets]
            elif hasattr(con,'target'):
                targets = [(con.target,getattr(con,'subtarget',''))]
            else:
                targets = []
            for target,subtarget in targets:
                if target is None:
                    # The custom-object attachment is intentionally unassigned
                    # until selected. Report it only while it is in use.
                    if 'CTRL_MCH_object_' in pb.name:
                        hand = 'IK_'+pb.name.split('CTRL_MCH_object_',1)[1]
                        settings = arm.pose.bones.get(settings_control_name)
                        if settings is None or settings.get(space_property(hand),0) != 4:
                            continue
                    issue('Missing target for '+con.name,pb.name)
                elif subtarget and (target.type!='ARMATURE' or target.pose.bones.get(subtarget) is None):
                    issue(f'Missing bone {subtarget} for {con.name}',pb.name)
    for curve in arm.animation_data.drivers if arm.animation_data else ():
        if not curve.driver.is_valid:
            match = re.search(r'pose.bones\["([^"]+)"\]',curve.data_path)
            issue('Invalid driver: '+curve.data_path,match.group(1) if match else '')
    return issues


def compare_source_animation(context, arm, actions, every_frame=True):
    """Read-only comparison; raw deform FCurves are retained by the importer."""
    result = {'checked_actions':0,'checked_frames':0,'skipped':[], 'worst':None, 'mismatches':0}
    deform = [pb.name for pb in arm.pose.bones if pb.bone.use_deform and not is_control_bone_name(pb.name)]
    controls = {pb.name:{key:pb[key] for key in pb.keys() if isinstance(pb[key],(float,int,bool))}
                for pb in arm.pose.bones if is_control_bone_name(pb.name)}
    constraints = [(con,con.mute) for pb in arm.pose.bones for con in pb.constraints]
    threshold = 1e-5 if context.scene.nwo.scale == 'blender' else 1e-3
    try:
        with rig.control_rig_bake_state(context,arm):
            for action,slot,start,end in rig.control_rig_action_bakes(arm,actions):
                curves = utils.get_fcurves(action,slot)
                if not curves or not any(fc.data_path.startswith(tuple(f'pose.bones["{name}"].' for name in deform)) for fc in curves):
                    result['skipped'].append(action.name)
                    continue
                result['checked_actions'] += 1
                frames = range(start,end+1) if every_frame else sorted({start,(start+end)//2,end})
                for frame in frames:
                    for con,_muted in constraints:
                        con.mute = True
                    utils.reset_control_rig_props(arm)
                    rig.assign_control_rig_bake_action(arm,action,slot)
                    context.scene.frame_set(frame)
                    context.view_layer.update()
                    raw = {name:arm.pose.bones[name].matrix.copy() for name in deform}
                    for con,muted in constraints:
                        con.mute = muted
                    utils.reset_control_rig_props(arm)
                    rig.assign_control_rig_bake_action(arm,action,slot)
                    context.scene.frame_set(frame)
                    context.view_layer.update()
                    result['checked_frames'] += 1
                    for name,expected in raw.items():
                        actual = arm.pose.bones[name].matrix
                        error = max(abs(actual[r][c]-expected[r][c]) for r in range(4) for c in range(4))
                        if error > threshold:
                            result['mismatches'] += 1
                        if result['worst'] is None or error>result['worst']['error']:
                            result['worst'] = {'error':error,'action':action.name,'slot':slot.identifier,'frame':frame,'bone':name,
                                'position':(actual.translation-expected.translation).length,
                                'rotation_degrees':degrees(actual.to_quaternion().rotation_difference(expected.to_quaternion()).angle)}
    finally:
        for con,muted in constraints:
            con.mute = muted
        for name,values in controls.items():
            pb = arm.pose.bones.get(name)
            if pb:
                for key,value in values.items(): pb[key]=value
        arm.update_tag()
        context.view_layer.update()
    return result
