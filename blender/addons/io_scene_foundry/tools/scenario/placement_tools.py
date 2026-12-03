"""Batch tools for authored Reach scenario object placements."""
from itertools import groupby
import json
import math

import bpy
from mathutils import Matrix, Vector

from ... import utils
from ...coordinate_system import CoordinateSystem, placement_matrix
from ...scenario_object_identity import ObjectIdentifier
from ...tags.backend import read_only_tags
from ...tags.scenario import ScenarioDocument
from . import attachments, multiplayer_placements, object_edits, trigger_volumes
from .object_collections import ObjectCollections, source_key
from .objects import SCENARIO_OBJECT, placement_probe_property


def matches(ob, source):
    if ob.type != 'EMPTY' or ob.nwo.marker_type != SCENARIO_OBJECT or ob.nwo.get('runtime_read_only'):
        return False
    authored = ob.nwo.scenario_object_source_scenario
    return source_key(authored) == source if authored else not ob.nwo.scenario_child_scenario


def scenario_path(context):
    from . import scenario_save

    return trigger_volumes.source_path(scenario_save.toolbar_source(context))


def scenario_source(context):
    path, root = scenario_path(context)
    return source_key(path.relative_to(root))


def visible_placements(context):
    from . import workspaces

    path, root = scenario_path(context)
    source = source_key(path.relative_to(root))
    area = workspaces.main_view(context.window.screen) if context.window else context.area
    viewport = area.spaces.active if area and area.type == 'VIEW_3D' else None
    for ob in object_edits.markers(context.scene, root, candidates=context.view_layer.objects):
        if matches(ob, source) and not ob.hide_select and ob.visible_get(view_layer=context.view_layer, viewport=viewport):
            yield ob


def bsp_names(path, root):
    with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as doc:
        return tuple(ref.ShortName.casefold() if (ref := doc.reference(row, 'structure bsp')) else ''
                     for row in doc.block(doc.tag.root(), 'structure bsps'))


def origin_bsp(ob, names):
    region = utils.true_region(ob.nwo)
    if region and region in names:
        return region
    identity = ObjectIdentifier.decode(ob.nwo.scenario_object_identifier)
    index = getattr(identity, 'origin_bsp', -1)
    return names[index] if 0 <= index < len(names) else ''


def requires_structure_build(ob):
    identity = ObjectIdentifier.decode(ob.nwo.scenario_object_identifier)
    return isinstance(identity, ObjectIdentifier) and identity.source == 0


def validate_matrix(matrix):
    if not all(math.isfinite(value) for row in matrix for value in row):
        raise ValueError('Scenario object transforms must be finite')
    columns = tuple(matrix.col[index].to_3d() for index in range(3))
    lengths = tuple(column.length for column in columns)
    if min(lengths) <= 1e-6 or max(lengths) - min(lengths) > .0001:
        raise ValueError('Scenario objects require nonzero uniform scale')
    axes = tuple(column.normalized() for column in columns)
    if any(abs(axes[a].dot(axes[b])) > .0001 for a, b in ((0, 1), (0, 2), (1, 2))):
        raise ValueError('Scenario objects cannot store sheared transforms')


def affine_transform(action, convention, *, vector, angle=0., pivot=(0, 0, 0), offset=0.):
    if not all(math.isfinite(value) for value in (*vector, angle, *pivot, offset)):
        raise ValueError('Enter a finite transform')
    if action == 'TRANSLATE':
        return Matrix.Translation(convention.position(vector, world_units=True))
    axis = convention.direction(vector)
    if axis.length < 1e-6:
        raise ValueError('Enter a nonzero axis or plane normal')
    axis.normalize()
    point = Vector(pivot)
    if action == 'ROTATE':
        linear = Matrix.Rotation(angle, 4, axis)
    else:
        point += axis * convention.distance(offset, world_units=True)
        linear = Matrix.Identity(4)
        for row in range(3):
            for col in range(3):
                linear[row][col] -= 2 * axis[row] * axis[col]
    return Matrix.Translation(point) @ linear @ Matrix.Translation(-point)


def apply_matrices(context, pairs):
    from ..game_view_scene import same_matrix

    def depth(ob):
        level = 0
        while ob.parent is not None:
            ob = ob.parent
            level += 1
        return level

    originals = [(ob, ob.matrix_basis.copy()) for ob, _ in pairs]
    try:
        for _, layer in groupby(sorted(pairs, key=lambda pair: depth(pair[0])), key=lambda pair: depth(pair[0])):
            for ob, matrix in layer:
                ob.matrix_world = matrix
            context.view_layer.update()
        for (ob, expected), (_, before) in zip(pairs, originals):
            if not same_matrix(expected, ob.matrix_world):
                raise ValueError(f'{ob.name}: its parent or constraints prevent this transform')
            p0, r0, s0 = before.decompose()
            p1, r1, s1 = ob.matrix_basis.decompose()
            if (any(lock and abs(a-b) > 1e-5 for lock, a, b in zip(ob.lock_location, p0, p1))
                    or (any(ob.lock_rotation) and abs(r0.dot(r1)) < .999999)
                    or any(lock and abs(a-b) > 1e-5 for lock, a, b in zip(ob.lock_scale, s0, s1))):
                raise ValueError(f'{ob.name}: unlock the affected transform channels first')
    except Exception:
        for ob, matrix in originals:
            ob.matrix_basis = matrix
        context.view_layer.update()
        raise


def can_edit(context):
    from . import workspaces

    return (context.mode == 'OBJECT' and workspaces.mode(context.workspace) == 'OBJECTS'
            and utils.get_game() == 'reach')


def copy_matrix(context, matrix):
    validate_matrix(matrix)
    convention = CoordinateSystem.from_scene(context.scene.nwo)
    halo = placement_matrix(matrix, convention.to_world_scale, convention.to_halo_rotation, marker=True)
    context.window_manager.clipboard = json.dumps({'foundry_placement_matrix': [tuple(row) for row in halo]})


def paste_matrix(context):
    try:
        rows = json.loads(context.window_manager.clipboard)['foundry_placement_matrix']
        if len(rows) != 4 or any(len(row) != 4 for row in rows) or tuple(rows[3]) != (0, 0, 0, 1):
            raise ValueError
        halo = Matrix(rows)
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise ValueError('Copy a scenario object transform first') from exc
    validate_matrix(halo)
    convention = CoordinateSystem.from_scene(context.scene.nwo)
    return placement_matrix(halo, 1 / convention.to_world_scale, convention.from_halo_rotation, marker=True)


class NWO_OT_CopyScenarioTransform(bpy.types.Operator):
    bl_idname = 'nwo.copy_scenario_transform'
    bl_label = 'Copy Active Transform'
    bl_description = 'Copy the active scenario object’s world position, orientation and scale'

    @classmethod
    def poll(cls, context):
        return can_edit(context) and context.object is not None

    def execute(self, context):
        ob = context.object
        try:
            if not matches(ob, scenario_source(context)):
                raise ValueError('Select a placement in this scenario')
            context.view_layer.update()
            copy_matrix(context, ob.matrix_world)
        except (ValueError, OSError, RuntimeError) as exc:
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_ScenarioPlacementBSP(bpy.types.PropertyGroup):
    pass


class NWO_OT_TransformScenarioPlacements(bpy.types.Operator):
    bl_idname = 'nwo.transform_scenario_placements'
    bl_label = 'Transform Scenario Objects'
    bl_options = {'UNDO'}

    action: bpy.props.EnumProperty(items=(
        ('TRANSLATE', 'Translate', 'Move placements by an offset in Halo world units'),
        ('ROTATE', 'Rotate', 'Rotate positions and orientations together around an axis'),
        ('MIRROR', 'Reflect', 'Mirror positions and orientations across a plane'),
        ('ALIGN', 'Match Active Rotation', 'Match the active placement’s rotation while preserving position and scale'),
        ('PASTE', 'Apply Copied Transform', 'Apply the copied world transform to each selected placement')),
        options={'HIDDEN', 'SKIP_SAVE'})
    scope: bpy.props.EnumProperty(name='Affect', items=(
        ('SELECTED', 'Selected Objects', 'Transform the selected authored placements'),
        ('BSP', 'In BSP', 'Transform scenario-owned placements with this origin BSP'),
        ('ALL', 'All in Scene', 'Transform all scenario-owned placements for this scenario in this Blender scene')),
        options={'SKIP_SAVE'})
    bsp: bpy.props.StringProperty(name='Origin BSP', options={'SKIP_SAVE'})
    bsp_choices: bpy.props.CollectionProperty(type=NWO_ScenarioPlacementBSP, options={'HIDDEN', 'SKIP_SAVE'})
    translation: bpy.props.FloatVectorProperty(name='Offset (World Units)', subtype='XYZ', options={'SKIP_SAVE'})
    normal: bpy.props.FloatVectorProperty(name='Normal', subtype='XYZ', default=(0., 0., 1.), options={'SKIP_SAVE'})
    angle: bpy.props.FloatProperty(name='Angle', subtype='ANGLE', options={'SKIP_SAVE'})
    offset: bpy.props.FloatProperty(name='Plane Offset (World Units)', options={'SKIP_SAVE'})
    use_cursor: bpy.props.BoolProperty(name='Use 3D Cursor as Origin', options={'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        return can_edit(context)

    def invoke(self, context, event):
        if self.action in {'ALIGN', 'PASTE'}:
            return self.execute(context)
        try:
            names = bsp_names(*scenario_path(context))
            self.bsp_choices.clear()
            for name in names:
                if name:
                    self.bsp_choices.add().name = name
            ob = context.object
            if ob and ob.type == 'EMPTY' and ob.nwo.marker_type == SCENARIO_OBJECT:
                self.bsp = origin_bsp(ob, names)
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}
        return context.window_manager.invoke_props_dialog(self)

    def draw(self, context):
        layout = self.layout
        layout.prop(self, 'scope')
        if self.scope == 'BSP':
            layout.prop_search(self, 'bsp', self, 'bsp_choices')
        if self.action == 'TRANSLATE':
            layout.prop(self, 'translation')
        else:
            layout.prop(self, 'normal', text='Axis' if self.action == 'ROTATE' else 'Plane Normal')
            layout.prop(self, 'angle' if self.action == 'ROTATE' else 'offset')
            layout.prop(self, 'use_cursor')

    def execute(self, context):
        from ..game_view_sapien_objects import changed

        try:
            path, root = scenario_path(context)
            source = source_key(path.relative_to(root))
            group = self.action not in {'ALIGN', 'PASTE'}
            scope = self.scope if group else 'SELECTED'
            candidates = object_edits.markers(context.scene, root, candidates=context.selected_objects if scope == 'SELECTED' else None)
            selected = {ob for ob in candidates if matches(ob, source)}
            if scope != 'SELECTED':
                selected = {ob for ob in selected if not requires_structure_build(ob)}
            if scope == 'BSP':
                names = bsp_names(path, root)
                if not self.bsp or self.bsp.casefold() not in names:
                    raise ValueError('Choose an origin BSP')
                selected = {ob for ob in selected if origin_bsp(ob, names) == self.bsp.casefold()}
            active = context.view_layer.objects.active
            aligning = self.action == 'ALIGN'
            if aligning:
                if active not in selected or len(selected) < 2:
                    raise ValueError('Select at least two placements and make the reference placement active')
            if not selected:
                raise ValueError('No editable scenario objects match this scope')
            context.view_layer.update()
            pairs = []
            if group:
                transform = affine_transform(self.action, CoordinateSystem.from_scene(context.scene.nwo),
                    vector=self.translation if self.action == 'TRANSLATE' else self.normal, angle=self.angle,
                    pivot=context.scene.cursor.location if self.use_cursor else (0, 0, 0), offset=self.offset)
            elif aligning:
                validate_matrix(active.matrix_world)
                rotation = active.matrix_world.decompose()[1]
            else:
                copied = paste_matrix(context)
            targets = selected - {active} if aligning else selected
            for ob in sorted(targets, key=lambda ob: ob.name):
                if requires_structure_build(ob):
                    raise ValueError(f'{ob.name}: change its compiled placement in the BSP source and rebuild the BSP')
                if attachments.attached(ob):
                    if attachments.selected_ancestor(ob, selected) is not None:
                        # A selected child follows its parent, including when
                        # that parent is the alignment reference.
                        continue
                    raise ValueError(f'{ob.name}: move its attachment parent or detach the object first')
                if ob.library or ob.override_library or ob.name not in context.view_layer.objects:
                    raise ValueError(f'{ob.name}: use a local placement included in the active view layer')
                before = ob.matrix_world
                validate_matrix(before)
                if group:
                    after = transform @ before
                elif aligning:
                    after = Matrix.LocRotScale(before.translation, rotation, before.decompose()[2])
                else:
                    after = copied
                validate_matrix(after)
                pairs.append((ob, after))
            if not pairs:
                raise ValueError('Select an unattached placement to transform')
            changes_handedness = any(ob.matrix_world.is_negative != matrix.is_negative for ob, matrix in pairs)
            apply_matrices(context, pairs)
            if changes_handedness:
                changed(context=context)
        except (OSError, ReferenceError, RuntimeError, ValueError) as exc:
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_FindScenarioPlacements(bpy.types.Operator):
    bl_idname = 'nwo.find_scenario_placements'
    bl_label = 'Find Scenario Objects'
    bl_description = 'Select visible placements by name, tag path, editor folder, lighting group, Megalo label or multiplayer team'
    bl_options = {'UNDO'}

    query: bpy.props.StringProperty(name='Search', options={'SKIP_SAVE'})
    use_megalo_label: bpy.props.BoolProperty(name='Match Megalo Label', options={'SKIP_SAVE'})
    use_airprobe: bpy.props.BoolProperty(name='Match Light Airprobe', options={'SKIP_SAVE'})

    def label_choices(self, context, text):
        return getattr(self, '_labels', ())

    def probe_choices(self, context, text):
        return getattr(self, '_probes', ())

    airprobe: bpy.props.StringProperty(name='Light Airprobe', search=probe_choices, options={'SKIP_SAVE'},
        description='Use the exact lighting group name. Leave empty to find placements using automatic lighting')
    megalo_label: bpy.props.StringProperty(name='Megalo Label', search=label_choices, options={'SKIP_SAVE'},
        description='Match the whole label, ignoring letter case. Leave empty to find unlabelled multiplayer placements')
    owner_team: bpy.props.EnumProperty(name='Owner Team', items=multiplayer_placements.team_items(), default='ANY',
                                       options={'SKIP_SAVE'})
    extend: bpy.props.BoolProperty(name='Extend Selection', options={'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        return can_edit(context)

    def invoke(self, context, event):
        try:
            labels = {}
            probes = set()
            for ob in visible_placements(context):
                prop = placement_probe_property('reach', ob.nwo.scenario_object_type)
                if prop and (group := getattr(ob.nwo, prop)):
                    probes.add(group)
                field = multiplayer_placements.fields(ob.nwo.scenario_object_type).get(multiplayer_placements.LABEL)
                if field and (label := multiplayer_placements.value(ob.nwo, field)):
                    labels.setdefault(label.casefold(), label)
            self._labels = [labels[key] for key in sorted(labels)]
            self._probes = sorted(probes, key=str.casefold)
        except (OSError, RuntimeError, ValueError) as exc:
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}
        return context.window_manager.invoke_props_dialog(self)

    def draw(self, context):
        self.layout.prop(self, 'query', text='Name, Tag or Folder')
        self.layout.prop(self, 'use_airprobe')
        if self.use_airprobe:
            self.layout.prop(self, 'airprobe')
        self.layout.prop(self, 'use_megalo_label')
        if self.use_megalo_label:
            self.layout.prop(self, 'megalo_label')
        self.layout.prop(self, 'owner_team')
        self.layout.prop(self, 'extend')

    def execute(self, context):
        try:
            tokens = self.query.casefold().replace('\\', '/').split()
            label = self.megalo_label if self.use_megalo_label else None
            if not tokens and label is None and self.owner_team == 'ANY' and not self.use_airprobe:
                raise ValueError('Enter a search or choose a placement filter.')
            found = []
            for ob in visible_placements(context):
                if self.use_airprobe:
                    prop = placement_probe_property('reach', ob.nwo.scenario_object_type)
                    if not prop or getattr(ob.nwo, prop) != self.airprobe:
                        continue
                if not multiplayer_placements.matches(ob.nwo, label, self.owner_team):
                    continue
                text = ' '.join((ob.name, ob.nwo.marker_game_instance_tag_name, ob.nwo.scenario_editor_folder))
                text = text.casefold().replace('\\', '/')
                if all(token in text for token in tokens):
                    found.append(ob)
            if not found:
                raise ValueError('No visible scenario objects match this search')
            if not self.extend:
                for ob in context.selected_objects:
                    ob.select_set(False)
            for ob in found:
                ob.select_set(True)
            layer = context.view_layer.objects
            if layer.active not in found:
                layer.active = found[0]
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'INFO'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_AssignScenarioEditorFolder(bpy.types.Operator):
    bl_idname = 'nwo.assign_scenario_editor_folder'
    bl_label = 'Assign Editor Folder'
    bl_description = 'Move selected placements into the corresponding Outliner folders. Use parent/child to nest folders'
    bl_options = {'UNDO'}

    folder: bpy.props.StringProperty(name='Folder', options={'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        return can_edit(context) and bool(context.selected_objects)

    def invoke(self, context, event):
        if context.object and context.object.type == 'EMPTY':
            self.folder = context.object.nwo.scenario_editor_folder
        return context.window_manager.invoke_props_dialog(self)

    def execute(self, context):
        from ...tags.scenario_markers import block_fields
        from ..game_view_sapien_objects import changed
        from . import workspaces

        try:
            source = scenario_source(context)
            selected = [ob for ob in context.selected_objects if matches(ob, source)]
            if not selected:
                raise ValueError('Select scenario objects to organise')
            if any(ob.library or ob.override_library or len(ob.users_scene) > 1 for ob in selected):
                raise ValueError('Use local placements linked only to this scene')
            folder = self.folder.replace('\\', '/').strip().strip('/')
            parts = [part.strip() for part in folder.split('/')] if folder else []
            limit = block_fields('reach', 'editor folders')['name'].get('definition', 256)
            if any(not part or part in {'.', '..'} or len(part.encode('utf-8')) >= limit for part in parts):
                raise ValueError('Enter a valid editor folder path using parent/child names')
            folder = '/'.join(parts)
            prior = [(ob, ob.nwo.scenario_editor_folder, tuple(ob.users_collection)) for ob in selected]
            active = context.view_layer.objects.active
            created = []
            try:
                hierarchy = ObjectCollections(context.scene, source=source, created=created)
                for ob in selected:
                    hierarchy.place(ob, ob.nwo.scenario_object_type, folder, keep_other_collections=True)
                    ob.nwo.scenario_editor_folder = folder
                context.view_layer.update()
                workspaces.visibility_changed(None, context)
                for ob in selected:
                    ob.select_set(True)
                context.view_layer.objects.active = active
            except Exception:
                for ob, previous, memberships in prior:
                    for collection in memberships:
                        if ob.name not in collection.objects:
                            collection.objects.link(ob)
                    for collection in tuple(ob.users_collection):
                        if collection not in memberships:
                            collection.objects.unlink(ob)
                    ob.nwo.scenario_editor_folder = previous
                for collection in reversed(created):
                    bpy.data.collections.remove(collection)
                raise
            changed(context=context)
        except (OSError, RuntimeError, ReferenceError, ValueError) as exc:
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_MT_ScenarioPlacementTransforms(bpy.types.Menu):
    bl_label = 'Transform Objects'

    def draw(self, context):
        from .. import game_view, game_view_placement

        layout = self.layout
        layout.operator_context = 'INVOKE_DEFAULT'
        for action, label in (('TRANSLATE', 'Translate'), ('ROTATE', 'Rotate'), ('MIRROR', 'Reflect')):
            layout.operator('nwo.transform_scenario_placements', text=label).action = action
        layout.separator()
        layout.operator('nwo.transform_scenario_placements', text='Match Active Rotation').action = 'ALIGN'
        layout.operator('nwo.copy_scenario_transform', icon='COPYDOWN')
        layout.operator('nwo.transform_scenario_placements', text='Apply Copied Transform', icon='PASTEDOWN').action = 'PASTE'
        if game_view_placement.available(context):
            layout.separator()
            layout.operator('nwo.game_surface_place', text='Place on Surface', icon='PIVOT_CURSOR')
            if game_view_placement.floor_supported(game_view._live.session):
                layout.operator('nwo.game_surface_place', text='Drop to Floor', icon='TRIA_DOWN').floor = True


def draw(layout):
    row = layout.row(align=True)
    row.operator_context = 'INVOKE_DEFAULT'
    row.operator('nwo.find_scenario_placements', text='Find Objects', icon='VIEWZOOM')
    row.menu('NWO_MT_ScenarioPlacementTransforms', text='Transform')
    row.operator('nwo.assign_scenario_editor_folder', text='', icon='FILE_FOLDER')


classes = (NWO_ScenarioPlacementBSP, NWO_OT_CopyScenarioTransform, NWO_OT_TransformScenarioPlacements, NWO_OT_FindScenarioPlacements,
           NWO_OT_AssignScenarioEditorFolder, NWO_MT_ScenarioPlacementTransforms, multiplayer_placements.NWO_OT_CopyMultiplayerPlacement,
           multiplayer_placements.NWO_OT_FrameMultiplayerBoundary, multiplayer_placements.NWO_OT_AssignMapVariantParent)
