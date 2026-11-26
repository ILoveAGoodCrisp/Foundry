from math import copysign, prod

import bpy
from bpy.props import FloatProperty, FloatVectorProperty
from mathutils import Euler, Matrix, Quaternion, Vector

from ... import marker_axis, utils
from ...coordinate_system import CoordinateSystem, axis_rotation, placement_matrix


def _object_rotations(obj):
    mode = obj.rotation_mode
    if mode == 'QUATERNION':
        return obj.delta_rotation_quaternion.normalized(), obj.rotation_quaternion.normalized()
    if mode == 'AXIS_ANGLE':
        angle, x, y, z = obj.rotation_axis_angle
        return Quaternion(), Quaternion((x, y, z), angle)
    return obj.delta_rotation_euler.to_quaternion(), obj.rotation_euler.to_quaternion()


def _bounds_size(obj):
    corners = tuple(obj.bound_box)
    return Vector(tuple(max(c[i] for c in corners) - min(c[i] for c in corners) for i in range(3)))


class _ObjectPlacement:
    def __init__(self, obj):
        self.object = obj
        self.evaluated = obj.evaluated_get(bpy.context.evaluated_depsgraph_get())
        self.convention = CoordinateSystem.from_scene(utils.get_scene_props())
        marker = obj.type == 'EMPTY' and marker_axis.uses_scene_axes(
            obj, utils.get_game(use_external=False))
        angle = self.convention.to_halo_rotation
        self.matrix = placement_matrix(self.evaluated.matrix_world, self.convention.to_world_scale,
                                       angle, marker=marker)
        self.swap_xy = marker and axis_rotation(angle)[0][0] == 0

    def local_axes(self, values):
        x, y, z = values
        return Vector((y, x, z) if self.swap_xy else (x, y, z))

    def parent_basis(self):
        if self.evaluated.parent is None:
            return Matrix.Identity(3)
        return self.evaluated.convert_space(matrix=Matrix.Identity(4), from_space='LOCAL',
                                            to_space='WORLD').to_3x3()

    def scale_signs(self):
        obj = self.evaluated
        signs = Vector(tuple(copysign(1, s * d) for s, d in zip(obj.scale, obj.delta_scale)))
        handedness = prod(signs)
        determinant = self.matrix.determinant()
        if determinant == 0:
            determinant = self.parent_basis().determinant() * handedness
        # Assign an inherited reflection to the object's local X axis.
        if determinant * handedness < 0:
            signs.x = -signs.x
        return self.local_axes(signs)

    def rotation(self):
        basis = self.matrix.to_3x3()
        for i, sign in enumerate(self.scale_signs()):
            basis.col[i] *= sign
        return basis.to_quaternion()

    def scale(self):
        return Vector(tuple(axis.length * sign for axis, sign in zip(self.matrix.to_3x3().col,
                                                                    self.scale_signs())))

    def set_location(self, value):
        inverse = self.parent_basis().inverted(None)
        if inverse is not None:
            offset = self.convention.position(Vector(value) - self.matrix.translation, world_units=True)
            self.object.location += inverse @ offset

    def set_rotation(self, value):
        obj = self.object
        parent = self.parent_basis()
        inverse = parent.inverted(None)
        if inverse is None:
            return
        turn = value.normalized() @ self.rotation().inverted()
        axes = axis_rotation(self.convention.from_halo_rotation).to_3x3()
        world_turn = axes @ turn.to_matrix() @ axes.transposed()
        delta, base = _object_rotations(self.evaluated)
        # Apply the world-space turn in the object's parent space.
        rotated = (inverse @ world_turn @ parent @ (delta @ base).to_matrix()).to_quaternion()
        rotation = delta.inverted() @ rotated
        if obj.rotation_mode == 'QUATERNION':
            rotation.make_compatible(obj.rotation_quaternion)
            obj.rotation_quaternion = rotation
        elif obj.rotation_mode == 'AXIS_ANGLE':
            axis, angle = rotation.to_axis_angle()
            obj.rotation_axis_angle = (angle, *axis)
        else:
            obj.rotation_euler = rotation.to_euler(obj.rotation_mode, obj.rotation_euler)

    def scale_factors(self, current):
        """World scale per unit of authored scale, in the object's local axis order."""
        obj = self.evaluated
        factors = current.copy()
        for i, scale in enumerate(obj.scale):
            if scale != 0:
                factors[i] /= scale
            else:
                # Recover a collapsed axis from the rotation and parent basis.
                parent = self.parent_basis()
                delta, base = _object_rotations(obj)
                axis = (parent @ (delta @ base).to_matrix()).col[i]
                sign = -1 if i == 0 and parent.determinant() < 0 else 1
                factors[i] = axis.length * obj.delta_scale[i] * sign
        return factors

    def set_scale(self, value):
        current = self.local_axes(self.scale())
        updated = self.object.scale.copy()
        for i, (target, factor) in enumerate(zip(self.local_axes(value), self.scale_factors(current))):
            if factor != 0 and target != current[i]:
                updated[i] = target / factor
        self.object.scale = updated

    def dimensions(self):
        return self.local_axes(self.evaluated.dimensions) * self.convention.to_world_scale

    def set_dimensions(self, value):
        current = self.evaluated.dimensions * self.convention.to_world_scale
        factors = self.scale_factors(self.local_axes(self.scale()))
        updated = self.object.scale.copy()
        for i, (target, factor, extent) in enumerate(zip(self.local_axes(value), factors,
                                                        _bounds_size(self.evaluated))):
            size_per_scale = abs(factor) * extent * self.convention.to_world_scale
            if size_per_scale != 0 and target != current[i]:
                updated[i] = copysign(target / size_per_scale, updated[i])
        self.object.scale = updated


class NWO_HaloTransformProperties(bpy.types.PropertyGroup):
    def _placement(self):
        return _ObjectPlacement(self.id_data)

    def _get_euler(self):
        return tuple(self._placement().rotation().to_euler(self.id_data.rotation_mode))

    def _set_euler(self, value):
        self._placement().set_rotation(Euler(value, self.id_data.rotation_mode).to_quaternion())

    def _set_quaternion(self, value):
        if any(value):
            self._placement().set_rotation(Quaternion(value))

    def _set_angle(self, value):
        placement = self._placement()
        placement.set_rotation(Quaternion(placement.rotation().axis, value))

    def _set_axis(self, value):
        if any(value):
            placement = self._placement()
            placement.set_rotation(Quaternion(value, placement.rotation().angle))

    location: FloatVectorProperty(
        name='Location', description='Halo world position in world units',
        options=set(), precision=6,
        get=lambda self: tuple(self._placement().matrix.translation),
        set=lambda self, value: self._placement().set_location(value))
    rotation_euler: FloatVectorProperty(
        name='Rotation', options=set(), subtype='EULER', precision=3,
        get=_get_euler, set=_set_euler)
    rotation_quaternion: FloatVectorProperty(
        name='Rotation', options=set(), subtype='QUATERNION', size=4, precision=6,
        get=lambda self: tuple(self._placement().rotation()), set=_set_quaternion)
    rotation_angle: FloatProperty(
        name='Angle', options=set(), subtype='ANGLE', precision=3,
        get=lambda self: self._placement().rotation().angle, set=_set_angle)
    rotation_axis: FloatVectorProperty(
        name='Axis', options=set(), precision=6,
        get=lambda self: tuple(self._placement().rotation().axis), set=_set_axis)
    scale: FloatVectorProperty(
        name='Scale', description='Object scale in Halo coordinates', options=set(), precision=6,
        get=lambda self: tuple(self._placement().scale()),
        set=lambda self, value: self._placement().set_scale(value))
    dimensions: FloatVectorProperty(
        name='Dimensions', description='Object dimensions in world units', options=set(), min=0, precision=6,
        get=lambda self: tuple(self._placement().dimensions()),
        set=lambda self, value: self._placement().set_dimensions(value))


def _draw_vector(layout, props, name, *, axes='XYZ', indices=(0, 1, 2), enabled=None):
    for axis, i in zip(axes, indices):
        row = layout.row(align=True)
        if enabled is not None:
            row.enabled = bool(enabled[i])
        row.prop(props, name, index=i, text=axis)


class NWO_PT_HaloTransform(bpy.types.Panel):
    bl_label = 'Halo Transform'
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'Item'
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        return context.active_object is not None

    def draw(self, context):
        obj = context.active_object
        props = obj.nwo_halo_transform
        layout = self.layout
        layout.enabled = obj.is_editable

        layout.label(text='Location (WU)')
        _draw_vector(layout.column(align=True), props, 'location')

        mode = obj.rotation_mode
        rotation_modes = obj.bl_rna.properties['rotation_mode'].enum_items
        mode_name = 'IJKW Quaternion' if mode == 'QUATERNION' else rotation_modes[mode].name
        layout.label(text=f'Rotation ({mode_name})')
        column = layout.column(align=True)
        if mode == 'QUATERNION':
            _draw_vector(column, props, 'rotation_quaternion', axes='IJKW', indices=(1, 2, 3, 0))
        elif mode == 'AXIS_ANGLE':
            column.prop(props, 'rotation_angle')
            _draw_vector(column, props, 'rotation_axis')
        else:
            _draw_vector(column, props, 'rotation_euler')

        layout.label(text='Scale')
        _draw_vector(layout.column(align=True), props, 'scale')

        layout.label(text='Dimensions (WU)')
        placement = _ObjectPlacement(obj)
        bounds = placement.local_axes(_bounds_size(placement.evaluated))
        _draw_vector(layout.column(align=True), props, 'dimensions', enabled=bounds)
