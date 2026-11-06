"""Create editable decorator placement clouds without importing a scenario."""
from pathlib import Path

import bpy
import numpy as np
from mathutils import Matrix

from .. import import_transform, utils
from ..coordinate_system import CoordinateSystem
from ..tags.backend import read_only_tags
from ..tags.decorator_set import DecoratorSetTag
from .get_tag_list import tag_list_items


_type_items = {}
_no_types = [('NONE', 'No decorator types available', '')]
MAX_POINTS = 262_144


def decorator_types(path):
    """Keep enum strings alive and invalidate them when the tag changes."""
    full_path = Path(utils.get_tags_path(), path)
    try:
        stamp = full_path.stat().st_mtime_ns
    except OSError:
        return _no_types
    key = (str(full_path), utils.get_game(), stamp)
    if key not in _type_items:
        with read_only_tags(), DecoratorSetTag(path=path) as tag:
            _type_items[key] = [(str(item.decorator_type_index), item.decorator_type_name,
                                 f'Type index {item.decorator_type_index}', item.decorator_type_index)
                                for item in tag.get_decorator_types()] or _no_types
    return _type_items[key]


def placement_points(context, source, mode, density, seed, align):
    """Bake mesh transforms into points, never into the decorator instance scale."""
    if mode == 'EMPTY':
        return np.empty((0, 3)), np.empty((0, 3)), context.scene.cursor.location.copy()
    if source is None or source.type != 'MESH':
        raise ValueError('Choose a mesh to create decorator placements from')
    evaluated = source.evaluated_get(context.evaluated_depsgraph_get())
    mesh = evaluated.to_mesh()
    try:
        world = evaluated.matrix_world
        origin = world.translation.copy()
        vertices = np.array([world @ vertex.co for vertex in mesh.vertices], dtype=np.float64).reshape(-1, 3)
        if mode == 'VERTICES':
            if len(vertices) > MAX_POINTS:
                raise ValueError(f'Use a mesh with at most {MAX_POINTS:,} vertices')
            positions = vertices
            normal_matrix = world.to_3x3().inverted_safe().transposed()
            normals = np.array([normal_matrix @ vertex.normal for vertex in mesh.vertices]).reshape(-1, 3)
        else:
            mesh.calc_loop_triangles()
            triangles = np.array([triangle.vertices[:] for triangle in mesh.loop_triangles], dtype=np.int32).reshape(-1, 3)
            corners = vertices[triangles]
            cross = np.cross(corners[:, 1] - corners[:, 0], corners[:, 2] - corners[:, 0])
            areas = np.linalg.norm(cross, axis=1) * .5
            total = float(areas.sum())
            if total <= 0:
                raise ValueError('The source mesh has no surface area to scatter on')
            # Density is per square metre in either Foundry scene scale.
            metre = 1 / CoordinateSystem.from_scene(utils.get_scene_props()).meters_per_unit
            count = round(total / (metre * metre) * density)
            if count > MAX_POINTS:
                raise ValueError(f'This density would create {count:,} points; lower it to stay below {MAX_POINTS:,}')
            if count == 0:
                raise ValueError('This density creates no points; increase the density')
            rng = np.random.default_rng(seed)
            indices = rng.choice(len(triangles), count, p=areas / total)
            uv = rng.random((count, 2))
            root = np.sqrt(uv[:, 0])
            weights = np.column_stack((1 - root, root * (1 - uv[:, 1]), root * uv[:, 1]))
            positions = np.einsum('ij,ijk->ik', weights, corners[indices])
            normals = cross[indices]
        if not len(positions):
            raise ValueError('The source mesh has no vertices')
        if not align:
            normals = np.tile((0., 0., 1.), (len(positions), 1))
        lengths = np.linalg.norm(normals, axis=1)
        normals[lengths < 1e-8] = (0, 0, 1)
        normals /= np.linalg.norm(normals, axis=1)[:, None]
        inverse = np.asarray(import_transform.rotation_matrix().to_3x3().transposed())
        return (positions - origin) @ inverse.T, normals @ inverse.T, origin
    finally:
        evaluated.to_mesh_clear()


def create_cloud(context, path, type_index, type_name, positions, normals, origin,
                 *, source=None, seed=0, random_rotation=True, scale_min=1., scale_max=1.):
    from .importer import _set_color_point_attribute, _set_vector_point_attribute

    name = f'{Path(path).stem}_{type_name}_decorator_cloud'
    points = bpy.data.pointclouds.new(name)
    ob = bpy.data.objects.new(name, points)
    try:
        points.resize(len(positions))
        position = points.attributes.get('position')
        if position is None:
            position = points.attributes.new('position', 'FLOAT_VECTOR', 'POINT')
        position.data.foreach_set('vector', np.asarray(positions, dtype=np.float32).ravel())
        radius = points.attributes.new('radius', 'FLOAT', 'POINT')
        radius.data.foreach_set('value', np.full(len(positions), .5 * import_transform.scale_factor(), dtype=np.float32))
        _set_vector_point_attribute(points, 'normal', normals)
        rng = np.random.default_rng(seed)
        info = np.ones((len(positions), 4), dtype=np.float32)
        info[:, 0] = rng.random(len(positions)) if random_rotation else 0
        info[:, 1:3] = 0
        _set_color_point_attribute(points, 'decorator_info', info)
        scales = np.ones((len(positions), 4), dtype=np.float32)
        scales[:, :3] = rng.uniform(scale_min, scale_max, len(positions))[:, None]
        _set_color_point_attribute(points, 'decorator_scale', scales)
        _set_color_point_attribute(points, 'decorator_tint', np.ones((len(positions), 4), dtype=np.float32))
        _set_color_point_attribute(points, 'decorator_source', np.tile((-1., 0., 0., -1.), (len(positions), 1)))
        ob.matrix_world = Matrix.Translation(origin) @ import_transform.rotation_matrix()
        ob.nwo.marker_decorator_tag_name = path
        ob.nwo.marker_game_instance_tag_variant_name = type_name
        ob.nwo.decorator_type_index = type_index
        if source is not None:
            ob.nwo.region_name = utils.true_region(source.nwo)
            ob.nwo.scenario_child_scenario = source.nwo.scenario_child_scenario
        context.collection.objects.link(ob)
        if not len(positions):
            # New points get zero-filled stored attributes in Blender. Supply
            # defaults during evaluation so a newly added point has scale one.
            for name in ('normal', 'decorator_info', 'decorator_scale', 'decorator_tint', 'decorator_source'):
                points.attributes.remove(points.attributes[name])
            add_empty_cloud_defaults(ob)
        points.update_tag()
        return ob
    except Exception:
        bpy.data.objects.remove(ob, do_unlink=True)
        bpy.data.pointclouds.remove(points)
        raise


def add_empty_cloud_defaults(cloud):
    name = 'Decorator Cloud Defaults'
    group = bpy.data.node_groups.get(name)
    if group is None or group.get('nwo_decorator_defaults') != 1:
        group = bpy.data.node_groups.new(name, 'GeometryNodeTree')
        group['nwo_decorator_defaults'] = 1
        group.interface.new_socket(name='Geometry', in_out='INPUT', socket_type='NodeSocketGeometry')
        group.interface.new_socket(name='Geometry', in_out='OUTPUT', socket_type='NodeSocketGeometry')
        geometry = group.nodes.new('NodeGroupInput').outputs['Geometry']
        defaults = [('normal', 'FLOAT_VECTOR', 'VECTOR', (0, 0, 1)),
                    ('decorator_info', 'FLOAT_COLOR', 'RGBA', (0, 0, 0, 1)),
                    ('decorator_scale', 'FLOAT_COLOR', 'RGBA', (1, 1, 1, 1)),
                    ('decorator_tint', 'FLOAT_COLOR', 'RGBA', (1, 1, 1, 1))]
        for index, (attribute, data_type, switch_type, value) in enumerate(defaults):
            read = group.nodes.new('GeometryNodeInputNamedAttribute')
            read.data_type = data_type
            read.inputs['Name'].default_value = attribute
            read.location = (index * 500, -200)
            switch = group.nodes.new('GeometryNodeSwitch')
            switch.input_type = switch_type
            switch.inputs['False'].default_value = value
            switch.location = (index * 500 + 180, -200)
            group.links.new(read.outputs['Exists'], switch.inputs['Switch'])
            group.links.new(read.outputs['Attribute'], switch.inputs['True'])
            store = group.nodes.new('GeometryNodeStoreNamedAttribute')
            store.data_type = data_type
            store.domain = 'POINT'
            store.inputs['Name'].default_value = attribute
            store.location = (index * 500 + 350, 100)
            group.links.new(geometry, store.inputs['Geometry'])
            group.links.new(switch.outputs['Output'], store.inputs['Value'])
            geometry = store.outputs['Geometry']
        output = group.nodes.new('NodeGroupOutput')
        output.location = (len(defaults) * 500, 100)
        group.links.new(geometry, output.inputs['Geometry'])
    cloud.modifiers.new(name, 'NODES').node_group = group


def attach_preview(context, cloud):
    from .importer import (_decorator_instance_source_empty, _add_decorator_cloud_instance_nodes,
                           import_game_instance_geometry)
    source = _decorator_instance_source_empty(cloud)
    context.collection.objects.link(source)
    original_modifiers = set(cloud.modifiers)
    try:
        collection = import_game_instance_geometry(context, source)
        if collection is None or not collection.all_objects:
            raise ValueError('The selected decorator type has no preview geometry')
        modifier = _add_decorator_cloud_instance_nodes(cloud, source)
        if modifier.node_group is None:
            raise ValueError('The Instanced Decorators node group is unavailable')
    except Exception:
        for modifier in list(cloud.modifiers):
            if modifier not in original_modifiers:
                cloud.modifiers.remove(modifier)
        bpy.data.objects.remove(source, do_unlink=True)
        raise
    else:
        for collection in tuple(source.users_collection):
            collection.objects.unlink(source)


class NWO_OT_CreateDecoratorCloud(bpy.types.Operator):
    bl_idname = 'nwo.create_decorator_cloud'
    bl_label = 'Create Decorator Cloud'
    bl_description = 'Create decorator placement points from a mesh, scatter them on a surface, or start with an empty cloud'
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return (context.mode == 'OBJECT' and utils.poll_ui(('scenario', 'resource'))
                and utils.poll_project(cls))

    def tag_items(self, context):
        return tag_list_items('marker_decorator_tag_name')

    def type_items(self, context):
        try:
            return decorator_types(self.decorator_set)
        except Exception:
            return _no_types

    def update_tag(self, context):
        self.decorator_type = NWO_OT_CreateDecoratorCloud.type_items(self, context)[0][0]

    decorator_set: bpy.props.EnumProperty(name='Decorator Set', items=tag_items, update=update_tag)
    decorator_type: bpy.props.EnumProperty(name='Decorator Type', items=type_items)
    mode: bpy.props.EnumProperty(name='Placements', items=[
        ('EMPTY', 'Empty Cloud', 'Start with no points at the 3D cursor'),
        ('VERTICES', 'Mesh Vertices', 'Create one placement at each evaluated vertex of the source mesh'),
        ('SURFACE', 'Scatter on Surface', 'Create editable points distributed across the source mesh')])
    source: bpy.props.StringProperty(name='Source Mesh')
    density: bpy.props.FloatProperty(name='Density / m²', default=10., min=.001, soft_max=1000.)
    seed: bpy.props.IntProperty(name='Seed', default=0, min=0)
    align: bpy.props.BoolProperty(name='Align to Surface', default=True)
    random_rotation: bpy.props.BoolProperty(name='Random Rotation', default=True)
    scale_min: bpy.props.FloatProperty(name='Minimum Scale', default=1., min=.001, soft_max=5.)
    scale_max: bpy.props.FloatProperty(name='Maximum Scale', default=1., min=.001, soft_max=5.)

    def invoke(self, context, event):
        if not self.tag_items(context):
            self.report({'WARNING'}, 'No decorator sets were found in the selected project')
            return {'CANCELLED'}
        active = context.object
        if active is not None:
            if active.type == 'MESH' and not utils.is_decorator_cloud(active):
                self.source = active.name
                if not self.properties.is_property_set('mode'):
                    self.mode = 'VERTICES'
            path = active.nwo.marker_decorator_tag_name
            if path in {item[0] for item in self.tag_items(context)}:
                self.decorator_set = path
                index = str(active.nwo.decorator_type_index)
                if index in {item[0] for item in self.type_items(context)}:
                    self.decorator_type = index
        return context.window_manager.invoke_props_dialog(self, width=460)

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.use_property_decorate = False
        layout.prop(self, 'decorator_set')
        layout.prop(self, 'decorator_type')
        layout.prop(self, 'mode')
        if self.mode != 'EMPTY':
            layout.prop_search(self, 'source', context.scene, 'objects')
            if self.mode == 'SURFACE':
                layout.prop(self, 'density')
            layout.prop(self, 'align')
            layout.prop(self, 'random_rotation')
            layout.prop(self, 'scale_min')
            layout.prop(self, 'scale_max')
            layout.prop(self, 'seed')

    def execute(self, context):
        if not utils.require_project(self):
            return {'CANCELLED'}
        try:
            if self.scale_min > self.scale_max:
                raise ValueError('Minimum scale must not exceed maximum scale')
            path = self.decorator_set
            # Re-read at execution: the tag may have changed while the dialog was open.
            with read_only_tags(), DecoratorSetTag(path=path, tag_must_exist=True) as tag:
                selected = next((item for item in tag.get_decorator_types()
                                 if str(item.decorator_type_index) == self.decorator_type), None)
            if selected is None:
                raise ValueError('Choose a valid decorator type')
            source = context.scene.objects.get(self.source) if self.mode != 'EMPTY' else None
            positions, normals, origin = placement_points(context, source, self.mode, self.density, self.seed, self.align)
            cloud = create_cloud(context, path, selected.decorator_type_index, selected.decorator_type_name,
                                 positions, normals, origin, source=source,
                                 seed=self.seed, random_rotation=self.random_rotation,
                                 scale_min=self.scale_min, scale_max=self.scale_max)
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        try:
            attach_preview(context, cloud)
        except Exception as exc:
            # The placements remain useful and exportable if preview assets are missing.
            self.report({'WARNING'}, f'Created cloud, but could not load its preview: {exc}')
        for ob in context.selected_objects:
            ob.select_set(False)
        cloud.select_set(True)
        context.view_layer.objects.active = cloud
        self.report({'INFO'}, f'Created {len(positions):,} decorator placement points')
        return {'FINISHED'}
