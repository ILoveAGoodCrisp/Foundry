from collections import defaultdict
from contextlib import ExitStack, nullcontext
from pathlib import Path

import bpy

from ... import utils
from ...auto_bsp import AutoBSPAssigner
from ...coordinate_system import CoordinateSystem, placement_matrix
from ...exceptions import ExportCancelled
from ...game_instance import unique_game_instance_name
from ...game_capabilities import supports
from ...tags.backend import TagDocument
from ...tags.scenario_markers import MARKER_PREFIX
from ...tags.structure_meta import EffectMarker, GameInstanceMarker, LightConeMarker, StructureMetaDocument

_OTHER_GAME_INSTANCES = {'.prefab', '.cheap_light', '.light', '.leaf',
                         '.decal', '.decal_system', '.decorator_set', '.detail_object_collection'}
_MARKER_TYPES = {MARKER_PREFIX + kind: kind for kind in ('envfx', 'lightCone', 'game_instance')}


def gather_markers(context):
    from ...granny.mirror import mirror_matrix

    settings = context.scene.nwo
    export_settings = context.scene.nwo_export
    regions = [region.name for region in settings.regions_table]
    default_region = regions[0] if regions else 'default'
    convention = CoordinateSystem.from_scene(settings)
    collection_map = utils.create_parent_mapping(context)
    parents = {ob.parent for ob in bpy.data.objects if ob.parent}
    markers = defaultdict(list)
    used_names = set()

    with utils.DepsgraphRead():
        depsgraph = context.evaluated_depsgraph_get()
        assigner = AutoBSPAssigner(context, settings, True, collection_map, depsgraph=depsgraph)
        for inst in depsgraph.object_instances:
            original = (inst.instance_object if inst.is_instance else inst.object).original
            nwo = original.nwo
            kind = _MARKER_TYPES.get(nwo.marker_type) if utils.is_marker(original) else None
            if not kind or original in parents:
                continue
            if (not inst.is_instance and original.is_instancer and original.instance_collection
                    and original.instance_collection.all_objects and not nwo.marker_instance):
                continue
            parent = inst.parent.original if inst.is_instance and inst.parent is not None else original
            if utils.ignore_for_export_fast(original, collection_map, parent):
                continue
            if (inst.is_instance and parent.type == 'POINTCLOUD'
                    and utils.ignore_for_export_fast(parent, collection_map, parent)):
                continue

            collection = collection_map.get(parent.nwo.export_collection)
            region = collection.region if collection and collection.region else nwo.region_name
            world = inst.matrix_world.copy()
            if assigner.enabled:
                proxy = utils.ExportObject()
                proxy.ob, proxy.name, proxy.type, proxy.nwo = original, original.name, original.type, nwo
                proxy.matrix_world = world
                proxy.collection_region = collection.region if collection else ''
                region = assigner.region_for_object(proxy)
                if region is None:
                    continue
            region = region if region in regions else default_region

            matrix = placement_matrix(world, convention.to_world_scale, convention.to_halo_rotation, marker=True)
            if export_settings.granny_mirror:
                matrix = mirror_matrix(matrix)
            position, rotation, scale = matrix.decompose()
            transform = tuple(position), (rotation.x, rotation.y, rotation.z, rotation.w)
            if kind == 'envfx':
                marker = EffectMarker(original.name, *transform, nwo.marker_looping_effect)
            elif kind == 'lightCone':
                rgba = nwo.marker_light_cone_color
                color = (rgba[3], *utils.color_3p(rgba))
                marker = LightConeMarker(original.name, *transform, nwo.marker_light_cone_tag,
                    nwo.marker_light_cone_length, nwo.marker_light_cone_width,
                    nwo.marker_light_cone_intensity, color, nwo.marker_light_cone_curve)
            else:
                name = unique_game_instance_name(original.name, used_names)
                reference = nwo.marker_game_instance_tag_name.lower()
                if not reference or Path(reference).suffix in _OTHER_GAME_INSTANCES:
                    continue
                marker = GameInstanceMarker(name, *transform, reference, abs(scale.x),
                    nwo.marker_game_instance_tag_variant_name, nwo.marker_always_run_scripts)
            markers[region].append(marker)
    return markers


def _export_structure_metadata(context, scenario_path, tags_root, game):
    markers = gather_markers(context)
    regions = {region.name for region in context.scene.nwo.regions_table} or {'default'}
    shared = markers.pop('shared', [])
    written = 0
    destinations = set()
    assigned = set()
    with ExitStack() as stack:
        scenario = stack.enter_context(TagDocument(scenario_path, tags_root=tags_root, game=game, must_exist=True))
        for row in scenario.block(scenario.tag.root(), 'structure bsps'):
            bsp_ref = scenario.reference(row, 'structure bsp')
            if bsp_ref is None:
                continue
            region = bsp_ref.ShortName
            if region not in regions:
                region = region.removeprefix(scenario.system_path.stem + '_')
            if region not in regions or region == 'shared':
                continue
            if region in assigned:
                raise ExportCancelled(f'More than one scenario BSP matches Blender BSP {region!r}.')
            bsp = stack.enter_context(TagDocument(bsp_ref, tags_root=tags_root, game=game, must_exist=True))
            root = bsp.tag.root()
            reference = bsp.reference(root, 'structure meta data') or scenario.reference(row, 'structure metadata')
            path = reference or Path(bsp_ref.RelativePathWithExtension).with_suffix('.structure_meta')
            meta = stack.enter_context(StructureMetaDocument(path, tags_root=tags_root, game=game))
            if meta.system_path in destinations:
                raise ExportCancelled(f'Multiple BSPs reference {meta.path}. Give each BSP its own structure metadata tag.')
            destinations.add(meta.system_path)
            assigned.add(region)
            placements = sorted([*markers.get(region, ()), *shared], key=lambda marker: marker.name)
            written += meta.replace_markers(placements)
            bsp.set_reference(root, 'structure meta data', meta.path)
            scenario.set_reference(row, 'structure metadata', meta.path)

        missing = markers.keys() - assigned
        if missing or not assigned:
            names = ', '.join(sorted(missing or regions - {'shared'}))
            raise ExportCancelled(f'Export the scenario BSPs before writing structure metadata ({names}).')
    return written


def export_structure_metadata(context):
    settings = utils.get_scene_props()
    game = utils.get_game(settings.scene_project, use_external=False)
    if settings.asset_type != 'scenario' or not supports(game, 'structure_metadata'):
        raise ExportCancelled('Structure metadata export is available for Halo 4 scenarios.')
    scenario_path = utils.get_asset_tag('.scenario', True)
    if not scenario_path:
        raise ExportCancelled('Export the scenario BSPs before writing structure metadata.')
    scene = settings.id_data
    scope = (nullcontext() if scene == context.scene else
             context.temp_override(scene=scene, view_layer=scene.view_layers[0]))
    try:
        with scope:
            return _export_structure_metadata(context, scenario_path, utils.get_tags_path(), game)
    except ExportCancelled:
        raise
    except (OSError, ValueError, RuntimeError) as error:
        raise ExportCancelled(str(error)) from error


class NWO_OT_ExportStructureMetadata(bpy.types.Operator):
    bl_idname = 'nwo.export_structure_metadata'
    bl_label = 'Export Structure Metadata'
    bl_description = 'Export environment effects, light cones and game instances to the BSP structure metadata tags'

    @classmethod
    def poll(cls, context):
        settings = utils.get_scene_props()
        return (settings.asset_type == 'scenario' and utils.valid_nwo_asset(context)
                and supports(utils.get_game(settings.scene_project, use_external=False), 'structure_metadata'))

    def execute(self, context):
        try:
            count = export_structure_metadata(context)
        except ExportCancelled as error:
            self.report({'ERROR'}, str(error))
            return {'CANCELLED'}
        self.report({'INFO'}, f'Exported {count} structure metadata placements')
        return {'FINISHED'}
