"""Scenario Object export, refresh and child-scenario selection."""
from pathlib import Path
from math import pi
from types import SimpleNamespace
import bpy
from mathutils import Euler, Matrix, Vector

from ... import utils, import_transform
from ...scenario_object_identity import ObjectIdentifier
from ...props.scenario_objects import authored_options, expansion_property
from ...tags.backend import read_only_tags
from ...tags.scenario import ScenarioDocument
from ...tags.scenario_objects import (ObjectExport, object_types, object_fields, native_field,
    placement_path, placement_identifier, replace_objects, authoring_property, supports_child_scenarios, bsp_references, object_identifier)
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


def gather_scenario_objects(context):
    objects = []
    mapping = utils.create_parent_mapping(context)
    with utils.DepsgraphRead():
        for instance in context.evaluated_depsgraph_get().object_instances:
            original = (instance.instance_object if instance.is_instance else instance.object).original
            parent = instance.parent if instance.is_instance else original
            if original.type != 'EMPTY' or original.nwo.marker_type != SCENARIO_OBJECT or utils.ignore_for_export_fast(original, mapping, parent):
                continue
            objects.append(SimpleNamespace(name=original.name, nwo=original.nwo,
                parent=original.parent, matrix_world=instance.matrix_world.copy()))
    return objects


def object_placement(ob, game, scenario):
    matrix = scenario_object_export_matrix(ob, game)
    scale = ob.matrix_world.to_scale()
    if game != 'halo1' and max(abs(value) for value in scale) - min(abs(value) for value in scale) > 0.0001:
        raise ValueError(f'{ob.name}: scenario objects require uniform scale')
    nwo = ob.nwo
    region = utils.true_region(nwo)
    origin = next((i for i, row in enumerate(scenario.block(scenario.tag.root(), 'structure bsps'))
                   if (ref := scenario.reference(row, 'structure bsp')) is not None and ref.ShortName == region), -1)
    parent = ob.parent
    parent_name = parent.name if game not in {'halo1', 'halo2'} and parent is not None and parent.nwo.marker_type == SCENARIO_OBJECT else ''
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
    return ObjectExport(nwo.scenario_object_type, ob.name, utils.relative_path(nwo.marker_game_instance_tag_name.strip()),
        tuple(position), (euler.z, -euler.y, euler.x), abs(scale.x), nwo.scenario_object_unique_name,
        authored_options(nwo, game), origin_bsp=origin, mirrored=placement.determinant() < 0,
        parent_name=parent_name, editor_folder=nwo.scenario_editor_folder,
        identifier=ObjectIdentifier.decode(getattr(nwo, 'scenario_object_identifier', '')) if game != 'halo1' else None,
        source_scenario=getattr(nwo, 'scenario_object_source_scenario', ''))


def export_scenario_objects(*, context=None, objects=None, scenario_path=None, tags_root=None, game=None):
    settings = utils.get_scene_props()
    game = game or utils.get_project(settings.scene_project).game
    enabled = {block for block, *_ in object_types(game) if getattr(settings, authoring_property(block))}
    if not enabled:
        return 0
    if objects is None:
        objects = gather_scenario_objects(context or bpy.context)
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
        prepared = [(scenario, objects_, [object_placement(ob, game, scenario) for ob in objects_])
                    for scenario, objects_ in targets]
        preserved = {p.identifier.uid for _, _, points in prepared for p in points if p.identifier is not None}
        for scenario, objects_, points in prepared:
            identities = replace_objects(scenario, points, enabled, ids, preserved, reserved_identifiers=keys)
            updates.extend((ob.nwo, identity, scenario.path) for ob, identity in zip(objects_, identities))
    # Store newly allocated IDs only after the tag transaction has succeeded.
    for nwo, identity, source in updates:
        nwo.scenario_object_identifier = identity.encode() if identity is not None else ''
        nwo.scenario_object_source_scenario = source if identity is not None else ''
    from ..haloscript_dropped_placements import exported
    exported(objects)
    return len(objects)


def read_scenario_objects(scenario, inherited_bsps=()):
    """Keep native authored settings for every supported placement category."""
    from ...tags.scenario_markers import editor_folder_name
    result = []
    root = scenario.tag.root()
    names = [str(scenario.value(row, 'name')) for row in scenario.block(root, 'object names')]
    for block, palette, extension, _ in object_types(scenario.game):
        # The game's current schema can include categories absent from older tags.
        if root.field(block) is None or root.field(palette) is None:
            continue
        definitions = [scenario.reference(row, 'name') for row in scenario.block(root, palette)]
        for index, row in enumerate(scenario.block(root, block)):
            type_index = scenario.value(row, 'type')
            if type_index == -1:
                continue # Sapien keeps unassigned rows; these are not object placements.
            if not 0 <= type_index < len(definitions) or definitions[type_index] is None:
                raise ValueError(f'{scenario.path}: {block}[{index}] has an invalid palette index')
            definition = definitions[type_index].RelativePathWithExtension
            name_index = scenario.value(row, 'name')
            unique_name = 0 <= name_index < len(names) and bool(names[name_index])
            name = names[name_index] if unique_name else f'{Path(definition).stem}:{index}'
            transform = placement_path(scenario.game, block)
            position = tuple(native_field(row, (*transform, 'position')).value.to_array())
            rotation = native_field(row, (*transform, 'rotation')).value
            scale = 1. if scenario.game == 'halo1' else native_field(row, ('object data', 'scale')).value or 1.
            options = {}
            for field in object_fields(scenario.game, block):
                native = native_field(row, field.path, required=False)
                if native is None:
                    continue
                value = native.value
                catalog = native.options()
                if catalog is not None:
                    value = sum(1 << bit for bit, _, enabled in catalog.flags if enabled) if catalog.is_flags else catalog.current
                elif field.kind == 'rgb_color':
                    value = tuple((value.value >> bit & 255) / 255 for bit in (16, 8, 0))
                elif field.kind == 'real_rgb_color':
                    value = (value.red, value.green, value.blue)
                elif field.kind in {'real_bounds', 'angle_bounds'}:
                    value = (value.lower, value.upper)
                elif hasattr(value, 'to_array'):
                    value = tuple(value.to_array())
                options[field.path] = value
            parent_index = -1
            mirrored = False
            folder = ''
            if scenario.game != 'halo1':
                owner = row.field('object data').as_struct()
                transform_flags = owner.field('transform flags')
                if transform_flags is not None:
                    mirrored = transform_flags.get_flag('mirrored')
                elif scenario.game == 'halo2':
                    mirrored = any(field.get_flag('mirrored') for field in owner.fields_all()
                        if field.type_name == 'word flags' and field.options() and any(name == 'mirrored' for _, name, _ in field.options().flags))
                if owner.field('parent id') is not None:
                    parent_index = owner.field('parent id').as_struct().field('parent object').value
                folder_field = owner.field('editor folder')
                if folder_field is not None:
                    folder = editor_folder_name(scenario, folder_field.value)
            result.append((ObjectExport(block, name, definition, position,
                (rotation.yaw, rotation.pitch, rotation.roll), scale, unique_name, options,
                mirrored=mirrored, editor_folder=folder,
                identifier=placement_identifier(scenario.game, block, index, row),
                source_scenario=scenario.path), parent_index, name_index))
    return result


def apply_object_properties(nwo, point, game):
    """Share authoring settings between the full importer and placement refresh."""
    nwo['scenario_object_native_axes'] = True
    nwo.marker_type = SCENARIO_OBJECT
    nwo.scenario_object_type = point.block
    nwo.marker_game_instance_tag_name = point.definition
    nwo.scenario_object_unique_name = point.unique_name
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


def object_import_matrix(point, parent_index, named, game):
    def native_world(point, parent_index, ancestors=()):
        yaw, pitch, roll = point.rotation
        local = Matrix.LocRotScale(Vector(point.position), Euler((roll, -pitch, yaw), 'ZYX'),
            Vector.Fill(3, -point.scale if point.mirrored else point.scale))
        if parent_index in named:
            if parent_index in ancestors:
                raise ValueError('Scenario object attachments contain a parent cycle')
            parent, grandparent = named[parent_index]
            return native_world(parent, grandparent, (*ancestors, parent_index)) @ local
        return local
    # The marker conversion already changes both world and local axes. The
    # model preview (source or compiled) uses the same scene convention.
    world = native_world(point, parent_index)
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


def refresh_scenario_objects(context, *, scenario_path=None, tags_root=None, game=None):
    settings = utils.get_scene_props()
    game = game or utils.get_project(settings.scene_project).game
    tags_root = Path(tags_root or utils.get_tags_path())
    scenario_path = Path(scenario_path or utils.get_asset_tag('.scenario', True))
    # Read everything before deleting any Blender placement. A broken tag leaves the scene intact.
    records = []
    visited = set()
    def read(path, child_name='', inherited_bsps=()):
        full_path = (tags_root / path).resolve()
        if full_path in visited:
            return
        visited.add(full_path)
        with ScenarioDocument(full_path, tags_root=tags_root, game=game, must_exist=True) as scenario:
            references = bsp_references(scenario) or inherited_bsps
            records.append((child_name, read_scenario_objects(scenario, references)))
            if supports_child_scenarios(game):
                key = 'child scenario' if game == 'halo1' else 'tag'
                for row in scenario.block(scenario.tag.root(), 'child scenarios'):
                    ref = scenario.reference(row, key)
                    if ref is not None and Path(ref.Filename).parent == (tags_root / scenario_path).resolve().parent:
                        read(Path(ref.RelativePathWithExtension), ref.ShortName, references)
    with read_only_tags():
        read(scenario_path)
    old = {ob for ob in context.scene.objects if ob.type == 'EMPTY' and ob.nwo.marker_type == SCENARIO_OBJECT}
    # Collection instances are also placements even when their source objects are not linked to the scene.
    with utils.DepsgraphRead():
        for instance in context.evaluated_depsgraph_get().object_instances:
            original = (instance.instance_object if instance.is_instance else instance.object).original
            if original.type == 'EMPTY' and original.nwo.marker_type == SCENARIO_OBJECT:
                old.add(original)
    old_collections = [collection for collection in context.scene.collection.children_recursive
                       if collection.get('nwo_scenario_object_placements')]
    generated = []
    from .object_collections import ObjectCollections, PATH
    old_nodes = list(dict.fromkeys(c for root in old_collections for c in root.children_recursive if c.get(PATH)))
    collections = []
    try:
        source = (tags_root / scenario_path).resolve().relative_to(tags_root.resolve())
        hierarchy = ObjectCollections(context.scene, source=source, created=collections, reuse=False,
                                      blocks=(point.block for _, rows in records for point, _, _ in rows))
        for child_name, placements in records:
            named = {}
            parents = []
            native_named = {name_index: (point, parent_index) for point, parent_index, name_index in placements if point.unique_name}
            for point, parent_index, name_index in placements:
                ob = bpy.data.objects.new(point.name, None)
                generated.append(ob)
                ob.empty_display_type = 'ARROWS'
                apply_object_properties(ob.nwo, point, game)
                ob.nwo.scenario_child_scenario = child_name
                ob.matrix_world = object_import_matrix(point, parent_index, native_named, game)
                hierarchy.place(ob, point.block, point.editor_folder)
                if point.unique_name:
                    named[name_index] = ob
                parents.append((ob, parent_index))
            for ob, parent_index in parents:
                if parent_index in named:
                    world = ob.matrix_world.copy()
                    ob.parent = named[parent_index]
                    ob.matrix_world = world
    except Exception:
        for ob in generated:
            bpy.data.objects.remove(ob, do_unlink=True)
        for collection in reversed(collections):
            bpy.data.collections.remove(collection)
        raise
    # Free original names before giving the imported objects their exact scripted names.
    for ob in old:
        bpy.data.objects.remove(ob, do_unlink=True)
    for old_collection in (*reversed(old_nodes), *old_collections):
        if not old_collection.all_objects:
            bpy.data.collections.remove(old_collection)
    hierarchy.restore_names()
    for ob, point in zip(generated, (p for _, placements in records for p, _, _ in placements)):
        ob.name = point.name
    return generated


class NWO_OT_ResetScenarioObjectID(bpy.types.Operator):
    bl_idname = 'nwo.reset_scenario_object_id'
    bl_label = 'Reset Object ID'
    bl_description = 'Give this copied or changed Scenario Object a new ID on its next export; live UID sync resumes after exporting and reloading the map'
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
    bl_description = 'Replace all Blender Scenario Object placements with placements and settings from the asset scenario and its child scenarios'
    bl_options = {'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.scene.nwo.asset_type == 'scenario' and utils.valid_nwo_asset(context) and utils.get_project() is not None

    def execute(self, context):
        try:
            objects = refresh_scenario_objects(context)
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        self.report({'INFO'}, f'Updated {len(objects)} scenario object placements')
        return {'FINISHED'}


_child_items = []
_airprobe_items = []


class NWO_OT_GetScenarioAirprobes(bpy.types.Operator):
    bl_idname = 'nwo.get_scenario_airprobes'
    bl_label = 'Scenario Airprobes'
    bl_description = 'Select a light airprobe from the asset scenario'
    bl_options = {'UNDO'}

    @classmethod
    def poll(cls, context):
        return utils.poll_project(cls) and context.object is not None

    def items(self, context):
        global _airprobe_items
        if not utils.current_project_valid():
            _airprobe_items = [('', 'None', 'Use automatic lighting')]
            return _airprobe_items
        names = []
        project = utils.get_project()
        path = utils.get_asset_tag('.scenario', True)
        if project and path and (Path(utils.get_tags_path()) / path).is_file():
            with read_only_tags(), ScenarioDocument(path, tags_root=utils.get_tags_path(),
                    game=project.game, must_exist=True) as scenario:
                block = scenario.tag.root().field('airprobes')
                if block is not None:
                    names = sorted({str(scenario.value(row, 'airprobe name')) for row in block.as_block()
                                    if scenario.value(row, 'airprobe name')})
        _airprobe_items = [('', 'None', 'Use automatic lighting')] + [(name, name, '') for name in names]
        return _airprobe_items

    airprobe: bpy.props.EnumProperty(name='Light Airprobe', items=items)

    def execute(self, context):
        if not utils.require_project(self):
            return {'CANCELLED'}
        nwo = context.object.nwo
        for field in object_fields(utils.get_project().game, nwo.scenario_object_type):
            if field.path[-1] == 'light airprobe name':
                setattr(nwo, field.property_name(), self.airprobe)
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
        layout.prop(nwo, 'scenario_editor_folder')
    groups = {}
    for field in object_fields(game, nwo.scenario_object_type):
        path = field.path[:-1]
        heading = ' / '.join(name.replace('_', ' ').removesuffix(' data').title() for name in field.path[:-1]) or 'Placement'
        if path not in groups:
            groups[path] = _expandable_box(layout, nwo, path, heading)
        box = groups[path]
        if box is None:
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
            row.prop(nwo, field.property_name())
            if field.path[-1] == 'variant name' and bpy.ops.nwo.get_model_variants.poll():
                row.operator_menu_enum('nwo.get_model_variants', 'variant', text='', icon='DOWNARROW_HLT')
            elif field.path[-1] == 'light airprobe name':
                row.operator_menu_enum('nwo.get_scenario_airprobes', 'airprobe', text='', icon='DOWNARROW_HLT')
