"""Scenario Object export, refresh and child-scenario selection."""
from collections import Counter, defaultdict
from dataclasses import replace
from functools import lru_cache
from pathlib import Path
from math import pi
from types import SimpleNamespace
import bpy
from mathutils import Euler, Matrix, Vector

from ... import utils, import_transform
from ...scenario_authoring_scope import clear_reach_authoring_coverage, require_reach_authoring_coverage
from ...scenario_object_identity import ObjectIdentifier
from ...props.scenario_objects import authored_options, expansion_property
from ...tags.backend import read_only_tags
from ...tags.scenario import ScenarioDocument
from ...tags.scenario_objects import (ObjectExport, object_types, object_fields, native_field,
    placement_path, placement_identifier, replace_objects, authoring_property, supports_child_scenarios,
    bsp_references, context_block, object_identifier)
from .targets import scenario_targets

SCENARIO_OBJECT = '_connected_geometry_marker_type_scenario_object'


def scenario_object_export_matrix(ob, game):
    matrix = utils.halo_transforms_matrix(ob.matrix_world, marker=True)
    if game not in {'halo3', 'halo3odst'} or ob.nwo.get('scenario_object_native_axes', False):
        return matrix
    # Older scenes stored an extra world-space quarter turn on H3/ODST
    # placements. Keep their export unchanged; new imports use native axes.
    result = Matrix.Rotation(-pi / 2, 4, 'Z') @ matrix
    result.translation = matrix.translation
    return result


def gather_scenario_objects(context, *, object_scope=None):
    objects = []
    mapping = utils.create_parent_mapping(context)
    with utils.DepsgraphRead():
        for instance in context.evaluated_depsgraph_get().object_instances:
            original = (instance.instance_object if instance.is_instance else instance.object).original
            parent = instance.parent if instance.is_instance else original
            if (original.type != 'EMPTY' or original.nwo.marker_type != SCENARIO_OBJECT
                    or utils.ignore_for_export_fast(original, mapping, parent, object_scope)):
                continue
            objects.append(SimpleNamespace(name=original.name, nwo=original.nwo,
                parent=original.parent, matrix_world=instance.matrix_world.copy()))
    return objects


def _imported_scenario_object_name(ob):
    imported = ob.nwo.get('scenario_object_imported_name')
    if imported and ob.name == imported['display']:
        return imported['tag']
    return ob.name


def _remember_scenario_object_name(nwo, point):
    # Blender object names are global, while tag names are local to a scenario.
    display_name = nwo.id_data.name
    if point.unique_name and display_name != point.name:
        nwo['scenario_object_imported_name'] = {'display': display_name, 'tag': point.name}
    else:
        nwo.pop('scenario_object_imported_name', None)


def _scenario_object_names(objects):
    names = {ob.name: _imported_scenario_object_name(ob) for ob in objects if ob.nwo.scenario_object_unique_name}
    counts = Counter(names.values())
    # Preserve name collisions between tags. Within one tag, keep Blender's
    # unique names if the source itself used the same name on multiple rows.
    return {display: tag if counts[tag] == 1 and tag not in names else display
            for display, tag in names.items()}


def object_placement(ob, game, scenario, *, names=None):
    matrix = scenario_object_export_matrix(ob, game)
    scale = ob.matrix_world.to_scale()
    if game != 'halo1' and max(abs(value) for value in scale) - min(abs(value) for value in scale) > 0.0001:
        raise ValueError(f'{ob.name}: scenario objects require uniform scale')
    nwo = ob.nwo
    region = utils.true_region(nwo)
    if hasattr(scenario, 'structure_names'):
        origin = next((i for i, name in enumerate(scenario.structure_names) if name == region), -1)
    else:
        origin = next((i for i, row in enumerate(scenario.block(scenario.tag.root(), 'structure bsps'))
                       if (ref := scenario.reference(row, 'structure bsp')) is not None and ref.ShortName == region), -1)
    parent = ob.parent
    parent_name = ''
    if game not in {'halo1', 'halo2'} and parent is not None and parent.nwo.marker_type == SCENARIO_OBJECT:
        parent_name = (names.get(parent.name, _imported_scenario_object_name(parent))
                       if names is not None else parent.name)
    if parent_name and parent.nwo.scenario_child_scenario != nwo.scenario_child_scenario:
        raise ValueError(f'{ob.name}: scenario object attachments must use the same scenario')
    position, rotation, _ = matrix.decompose()
    sign = -1 if ob.matrix_world.determinant() < 0 else 1
    placement = Matrix.LocRotScale(position, rotation, Vector(tuple(sign * abs(value) for value in scale)))
    if parent_name:
        if not parent.nwo.scenario_object_unique_name:
            raise ValueError(f'{ob.name}: the parent Scenario Object must have Unique Name enabled')
        parent_matrix = scenario_object_export_matrix(parent, game)
        parent_position, parent_rotation, _ = parent_matrix.decompose()
        parent_sign = -1 if parent.matrix_world.determinant() < 0 else 1
        parent_placement = Matrix.LocRotScale(parent_position, parent_rotation,
            Vector(tuple(parent_sign * abs(value) for value in parent.matrix_world.to_scale())))
        placement = parent_placement.inverted_safe() @ placement
    position, rotation, scale = placement.decompose()
    euler = rotation.to_euler('ZYX')
    managed_attachment = game == 'reach' and parent_name and nwo.get('scenario_marker_attachment')
    if managed_attachment:
        # The parent/marker relationship is authored; its displayed offset is
        # a derived preview and must never become a placement transform.
        position, euler, scale = Vector((0,0,0)), Euler((0,0,0)), Vector((1,1,1))
    from .node_poses import staged
    name = names.get(ob.name, ob.name) if names is not None else ob.name
    return ObjectExport(nwo.scenario_object_type, name, utils.relative_path(nwo.marker_game_instance_tag_name.strip()),
        tuple(position), (euler.z, -euler.y, euler.x), abs(scale.x), nwo.scenario_object_unique_name,
        authored_options(nwo, game), origin_bsp=origin, mirrored=False if managed_attachment else placement.determinant() < 0,
        parent_name=parent_name, editor_folder=nwo.scenario_editor_folder,
        identifier=ObjectIdentifier.decode(getattr(nwo, 'scenario_object_identifier', '')) if game != 'halo1' else None,
        source_scenario=getattr(nwo, 'scenario_object_source_scenario', ''),
        node_orientations=staged(nwo) if game == 'reach' else None,
        map_variant_parent=nwo.scenario_map_variant_parent if game == 'reach' and nwo.is_property_set('scenario_map_variant_parent') else None)


def _clear_missing_device_groups(scenario, placements, warnings):
    if not placements:
        return
    group_count = len(context_block(scenario, 'device groups'))
    for point in placements:
        missing = {}
        for field in object_fields(scenario.game, point.block):
            if field.index_block != 'device groups':
                continue
            index = point.options.get(field.path, -1)
            if index != -1 and not 0 <= index < group_count:
                missing[field.path] = -1
                warnings.append(f'{point.name}: {field.path[-1]} index {index} is missing from '
                                f'{scenario.path}. Exported with no group assigned to this field.')
        yield replace(point, options=point.options | missing) if missing else point


def export_scenario_objects(*, context=None, objects=None, scenario_path=None, tags_root=None, game=None,
                            new_scenario=False, object_scope=None):
    settings = utils.get_scene_props()
    game = game or utils.get_project(settings.scene_project).game
    enabled = {block for block, *_ in object_types(game) if getattr(settings, authoring_property(block))}
    if not enabled:
        return 0
    if game == 'reach' and not new_scenario:
        require_reach_authoring_coverage(settings, owners={authoring_property(block) for block in enabled})
    if objects is None:
        objects = gather_scenario_objects(context or bpy.context, object_scope=object_scope)
    objects = [ob for ob in objects if ob.nwo.scenario_object_type in enabled]
    from ..haloscript_dropped_placements import validate_export
    validate_export(objects)
    if game != 'halo1':
        owners = set()
        for ob in objects:
            owner = ob.nwo.as_pointer()
            if owner in owners:
                raise ValueError(f'{ob.name}: use Make Instances Real before exporting; each scenario placement needs its own saved object ID')
            owners.add(owner)
    updates = []
    warnings = []
    with scenario_targets(objects, scenario_path=scenario_path or utils.get_asset_tag('.scenario', True),
            tags_root=tags_root or utils.get_tags_path(), game=game, include_existing_children=True) as targets:
        ids = set()
        keys = set()
        if game != 'halo1':
            for scenario, _ in targets:
                for block, *_ in object_types(game):
                    if block not in enabled:
                        for row in scenario.block(scenario.tag.root(), block):
                            identity = object_identifier(row)
                            if identity is not None:
                                ids.add(identity.uid)
                                keys.add(identity.key)
        prepared = []
        for scenario, objects_ in targets:
            names = _scenario_object_names(objects_)
            points = [object_placement(ob, game, scenario, names=names) for ob in objects_]
            prepared.append((scenario, objects_, points))
        preserved = {p.identifier.uid for _, _, points in prepared for p in points if p.identifier is not None}
        for scenario, objects_, points in prepared:
            points = _clear_missing_device_groups(scenario, points, warnings)
            identities = replace_objects(scenario, points, enabled, ids, preserved, reserved_identifiers=keys,
                                         warn_missing_reference=warnings.append)
            updates.extend((ob, identity, scenario.path) for ob, identity in zip(objects_, identities))
    # Store newly allocated IDs only after the tag transaction has succeeded.
    for ob, identity, source in updates:
        nwo = ob.nwo
        nwo.scenario_object_identifier = identity.encode() if identity is not None else ''
        nwo.scenario_object_source_scenario = source if identity is not None else ''
    for warning in warnings:
        utils.print_warning(warning)
    from ..haloscript_dropped_placements import exported
    saved_objects = [ob for ob, identity, _ in updates if identity is not None]
    exported(saved_objects)
    return len(saved_objects)


def read_scenario_objects(scenario, inherited_bsps=()):
    from ...tags.scenario_object_edits import read_placements
    return read_placements(scenario, inherited_bsps)


def apply_object_properties(nwo, point, game):
    """Share authoring settings between the full importer and placement refresh."""
    nwo['scenario_object_native_axes'] = True
    nwo.marker_type = SCENARIO_OBJECT
    nwo.scenario_object_type = point.block
    nwo.marker_game_instance_tag_name = point.definition
    nwo.scenario_object_unique_name = point.unique_name
    if game == 'reach' and point.map_variant_parent is not None:
        nwo.scenario_map_variant_parent = point.map_variant_parent
    elif nwo.is_property_set('scenario_map_variant_parent'):
        nwo.property_unset('scenario_map_variant_parent')
    _remember_scenario_object_name(nwo, point)
    nwo.scenario_object_identifier = point.identifier.encode() if point.identifier is not None else ''
    nwo.scenario_object_source_scenario = point.source_scenario if point.identifier is not None else ''
    nwo.scenario_editor_folder = point.editor_folder
    for field in object_fields(game, point.block):
        if field.path not in point.options:
            continue
        value = point.options[field.path]
        if field.kind.endswith('_flags'):
            for i, name in enumerate(field.options):
                if not name.lower().startswith(('unused', 'obsolete')):
                    setattr(nwo, field.property_name(name), bool(value & (1 << i)))
        else:
            try:
                setattr(nwo, field.property_name(), str(value) if field.kind.endswith('_enum') else value)
            except (TypeError, ValueError) as exc:
                raise ValueError(f'{point.block}: cannot import {field.path}: {value!r}') from exc
    nwo.marker_game_instance_tag_variant_name = next(
        (value for path, value in point.options.items() if path[-1] == 'variant name'), '')
    if game == 'reach':
        from .node_poses import remember_saved
        remember_saved(nwo, point.node_orientations)


def object_world_matrix(point, parent_index, named, ancestors=()):
    yaw, pitch, roll = point.rotation
    local = Matrix.LocRotScale(Vector(point.position), Euler((roll, -pitch, yaw), 'ZYX'),
        Vector.Fill(3, -point.scale if point.mirrored else point.scale))
    if parent_index in named:
        if parent_index in ancestors:
            raise ValueError('Scenario object attachments contain a parent cycle')
        parent, grandparent = named[parent_index]
        return object_world_matrix(parent, grandparent, named, (*ancestors, parent_index)) @ local
    return local


def object_import_matrix(point, parent_index, named, game):
    # The marker conversion already changes both world and local axes. The
    # model preview (source or compiled) uses the same scene convention.
    world = object_world_matrix(point, parent_index, named)
    world.translation *= 100
    return import_transform.marker_matrix(world)


def recover_scenario_object_ids(context, *, scenario_path, tags_root, game, validate=None):
    """Link legacy markers without replacing geometry or overwriting edits.

    Old imports have no persistent identity. An unnamed marker must still match
    exactly one authored tag and world transform; names such as tree:12 are only
    display names and cannot prove identity after a placement list is reordered.
    """
    from collections import Counter
    from ...game.object_transform import key
    tags_root = Path(tags_root).resolve()
    candidates, visited = [], set()

    def read(path):
        full_path = (tags_root / path).resolve()
        if not full_path.is_relative_to(tags_root):
            raise ValueError('Scenario references must be inside the project tags folder')
        if full_path in visited:
            return
        visited.add(full_path)
        with ScenarioDocument(full_path, tags_root=tags_root, game=game, must_exist=True) as scenario:
            records = read_scenario_objects(scenario)
            named = {index: (point, parent) for point, parent, index in records if point.unique_name}
            for point, parent, _ in records:
                if point.identifier is not None:
                    candidates.append((point, object_import_matrix(point, parent, named, game)))
            if supports_child_scenarios(game):
                for row in scenario.block(scenario.tag.root(), 'child scenarios'):
                    ref = scenario.reference(row, 'child scenario' if game == 'halo1' else 'tag')
                    if ref is not None:
                        read(ref.RelativePathWithExtension)

    with read_only_tags():
        read(str(scenario_path).removesuffix('.scenario') + '.scenario')
    markers = [ob for ob in context.scene.objects if ob.type == 'EMPTY' and ob.nwo.marker_type == SCENARIO_OBJECT]
    def address(identity, source):
        return (identity.key, key(source)) if game == 'halo1' else identity.key
    identities = Counter(address(point.identifier, point.source_scenario) for point, _ in candidates)
    claimed = Counter()
    for ob in markers:
        try:
            identity = ObjectIdentifier.decode(ob.nwo.scenario_object_identifier)
        except ValueError:
            continue
        if identity is not None:
            claimed[address(identity, ob.nwo.scenario_object_source_scenario)] += 1

    pending, missing = [], 0
    for ob in markers:
        source = ob.nwo.scenario_object_source_scenario
        if ob.nwo.scenario_object_identifier and source:
            continue
        missing += 1
        # Newly kept drops acquire their identity by export. They must never
        # borrow an existing placement merely because their poses coincide.
        if ob.nwo.get('live_drop_kept', False):
            continue
        try:
            identity = ObjectIdentifier.decode(ob.nwo.scenario_object_identifier)
        except ValueError:
            continue
        definition = key(utils.relative_path(ob.nwo.marker_game_instance_tag_name))
        matches = []
        for point, world in candidates:
            if key(point.definition) != definition or source and key(point.source_scenario) != key(source):
                continue
            if identity is not None:
                if point.identifier.key == identity.key:
                    matches.append(point)
                continue
            if point.unique_name != ob.nwo.scenario_object_unique_name:
                continue
            if point.unique_name:
                if point.name.casefold() != ob.name.casefold():
                    continue
            elif any(abs(ob.matrix_world[r][c] - world[r][c]) > (.001 if c == 3 else .0001)
                     for r in range(3) for c in range(4)):
                continue
            matches.append(point)
        if len(matches) == 1:
            point = matches[0]
            identity_key = address(point.identifier, point.source_scenario)
            if identities[identity_key] == 1 and claimed[identity_key] == (1 if identity is not None else 0):
                pending.append((ob, point))
    # Two Blender copies must not both acquire the same placement identity.
    claims = Counter(address(point.identifier, point.source_scenario) for _, point in pending)
    # Automatic recovery must not publish IDs from a map that changed while
    # reading the scenario. Validate before changing any Blender properties.
    if validate is not None:
        validate()
    recovered = []
    for ob, point in pending:
        if claims[address(point.identifier, point.source_scenario)] != 1:
            continue
        ob.nwo.scenario_object_identifier = point.identifier.encode()
        ob.nwo.scenario_object_source_scenario = point.source_scenario
        recovered.append(ob)
    return recovered, missing - len(recovered)


def refresh_scenario_objects(context, *, scenario_path=None, tags_root=None, game=None, merge=None,
                             capture_rollback=False):
    settings = context.scene.nwo
    game = game or utils.get_project(settings.scene_project).game
    scoped = scenario_path is not None and game == 'reach'
    tags_root = Path(tags_root or utils.get_tags_path()).resolve()
    scenario_path = (tags_root / (scenario_path or utils.get_asset_tag('.scenario', True))).resolve()
    from .object_collections import ObjectCollections, PATH, ROOT, SOURCE, source_key, legacy_projects, belongs_to_project
    # Read everything before deleting any Blender placement. A broken tag leaves the scene intact.
    records = []
    visited = set()
    baselines = {}
    group_snapshot = None
    def read(path, child_name='', inherited_bsps=()):
        nonlocal group_snapshot
        full_path = (tags_root / path).resolve()
        if not full_path.is_relative_to(tags_root):
            raise ValueError('Scenario references must stay inside the project tags folder')
        if full_path in visited:
            return
        visited.add(full_path)
        with ScenarioDocument(full_path, tags_root=tags_root, game=game, must_exist=True) as scenario:
            if merge is not None:
                # An undo-save can read the previous tag through save history.
                # Bind these markers to the exact destination written by the merge.
                scenario._tag = scenario.api.TagFile.read_from_bytes(merge[0])
            references = bsp_references(scenario) or inherited_bsps
            placements = read_scenario_objects(scenario, references)
            records.append((child_name, placements))
            if game == 'reach':
                from ...tags import scenario_devices, scenario_object_edits
                from ...tags.scenario_resource_layout import object_layout
                baselines[str(full_path).casefold()] = dict(revision=scenario_object_edits.revision(scenario),
                    baseline=sorted({point.identifier.encode() for point, _, _ in placements if point.identifier}),
                    layout=object_layout(scenario), project_scoped=True)
                if full_path == scenario_path:
                    group_snapshot = scenario_devices.snapshot(scenario), scenario_devices.revision(scenario)
            if merge is None and supports_child_scenarios(game):
                key = 'child scenario' if game == 'halo1' else 'tag'
                for row in scenario.block(scenario.tag.root(), 'child scenarios'):
                    ref = scenario.reference(row, key)
                    if ref is not None and (scoped or Path(ref.Filename).parent == scenario_path.parent):
                        read(Path(ref.RelativePathWithExtension), ref.ShortName, references)
    with read_only_tags():
        read(scenario_path)
    sources = {source_key(path.relative_to(tags_root)) for path in visited}
    legacy_sources = legacy_projects(context.scene)
    foreign = {ob for c in context.scene.collection.children_recursive if scoped and c.get(ROOT)
               and not belongs_to_project(c, tags_root, legacy_sources) for ob in c.all_objects}
    def belongs(ob):
        if ob.type != 'EMPTY' or ob.nwo.marker_type != SCENARIO_OBJECT:
            return False
        if not scoped:
            return True
        return (ob not in foreign and source_key(ob.nwo.scenario_object_source_scenario) in sources
                and not ob.nwo.get('runtime_read_only') and not ob.nwo.get('live_drop_kept'))
    old = {ob for ob in context.scene.objects if belongs(ob)}
    # Collection instances are also placements even when their source objects are not linked to the scene.
    with utils.DepsgraphRead():
        for instance in context.evaluated_depsgraph_get().object_instances:
            original = (instance.instance_object if instance.is_instance else instance.object).original
            if belongs(original):
                old.add(original)
    if scoped:
        local = set(context.scene.objects)
        if any(ob not in local or ob.library or ob.override_library or len(ob.users_scene) != 1 for ob in old):
            raise ValueError('Make shared, linked or instanced scenario placements local to this scene before reloading')
    if merge is not None:
        from .object_edits import merged_references
        child, placements = records[0]
        placements = merged_references(old, placements, merge[1])
        records[0] = child, placements
        baselines[str(scenario_path).casefold()]['baseline'] = sorted({
            point.identifier.encode() for point, _, _ in placements if point.identifier is not None})
    old_collections = [collection for collection in context.scene.collection.children_recursive
                       if collection.get('nwo_scenario_object_placements')
                       and (not scoped or collection.get(SOURCE) in sources and belongs_to_project(collection, tags_root, legacy_sources))]
    if scoped:
        shared = {collection for scene in bpy.data.scenes if scene != context.scene
                  for collection in scene.collection.children_recursive}
        old_collections = [collection for collection in old_collections if collection not in shared]
    old_nodes = {c for root in old_collections for c in root.children_recursive if c.get(PATH)}
    from ..game_view_scene import Prepared
    prepared = Prepared(context.scene, context.scene, context.window)
    points = []
    try:
        source = scenario_path.relative_to(tags_root)
        # Child scenarios may already have their own imported objects tree.
        roots = {c.get(SOURCE) for c in old_collections if c.get(ROOT)} if scoped else set()
        owners = {source_key(source): source}
        categories = defaultdict(set)
        if not scoped:
            categories[source_key(source)] = set()
        for _, placements in records:
            for point, _, _ in placements:
                owner = source_key(point.source_scenario)
                if owner in roots:
                    owners[owner] = point.source_scenario
                else:
                    owner = source_key(source)
                categories[owner].add(point.block)
        hierarchies = {owner: ObjectCollections(context.scene, source=owners[owner], tags_root=tags_root, created=prepared.collections,
                       reuse=scoped, record=prepared.set, blocks=blocks) for owner, blocks in categories.items()}
        for child_name, placements in records:
            named = {}
            parents = []
            native_named = {name_index: (point, parent_index) for point, parent_index, name_index in placements if point.unique_name}
            for point, parent_index, name_index in placements:
                ob = bpy.data.objects.new(point.name, None)
                prepared.created.append(ob)
                points.append(point)
                ob.empty_display_type = 'ARROWS'
                apply_object_properties(ob.nwo, point, game)
                ob.nwo.scenario_child_scenario = child_name
                ob.matrix_world = object_import_matrix(point, parent_index, native_named, game)
                owner = source_key(point.source_scenario)
                hierarchy = hierarchies[owner if owner in roots else source_key(source)]
                hierarchy.place(ob, point.block, point.editor_folder)
                if point.unique_name:
                    named[name_index] = ob
                parents.append((ob, parent_index))
            for ob, parent_index in parents:
                if parent_index in named:
                    world = ob.matrix_world.copy()
                    ob.parent = named[parent_index]
                    ob.matrix_world = world
            if game == 'reach':
                from . import attachments
                attachments.prepare(context, [ob for ob, _ in parents])
        context.view_layer.update()
        if scoped:
            from .object_edits import refresh_bindings
            matches, detach = refresh_bindings(context, old, prepared.created, points)
    except Exception:
        prepared.rollback()
        raise
    rollback = None
    try:
        generated = prepared.created
        if scoped:
            from .object_edits import RefreshRollback, reuse_placements
            active = context.view_layer.objects.active
            selected = tuple(context.selected_objects)
            if merge is not None:
                rollback = RefreshRollback(context, prepared, old, detach)
            generated = reuse_placements(generated, points, matches, (*old_nodes, *old_collections))
            if matches:
                remaining = [stage for stage in prepared.created if stage not in matches]
                bpy.data.batch_remove(tuple(matches))
                prepared.created[:] = remaining
            old.difference_update(matches.values())
            if active in old:
                active = None
            selected = tuple(ob for ob in selected if ob not in old)
            for ob, world in detach:
                ob.parent = None
                ob.matrix_world = world
        # Free original names before giving the imported objects their exact scripted names.
        for ob in old:
            if rollback is not None:
                rollback.retire(ob)
            else:
                bpy.data.objects.remove(ob, do_unlink=True)
        if not scoped:
            # Remove descendants before their parents when rebuilding a legacy import.
            for collection in dict.fromkeys(c for root in old_collections for c in reversed(root.children_recursive)
                                            if c in old_nodes):
                if not collection.all_objects:
                    bpy.data.collections.remove(collection)
            for collection in old_collections:
                if not collection.all_objects:
                    bpy.data.collections.remove(collection)
            for hierarchy in hierarchies.values():
                hierarchy.restore_names()
        for ob, point in zip(generated, points):
            if ob.name != point.name:
                ob.name = f'Foundry Placement {ob.session_uid}'
        for ob, point in zip(generated, points):
            ob.name = point.name
            _remember_scenario_object_name(ob.nwo, point)
        if game == 'reach':
            from . import object_edits
            object_edits.accept_refresh(context.scene, scenario_path, tags_root, baselines, group_snapshot)
            if merge is None:
                clear_reach_authoring_coverage(settings, {authoring_property(block) for block, *_ in object_types(game)},
                                               sources if scoped else None)
        if scoped:
            layer = context.view_layer
            layer.update()
            for ob in selected:
                if layer.objects.get(ob.name) == ob:
                    ob.select_set(True, view_layer=layer)
            if active is not None and layer.objects.get(active.name) == active:
                layer.objects.active = active
    except Exception:
        if rollback is not None:
            rollback.restore()
        elif merge is not None:
            prepared.rollback()
        raise
    if capture_rollback:
        return generated, rollback
    if rollback is not None:
        rollback.finish()
    return generated


class NWO_OT_ResetScenarioObjectID(bpy.types.Operator):
    bl_idname = 'nwo.reset_scenario_object_id'
    bl_label = 'Reset Object ID'
    bl_description = 'Give this copied or changed Scenario Object an independent placement ID on its next sync or save'
    bl_options = {'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.object is not None and context.object.nwo.marker_type == SCENARIO_OBJECT

    def execute(self, context):
        context.object.nwo.scenario_object_identifier = ''
        context.object.nwo.scenario_object_source_scenario = ''
        return {'FINISHED'}


class NWO_OT_RefreshScenarioObjects(bpy.types.Operator):
    bl_idname = 'nwo.refresh_scenario_objects'
    bl_label = 'Update Scenario Objects From Tag'
    bl_description = 'Reload scenario placements and device groups from the saved scenario and its child scenarios'
    bl_options = {'UNDO'}

    scenario: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        if context.mode != 'OBJECT' or utils.get_project() is None:
            return False
        from .workspaces import mode
        return mode(context.workspace) == 'OBJECTS' or (
            context.scene.nwo.asset_type == 'scenario' and utils.valid_nwo_asset(context))

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(self, event, title='Reload Scenario Object Placements?',
            message='Any unsaved edits to these placements and device groups will be discarded.',
            confirm_text='Reload Placements')

    def execute(self, context):
        try:
            args = {}
            if self.scenario or utils.get_game() == 'reach':
                from .. import game_view
                from . import save_history, trigger_volumes
                path, root = trigger_volumes.source_path(self.scenario or utils.get_asset_tag('.scenario', True))
                view = game_view._live
                if view is not None and view.scene == context.scene:
                    raise ValueError('Stop Live View before reloading placements from the saved scenario tag')
                if self.scenario:
                    args = dict(scenario_path=path, tags_root=root, game='reach')
            placements = refresh_scenario_objects(context, **args)
            from . import multiplayer_placements
            multiplayer_placements.clear_preview()
            if self.scenario or utils.get_game() == 'reach':
                save_history.forget_external(context.scene, path)
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        self.report({'INFO'}, f'Reloaded {len(placements)} scenario object placements')
        return {'FINISHED'}


_child_items = []
_airprobe_items = []
_airprobe_numbers = {}


@lru_cache(maxsize=None)
def placement_probe_property(game, block):
    return next((field.property_name() for field in object_fields(game, block)
                 if field.path[-1] == 'light airprobe name'), None)


def placement_probe_source(context):
    from . import placement_tools, workspaces
    from .object_collections import foreign_objects

    root = Path(utils.get_tags_path()).resolve()
    ob = context.object
    game = utils.get_project().game
    if ob is None or ob.nwo.marker_type != SCENARIO_OBJECT or ob.nwo.get('runtime_read_only'):
        raise ValueError('Select a scenario placement to assign its lighting.')
    source = None
    if game == 'reach':
        if ob in foreign_objects(context.scene, root):
            raise ValueError('This placement belongs to another project.')
        owner = ob.nwo.scenario_object_source_scenario
        if workspaces.mode(context.workspace) == 'OBJECTS':
            path, _ = placement_tools.scenario_path(context)
            if owner and root / owner != path and not workspaces.editing_source(context.workspace, root / owner, children=True):
                raise ValueError('The selected placement belongs to another scenario.')
            source = path
        elif owner:
            source = owner
    if not source:
        source = utils.get_asset_tag('.scenario', True)
    if not source:
        raise ValueError('Choose the scenario for this placement first.')
    path = (root / source).resolve()
    if not path.is_relative_to(root) or path.suffix.lower() != '.scenario' or not path.is_file():
        raise ValueError('The placement’s scenario is unavailable in this project.')
    return path, root, game


def placement_probe_names(context, path, root, game):
    if game == 'reach':
        from . import airprobes
        collection = airprobes.collection_for(context.scene, path)
        if collection is not None:
            return {ob.nwo_airprobe.name for ob in collection.objects
                    if ob.type == 'EMPTY' and ob.nwo.marker_type == airprobes.tags.MARKER and ob.nwo_airprobe.name}
        with airprobes.source_document(context.scene, path, root) as doc:
            return {name for row in doc.block(doc.tag.root(), 'airprobes') if (name := doc.value(row, 'airprobe name'))}
    with read_only_tags(), ScenarioDocument(path, tags_root=root, game=game, must_exist=True) as doc:
        field = doc.tag.root().field('airprobes')
        if field is None:
            return set()
        return {name for row in field.as_block() if (name := doc.value(row, 'airprobe name'))}


class NWO_OT_GetScenarioAirprobes(bpy.types.Operator):
    bl_idname = 'nwo.get_scenario_airprobes'
    bl_label = 'Scenario Airprobes'
    bl_description = 'Choose a named lighting probe for this placement'
    bl_options = {'UNDO'}
    bl_property = 'airprobe'

    create: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})
    new_name: bpy.props.StringProperty(name='New Airprobe Name', options={'SKIP_SAVE'})

    @classmethod
    def description(cls, context, properties):
        if properties.create:
            return 'Create a named airprobe at the placement origin and assign it to this object'
        return cls.bl_description

    @classmethod
    def poll(cls, context):
        return utils.poll_project(cls) and context.object is not None

    def items(self, context):
        global _airprobe_items
        if context is None:
            return _airprobe_items
        names = getattr(self, 'choices', None)
        if names is None:
            try:
                names = placement_probe_names(context, *placement_probe_source(context)) if utils.current_project_valid() else ()
            except (OSError, RuntimeError, ValueError):
                names = ()
        automatic = 'AUTOMATIC'
        while automatic in names:
            automatic += '_'
        _airprobe_items = [(automatic, 'Automatic Lighting', 'Clear the named lighting assignment', 0)]
        for name in sorted(names, key=str.casefold):
            number = _airprobe_numbers.setdefault(name, len(_airprobe_numbers) + 1)
            _airprobe_items.append((name, name, '', number))
        return _airprobe_items

    airprobe: bpy.props.EnumProperty(name='Light Airprobe', items=items, options={'SKIP_SAVE'})

    def invoke(self, context, event):
        try:
            source = placement_probe_source(context)
            self.opened = (context.scene.session_uid, context.object.session_uid, source)
            self.choices = placement_probe_names(context, *source)
            if self.create:
                base = _imported_scenario_object_name(context.object) + '_probe'
                name, suffix = base, 2
                existing = {choice.casefold() for choice in self.choices}
                while name.casefold() in existing:
                    name = f'{base}_{suffix}'
                    suffix += 1
                self.new_name = name
                return context.window_manager.invoke_props_dialog(self)
            context.window_manager.invoke_search_popup(self)
            return {'RUNNING_MODAL'}
        except (OSError, RuntimeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

    def draw(self, context):
        self.layout.prop(self, 'new_name')

    def execute(self, context):
        if not utils.require_project(self):
            return {'CANCELLED'}
        try:
            source = placement_probe_source(context)
            ob = context.object
            if hasattr(self, 'opened') and self.opened != (context.scene.session_uid, ob.session_uid, source):
                raise ValueError('The scenario or placement changed. Open the airprobe picker again.')
            path, root, game = source
            prop = placement_probe_property(game, ob.nwo.scenario_object_type)
            if prop is None or not ob.is_editable:
                raise ValueError('This placement cannot be assigned a lighting probe.')
            if self.create:
                from . import airprobes, placement_tools
                if not placement_tools.can_edit(context):
                    raise ValueError('Open Halo Scenario Objects to create a placement airprobe.')
                airprobes.create_for_placement(context, path, root, ob, prop, self.new_name)
            else:
                automatic = self.properties.get('airprobe', 0) == 0
                name = '' if automatic else self.airprobe
                if not automatic and name not in placement_probe_names(context, *source):
                    raise ValueError('This airprobe is no longer available.')
                setattr(ob.nwo, prop, name)
        except (OSError, RuntimeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_SelectChildScenario(bpy.types.Operator):
    bl_idname = 'nwo.select_child_scenario'
    bl_label = 'Select Child Scenario'
    bl_description = 'Search scenario tags in the asset scenario folder'
    bl_options = {'UNDO'}
    bl_property = 'child_scenario'

    @classmethod
    def poll(cls, context):
        return utils.poll_project(cls) and utils.valid_nwo_asset(context)

    def items(self, context):
        if not utils.current_project_valid():
            return []
        return _child_items

    child_scenario: bpy.props.EnumProperty(name='Child Scenario', items=items)
    scene_property: bpy.props.StringProperty(options={'HIDDEN'})

    def invoke(self, context, event):
        if not utils.require_project(self):
            return {'CANCELLED'}
        global _child_items
        main = Path(utils.get_asset_tag('.scenario', True))
        folder = Path(utils.get_tags_path()) / main.parent
        _child_items = [(path.stem, path.stem, str(path)) for path in sorted(folder.glob('*.scenario')) if path.name.casefold() != main.name.casefold()]
        if not _child_items:
            self.report({'INFO'}, 'No child scenario tags found in the asset scenario folder')
            return {'CANCELLED'}
        context.window_manager.invoke_search_popup(self)
        return {'FINISHED'}

    def execute(self, context):
        if not utils.require_project(self):
            return {'CANCELLED'}
        if self.scene_property:
            setattr(utils.get_scene_props(), self.scene_property, self.child_scenario)
        else:
            if context.object is None:
                return {'CANCELLED'}
            context.object.nwo.scenario_child_scenario = self.child_scenario
        return {'FINISHED'}


def draw_child_scenario(layout, nwo, game):
    if supports_child_scenarios(game):
        row = layout.row(align=True)
        row.prop(nwo, 'scenario_child_scenario')
        row.operator('nwo.select_child_scenario', text='', icon='VIEWZOOM')


def _expandable_box(layout, nwo, path, title):
    box = layout.box()
    key = expansion_property(path)
    expanded = getattr(nwo, key)
    header = box.row(align=True)
    header.use_property_split = False
    header.alignment = 'LEFT'
    header.prop(nwo, key, text=title,
                icon='TRIA_DOWN' if expanded else 'TRIA_RIGHT', emboss=False)
    return box.column(align=True) if expanded else None


def draw_scenario_object(layout, nwo, game):
    from .object_authoring import draw as draw_authoring
    from . import multiplayer_placements
    draw_authoring(layout, bpy.context)
    if game == 'reach':
        from .object_authoring import controller
        if controller(bpy.context) is None and bpy.context.object:
            from .attachments import draw
            draw(layout, bpy.context, bpy.context.object)
    from ..haloscript_dropped_placements import draw as draw_kept_drop
    draw_kept_drop(layout, bpy.context)
    from ...ui.panel import draw_tag_path
    layout.prop(nwo, 'scenario_object_type')
    layout.prop(utils.get_scene_props(), authoring_property(nwo.scenario_object_type))
    draw_tag_path(layout, nwo, 'scenario_object_tag_name')
    layout.operator('nwo.import_game_instance_tag', text='Import Object Geometry', icon='IMPORT')
    layout.prop(nwo, 'scenario_object_unique_name')
    if game != 'halo1':
        if nwo.scenario_object_identifier:
            layout.operator('nwo.reset_scenario_object_id', icon='FILE_REFRESH')
        from .placement_tools import can_edit
        if game == 'reach' and can_edit(bpy.context):
            row = layout.row(align=True)
            row.operator_context = 'INVOKE_DEFAULT'
            row.operator('nwo.assign_scenario_editor_folder', text=nwo.scenario_editor_folder or 'Assign Editor Folder',
                         icon='FILE_FOLDER')
        else:
            layout.prop(nwo, 'scenario_editor_folder')
    groups = {}
    for field in object_fields(game, nwo.scenario_object_type):
        path = field.path[:-1]
        heading = ' / '.join(name.replace('_', ' ').removesuffix(' data').title() for name in field.path[:-1]) or 'Placement'
        if path not in groups:
            groups[path] = _expandable_box(layout, nwo, path, heading)
            if groups[path] is not None and game == 'reach' and path == multiplayer_placements.forge.GROUP:
                multiplayer_placements.draw_parent(groups[path], nwo)
        box = groups[path]
        if box is None:
            continue
        if game == 'reach' and path == multiplayer_placements.GROUP and field.path[-1] in multiplayer_placements.BOUNDARY_FIELDS:
            if field.path[-1] == multiplayer_placements.SHAPE:
                multiplayer_placements.draw_boundary(box, nwo)
                if can_edit(bpy.context) and bpy.context.active_object == nwo.id_data:
                    copy = box.row()
                    copy.operator_context = 'INVOKE_DEFAULT'
                    copy.operator('nwo.copy_multiplayer_placement', text='Copy Settings to Selected…', icon='COPYDOWN')
            continue
        if field.kind.endswith('_flags'):
            flags = _expandable_box(box, nwo, field.path, field.path[-1].title())
            if flags is None:
                continue
            for name in field.options:
                if not name.lower().startswith(('unused', 'obsolete')):
                    flags.prop(nwo, field.property_name(name))
        else:
            row = box.row(align=True)
            if game == 'reach' and field.index_block == 'device groups':
                from .devices import draw_assignment
                if draw_assignment(row, bpy.context, nwo, field): continue
            row.prop(nwo, field.property_name())
            if game == 'reach' and path == multiplayer_placements.forge.GROUP and field.path[-1] in {'parent marker', 'connection marker'}:
                picker = row.row(align=True)
                picker.enabled = (bpy.context.active_object == nwo.id_data and (field.path[-1] == 'connection marker'
                                  or bool(nwo.scenario_map_variant_parent) or not nwo.is_property_set('scenario_map_variant_parent')))
                picker.operator_context = 'INVOKE_DEFAULT'
                op = picker.operator('nwo.pick_attachment_marker', text='', icon='VIEWZOOM')
                op.map_variant = True
                op.field = field.path[-1]
            elif field.path[-1] == 'variant name' and bpy.ops.nwo.get_model_variants.poll():
                row.operator_menu_enum('nwo.get_model_variants', 'variant', text='', icon='DOWNARROW_HLT')
            elif field.path[-1] == 'light airprobe name':
                if game == 'reach':
                    row.operator_context = 'INVOKE_DEFAULT'
                    row.operator('nwo.get_scenario_airprobes', text='', icon='VIEWZOOM')
                    if can_edit(bpy.context):
                        row.operator('nwo.get_scenario_airprobes', text='', icon='ADD').create = True
                else:
                    row.operator_menu_enum('nwo.get_scenario_airprobes', 'airprobe', text='', icon='DOWNARROW_HLT')
