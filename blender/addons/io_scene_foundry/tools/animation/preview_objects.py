from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import bpy
from mathutils import Matrix

from ... import utils
from ...animation_events import canonical_frame_event
from ...tags.animation_graph import AnimationGraphTag
from ...tags.animation_names import animation_name_key
from ...tags.backend import read_only_tags
from ...tags.bitmap import skip_bitmap_plate_generation
from ...tags.frame_event_list import FRAME_EVENT_TYPE
from ...tags.model import ModelDocument
from ...tags.object import ObjectDocument


TEMP_KEY = 'foundry_animation_preview_temp'
OWNER_KEY = 'foundry_animation_preview_owner'
UNIT_EXTENSIONS = ('.biped', '.vehicle', '.giant')


def find_sync_action(graph, name):
    key = animation_name_key(name)
    return next(((action, participant)
                 for action in graph.sync_actions() for participant in action.participants
                 if animation_name_key(participant.animation) == key), None)


def _opposite_role(matches, current):
    return min(matches, key=lambda match: match[1].initiator == current.initiator, default=None)


def _partner_clip(action, participant, graph_path, render_model):
    from .preview import TAG_ERRORS, _object_graph, _tag_project

    for reference in action.other_objects:
        if reference is None:
            continue
        path = Path(reference.Filename)
        if not path.is_file():
            continue
        try:
            graph_path_other, render_other = _object_graph(path)
            if graph_path_other is None or not graph_path_other.is_file():
                continue
            with _tag_project(graph_path_other), read_only_tags(), AnimationGraphTag(path=graph_path_other) as graph:
                counterpart = _opposite_role(
                    ((a, p) for a in graph.sync_actions() if (a.group, a.name) == (action.group, action.name)
                     for p in a.participants), participant,
                )
            if counterpart is not None:
                return path, graph_path_other, render_other, *counterpart
        except TAG_ERRORS as exc:
            utils.print_warning(f'Could not read sync participant {path.name}: {exc}')

    counterpart = _opposite_role(((action, p) for p in action.participants if p is not participant), participant)
    if counterpart is not None:
        return None, graph_path, render_model, *counterpart
    raise ValueError(f'No companion animation found for sync action {action.name}')


@contextmanager
def preserve_selection(context):
    active = context.view_layer.objects.active
    selected = set(context.selected_objects)
    was_posing = context.mode == 'POSE'
    if was_posing:
        bpy.ops.object.mode_set(mode='OBJECT')
    try:
        yield
    finally:
        if context.mode != 'OBJECT':
            bpy.ops.object.mode_set(mode='OBJECT')
        for ob in set(context.selected_objects) | selected:
            ob.select_set(ob in selected)
        context.view_layer.objects.active = active
        if was_posing:
            bpy.ops.object.mode_set(mode='POSE')


@contextmanager
def _companion_collection(scene, name, temporary):
    from ..importer import remove_collection_hierarchy

    existing_data = set(bpy.data.meshes) | set(bpy.data.armatures) if temporary else set()
    existing_materials = set(bpy.data.materials) if temporary else set()
    collection = bpy.data.collections.new(name)
    scene.collection.children.link(collection)
    collection.nwo.type = 'exclude'
    try:
        yield collection
    except Exception:
        remove_collection_hierarchy(collection)
        raise

    for ob in collection.all_objects:
        ob.nwo.export_this = False
        if temporary:
            ob[TEMP_KEY] = True
            if ob.data is not None and ob.data not in existing_data:
                ob.data[TEMP_KEY] = True
            for slot in ob.material_slots:
                if slot.material is not None and slot.material not in existing_materials:
                    slot.material[TEMP_KEY] = True
    if temporary:
        collection[TEMP_KEY] = True
        for child in collection.children_recursive:
            child[TEMP_KEY] = True


def clear_temporary_objects(scene, armature=None, *, owner=None):
    for collection in list(scene.collection.children):
        if owner is not None and collection.get(OWNER_KEY) != owner:
            continue
        if not collection.get(TEMP_KEY) or (armature is not None and armature.name in collection.all_objects):
            continue
        from ..importer import remove_orphan_object_data

        objects = [ob for ob in collection.all_objects if ob.get(TEMP_KEY)]
        object_data = {ob.data for ob in objects if ob.data is not None and ob.data.get(TEMP_KEY)}
        materials = {slot.material for ob in objects for slot in ob.material_slots
                     if slot.material is not None and slot.material.get(TEMP_KEY)}
        actions = {data.action for ob in objects if (data := ob.animation_data) is not None
                   and data.action is not None and data.action.get(TEMP_KEY)}
        bpy.data.batch_remove(objects)
        for data in object_data:
            remove_orphan_object_data(data)
        for action in actions:
            if not action.users:
                bpy.data.actions.remove(action)
        for material in materials:
            if not material.users:
                bpy.data.materials.remove(material)
        for child in reversed([collection, *collection.children_recursive]):
            if child.get(TEMP_KEY) and not (child.objects or child.children):
                bpy.data.collections.remove(child)


def _clone_unit(armature, collection):
    from ..importer import clone_collection_hierarchy

    source = bpy.data.collections.new('Sync Participant Source')
    try:
        source.objects.link(armature)
        parents = [armature]
        while parents:
            for child in parents.pop().children:
                if child.type in {'MESH', 'EMPTY'} and not child.get(TEMP_KEY):
                    source.objects.link(child)
                    parents.append(child)
        _, objects = clone_collection_hierarchy(source, collection, copy_object_data=True,
                                                collection_name=armature.name)
    finally:
        bpy.data.collections.remove(source)

    actor = objects[armature]
    for bone in actor.pose.bones:
        for constraint in bone.constraints:
            target = getattr(constraint, 'target', None)
            if target in objects:
                constraint.target = objects[target]
            if constraint.type == 'ARMATURE':
                for entry in constraint.targets:
                    if entry.target in objects:
                        entry.target = objects[entry.target]
    if actor.animation_data:
        actor.animation_data.use_nla = False
    return actor


def _clear_material_slots(objects):
    for mesh in {ob.data for ob in objects if ob.type == 'MESH'}:
        mesh.materials.clear()


def _build_reused_materials(objects, existing_materials, corinth):
    from ..shader_reader import tag_to_nodes

    copies = {}
    for ob in objects:
        for slot in ob.material_slots:
            mat = slot.material
            if mat not in existing_materials or not mat.nwo.shader_path:
                continue
            if mat.node_tree and any(
                    node.type not in {'BSDF_PRINCIPLED', 'OUTPUT_MATERIAL'}
                    and (node.type != 'GROUP' or node.node_tree is None or node.node_tree.name != 'Foundry Node')
                    for node in mat.node_tree.nodes):
                continue
            if mat not in copies:
                copy = mat.copy()
                tag_to_nodes(corinth, copy, mat.nwo.shader_path)
                copies[mat] = copy
            slot.material = copies[mat]
    return copies.values()


@contextmanager
def _preview_material_loading():
    from .preview import TAG_ERRORS

    try:
        with skip_bitmap_plate_generation():
            yield
    except TAG_ERRORS as exc:
        utils.print_warning(f'Could not finish loading preview materials: {exc}')


def _finish_imported_materials(context, importer, starting_materials, objects, load_materials):
    if load_materials:
        from ..importer import setup_materials

        with _preview_material_loading():
            # Build tag shaders on copies of reused placeholders.
            starting_materials.update(_build_reused_materials(objects, starting_materials, importer.corinth))
            setup_materials(context, importer, starting_materials, objects, True,
                            emissive_meshes=importer.emissive_meshes)
    else:
        _clear_material_slots(objects)
        bpy.data.batch_remove([mat for mat in bpy.data.materials if mat not in starting_materials and not mat.users])


def _import_object(context, path, collection, *, load_materials, weapon_parent=None, weapon_left_hand=False,
                   vehicle_variant=None):
    from ..importer import NWOImporter
    from .preview import _tag_project

    with _tag_project(path) as game, read_only_tags():
        starting_materials = set(bpy.data.materials)
        importer = NWOImporter(context)
        importer.tag_render = True
        importer.tag_markers = True
        importer.weapon_parent_armature = weapon_parent
        importer.weapon_left_hand = weapon_left_hand
        if vehicle_variant is not None:
            importer.tag_variant = vehicle_variant
            importer.import_variant_children = True
        elif weapon_parent is None:
            with ObjectDocument(path, tags_root=utils.get_tags_path(), game=game, must_exist=True) as obj:
                importer.tag_variant = obj.get_default_variant()
        objects, _ = importer.import_object([str(path)], None, make_non_export=True,
                                            parent_collection=collection, defer_variant_child_parenting=False)
        actor = next((ob for ob in objects if ob.type == 'ARMATURE'), None)
        if actor is None:
            raise ValueError(f'No armature could be imported from {path.name}')
        _finish_imported_materials(context, importer, starting_materials, objects, load_materials)
    return actor


def _align_action_start(action, armature, start):
    offset = start - action.frame_start
    if not offset:
        return
    for curve in utils.get_fcurves(action, armature.animation_data.action_slot):
        for point in curve.keyframe_points:
            point.co.x += offset
            point.handle_left.x += offset
            point.handle_right.x += offset
        curve.update()
    action.frame_start = min(action.frame_start, start)
    action.frame_end += offset
    action.frame_start = start


def load_sync_participant(context, armature, graph_path, render_model, sync, *, root_translation_scale_only=False,
                          no_root_movement=False, animation=None, weapon_override='', temporary=True,
                          load_materials=True, bake_ik=True, bake_replacement_corrections=True,
                          apply_object_space_offsets=True):
    from .preview import _load_preview, _tag_project

    sync_action, participant = sync
    path, graph_other, render_other, counterpart_sync, counterpart = _partner_clip(
        sync_action, participant, graph_path, render_model)
    primary_action = armature.animation_data.action if armature.animation_data else None
    primary_start = int(animation.frame_start if animation is not None else primary_action.frame_start)
    primary_end = int(animation.frame_end if animation is not None else primary_action.frame_end)
    with _companion_collection(context.scene, 'Animation Preview Sync Participant', temporary) as collection:
        if path:
            actor = _import_object(context, path, collection, load_materials=load_materials)
        else:
            actor = _clone_unit(armature, collection)
            if load_materials:
                with _tag_project(graph_path), read_only_tags(), _preview_material_loading():
                    _build_reused_materials(collection.all_objects, set(bpy.data.materials), utils.is_corinth(context))
            else:
                _clear_material_slots(collection.all_objects)
        # Both clips play in the same scene space. Their root tracks place the actors.
        actor.matrix_world = armature.matrix_world.copy()
        action, _ = _load_preview(
            context, actor, graph_other, render_other, counterpart.animation,
            root_translation_scale_only=root_translation_scale_only, no_root_movement=no_root_movement,
            bake_replacement_corrections=bake_replacement_corrections,
            apply_object_space_offsets=apply_object_space_offsets, update_timeline=False,
        )
        _align_action_start(action, actor, primary_start)
        if temporary:
            action[TEMP_KEY] = True
    if participant.initiator:
        return _load_sync_weapon(context, armature, graph_path, sync_action, participant, primary_start, primary_end,
                                 animation=animation, override=weapon_override, temporary=temporary,
                                 load_materials=load_materials, bake_ik=bake_ik)
    if counterpart.initiator:
        _load_sync_weapon(context, actor, graph_other, counterpart_sync, counterpart, int(action.frame_start),
                          int(action.frame_end), temporary=temporary, load_materials=load_materials, bake_ik=bake_ik)
    return False


@lru_cache(maxsize=8)
def _weapon_paths(root):
    paths = (Path(path).relative_to(root).as_posix() for path in utils.paths_in_dir(str(root), '.weapon'))
    return tuple(sorted(paths, key=lambda path: (not path.casefold().startswith('objects/weapons/'), path.casefold())))


def weapon_search(properties, context, _edit_text):
    from .preview import TAG_ERRORS, _search_armature, resolve_preview_graph

    armature = _search_armature(properties, context)
    if armature is None:
        return ()
    try:
        graph, _ = resolve_preview_graph(armature, properties.graph_path, allow_missing=hasattr(properties, 'recompile'))
        return weapon_tag_paths(graph)
    except TAG_ERRORS:
        return ()


def _preview_project(graph_path):
    from .preview import _tag_project

    if graph_path is None:
        tags = utils.get_tags_path()
        return Path(tags).resolve() if tags else None, utils.get_game()
    with _tag_project(graph_path) as game:
        return Path(utils.get_tags_path()).resolve(), game


def weapon_tag_paths(graph_path):
    root, _ = _preview_project(graph_path)
    return _weapon_paths(root) if root is not None and root.is_dir() else ()


@lru_cache(maxsize=2048)
def _weapon_metadata(path, root, game, _mtime_ns, _size):
    with read_only_tags(), ObjectDocument(path, tags_root=root, game=game, must_exist=True) as weapon:
        weapon_class, weapon_type = (str(name or '').strip().casefold() for name in weapon.get_weapon_names())
        return weapon_class, weapon_type, weapon.get_model_tag_path_full(), weapon.can_dual_wield()


def _matches_weapon(path, root, game, parsed, halo1_labels=()):
    from .preview import TAG_ERRORS

    try:
        stat = path.stat()
        weapon_class, weapon_type, model_path, dual_wieldable = _weapon_metadata(
            path, root, game, stat.st_mtime_ns, stat.st_size)
        if parsed.weapon_class == 'dual':
            # A weapon used in the dual stance can retain its ordinary weapon class.
            labels_match = dual_wieldable and parsed.weapon_type in {'any', weapon_type}
        elif game == 'halo1':
            labels_match = (parsed.weapon_type == weapon_type if parsed.weapon_type != 'any'
                            else parsed.weapon_class == 'any' or weapon_type in halo1_labels)
        else:
            labels_match = parsed.weapon_class in {'any', weapon_class} and parsed.weapon_type in {'any', weapon_type}
        # Placeholder tags (such as Halo 2's unarmed.weapon) can have valid weapon labels.
        if not labels_match or not model_path or not Path(model_path).is_file():
            return False
        if game == 'halo1':
            return True
        with read_only_tags(), ModelDocument(model_path, tags_root=root, game=game, must_exist=True) as model:
            render_path = model.get_render_model()
        return bool(render_path and Path(render_path).is_file())
    except TAG_ERRORS:
        return False


def _unit_paths(armature, graph_path):
    from .preview import _tag_file

    sources = (armature.get('foundry_source_object_tag', ''), armature.nwo.cinematic_object)
    candidates = [path for source in sources if source and (path := _tag_file(source)).is_file()]
    if not candidates and graph_path is not None:
        candidates = [path for ext in UNIT_EXTENSIONS if (path := graph_path.with_suffix(ext)).is_file()]
    return (path for path in dict.fromkeys(candidates) if path.suffix.lower() in UNIT_EXTENSIONS)


def _default_weapon(armature, graph_path):
    from .preview import TAG_ERRORS, _tag_project

    for path in _unit_paths(armature, graph_path):
        try:
            with _tag_project(path) as game, read_only_tags():
                root = Path(utils.get_tags_path()).resolve()
                with ObjectDocument(path, tags_root=root, game=game, must_exist=True) as unit:
                    default = next(iter(unit.get_unit_weapons()), None)
            if default is not None:
                return Path(default.Filename), root, game
        except TAG_ERRORS as exc:
            utils.print_warning(f'Could not read default weapon from {path.name}: {exc}')
    return None


def _halo1_weapon_labels(graph_path, mode, weapon_class):
    from .preview import _tag_project

    # Halo CE stores the class-to-label mapping in the unit animation graph.
    by_mode = defaultdict(set)
    with _tag_project(graph_path), read_only_tags(), AnimationGraphTag(path=graph_path) as graph:
        for unit in graph.block(graph.tag.root(), 'units'):
            seat = str(graph.value(unit, 'label')).casefold()
            for weapon in graph.block(unit, 'weapons'):
                if str(graph.value(weapon, 'name')).casefold() == weapon_class:
                    by_mode[seat].update(str(graph.value(kind, 'label')).casefold()
                                         for kind in graph.block(weapon, 'weapon types'))
    return by_mode.get(mode) or set().union(*by_mode.values())


def select_weapon(armature, graph_path, animation_name, override, *, weapon_class='any'):
    root, game = _preview_project(graph_path)
    if override.strip():
        path = override.strip().strip('"')
        if path.startswith('//'):
            path = bpy.path.abspath(path)
        path = Path(path)
        if not path.is_absolute():
            if root is None:
                raise ValueError('Select a Halo project or enter a full weapon tag path')
            path = root / path
        path = path.resolve()
        if path.suffix.lower() != '.weapon' or not path.is_file():
            raise ValueError(f'Choose an existing .weapon tag: {path}')
        return path

    parsed = utils.AnimationName(animation_name.casefold(), game=game)
    if weapon_class != 'any' and parsed.weapon_class != weapon_class:
        parsed.weapon_class = weapon_class
        parsed.weapon_type = 'any'
    halo1_labels = (_halo1_weapon_labels(graph_path, parsed.mode, parsed.weapon_class)
                    if game == 'halo1' and graph_path is not None and parsed.weapon_type == 'any'
                    and parsed.weapon_class != 'any' else ())
    default = _default_weapon(armature, graph_path)
    if default is not None and _matches_weapon(*default, parsed, halo1_labels):
        return default[0]
    if root is None or not root.is_dir() or parsed.weapon_class == parsed.weapon_type == 'any':
        return None
    return next((path for name in _weapon_paths(root)
                 if _matches_weapon(path := root / name, root, game, parsed, halo1_labels)), None)


@dataclass(frozen=True)
class VehicleSeat:
    path: Path
    variant: str
    marker: str = ''
    child: Path | None = None


def _vehicle_variants(path, root, game, default):
    if not path or game == 'halo1':
        return ((default, ()),)
    with ModelDocument(path, tags_root=root, game=game, must_exist=True) as model:
        variants = dict.fromkeys(name for name in (default, *model.get_model_variants()) if name)
        return tuple((variant, tuple(Path(child.child_object.Filename)
                                     for child in model.get_variant_children(variant)
                                     if child.child_object is not None))
                     for variant in variants) or (('', ()),)


def _vehicle_seat_order(seat, mode, root):
    relative = seat.path.relative_to(root)
    stem = seat.path.stem.casefold()
    label_prefixes = (stem + '_', stem + '-', stem + ' ')
    name_match = len(stem) if mode == stem or mode.startswith(label_prefixes) else 0
    short_prefix, separator, _ = mode.partition('-')
    abbreviated_match = separator and len(short_prefix) == 1 and stem.startswith(short_prefix)
    folders = tuple(part.casefold() for part in relative.parts[:2])
    vehicle_folder = folders[0] == 'vehicles' or folders == ('objects', 'vehicles')
    return (not bool(seat.marker), -name_match, not abbreviated_match, not vehicle_folder,
            seat.path.parent.name.casefold() != stem, len(relative.parts), relative.as_posix().casefold())


@lru_cache(maxsize=8)
def _vehicle_index(root, game):
    from .preview import TAG_ERRORS

    paths = sorted((Path(path) for path in utils.paths_in_dir(str(root), '.vehicle')),
                   key=lambda path: path.as_posix().casefold())
    tags = {}
    variants_by_path = {}
    with read_only_tags():
        for path in paths:
            try:
                with ObjectDocument(path, tags_root=root, game=game, must_exist=True) as obj:
                    model = obj.get_model_tag_path_full()
                    if not model or not Path(model).is_file():
                        continue
                    tags[path] = tuple((str(label).strip().casefold(), str(marker or '').strip())
                                       for label, marker in obj.get_vehicle_seats() if label)
                    default = obj.get_default_variant() or ''
                    variants_by_path[path] = ((default, ()),)
                    variants_by_path[path] = _vehicle_variants(model, root, game, default)
            except TAG_ERRORS as exc:
                utils.print_warning(f'Could not read vehicle seats or variants in {path.name}: {exc}')

    modes = defaultdict(dict)
    for path, variants in variants_by_path.items():
        for mode, marker in tags[path]:
            modes[mode][path] = VehicleSeat(path, variants[0][0], marker)
        for variant, children in variants:
            for child in children:
                for mode, marker in tags.get(child, ()):
                    modes[mode].setdefault(path, VehicleSeat(path, variant, marker, child))
    seats = {mode: tuple(sorted(vehicles.values(), key=lambda seat: _vehicle_seat_order(seat, mode, root)))
             for mode, vehicles in modes.items()}
    return seats, {path: variants[0][0] for path, variants in variants_by_path.items()}


@lru_cache(maxsize=256)
def _vehicle_animation_mode(name, game):
    return utils.AnimationName(name, game=game).mode


def _vehicle_seat_matches(root, game, animation_name):
    if root is None or not root.is_dir():
        return 'any', ()
    mode = _vehicle_animation_mode(animation_name_key(animation_name), game)
    if mode == 'any':
        return mode, ()
    seats, _ = _vehicle_index(root, game)
    return mode, seats.get(mode, ())


def uses_vehicle_seat(graph_path, animation_name):
    root, game = _preview_project(graph_path)
    return bool(_vehicle_seat_matches(root, game, animation_name)[1])


def vehicle_tag_paths(graph_path, animation_name):
    root, game = _preview_project(graph_path)
    if root is None or not root.is_dir():
        return ()
    _, matches = _vehicle_seat_matches(root, game, animation_name)
    _, paths = _vehicle_index(root, game)
    ordered = dict.fromkeys([*(seat.path for seat in matches), *paths])
    return tuple(path.relative_to(root).as_posix() for path in ordered)


def vehicle_search(properties, context, _edit_text):
    from .preview import TAG_ERRORS, _search_armature, resolve_preview_graph

    armature = _search_armature(properties, context)
    if armature is None:
        return ()
    try:
        graph, _ = resolve_preview_graph(armature, properties.graph_path, allow_missing=hasattr(properties, 'recompile'))
        return vehicle_tag_paths(graph, properties.animation_name)
    except TAG_ERRORS:
        return ()


def select_vehicle(graph_path, animation_name, override):
    root, game = _preview_project(graph_path)
    mode, matches = _vehicle_seat_matches(root, game, animation_name)
    if not matches:
        return None
    if not override.strip():
        return matches[0]

    from .preview import _tag_project

    value = override.strip().strip('"')
    path = (root / (bpy.path.abspath(value) if value.startswith('//') else value)).resolve()
    if path.suffix.lower() != '.vehicle' or not path.is_file():
        raise ValueError(f'Choose an existing .vehicle tag: {path}')
    with _tag_project(path) as game:
        seats, variants = _vehicle_index(Path(utils.get_tags_path()).resolve(), game)
        return next((seat for seat in seats.get(mode, ()) if seat.path == path),
                    VehicleSeat(path, variants.get(path, '')))


def _vehicle_seat_variant(seat):
    from ...tags.render_model import RenderModelMetadataTag
    from .preview import TAG_ERRORS, _tag_project

    # A seat can be enabled only in certain variants, such as the Falcon's bench.
    if seat.child is not None or not seat.marker or not seat.variant:
        return seat.variant
    try:
        with _tag_project(seat.path) as game, read_only_tags():
            if game == 'halo1':
                return seat.variant
            root = utils.get_tags_path()
            with ObjectDocument(seat.path, tags_root=root, game=game, must_exist=True) as vehicle:
                model_path = vehicle.get_model_tag_path_full()
            with ModelDocument(model_path, tags_root=root, game=game, must_exist=True) as model:
                variants = dict.fromkeys((seat.variant, *model.get_model_variants()))
                if len(variants) < 2:
                    return seat.variant
                with RenderModelMetadataTag(path=model.get_render_model(), tag_must_exist=True) as render:
                    regions = render.regions()
                    group = next((group for group in render.marker_groups() if group.name == seat.marker), None)
                if group is not None and all(marker.region_index >= 0 for marker in group.markers):
                    marker_permutations = {
                        (regions[m.region_index].name, regions[m.region_index].permutations[m.permutation_index].name)
                        for m in group.markers
                        if 0 <= m.region_index < len(regions)
                        and 0 <= m.permutation_index < len(regions[m.region_index].permutations)
                    }
                    for variant in variants:
                        allowed = model.get_variant_regions_and_permutations(variant, -1)
                        if not allowed or not marker_permutations.isdisjoint(allowed):
                            return variant
    except TAG_ERRORS as exc:
        utils.print_warning(f'Could not read the seat marker variants in {seat.path.name}: {exc}')
    return seat.variant


def load_vehicle(context, armature, seat, *, temporary=True, load_materials=True):
    from ..importer import _armature_attachment_markers

    with _companion_collection(context.scene, 'Animation Preview Vehicle', temporary) as collection:
        vehicle = _import_object(context, seat.path, collection, load_materials=load_materials,
                                 vehicle_variant=_vehicle_seat_variant(seat))
        seat_owner = vehicle
        if seat.child is not None:
            child_path = str(seat.child.relative_to(_preview_project(seat.path)[0])).casefold()
            seat_owner = next((ob for ob in collection.all_objects if ob.type == 'ARMATURE'
                               and str(Path(ob.nwo.cinematic_object)).casefold() == child_path), None)
        marker = _armature_attachment_markers(seat_owner).get(seat.marker) if seat_owner is not None else None
        context.view_layer.update()
        # Seat animations are relative to the seat. Move the vehicle, leaving the preview rig in place.
        offset = marker.matrix_world.inverted() @ vehicle.matrix_world if marker is not None else Matrix.Identity(4)
        vehicle.parent = armature
        vehicle.matrix_parent_inverse = offset
        vehicle.matrix_basis = Matrix.Identity(4)
    return seat_owner or vehicle, marker is not None


def load_weapon(context, armature, path, *, temporary=True, load_materials=True, graph_path=None,
                animation_name='', base_animation_name='', animation=None, bake_ik=True, mode_target=None):
    from .preview_weapon_ik import bake_weapon_ik

    _, game = _preview_project(graph_path)
    dual = animation_name and utils.AnimationName(animation_name.casefold(), game=game).weapon_class == 'dual'
    off_hand_weapon = None
    with _companion_collection(context.scene, 'Animation Preview Weapon', temporary) as collection:
        weapon = _import_object(context, path, collection, weapon_parent=armature, load_materials=load_materials)
        if dual:
            off_hand_weapon = _import_object(context, path, collection, weapon_parent=armature,
                                             weapon_left_hand=True, load_materials=load_materials)
    bake_weapon_ik(context, armature, weapon, graph_path, animation_name,
                   base_name=base_animation_name, animation=animation, enabled=bake_ik,
                   off_hand_weapon=off_hand_weapon, mode_target=mode_target)


def _sync_weapon_draw_frame(graph_path, animation_name, start, end, animation):
    from .preview import _tag_project, preview_clip_sources

    event_type = 'tertiary keyframe'
    if animation is not None:
        authored = [event.frame_frame for event in animation.animation_events
                    if event.event_type == FRAME_EVENT_TYPE and canonical_frame_event(event.frame_name) == event_type
                    and start <= event.frame_frame <= end]
        if authored:
            return min(authored)
    source = preview_clip_sources(graph_path)[0].get(animation_name_key(animation_name))
    path = source.path if source is not None else graph_path
    with _tag_project(path), read_only_tags(), AnimationGraphTag(path=path) as graph:
        offsets = graph.frame_event_offsets(animation_name, event_type)
    if animation is not None:
        offsets = (utils.blender_frame(offset) for offset in offsets)
    return next((start + offset for offset in offsets if 0 <= offset <= end - start), None)


def _key_weapon_draw(attachment, stow_target, start, draw_frame, temporary):
    hand = next((constraint for constraint in attachment.constraints
                 if constraint.type == 'COPY_TRANSFORMS' and constraint.target is not None), None)
    if hand is None or hand.target == stow_target:
        return
    hand_index = attachment.constraints.find(hand.name)
    stow = attachment.constraints.new(type='COPY_TRANSFORMS')
    stow.name = 'Stowed Weapon'
    stow.target = stow_target
    attachment.constraints.move(len(attachment.constraints) - 1, hand_index)
    hand.name = 'Drawn Weapon'
    hand.influence = 0.0
    hand.keyframe_insert(data_path='influence', frame=start)
    hand.influence = 1.0
    hand.keyframe_insert(data_path='influence', frame=draw_frame)
    data = attachment.animation_data
    curve = utils.get_fcurves(data.action, data.action_slot).find(hand.path_from_id('influence'))
    for key in curve.keyframe_points:
        key.interpolation = 'CONSTANT'
    if temporary:
        data.action[TEMP_KEY] = True


def _load_sync_class_weapon(context, armature, path, start, draw_frame, temporary, load_materials):
    from ..importer import _armature_attachment_markers, _weapon_attachment_markers
    from .preview import _tag_project

    with _companion_collection(context.scene, 'Animation Preview Weapon', temporary) as collection:
        weapon = _import_object(context, path, collection, weapon_parent=armature, load_materials=load_materials)
        if draw_frame is None or draw_frame <= start or weapon.parent is None:
            return weapon
        with _tag_project(path) as game, read_only_tags():
            with ObjectDocument(path, tags_root=utils.get_tags_path(), game=game, must_exist=True) as tag:
                stow_marker = tag.get_weapon_stow_anchor()
        body_markers = _armature_attachment_markers(armature)
        weapon_markers = _armature_attachment_markers(weapon)
        body_name, weapon_name = _weapon_attachment_markers(game, body_markers, weapon_markers,
                                                           stow=stow_marker, secondary=True)
        if not body_name:
            return weapon

        attachment = weapon.parent
        context.view_layer.update()
        # The hand and stow grips can be at different points on the weapon.
        # Express the hand-grip origin relative to the weapon's stow anchor.
        anchor = weapon_markers.get(weapon_name, weapon)
        stow_target = bpy.data.objects.new(f'{weapon.name}_stow_target', None)
        collection.objects.link(stow_target)
        stow_target.hide_set(True)
        stow_target.parent = body_markers[body_name]
        stow_target.matrix_basis = anchor.matrix_world.inverted_safe() @ attachment.matrix_world
        _key_weapon_draw(attachment, stow_target, start, draw_frame, temporary)
    return weapon


def _load_sync_weapon(context, armature, graph_path, action, participant, start, end, *, animation=None,
                      override='', temporary, load_materials, bake_ik=True):
    from .preview import TAG_ERRORS
    from .preview_weapon_ik import bake_weapon_ik

    _, game = _preview_project(graph_path)
    parsed = utils.AnimationName(participant.animation.casefold(), game=game)
    weapon_class = action.weapon_class.casefold()
    if weapon_class == 'any':
        weapon_class = parsed.weapon_class
    draw_frame = _sync_weapon_draw_frame(graph_path, participant.animation, start, end, animation)
    if weapon_class != 'any':
        weapon = select_weapon(armature, graph_path, participant.animation, override, weapon_class=weapon_class)
        if weapon is None:
            raise ValueError(f'No weapon matches the sync action weapon class {weapon_class}')
        weapon_rig = _load_sync_class_weapon(context, armature, weapon, start, draw_frame, temporary, load_materials)
        usages = ('primary_weapon', 'assassination')
    else:
        weapon_rig = _load_assassination_weapon(context, armature, graph_path, start, draw_frame,
                                               temporary, load_materials)
        usages = ('assassination',)
    if weapon_rig is not None:
        try:
            bake_weapon_ik(context, armature, weapon_rig, graph_path, participant.animation,
                           animation=animation, usages=usages, draw_frame=draw_frame, enabled=bake_ik)
        except TAG_ERRORS as exc:
            utils.print_warning(f'Could not bake weapon IK for {participant.animation}: {exc}')
    return weapon_class != 'any'


def _load_assassination_weapon(context, armature, graph_path, start, draw_frame, temporary, load_materials):
    from ...tags.model import ChildObject
    from ..importer import NWOImporter, _armature_attachment_markers, _matching_marker_name
    from .preview import _tag_project

    source = next(_unit_paths(armature, graph_path), None)
    if source is None:
        return
    with _tag_project(source) as game, read_only_tags():
        with ObjectDocument(source, tags_root=utils.get_tags_path(), game=game, must_exist=True) as unit:
            weapon = unit.get_assassination_weapon()
        if weapon is None:
            return
        reference, stow_marker, out_marker, anchor_marker = weapon
        body_markers = _armature_attachment_markers(armature)
        markers = {ob: name for name, ob in body_markers.items()}
        child = ChildObject(child_object=reference, child_variant_name='',
                            parent_marker=_matching_marker_name(out_marker, 'right_hand', markers.values()),
                            child_marker=anchor_marker)
        with _companion_collection(context.scene, 'Animation Preview Assassination Weapon', temporary) as collection:
            starting_materials = set(bpy.data.materials)
            importer = NWOImporter(context)
            importer.tag_render = True
            importer.tag_markers = True
            objects = importer.import_child_object(child, armature, markers, collection, False,
                                                   defer_parenting=False)
            if not objects:
                raise ValueError(f'Could not import assassination weapon {reference.RelativePathWithExtension}')
            _finish_imported_materials(context, importer, starting_materials, objects, load_materials)
            if draw_frame is not None and draw_frame > start and stow_marker in body_markers:
                attachment = next((ob for ob in objects if ob.parent == armature), None)
                if attachment is not None:
                    _key_weapon_draw(attachment, body_markers[stow_marker], start, draw_frame, temporary)
            return next((ob for ob in objects if ob.type == 'ARMATURE'), None)
