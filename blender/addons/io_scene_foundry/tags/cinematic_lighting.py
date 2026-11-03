import math
import json

from mathutils import Matrix, Vector

from .light import LightTag
from .. import utils
from .blender import BlenderTag
from .lighting import CinematicLightingDocument
from .cinematic_sh import fit_probe
from .cinematic_lighting_source import probe_metadata
from .cinematic_dynamic import source_direction as dynamic_source_direction, orbit_parameters
from .. import import_transform
import bpy

def _cinematic_light_source_vector(direction_angle: float, front_back_angle: float) -> Vector:
    yaw = math.radians(direction_angle)
    pitch = math.radians(front_back_angle)
    return Vector((math.cos(pitch) * math.cos(yaw), math.cos(pitch) * math.sin(yaw), math.sin(pitch))).normalized()

def _tag_path_to_string(tag_path) -> str:
    return getattr(tag_path, "RelativePathWithExtension", str(tag_path))

def _root_bone_matrix(armature: bpy.types.Object) -> Matrix:
    if armature is None:
        return Matrix.Identity(4)
    if len(armature.pose.bones) == 0:
        return armature.matrix_world.copy()
    return armature.matrix_world @ armature.pose.bones[0].matrix

def _set_armature_root_parent(ob: bpy.types.Object, armature: bpy.types.Object, matrix: Matrix):
    matrix = import_transform.transform_matrix(matrix, rotate=False)
    ob.parent = armature
    if len(armature.pose.bones) > 0:
        bone = armature.pose.bones[0]
        ob.parent_type = 'BONE'
        ob.parent_bone = bone.name
        ob.matrix_world = armature.matrix_world @ bone.matrix @ matrix
    else:
        ob.matrix_world = armature.matrix_world @ matrix

def _set_object_parent(ob: bpy.types.Object, parent: bpy.types.Object, matrix: Matrix):
    ob.parent = parent
    ob.matrix_parent_inverse = Matrix.Identity(4)
    ob.matrix_local = import_transform.transform_matrix(matrix, rotate=False)

def place_cinematic_dynamic_lights(context, placements):
    """Initialize all dynamic lights from evaluated shot-start poses and cameras.

    Even following lights need this sample: Halo creates them in camera space,
    then stores a node-relative transform so subsequent movement follows the actor.
    """
    if not placements:
        return
    original_scene = context.window.scene
    try:
        for (scene, frame), lights in placements.items():
            context.window.scene = scene
            original_frame, original_subframe = scene.frame_current, scene.frame_subframe
            try:
                scene.frame_set(frame)
                depsgraph = context.evaluated_depsgraph_get()
                for light, ob, armature, marker, camera in lights:
                    light.place(ob,
                        armature.evaluated_get(depsgraph) if armature is not None else None,
                        marker.evaluated_get(depsgraph) if marker is not None else None,
                        camera.evaluated_get(depsgraph) if camera is not None else None)
            finally:
                scene.frame_set(original_frame, subframe=original_subframe)
    finally:
        context.window.scene = original_scene

class CinematicLight:
    def __init__(self):
        self.matrix: Matrix = None
        self.intensity = 0.0
        self.color = 0.0, 0.0, 0.0
        self.valid_color = False
        self.valid_intensity = False
        self.direction_angle = 0.0
        self.front_back_angle = 0.0
        self.distance = 0.0
        
    def compute_matrix(self, direction_angle: float, front_back_angle: float, distance: float=0.0):
        self.direction_angle = direction_angle
        self.front_back_angle = front_back_angle
        self.distance = distance
        source_direction = _cinematic_light_source_vector(direction_angle, front_back_angle)
        position = source_direction * distance * 100
        rot = source_direction.to_track_quat('Z', 'Y').to_matrix().to_4x4()
        self.matrix = Matrix.Translation(position) @ rot
        
    def set_color(self, color_data):
        self.color = [utils.srgb_to_linear(n) for n in color_data]
        self.valid_color = any(n > 0.0 for n in self.color)
        
    def set_intensity(self, intensity_data):
        self.intensity = intensity_data
        self.valid_intensity = self.intensity > 0.0
        
    def _set_metadata(self, ob: bpy.types.Object, light_type: str):
        ob.nwo.is_cinematic_light = True

    def to_blender(self, armature: bpy.types.Object, marker: bpy.types.Object, light_name: str):
        data = bpy.data.lights.new(light_name, 'SUN')
        data.energy = self.intensity
        data.color = self.color
        data.use_shadow = False
        ob = bpy.data.objects.new(data.name, data)
        if marker is not None:
            _set_object_parent(ob, marker, self.matrix)
        else:
            _set_armature_root_parent(ob, armature, self.matrix)
        self._set_metadata(ob, "vmf")
        
        return ob
        
class DynamicLight(CinematicLight):
    def __init__(self):
        super().__init__()
        self.follow_object = False
        self.use_marker = False
        self.light_tag = ""
        self.source_tag = ""
        self.source_index = 0
        
    def compute_matrix(self, direction_angle, front_back_angle, distance=0.):
        self.direction_angle, self.front_back_angle, self.distance = direction_angle, front_back_angle, distance
        source = Vector(dynamic_source_direction(direction_angle, front_back_angle))
        self.matrix = self._lamp_matrix(-source, Vector((0, 0, 1)), source * distance * 100)

    @staticmethod
    def _lamp_matrix(forward, up, position):
        forward = forward.normalized()
        left = up.cross(forward)
        if left.length_squared < 1e-10:
            # At a camera-up pole roll is undefined; keep a stable orthogonal axis.
            left = forward.orthogonal()
        left.normalize()
        up = forward.cross(left).normalized()
        matrix = Matrix((-left, up, -forward)).transposed().to_4x4()
        matrix.translation = position
        return matrix

    @staticmethod
    def _camera_frame(camera):
        # Camera local X/Y/-Z are right/up/forward; Halo uses forward/left/up.
        basis = Matrix(((0, -1, 0), (0, 0, 1), (-1, 0, 0)))
        if camera is None:
            return import_transform.rotation_matrix().to_3x3()
        return camera.matrix_world.to_quaternion().to_matrix() @ basis

    def to_blender(self, armature: bpy.types.Object, marker: bpy.types.Object, light_name: str, camera=None):
        with LightTag(path=self.light_tag) as light:
            data = light.to_blender()
            
        ob = bpy.data.objects.new(light_name, data)
        if utils.is_corinth():
            from ..rendering.corinth_lighting import configure_object
            configure_object(ob)
        self.place(ob, armature, marker, camera)
        self._set_metadata(ob, "dynamic")
        ob['foundry_cinematic_light_tag'] = _tag_path_to_string(self.light_tag)
        ob['foundry_cinematic_dynamic_version'] = 1
        ob['foundry_cinematic_follow_object'] = self.follow_object
        ob['foundry_cinematic_position_at_marker'] = self.use_marker
        ob['foundry_cinematic_source_tag'] = self.source_tag
        ob['foundry_cinematic_source_index'] = self.source_index
        if armature is not None:
            ob['foundry_cinematic_actor'] = armature.original
        if marker is not None:
            ob['foundry_cinematic_marker_object'] = marker.original
        if camera is not None:
            ob['foundry_cinematic_camera'] = camera.original
        
        return ob

    def place(self, ob, armature, marker, camera=None):
        # The marker supplies the orbit centre regardless of the flag. With no
        # marker Halo uses its bounding-sphere centre: node zero transforms the
        # object's authored bounding offset. Only the origin uses this node;
        # the orbit orientation still comes from the initial camera frame.
        if marker is not None:
            origin = marker.matrix_world.translation
        elif armature is not None:
            offset = armature.get('foundry_cinematic_bounding_offset', (0., 0., 0.))
            origin = _root_bone_matrix(armature) @ import_transform.position(offset, rotate=False)
        else:
            origin = Vector((0, 0, 0))
        frame = self._camera_frame(camera)
        at_marker = self.use_marker and marker is not None
        if at_marker:
            # Imported marker axes include the scene-forward basis on the right.
            axes = (marker.matrix_world @ import_transform.rotation_matrix()).to_quaternion().to_matrix()
            matrix = self._lamp_matrix(axes.col[0], axes.col[2], origin)
        else:
            source = frame @ Vector(dynamic_source_direction(self.direction_angle, self.front_back_angle))
            matrix = self._lamp_matrix(-source, frame.col[2], origin + source * import_transform.distance(self.distance))
        ob.parent = None
        ob.matrix_parent_inverse = Matrix.Identity(4)
        if self.follow_object and armature is not None:
            # Halo attaches to the marker's node (or node zero), preserving the
            # initialized world transform. Bone parenting includes a tail offset.
            parent = armature.original
            bone_name = marker.parent_bone if marker is not None and marker.parent_type == 'BONE' else ''
            bone = armature.pose.bones.get(bone_name) if bone_name else None
            if bone is None and len(armature.pose.bones):
                bone = armature.pose.bones[0]
            if bone is not None:
                ob.parent = parent
                ob.parent_type, ob.parent_bone = 'BONE', bone.name
                parent_world = armature.matrix_world @ bone.matrix @ Matrix.Translation((0, bone.length, 0))
            else:
                ob.parent, ob.parent_type = parent, 'OBJECT'
                parent_world = armature.matrix_world
            ob.matrix_parent_inverse = parent_world.inverted_safe()
        ob.matrix_basis = matrix
        # This snapshot makes the inverse independent of the current camera or
        # actor pose. Keep it on the lamp for later cinematic export work.
        ob['foundry_cinematic_orbit_origin'] = tuple(origin)
        ob['foundry_cinematic_camera_frame'] = [v for row in frame for v in row]
        ob['foundry_cinematic_orbit_parameters'] = (self.direction_angle, self.front_back_angle, self.distance)
        ob['foundry_cinematic_distance_unit'] = import_transform.distance(1.)
        ob['foundry_cinematic_at_marker'] = at_marker
        ob['foundry_cinematic_initial_matrix'] = [v for row in matrix for v in row]

    @staticmethod
    def parameters_from_blender(ob):
        """Recover tag orbit values in the saved initialization frame.

        This is a geometry roundtrip helper, not a general cinematic exporter.
        Halo cannot express arbitrary spot aim independently of its orbit.
        """
        original = tuple(ob['foundry_cinematic_orbit_parameters'])
        # Parenting uses an inverse of the initialization parent frame, so the
        # basis is always the lamp transform in that saved frame. matrix_world
        # can be stale for lights hidden by another shot, especially after load.
        matrix = ob.matrix_basis
        if ob['foundry_cinematic_at_marker'] or original[2] == 0:
            initial = ob['foundry_cinematic_initial_matrix']
            if max(abs(v - initial[i]) for i, v in enumerate(v for row in matrix for v in row)) > 1e-4:
                raise ValueError('Marker-positioned or zero-distance lighting requires its original transform')
            return original
        values = ob['foundry_cinematic_camera_frame']
        frame = Matrix([values[i:i+3] for i in range(0, 9, 3)])
        offset = matrix.translation - Vector(ob['foundry_cinematic_orbit_origin'])
        expected_forward = -offset.normalized() * math.copysign(1, original[2])
        expected = DynamicLight._lamp_matrix(expected_forward, frame.col[2], matrix.translation)
        rotation = matrix.to_quaternion().to_matrix()
        if max(abs(rotation[r][c] - expected[r][c]) for r in range(3) for c in range(3)) > 1e-4:
            raise ValueError('The light aim and roll must match its cinematic orbit and camera')
        return orbit_parameters(frame.inverted() @ offset / ob['foundry_cinematic_distance_unit'],
                                pole_direction=original[0], distance_sign=original[2])
    
class CinLighting:
    def __init__(self, marker, persist, shot_index):
        self.marker = marker
        self.persist = persist
        self.shot_index = shot_index
        self.vmf_lights: list[CinematicLight] = []
        self.light_probes: list[CinematicLight] = []
        self.dynamic_lights: list[DynamicLight] = []
        self.cortana_lights: list[CinematicLight] = []
        self.source = None

    def create_preview(self, armature, marker, camera, collection, cameras=(), *, import_sh=True):
        """Create ordinary, editable lamps; retain the source on a separate rig.

        The importer supplies actor light linking and shot visibility. Generated
        preview lamps are deliberately excluded from ordinary light export.
        """
        if self.source is None:
            return None, []
        # Finish numerical work before creating Blender data, so a malformed
        # probe cannot leave half an assignment in the scene.
        probes = [(probe, fit_probe(probe)) for probe in self.source.probes()] if import_sh else []
        analytical = self.source.analytical_lights()
        name = f'{armature.name}_lighting_shot_{self.shot_index + 1}'
        rig = bpy.data.objects.new(name, None)
        collection.objects.link(rig)
        rig.empty_display_type = 'PLAIN_AXES'
        rig.empty_display_size = 0.25
        rig.nwo.export_this = False
        rig['foundry_cinematic_source'] = self.source.to_json()
        rig['foundry_cinematic_actor'] = armature
        rig['foundry_cinematic_shot'] = self.shot_index + 1
        rig['foundry_cinematic_marker'] = self.marker
        rig['foundry_cinematic_persist'] = self.persist
        rig['foundry_cinematic_preview_version'] = 1
        rig['foundry_cinematic_preview_notes'] = '\n'.join(self.source.preview_notes())
        if marker is not None:
            _set_object_parent(rig, marker, Matrix.Identity(4))
        else:
            _set_armature_root_parent(rig, armature, Matrix.Identity(4))
        # Halo cameras use +X forward/+Z up; Blender cameras use -Z/+Y.
        camera_basis = Matrix(((0, -1, 0), (0, 0, 1), (-1, 0, 0)))
        lights = []

        def add_light(label, direction, rgb, space, diffuse_only, probe_index, light_index):
            energy = max(rgb)
            if energy <= 0:
                return
            data = bpy.data.lights.new(f'{name}_{label}', 'SUN')
            data.energy = energy
            data.color = tuple(c / energy for c in rgb)
            data.angle = 0.0
            data.use_shadow = False
            data.diffuse_factor = 1.0
            data.specular_factor = 0.0 if diffuse_only else 1.0
            data.transmission_factor = 0.0 if diffuse_only else 1.0
            data.volume_factor = 0.0
            if hasattr(data, 'cycles'):
                data.cycles.max_bounces = 0
            vector = Vector(direction)
            if space == 'CAMERA':
                vector = camera_basis @ vector
            # Persistent camera-space probes follow each shot's camera. Instances
            # share a light datablock so editing a source lamp updates every shot.
            parents = (cameras or (camera,)) if space == 'CAMERA' else (rig,)
            for parent in parents:
                ob = bpy.data.objects.new(data.name, data)
                ob.nwo.is_cinematic_light = True
                ob.nwo.export_this = False
                ob['foundry_cinematic_rig'] = rig
                ob['foundry_cinematic_probe'] = probe_index
                ob['foundry_cinematic_sample'] = light_index
                ob['foundry_cinematic_role'] = 'SH_DIFFUSE' if diffuse_only else 'ANALYTICAL'
                ob['foundry_cinematic_space'] = space
                ob.parent = parent
                if space == 'CAMERA':
                    ob['foundry_cinematic_camera'] = parent
                ob.matrix_parent_inverse = Matrix.Identity(4)
                ob.matrix_basis = vector.to_track_quat('Z', 'Y').to_matrix().to_4x4()
                lights.append(ob)

        for probe_index, (probe, fit) in enumerate(probes):
            for light_index, (direction, rgb) in enumerate(zip(fit.directions, fit.colors)):
                add_light(f'{probe.name}_{light_index + 1:02}', direction, rgb, probe.space,
                          True, probe_index, light_index)
        for i, (direction, rgb) in enumerate(analytical):
            add_light(f'Analytical_{i + 1}', direction, rgb, 'ACTOR', False, -1, i)
        rig['foundry_cinematic_fit'] = json.dumps(
            [probe_metadata(probe, fit) for probe, fit in probes], separators=(',', ':'))
        return rig, lights
    
class CinematicLightingTag(BlenderTag, CinematicLightingDocument):
    tag_ext = 'new_cinematic_lighting'

    def __init__(self, path='', *, tag_must_exist=False, **kwargs):
        super().__init__(path, tag_must_exist=tag_must_exist, **kwargs)

    def to_cinematic_lighting(self, marker, persist, shot_index) -> CinLighting:
        lighting = CinLighting(marker, persist, shot_index)
        lighting.template = self.tag_path.RelativePathWithExtension
        lighting.source = self.lighting_source()
        for record in self.dynamic_lights():
            light = DynamicLight()
            light.light_tag = record.reference
            light.source_tag = lighting.template
            light.source_index = record.source_index
            light.follow_object = record.follow_object
            light.use_marker = record.use_marker
            light.compute_matrix(record.direction, record.front_back, record.distance)
            lighting.dynamic_lights.append(light)
        return lighting
