

from pathlib import Path
import time
from uuid import uuid4
import bpy
from ..tags.prefab import ScenarioStructureBspMetadataTag
from ..tags.prefab_sync import PREFAB_GAMES, Placement, sync_prefabs
from ..exceptions import ExportCancelled
from .. import utils

class BlamPrefab:
    def __init__(self, ob, bsp=None, scale=None, rotation=None):
        nwo = ob.nwo
        self.name = ob.name
        self.bsp = bsp
        self.reference = nwo.marker_game_instance_tag_name
        matrix = ob.matrix_world
        mscale = matrix.to_scale()
        self.scale = str(max(mscale[0], mscale[1], mscale[2]))
        matrix = utils.halo_transforms(ob, scale, rotation, True)
        matrix_3x3 = matrix.to_3x3().normalized()
        # forward = -matrix_3x3.col[1]
        # self.forward = [str(n) for n in forward]
        # left_matrix = matrix_3x3.col[0]
        # self.left = [str(n) for n in left_matrix]
        # self.up = [str(n) for n in matrix_3x3.col[2]]
        # self.position = [str(n) for n in matrix.translation]
        # self.props = nwo
        forward = matrix_3x3.col[0]
        left_matrix = matrix_3x3.col[1]
        up_matrix = matrix_3x3.col[2]
        self.forward = [str(n) for n in forward]
        self.left = [str(n) for n in left_matrix]
        self.up = [str(n) for n in up_matrix]
        self.position = [str(n) for n in matrix.translation]
        self.props = nwo
    
class NWO_OT_ExportPrefabs(bpy.types.Operator):
    bl_idname = "nwo.export_prefabs"
    bl_label = "Export Prefabs"
    bl_description = ("Update prefab placements in existing BSP tags without recompiling structure, "
                      "and refresh connected Sapien and Tag Test sessions")

    @classmethod
    def poll(cls, context):
        return (utils.valid_nwo_asset(context) and utils.get_scene_props().asset_type == 'scenario'
                and utils.supports_game_feature('prefabs'))

    def execute(self, context):
        warnings = []
        try:
            counts = export_prefabs(warn=warnings.append)
        except ExportCancelled as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        if counts is not None and (counts or not warnings):
            self.report({'INFO'}, f'Exported {sum(counts.values())} prefab instances in {len(counts)} BSPs')
        for warning in warnings:
            self.report({'WARNING'}, warning)
        return {"FINISHED"}
    
def gather_prefabs(context):
    print("--- Start prefab gather")
    start = time.perf_counter()

    def is_prefab_instance(nwo):
        return (nwo.marker_type == '_connected_geometry_marker_type_game_instance'
                and nwo.marker_game_instance_tag_name.strip().lower().endswith(".prefab"))
    
    collection_map = utils.create_parent_mapping(context)
    proxies = {}
    with utils.DepsgraphRead():
        depsgraph = context.evaluated_depsgraph_get()

        for inst in depsgraph.object_instances:
            obj = inst.object
            original = obj.original
            nwo = original.nwo
            parent = original
            
            if inst.is_instance:
                obj = inst.instance_object
                original = obj.original
                nwo = original.nwo
                parent = inst.parent.original if inst.parent is not None else original
            
            if not (original.type == 'EMPTY' and is_prefab_instance(nwo)):
                continue

            if utils.ignore_for_export_fast(original, collection_map, parent):
                continue
            
            collection = collection_map.get(parent.nwo.export_collection)

            proxy = utils.ExportObject()
            proxy.name = original.name
            proxy.ob = original
            proxy.type = original.type
            proxy.nwo = nwo
            proxy.matrix_world = inst.matrix_world.copy()
            proxy.parent = parent
            proxy.occurrence = tuple(inst.persistent_id) if inst.is_instance else ()
            if collection is not None and collection.region:
                proxy.collection_region = collection.region
                region = collection.region
            else:
                region = nwo.region_name

            proxies[proxy] = region

    print(len(proxies), "prefabs found")
    print("--- Gathered prefabs in: {:.3f}s".format(time.perf_counter() - start))
        
    return proxies

def _placements(context, regions):
    from .haloscript_transform import matrix_components
    markers = gather_prefabs(context)
    identities = {}
    assigned = set()

    def identity(obj):
        if obj not in identities:
            if obj.library:
                key = obj.library.filepath + '/' + obj.name_full
            else:
                key = obj.nwo.get('prefab_id')
                # Blender duplicates custom properties with the object.
                if not key or key in assigned:
                    key = uuid4().hex
                    obj.nwo['prefab_id'] = key
            identities[obj] = key
            assigned.add(key)
        return identities[obj]

    result = {}
    for proxy, region in markers.items():
        if regions is not None and region not in regions:
            continue
        if not region or region.lower() == 'shared':
            raise ExportCancelled(f'{proxy.name}: assign the prefab to a specific BSP')
        key = identity(proxy.ob)
        if proxy.occurrence:
            key += f'/{identity(proxy.parent)}/{proxy.occurrence}'
        try:
            position, orientation, scale = matrix_components(proxy.matrix_world)
        except ValueError as exc:
            raise ExportCancelled(f'{proxy.name}: {exc}') from exc
        basis = orientation.to_matrix()
        result.setdefault(region, []).append(Placement(
            key, proxy.name, utils.relative_path(proxy.nwo.marker_game_instance_tag_name.strip()),
            tuple(position), *(tuple(axis) for axis in basis.col), scale))
    return result


def export_prefabs(*, scenario=None, regions=None, rebuilt=(), warn=None):
    game = utils.get_game(utils.get_scene_props().scene_project, use_external=False)
    changed_bsps = []
    if game in PREFAB_GAMES:
        try:
            markers = _placements(bpy.context, regions)
            scenario = scenario or utils.get_asset_tag('.scenario', True)
            if not scenario:
                raise ExportCancelled('Export the scenario structure before exporting its prefab placements')
            counts = sync_prefabs(scenario, utils.get_tags_path(), game, markers, regions=regions,
                                  data_root=utils.get_data_path(), rebuilt=rebuilt, changed_bsps=changed_bsps,
                                  warn=warn or utils.print_warning)
        except ExportCancelled:
            raise
        except Exception as exc:
            raise ExportCancelled(f'Could not export prefabs: {exc}') from exc
        _refresh_tools(game, scenario, changed_bsps)
        return counts

    asset_path = utils.get_asset_path()
    prefabs = [BlamPrefab(ob, region) for ob, region in gather_prefabs(bpy.context).items()]
    bsps = [r.name for r in utils.get_scene_props().regions_table if r.name.lower() != 'shared']
    structure_bsp_paths = [str(Path(asset_path, f'{b}.scenario_structure_bsp')) for b in bsps]
    for idx, bsp_path in enumerate(structure_bsp_paths):
        b = bsps[idx]
        prefabs_list = [prefab for prefab in prefabs if prefab.bsp == b]
        with ScenarioStructureBspMetadataTag(path=bsp_path) as bsp:
            bsp.write_prefabs(prefabs_list)
            if bsp.tag_has_changes:
                changed_bsps.append(bsp.system_path)
    _refresh_tools(game, scenario or utils.get_asset_tag('.scenario', True), changed_bsps)


def _refresh_tools(game, scenario, changed_bsps):
    if not changed_bsps:
        return
    try:
        from ..game.prefab_reload import refresh_prefabs
        pending = refresh_prefabs(utils.get_project_path(), utils.get_tags_path(), game, scenario, changed_bsps)
        for session, future in pending:
            if session.live_view:
                from .game_view import expect_frame_pause
                expect_frame_pause(session, future, timeout=30.)
    except Exception as exc:
        utils.print_warning(f'Prefabs were exported, but tool reload could not be requested: {exc}')
