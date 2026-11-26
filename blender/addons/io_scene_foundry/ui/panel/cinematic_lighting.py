"""Blender editor and preview for authored actor lighting."""
from functools import lru_cache
import json
import os
from pathlib import Path

import bpy
from bpy.utils import previews
from mathutils import Vector
import numpy as np

from ... import import_transform, utils
from ...tags.backend import read_only_tags
from ...tags.cinematic_lighting import CinLighting, DynamicLight, place_cinematic_dynamic_lights
from ...tags.cinematic_lighting_profile import (
    DEFAULT_PROFILE, NATIVE_GAMES, active_assignment, dynamic_profile, halo2_source_direction,
    native_parameters, scaled_color, update_native_parameters,
)
from ...tags.cinematic_lighting_source import CinematicLightingSource
from ...tags.cinematic_sh import diffuse_irradiance
from ...tools.get_tag_list import tag_list_items
from .cinematic import (
    _camera_for_cinematic_lighting_shot, _cinematic_lighting_shot_markers, _current_cinematic_lighting_shot_index,
)


_SPHERE_SIZE = 96
_sphere_previews = None
_sphere_key = None


@lru_cache(maxsize=1)
def _sphere_surface():
    radius = _SPHERE_SIZE / 2 - 2
    axis = (np.arange(_SPHERE_SIZE) + .5 - _SPHERE_SIZE / 2) / radius
    right, up = np.meshgrid(axis, axis)
    squared = right * right + up * up
    # Halo's front-back angle is measured from +X, with +Z up.
    normals = np.stack((np.sqrt(np.maximum(1 - squared, 0)), right, up), axis=-1).reshape(-1, 3)
    alpha = np.clip((1 - np.sqrt(squared)) * radius + .5, 0, 1).ravel()
    return normals, alpha


def _sphere_pixels(game, profile):
    normals, alpha = _sphere_surface()
    if game == 'halo2':
        source = CinematicLightingSource(game, '', {'ambient_rgb': scaled_color(profile, 'ambient')})
        direct = [(halo2_source_direction(profile[f'{name}_yaw'], profile[f'{name}_angle']),
                   scaled_color(profile, name)) for name in ('primary', 'secondary')]
    else:
        game = 'reach' if game == 'halo1' else game
        source = CinematicLightingSource(game, '', native_parameters(game, profile))
        direct = source.analytical_lights()

    light = np.zeros_like(normals)
    for probe in source.probes():
        light += diffuse_irradiance(probe.coefficients, normals)
    for direction, rgb in direct:
        light += np.maximum(normals @ direction, 0)[:, None] * rgb

    # Compress highlights together so bright lights retain their hue.
    light /= 1 + np.max(light, axis=1, keepdims=True)
    srgb = np.where(light <= .0031308, 12.92 * light, 1.055 * light ** (1 / 2.4) - .055)
    # Blender draws preview icons with premultiplied alpha.
    return np.column_stack((srgb * alpha[:, None], alpha)).ravel().astype(np.float32)


def _sphere_icon(game, profile):
    global _sphere_previews, _sphere_key
    key = game, tuple((key, value) for key, value in profile.items() if not key.startswith('dynamic_'))
    if _sphere_previews is None:
        _sphere_previews = previews.new()
        preview = _sphere_previews.new('lighting')
        preview.icon_size = preview.image_size = (_SPHERE_SIZE, _SPHERE_SIZE)
    else:
        preview = _sphere_previews['lighting']
    if key != _sphere_key:
        pixels = _sphere_pixels(game, profile)
        preview.icon_pixels_float = preview.image_pixels_float = pixels
        _sphere_key = key
    return preview.icon_id


def free_sphere_preview():
    global _sphere_previews, _sphere_key
    if _sphere_previews is not None:
        previews.remove(_sphere_previews)
        _sphere_previews = None
    _sphere_key = None


def _marker_matches(self, context, edit_text):
    from .object import _actor_attachment_marker_items_from_tag_path

    actor = context.object
    if actor is None or not actor.nwo.cinematic_object:
        return ()
    with read_only_tags():
        return tuple(name for name, _, _ in _actor_attachment_marker_items_from_tag_path(actor.nwo.cinematic_object) if name)


def _light_tag_matches(self, context, edit_text):
    return ((path, label) for path, label, _ in tag_list_items('light_tag_override'))


class NWO_OT_ActorCinematicLightBrowse(bpy.types.Operator):
    bl_idname = 'nwo.actor_cinematic_light_browse'
    bl_label = 'Browse Light Tags'
    bl_description = 'Choose a dynamic light tag from the current project'
    bl_options = {'INTERNAL'}

    filepath: bpy.props.StringProperty(subtype='FILE_PATH', options={'SKIP_SAVE'})
    filter_glob: bpy.props.StringProperty(default='*.light', options={'HIDDEN', 'SKIP_SAVE'})

    def invoke(self, context, event):
        target = getattr(context, 'foundry_cinematic_lighting', None)
        tags_path = utils.get_tags_path()
        if target is None or not tags_path:
            return {'CANCELLED'}
        self._target = target
        self._tags_dir = Path(tags_path).resolve()
        self.filepath = str(self._tags_dir) + os.sep
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        if not hasattr(self, '_target'):
            return {'CANCELLED'}
        path = Path(self.filepath).resolve()
        if path.suffix.lower() != '.light' or not path.is_file() or not path.is_relative_to(self._tags_dir):
            self.report({'ERROR'}, 'Choose a .light tag inside the project tags folder')
            return {'CANCELLED'}
        try:
            self._target.dynamic_tag = str(path.relative_to(self._tags_dir))
        except ReferenceError:
            return {'CANCELLED'}
        if context.area is not None:
            context.area.tag_redraw()
        operators = context.window_manager.operators
        if operators and operators[-1].properties.as_pointer() == self._target.as_pointer():
            # On F9, writing to the parent RNA bypasses Blender's UI redo callback.
            if bpy.ops.ed.undo_redo.poll():
                bpy.ops.ed.undo_redo()
        return {'FINISHED'}


def _shot_frames(scene):
    return [scene.frame_start, *(marker.frame for marker in _cinematic_lighting_shot_markers(scene))]


def _scene_cameras(context):
    return [_camera_for_cinematic_lighting_shot(context, index)
            for index in range(len(_shot_frames(context.scene)))]


def _receivers(actor, scene):
    collection = bpy.data.collections.new(f'{actor.name} Lighting Receivers')
    scene_objects = set(scene.objects)
    receivers = {ob for ob in actor.children_recursive if ob.type == 'MESH' and ob in scene_objects}
    receivers.update(ob for ob in scene.objects if ob.type == 'MESH'
                     and any(mod.type == 'ARMATURE' and mod.object == actor for mod in ob.modifiers))
    for ob in receivers:
        collection.objects.link(ob)
    return collection


def _remove_preview(rig):
    if rig is None:
        return
    collection = rig.users_collection[0] if rig.users_collection else None
    if collection is None or not collection.get('foundry_authored_lighting'):
        return
    receivers = rig.get('foundry_lighting_receivers')
    lights = [ob for ob in collection.objects if ob.get('foundry_cinematic_rig') == rig]
    for ob in lights:
        light = ob.data if ob.type == 'LIGHT' else None
        action = ob.animation_data.action if ob.animation_data else None
        bpy.data.objects.remove(ob, do_unlink=True)
        if light is not None and not light.users:
            bpy.data.lights.remove(light)
        if action is not None and not action.users:
            bpy.data.actions.remove(action)
    bpy.data.objects.remove(rig, do_unlink=True)
    if not collection.objects and not collection.children:
        bpy.data.collections.remove(collection)
    if receivers is not None and not receivers.users:
        bpy.data.collections.remove(receivers)


def _halo2_preview_lights(scene, rig, p):
    basis = import_transform.rotation_matrix().to_3x3()
    anchor = scene.nwo.cinematic_anchor
    if anchor is not None:
        basis = anchor.matrix_world.to_quaternion().to_matrix() @ basis
    lights = []
    for name in ('primary', 'secondary'):
        rgb = scaled_color(p, name)
        energy = max(rgb)
        if not energy:
            continue
        light = bpy.data.lights.new(f'{rig.name} {name.title()}', 'SUN')
        light.energy = energy
        light.color = tuple(c / energy for c in rgb)
        light.use_shadow = False
        # light.use_shadow = name == 'primary'
        light.specular_factor = 1. if name == 'primary' else 0.
        ob = bpy.data.objects.new(light.name, light)
        direction = basis @ Vector(halo2_source_direction(p[f'{name}_yaw'], p[f'{name}_angle']))
        ob.rotation_euler = direction.to_track_quat('Z', 'Y').to_euler()
        lights.append(ob)
    return lights


def _create_preview(context, actor, shot, marker_name, persist, p, game, source_data=''):
    scene = context.scene
    camera = _camera_for_cinematic_lighting_shot(context, shot - 1)
    marker = next((ob for ob in actor.children_recursive if ob.type == 'EMPTY'
                   and marker_name and (ob.name == marker_name or ob.nwo.marker_model_group == marker_name)), None)
    lighting = CinLighting(marker_name, persist, shot - 1)
    source_game = 'reach' if game == 'halo1' else game
    if source_data:
        source = CinematicLightingSource.from_json(source_data)
        params = update_native_parameters(source, p)
        dynamics = [dynamic_profile(row) for row in params.get('dynamic lights', ())]
    else:
        params = {'ambient_rgb': scaled_color(p, 'ambient')} if game == 'halo2' else native_parameters(source_game, p)
        dynamics = [p] if p['dynamic_tag'] else []
    lighting.source = CinematicLightingSource(source_game, '', params)
    collection = bpy.data.collections.new(f'{actor.name} Lighting - Shot {shot}')
    collection['foundry_authored_lighting'] = True
    scene.collection.children.link(collection)
    rig = None
    try:
        cameras = ()
        if persist and any(probe.get('Is Camera-space') in ('On', 1)
                           for probe in params.get('Authored Light Probe', ())):
            cameras = tuple(dict.fromkeys(cam for cam in _scene_cameras(context)[shot - 1:] if cam is not None))
        rig, lights = lighting.create_preview(actor, marker, camera, collection, cameras)
        if game == 'halo2':
            lights.extend(_halo2_preview_lights(scene, rig, p))
        receivers = _receivers(actor, scene)
        rig['foundry_lighting_receivers'] = receivers

        def link(light):
            collection.objects.link(light)
            light.nwo.is_cinematic_light = True
            light.nwo.export_this = False
            light['foundry_cinematic_rig'] = rig
            light['foundry_authored_lighting'] = True
            light.light_linking.receiver_collection = receivers

        for light in lights:
            link(light)
        placements = []
        if dynamics and marker is None and actor.nwo.cinematic_object:
            from ...tags.object_blender import ObjectTag
            with read_only_tags(), ObjectTag(path=actor.nwo.cinematic_object) as obj:
                offset = obj.value(obj.object_struct(), 'bounding offset')
                actor['foundry_cinematic_bounding_offset'] = tuple(offset.to_array())
        for settings in dynamics:
            path = settings['dynamic_tag']
            if not path or not Path(utils.get_tags_path(), path).is_file():
                continue
            dynamic = DynamicLight()
            dynamic.light_tag = path
            dynamic.follow_object = settings['dynamic_follow']
            dynamic.use_marker = settings['dynamic_at_marker']
            dynamic.compute_matrix(settings['dynamic_yaw'], settings['dynamic_angle'], settings['dynamic_distance'])
            with read_only_tags():
                light = dynamic.to_blender(actor, marker, f'{rig.name} Dynamic', camera)
            link(light)
            placements.append((dynamic, light, actor, marker, camera))
        if placements:
            place_cinematic_dynamic_lights(context, {(scene, _shot_frames(scene)[shot - 1]): placements})
        return rig
    except Exception:
        if rig is not None:
            _remove_preview(rig)
        else:
            bpy.data.collections.remove(collection)
        raise


def refresh_actor_lighting(context, actor):
    scene = context.scene
    imported = {row.preview_rig for row in actor.nwo.cinematic_lighting_templates
                if row.preview_rig is not None and row.preview_rig.name in scene.objects}
    collections = {collection for rig in imported for collection in rig.users_collection}
    for collection in collections:
        saved = collection.get('foundry_lighting_visibility')
        if actor.nwo.cinematic_lighting == 'AUTHORED':
            if saved is None and all(ob in imported or ob.get('foundry_cinematic_rig') in imported
                                     or ob.get('foundry_cinematic_actor') == actor for ob in collection.objects):
                collection['foundry_lighting_visibility'] = (collection.hide_viewport, collection.hide_render)
                collection.hide_viewport = collection.hide_render = True
        elif saved is not None:
            collection.hide_viewport, collection.hide_render = map(bool, saved)
            del collection['foundry_lighting_visibility']
    frames = _shot_frames(scene)
    rows = [row for row in actor.nwo.cinematic_authored_lighting if row.scene == scene]
    choices = [active_assignment(actor, scene, shot) for shot in range(1, len(frames) + 1)]
    shot_cameras = None
    for assignment in rows:
        rig = assignment.preview_rig
        if rig is None or not rig.users_collection:
            continue
        if assignment.source_data and actor.nwo.cinematic_lighting == 'AUTHORED':
            stop = min((row.shot for row in rows if row.shot > assignment.shot
                        and row.marker == assignment.marker), default=len(frames) + 1)
            visible = [shot == assignment.shot or assignment.persist and assignment.shot < shot < stop
                       for shot in range(1, len(frames) + 1)]
        else:
            visible = [assignment == selected for selected in choices]
        for light in rig.users_collection[0].objects:
            if light.get('foundry_cinematic_rig') != rig:
                continue
            action = light.animation_data.action if light.animation_data else None
            if action is not None:
                light.animation_data_clear()
                if not action.users:
                    bpy.data.actions.remove(action)
            camera = light.get('foundry_cinematic_camera')
            if camera is not None and shot_cameras is None:
                shot_cameras = _scene_cameras(context)
            for index, (frame, show) in enumerate(zip(frames, visible, strict=True)):
                visible_in_camera = camera is None or shot_cameras[index] == camera
                light.hide_viewport = light.hide_render = not (show and visible_in_camera)
                light.keyframe_insert('hide_viewport', frame=frame)
                light.keyframe_insert('hide_render', frame=frame)
    scene.frame_set(scene.frame_current, subframe=scene.frame_subframe)


def restore_actor_lighting(context, actor, profiles, game):
    for profile in profiles:
        shot, persist, marker = (profile[key] for key in ('shot', 'persist', 'marker'))
        settings = {**DEFAULT_PROFILE, **profile['settings']}
        row = actor.nwo.cinematic_authored_lighting.add()
        row.scene, row.shot, row.persist, row.marker = context.scene, shot, persist, marker
        row.settings = json.dumps(settings)
        if 1 <= shot <= len(_shot_frames(context.scene)):
            row.preview_rig = _create_preview(context, actor, shot, marker, persist, settings, game)
    actor.nwo.cinematic_lighting = 'AUTHORED'


class NWO_OT_ActorCinematicLighting(bpy.types.Operator):
    bl_idname = 'nwo.actor_cinematic_lighting'
    bl_label = 'Cinematic Lighting'
    bl_description = 'Edit the actor lighting for this shot and build its Blender preview'
    bl_options = {'REGISTER', 'UNDO'}

    shot: bpy.props.IntProperty(default=0, options={'HIDDEN', 'SKIP_SAVE'})
    assignment_index: bpy.props.IntProperty(default=-1, options={'HIDDEN', 'SKIP_SAVE'})
    remove: bpy.props.BoolProperty(default=False, options={'HIDDEN', 'SKIP_SAVE'})
    persist: bpy.props.BoolProperty(name='Persist Across Shots', default=True)
    marker: bpy.props.StringProperty(name='Lighting Marker', search=_marker_matches,
        description='Render model marker that anchors the lighting. Leave blank to use the actor origin')

    primary_yaw: bpy.props.FloatProperty(name='Direction')
    primary_angle: bpy.props.FloatProperty(name='Front–Back')
    primary_color: bpy.props.FloatVectorProperty(name='Colour', subtype='COLOR_GAMMA', size=3, min=0., max=1.)
    primary_scale: bpy.props.FloatProperty(name='Scale', min=0., soft_max=4.)
    secondary_yaw: bpy.props.FloatProperty(name='Direction')
    secondary_angle: bpy.props.FloatProperty(name='Front–Back')
    secondary_color: bpy.props.FloatVectorProperty(name='Colour', subtype='COLOR_GAMMA', size=3, min=0., max=1.)
    secondary_scale: bpy.props.FloatProperty(name='Scale', min=0., soft_max=4.)
    ambient_color: bpy.props.FloatVectorProperty(name='Colour', subtype='COLOR_GAMMA', size=3, min=0., max=1.)
    ambient_scale: bpy.props.FloatProperty(name='Scale', min=0., soft_max=4.)
    bandwidth: bpy.props.FloatProperty(name='Bandwidth', min=0., soft_max=1.)
    vmf_scale: bpy.props.FloatProperty(name='VMF Light Scale', min=0., soft_max=4.)
    analytical_scale: bpy.props.FloatProperty(name='Analytical Light Scale', min=0., soft_max=4.)
    sampled_vmf: bpy.props.FloatProperty(name='Sampled VMF Weight', min=0., soft_max=1.)
    sampled_analytical: bpy.props.FloatProperty(name='Sampled Analytical Weight', min=0., soft_max=1.)
    dynamic_tag: bpy.props.StringProperty(name='Light Tag', search=_light_tag_matches,
        description='Search the project for a .light tag')
    dynamic_yaw: bpy.props.FloatProperty(name='Direction')
    dynamic_angle: bpy.props.FloatProperty(name='Front–Back')
    dynamic_distance: bpy.props.FloatProperty(name='Distance (World Units)')
    dynamic_follow: bpy.props.BoolProperty(name='Follow Actor')
    dynamic_at_marker: bpy.props.BoolProperty(name='Position at Marker')

    @classmethod
    def poll(cls, context):
        settings = utils.get_scene_props()
        return bool(context.object and context.object.type == 'ARMATURE'
                    and settings.asset_type == 'cinematic' and utils.get_game(settings.scene_project) != 'halo1')

    def _assignment(self, context):
        rows = context.object.nwo.cinematic_authored_lighting
        if self.assignment_index >= 0:
            if self.assignment_index < len(rows):
                row = rows[self.assignment_index]
                if row.scene == context.scene and row.shot == self.shot:
                    return row
            return None
        return next((row for row in rows if row.scene == context.scene and row.shot == self.shot), None)

    def invoke(self, context, event):
        self.shot = self.shot or _current_cinematic_lighting_shot_index(context.scene) + 1
        if self.assignment_index < 0:
            choices = [(index, row.marker) for index, row in enumerate(context.object.nwo.cinematic_authored_lighting)
                       if row.scene == context.scene and row.shot == self.shot]
            if len(choices) > 1:
                shot, remove, operator_id = self.shot, self.remove, self.bl_idname

                def draw_choices(menu, _context):
                    menu.layout.operator_context = 'INVOKE_DEFAULT'
                    for index, marker in choices:
                        item = menu.layout.operator(operator_id, text=marker or 'Actor Origin')
                        item.shot, item.assignment_index, item.remove = shot, index, remove

                action = 'Remove' if remove else 'Edit'
                context.window_manager.popup_menu(draw_choices, title=f'{action} Shot {shot} Lighting')
                return {'CANCELLED'}
        if self.remove:
            return self.execute(context)
        game = utils.get_game()
        profile = dict(DEFAULT_PROFILE)
        if game == 'halo2':
            profile.update(primary_angle=-30., secondary_angle=-12.)
        assignment = self._assignment(context)
        baseline = assignment if assignment is not None else active_assignment(context.object, context.scene, self.shot)
        if baseline is not None:
            profile.update(json.loads(baseline.settings))
        self.persist = baseline.persist if baseline is not None else True
        self.marker = baseline.marker if baseline is not None else context.object.nwo.cinematic_lighting_marker
        for key, value in profile.items():
            setattr(self, key, value)
        return context.window_manager.invoke_props_dialog(self, width=465, confirm_text='Apply')

    def _profile(self):
        return {key: tuple(getattr(self, key)) if isinstance(value, tuple) else getattr(self, key)
                for key, value in DEFAULT_PROFILE.items()}

    def draw(self, context):
        if self.remove:
            return
        game = utils.get_game()
        layout = self.layout
        layout.use_property_split = True
        layout.label(text=f'{context.object.name} · Shot {self.shot}')
        top = layout.split(factor=.75)
        settings = top.column(align=True)
        settings.prop(self, 'persist')
        if game != 'halo2':
            settings.prop(self, 'marker', icon='VIEWZOOM')
        preview = top.box().row()
        preview.alignment = 'CENTER'
        preview.template_icon(icon_value=_sphere_icon(game, self._profile()), scale=4.5)
        if game == 'halo1':
            layout.label(text='Blender preview only', icon='INFO')
        if game == 'halo2':
            layout.label(text='Enabled actors share one setup per shot', icon='INFO')
        direct = 'Directional' if game == 'reach' else 'Primary'
        fill = 'Analytical' if game == 'reach' else 'Secondary'
        for name, title in (('primary', direct), ('secondary', fill), ('ambient', 'Ambient')):
            box = layout.box()
            box.label(text=title, icon='LIGHT_SUN' if name != 'ambient' else 'WORLD')
            if name != 'ambient':
                box.prop(self, f'{name}_yaw', text='Yaw' if game == 'halo2' else 'Direction')
                box.prop(self, f'{name}_angle', text='Pitch' if game == 'halo2' else 'Front–Back Angle')
            box.prop(self, f'{name}_color')
            box.prop(self, f'{name}_scale')
            if name == 'primary' and game != 'halo2':
                box.prop(self, 'bandwidth', slider=True)
        if game == 'reach':
            box = layout.box()
            box.label(text='VMF and Analytical Lighting', icon='SHADING_RENDERED')
            for key in ('sampled_vmf', 'sampled_analytical', 'vmf_scale', 'analytical_scale'):
                box.prop(self, key)
        if game in NATIVE_GAMES:
            box = layout.box()
            box.label(text='Dynamic Light', icon='LIGHT_POINT')
            row = box.row(align=True)
            row.prop(self, 'dynamic_tag', icon='VIEWZOOM')
            button = row.row(align=True)
            button.operator_context = 'INVOKE_DEFAULT'
            button.context_pointer_set('foundry_cinematic_lighting', self.properties)
            button.operator('nwo.actor_cinematic_light_browse', text='', icon='FILE_FOLDER')
            if self.dynamic_tag:
                for key in ('dynamic_yaw', 'dynamic_angle', 'dynamic_distance', 'dynamic_follow', 'dynamic_at_marker'):
                    box.prop(self, key)

    def execute(self, context):
        actor, scene = context.object, context.scene
        self.shot = self.shot or _current_cinematic_lighting_shot_index(scene) + 1
        assignments = actor.nwo.cinematic_authored_lighting
        assignment = self._assignment(context)
        if self.assignment_index >= 0 and assignment is None:
            self.report({'WARNING'}, 'The lighting assignment has changed')
            return {'CANCELLED'}
        if self.remove:
            if assignment is None:
                return {'CANCELLED'}
            _remove_preview(assignment.preview_rig)
            index = next(i for i, row in enumerate(assignments) if row == assignment)
            assignments.remove(index)
            if not assignments:
                actor.nwo.cinematic_lighting = 'TEMPLATE' if actor.nwo.cinematic_lighting_templates else 'NONE'
                return {'FINISHED'}
        else:
            if not 1 <= self.shot <= len(_shot_frames(scene)):
                self.report({'ERROR'}, 'Choose an existing shot')
                return {'CANCELLED'}
            game = utils.get_game()
            profile = self._profile()
            profile['dynamic_tag'] = (utils.clean_tag_path(profile['dynamic_tag'], 'light')
                                      if game in NATIVE_GAMES else '')
            baseline = assignment if assignment is not None else active_assignment(actor, scene, self.shot)
            previous_path = json.loads(baseline.settings).get('dynamic_tag', '') if baseline is not None else ''
            source_data = baseline.source_data if baseline is not None else ''
            if (profile['dynamic_tag'] and profile['dynamic_tag'] != previous_path
                    and not Path(utils.get_tags_path(), profile['dynamic_tag']).is_file()):
                self.report({'ERROR'}, f"Missing light tag {profile['dynamic_tag']}")
                return {'CANCELLED'}
            try:
                rig = _create_preview(context, actor, self.shot, self.marker, self.persist, profile, game, source_data)
            except (ValueError, TypeError, OSError, RuntimeError) as exc:
                self.report({'ERROR'}, f'Could not build lighting preview: {exc}')
                return {'CANCELLED'}
            if assignment is None:
                assignment = assignments.add()
            else:
                _remove_preview(assignment.preview_rig)
            assignment.scene, assignment.shot, assignment.persist = scene, self.shot, self.persist
            assignment.marker, assignment.settings = self.marker, json.dumps(profile)
            assignment.source_data, assignment.preview_rig = source_data, rig
            if actor.nwo.cinematic_lighting != 'AUTHORED':
                actor.nwo.cinematic_lighting = 'AUTHORED'
                return {'FINISHED'}
        refresh_actor_lighting(context, actor)
        return {'FINISHED'}


def draw_actor_lighting(layout, actor, scene):
    shot = _current_cinematic_lighting_shot_index(scene) + 1
    layout.label(text=f'Current Shot {shot}')
    assignment = active_assignment(actor, scene, shot)
    if assignment is not None:
        if assignment.persist:
            layout.label(text=f'Lighting persists from Shot {assignment.shot}')
        else:
            layout.label(text='Lighting applies to this shot only')

    row = layout.row(align=True)
    row.operator('nwo.actor_cinematic_lighting', text='Edit Cinematic Lighting', icon='LIGHT_SUN').shot = 0
    if any(setup.scene == scene and setup.shot == shot for setup in actor.nwo.cinematic_authored_lighting):
        remove = row.operator('nwo.actor_cinematic_lighting', text='', icon='X')
        remove.shot, remove.remove = 0, True
