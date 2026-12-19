"""Realize the Halo 1 BSP exporter's cuts in the current Blender scene."""

from collections import defaultdict
from contextlib import ExitStack
import os

import bpy
import numpy as np
from mathutils import Vector

from .. import utils
from ..exceptions import ExportCancelled
from ..legacy.halo1_instance_geometry import _material_flags, _seals_bsp, _tool_point


_STRUCTURE = '_connected_geometry_mesh_type_structure'
_BSP_TYPES = {_STRUCTURE, '_connected_geometry_mesh_type_default', '_connected_geometry_mesh_type_poop',
              '_connected_geometry_mesh_type_collision'}


class _StitchSettings:
    """Use the export triangulation settings without changing saved scope."""
    export_structure = True
    export_all_permutations = True
    lightmap_all_bsps = True

    def __init__(self, settings):
        self.settings = settings

    def __getattr__(self, name):
        return getattr(self.settings, name)


def _face_properties(mesh, materials, indices):
    # Recreate the resolved H1 flags, including proxy overrides and negative
    # overrides on faces whose Blender material supplies a different default.
    masks = defaultdict(list)
    for index in np.unique(indices):
        variant = materials[index]
        flags = _material_flags(variant.name)
        material = variant.blender_material
        defaults = {prop.type: prop for prop in material.nwo.material_props} if material else {}
        mode = next((value for symbol, value in (('!', 'render_only'), ('@', 'collision_only'),
                     ('*', 'sphere_collision_only'), ('-', 'breakable')) if symbol in flags), 'normal')
        for kind, field, value, default in (
            ('face_mode', 'face_mode', mode, 'normal'),
            ('face_sides', 'two_sided', '%' in flags, False),
            ('transparent', 'transparent', '#' in flags, False),
            ('ladder', 'ladder', '^' in flags, False),
        ):
            if value != getattr(defaults.get(kind), field, default):
                masks[kind, field, value].append(index)
    for (kind, field, value), variants in masks.items():
        prop = utils.add_face_prop(mesh, kind, np.isin(indices, variants))
        setattr(prop, field, value)


def _corner_layers(mesh, materials, variants, corners):
    # Keep maps referenced by name in Blender, even when their order differs.
    # H1 takes the first regular UV map. If one mesh uses that name for a
    # secondary map, create a separate common UV0 to avoid overwriting either.
    layouts = {index: materials[index] for index in dict.fromkeys(variants)}
    uv_names = list(dict.fromkeys(name for m in layouts.values() for name in m.uv_names))
    primary = {index: next((name for name in m.uv_names if name.lower() != 'lighting'
                            and not name.startswith('W:')), None) for index, m in layouts.items()}
    first = next((name for name in primary.values() if name), None)
    if first and any(first in m.uv_names and first != primary[index] for index, m in layouts.items()):
        first = 'Structure UV'
        while first in uv_names:
            first += '_'
        uv_names.insert(0, first)

    for name in uv_names:
        layer = mesh.uv_layers.new(name=name, do_init=False)
        if layer is None:
            raise ExportCancelled(f'{mesh.name} has too many UV maps to join in Blender')
        uv = np.zeros((len(corners), 2), dtype=np.float32)
        channels = {}
        for index, variant in layouts.items():
            source = primary[index] if name == first else name
            if source in variant.uv_names:
                channels[index] = variant.uv_names.index(source)
        for i, index in enumerate(variants):
            if index in channels:
                channel = channels[index]
                for loop in range(3*i, 3*i+3):
                    uv[loop] = corners[loop].uvs[channel]
        layer.uv.foreach_set('vector', uv.ravel())

    for name in dict.fromkeys(name for m in layouts.values() for name in m.color_names):
        layer = mesh.color_attributes.new(name=name, type='FLOAT_COLOR', domain='CORNER')
        rgba = np.ones((len(corners), 4), dtype=np.float32)
        for i, index in enumerate(variants):
            names = layouts[index].color_names
            if name in names:
                start = 4 * names.index(name)
                for loop in range(3*i, 3*i+3):
                    rgba[loop] = corners[loop].color[start:start+4]
        layer.data.foreach_set('color', rgba.ravel())


def _populate_mesh(mesh, asset, faces, rotation, scale):
    # Share actual seam vertices while retaining UVs and normals per loop.
    # Keep coincident render overlays and two-sided proxy sheets off the shell.
    points = {}
    positions = []
    polygons = []
    corners = []
    slots = {}
    slot_indices = []
    variants = np.fromiter((face.material for face in faces), dtype=np.int32)
    for face in faces:
        variant = asset.materials[face.material]
        material = variant.blender_material
        if material not in slots:
            slots[material] = len(slots)
            mesh.materials.append(material)
        slot_indices.append(slots[material])
        flags = None if _seals_bsp(variant.name) else _material_flags(variant.name)
        polygon = []
        for index in face.vertices:
            vertex = asset.vertices[index]
            key = flags, _tool_point(vertex.position)
            if key not in points:
                points[key] = len(positions)
                positions.append(rotation @ Vector(tuple(c / scale for c in vertex.position)))
            polygon.append(points[key])
            corners.append(vertex)
        if len(set(polygon)) != 3:
            raise ExportCancelled(f'BSP [{asset.name}] contains a collapsed output triangle')
        polygons.append(polygon)

    mesh.from_pydata(positions, [], polygons, shade_flat=False)
    mesh.polygons.foreach_set('material_index', np.asarray(slot_indices, dtype=np.int32))
    mesh.nwo.mesh_type = _STRUCTURE
    _face_properties(mesh, asset.materials, variants)
    _corner_layers(mesh, asset.materials, variants, corners)
    mesh.normals_split_custom_set([rotation @ Vector(v.normal) for v in corners])
    mesh.update()


def _stitch_groups(export, selected):
    export.ready_scene(object_scope=set(export.context.scene.objects))
    export.get_initial_export_objects()
    scene = export.virtual_scene
    scene.for_editing = True
    # Portals, markers and other helper meshes stay editable in their own roles.
    originals = export.export_objects
    export.export_objects = [ob for ob in originals if utils.is_mesh(ob) and ob.data.nwo.mesh_type in _BSP_TYPES]
    export.map_halo_properties()

    def wanted(ob):
        return selected is None or ob.placement_owner in selected

    regions = {region for ob, (props, region, _, _) in export.ob_halo_data.items()
               if props.get('foundry_halo1_instance') and wanted(ob) and region != 'shared'}
    if not regions:
        raise ExportCancelled('Select instanced geometry to stitch' if selected is not None
                              else 'No exportable instanced geometry found')
    # Build bounds from the entire BSP so an automatic box still encloses
    # unselected instances when they are exported later.
    structure = {region for props, region, _, _ in export.ob_halo_data.values()
                 if not props.get('foundry_halo1_instance')}
    build = []
    sources = set()
    included = set()
    count = 0
    for ob in export.no_parent_objects:
        props, region, _, _ = export.ob_halo_data[ob]
        if region not in regions:
            continue
        if props.get('foundry_halo1_instance') and not wanted(ob):
            if region not in structure:
                build.append(ob)
            continue
        build.append(ob)
        included.add(ob)
        if props.get('foundry_halo1_proxy_geometry') != 'collision':
            sources.add(ob.placement_owner)
            count += int(bool(props.get('foundry_halo1_instance')))
    for ob in originals:
        if ob.placement_owner in sources and ob not in included:
            raise ExportCancelled(f'{ob.placement_owner.name} also generates other objects. Realize its instances first')

    export.no_parent_objects = build
    export.create_virtual_tree()
    export.prepare_legacy_skeleton()
    for ob in included:
        node = scene.nodes.get(ob)
        if node is None or node.mesh is None or node.invalid:
            raise ExportCancelled(f'{ob.name} has no valid faces to stitch')
    groups = defaultdict(list)
    for node in scene.nodes.values():
        if node.ob in included or node.ob.ob in export.temp_objects:
            groups[node.region].append(node)
    return groups, sources, count


def _build_structure(export, groups, pending):
    results = {}
    rotation = export.virtual_scene.rotation_matrix.to_3x3().transposed()
    for region, nodes in groups.items():
        asset = export.jms_asset(region, nodes, (), 'structure')
        if not asset.triangles:
            raise ExportCancelled(f'BSP [{region}] produced no structure faces')
        layers = defaultdict(list)
        for face in asset.triangles:
            layers[asset.materials[face.material].permutation].append(face)
        for layer, faces in layers.items():
            name = f'{region} structure' if len(layers) == 1 else f'{region} structure ({layer})'
            mesh = bpy.data.meshes.new(name)
            pending.callback(bpy.data.meshes.remove, mesh)
            _populate_mesh(mesh, asset, faces, rotation, export.to_halo_scale)
            result = bpy.data.objects.new(mesh.name, mesh)
            pending.callback(bpy.data.objects.remove, result, do_unlink=True)
            result.nwo.region_name = region
            result.nwo.permutation_name = layer
            # Prefer the original structure collection, falling back to the
            # scene root when its BSP is assigned by bounds or auto-generated.
            target = export.context.scene.collection
            for node in nodes:
                if (node.permutation == layer and node.ob.ob not in export.temp_objects
                        and node.ob.data.nwo.mesh_type == _STRUCTURE):
                    collection = node.ob.placement_owner.nwo.export_collection
                    scope = export.collection_map.get(collection)
                    if scope and scope.region in {None, region} and scope.permutation in {None, layer}:
                        target = bpy.data.collections[collection]
                    break
            results[result] = target
    return results


def _replace(context, sources, results, local_views, pending):
    # Do not unlink a source from a different scene or a shared collection.
    collections = {context.scene.collection, *context.scene.collection.children_recursive}
    shared = {collection for scene in bpy.data.scenes if scene != context.scene
              for collection in scene.collection.children_recursive}
    links = [(collection, ob) for ob in sources for collection in ob.users_collection if collection in collections]
    for collection, ob in links:
        if collection in shared or not collection.is_editable:
            raise ExportCancelled(f'{ob.name} belongs to a shared or read-only collection')
    for result, collection in results.items():
        collection.objects.link(result)
    context.view_layer.update()
    for result in results:
        # A disabled structure collection is restored after export preparation.
        if result.name not in context.view_layer.objects:
            results[result].objects.unlink(result)
            context.scene.collection.objects.link(result)
        for space in local_views:
            result.local_view_set(space, True)
    for collection, ob in links:
        collection.objects.unlink(ob)
        pending.callback(collection.objects.link, ob)
    context.view_layer.update()
    for result in results:
        result.select_set(True)
    context.view_layer.objects.active = next(iter(results))


def stitch_instance_geometry(context, selected_only):
    from ..export.legacy import LegacyExportScene

    settings = utils.get_scene_props()
    selected = set(context.selected_objects) if selected_only else None
    utils.normalize_scenario_mesh_types(settings, 'halo1')
    with ExitStack() as pending:
        # Stage every BSP off-scene. Restore export visibility, proxies and
        # temporary boxes before touching any of the user's source objects.
        with ExitStack() as cleanup:
            cleanup.callback(os.chdir, os.getcwd())
            export = LegacyExportScene(context, '', '', 'scenario', utils.get_asset_name() or context.scene.name,
                                       utils.get_asset_path_full() or utils.get_data_path(), False,
                                       _StitchSettings(utils.get_export_props()), settings, context.scene)
            export.new_scene('default')
            cleanup.callback(export.restore_scene)
            groups, sources, count = _stitch_groups(export, selected)
            results = _build_structure(export, groups, pending)
        _replace(context, sources, results, export.local_views, pending)
        pending.pop_all()
    # Other scenes, constraints and children can still reference a source.
    bpy.data.batch_remove([ob for ob in sources if not ob.users])
    return count, len(results)


class NWO_OT_StitchInstanceGeometry(bpy.types.Operator):
    bl_idname = 'nwo.stitch_instance_geometry'
    bl_label = 'Stitch Instance Geometry'
    bl_description = 'Apply the Halo 1 export cuts and join instances to their BSP structure in Blender'
    bl_options = {'REGISTER', 'UNDO'}

    selected_only: bpy.props.BoolProperty(
        name='Selected Only',
        description='Stitch only selected instances. Structure is always found automatically',
        default=True,
    )

    @classmethod
    def poll(cls, context):
        return (context.mode == 'OBJECT' and utils.get_scene_props().asset_type == 'scenario'
                and utils.get_game() == 'halo1')

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self, width=400)

    def draw(self, context):
        self.layout.prop(self, 'selected_only')
        scope = 'selected instances' if self.selected_only else 'all exportable instances'
        self.layout.label(text=f'Join {scope} to their BSP structure.')
        self.layout.label(text='This replaces the source objects with editable meshes.', icon='INFO')

    def execute(self, context):
        try:
            count, meshes = stitch_instance_geometry(context, self.selected_only)
        except (ValueError, RuntimeError, OSError) as error:
            self.report({'WARNING'}, str(error))
            return {'CANCELLED'}
        instances = 'instance' if count == 1 else 'instances'
        structures = 'structure mesh' if meshes == 1 else 'structure meshes'
        self.report({'INFO'}, f'Stitched {count} {instances} into {meshes} {structures}')
        return {'FINISHED'}
