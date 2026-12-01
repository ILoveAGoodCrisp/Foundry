import time
import types

import bpy

from .. import utils
from ..tags.scenario import ScenarioMetadataTag


AIRPROBE_MARKER_TYPE = "_connected_geometry_marker_type_airprobe"


class NWO_OT_ExportAirprobes(bpy.types.Operator):
    bl_idname = "nwo.export_airprobes"
    bl_label = "Export Airprobes"
    bl_description = "Exports all airprobes"
    bl_options = {"UNDO"}

    @classmethod
    def poll(cls, context):
        return (utils.valid_nwo_asset(context) and utils.get_scene_props().asset_type == 'scenario'
                and utils.supports_game_feature('airprobes'))

    def execute(self, context):
        if not utils.require_game_feature(self, 'airprobes'):
            return {'CANCELLED'}
        current_selection = context.selected_objects[:]
        current_object = context.object
        try:
            export_airprobes()
        except (ValueError, OSError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        for ob in current_selection:
            ob.select_set(True)
        context.view_layer.objects.active = current_object
        return {"FINISHED"}


def gather_airprobes(context):
    print("--- Start airprobe gather")
    start = time.perf_counter()

    collection_map = utils.create_parent_mapping(context)
    proxies = []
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
                parent = inst.parent

            if not (original.type == "EMPTY" and nwo.marker_type == AIRPROBE_MARKER_TYPE):
                continue

            if utils.ignore_for_export_fast(original, collection_map, parent):
                continue

            proxy = types.SimpleNamespace()
            proxy.name = original.name
            proxy.type = "EMPTY"
            proxy.nwo = nwo
            proxy.matrix_world = inst.matrix_world.copy()
            proxy.nwo_airprobe = getattr(original, 'nwo_airprobe', None)
            proxy.users_collection = original.users_collection
            proxies.append(proxy)

    print(len(proxies), "airprobes found")
    print("--- Gathered airprobes in: {:.3f}s".format(time.perf_counter() - start))

    return proxies


def _airprobe_items(airprobe_objects):
    if hasattr(airprobe_objects, "items"):
        return airprobe_objects.items()

    return [(ob, ob.name) for ob in airprobe_objects]


def _write_airprobes(scenario, airprobe_objects):
    root = scenario.tag.root()
    items = list(_airprobe_items(airprobe_objects))
    if scenario.game == 'reach':
        _write_reach_airprobes(scenario, items, explicit_names=hasattr(airprobe_objects, 'items'))
        return
    records = []
    corinth = scenario.game in {'halo4', 'halo2a'}
    bsps = [reference.ShortName for row in scenario.block(root, 'structure bsps')
            if (reference := scenario.reference(row, 'structure bsp')) is not None]
    for ob, name in items[:512]:
        bsp_index = -1
        if corinth:
            bsp_name = getattr(ob.nwo, 'airprobe_bsp', '') or utils.true_region(ob.nwo)
            if bsp_name not in bsps:
                asset_name = utils.get_asset_info()[1]
                qualified = asset_name + '_' + bsp_name
                if qualified in bsps:
                    bsp_name = qualified
                elif len(bsps) == 1 and not getattr(ob.nwo, 'airprobe_bsp', ''):
                    bsp_name = bsps[0]
                else:
                    raise ValueError(f'{name}: assign a valid airprobe BSP ({", ".join(bsps)})')
            bsp_index = bsps.index(bsp_name)
        records.append((ob, name, bsp_index))
    # Validate all BSP assignments before replacing the owned tag block.
    airprobes = scenario.block(root, 'airprobes')
    airprobes.clear()
    if len(items) > 512:
        utils.print_warning(f"More than 512 airprobes found [Total {len(items)}]. Exported first 512 only")
    for ob, name, bsp_index in records:
        index = airprobes.add()
        airprobes = scenario.block(root, 'airprobes')
        element = airprobes[index]
        matrix = utils.halo_transforms_matrix(ob.matrix_world)
        position = scenario.required_field(element, 'airprobe position')
        position.set(type(position.value)(*matrix.translation))
        scenario.required_field(element, 'airprobe name').set(utils.clean_text(name))
        if corinth:
            scenario.required_field(element, 'BSP index').set(bsp_index)
        scenario.tag_has_changes = True


def _write_reach_airprobes(scenario, items, *, explicit_names):
    from ..tags import scenario_airprobes as tags
    from .scenario import airprobes

    if len(items) > 512:
        utils.print_warning(f'More than 512 airprobes found. Exported first 512 of {len(items)}.')
    before = tags.read(scenario)
    points = []
    for ob, name in items[:512]:
        props = getattr(ob, 'nwo_airprobe', None)
        authored = props is not None and props.is_property_set('name')
        owned = authored and any(col.get(airprobes.COLLECTION) == str(scenario.system_path)
                                 for col in getattr(ob, 'users_collection', ()))
        index = props.index if owned and 0 <= props.index < len(before) else -1
        pos = tags.position(utils.halo_transforms_matrix(ob.matrix_world).translation)
        lighting = airprobes.lighting_relative(props.lighting, scenario.tags_root) if authored else ''
        probe_name = props.name if authored and not explicit_names else utils.clean_text(name)
        points.append(tags.Point(index, probe_name, pos, props.bsp_mask if authored else 0, lighting))
    points.sort(key=lambda p: (p.index < 0, p.index))
    edit = tags.Edit(before, tuple(points))
    if edit.before != edit.after:
        tags.check_named_users(scenario, edit, {})
        tags.stage(scenario, edit)
        scenario.tag_has_changes = True


def export_airprobes(airprobe_objects=None):
    if not utils.supports_game_feature('airprobes'):
        raise ValueError('This game has no scenario airprobes')
    scenario_path = utils.get_asset_tag(".scenario", True)
    if airprobe_objects is None:
        airprobe_objects = gather_airprobes(bpy.context)

    print("--- Writing airprobes to Tag")
    start = time.perf_counter()
    with ScenarioMetadataTag(path=scenario_path) as scenario:
        _write_airprobes(scenario, airprobe_objects)

    print("--- Completed airprobes tag write in", utils.human_time(time.perf_counter() - start, True))
