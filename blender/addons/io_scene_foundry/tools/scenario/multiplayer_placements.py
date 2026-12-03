"""Reach multiplayer placement filters, boundary previews and batch edits."""
from dataclasses import dataclass
from functools import lru_cache
import json
from math import cos, isfinite, sin, tau
from pathlib import Path

import bpy
import gpu
from mathutils import Matrix, Vector

from ... import utils
from ...coordinate_system import CoordinateSystem, axis_rotation
from ...tags.scenario_objects import object_fields, object_types
from ...tags import scenario_map_variant_parents as forge
from .objective_overlay import Overlay


GROUP = ('multiplayer data',)
SHAPE = 'boundary shape'
WIDTH = 'boundary width or radius'
LENGTH = 'boundary box length'
TOP = 'boundary positive height'
BOTTOM = 'boundary negative height'
LABEL = 'megalo label'
TEAM = 'owner team'
ORDER = 'spawn order'
DIMENSIONS = {'unused': (), 'sphere': (WIDTH,), 'cylinder': (WIDTH, TOP, BOTTOM),
              'box': (WIDTH, LENGTH, TOP, BOTTOM)}
BOUNDARY_FIELDS = {SHAPE, WIDTH, LENGTH, TOP, BOTTOM}
SIZE_FIELDS = (WIDTH, LENGTH, TOP, BOTTOM)
_boundary_overlay = Overlay()
_circle = tuple((cos(i * tau / 64), sin(i * tau / 64)) for i in range(64))
_prepared = {}


@dataclass(frozen=True)
class BoundaryDefaults:
    shape: str = 'unused'
    dimensions: tuple = (0., 0., 0., 0.)
    fixed: bool = False
    offset: tuple = (0., 0., 0.)
    marker: str = ''


@dataclass
class PreviewSource:
    key: tuple
    revision: tuple | None
    defaults: BoundaryDefaults | None = None
    error: str = ''
    live_request: tuple | None = None
    live_center: tuple | None = None
    live_due: float = 0.


@lru_cache(maxsize=None)
def fields(block):
    if not any(name == block for name, *_ in object_types('reach')):
        return {}
    return {f.path[-1]: f for f in object_fields('reach', block) if f.path[:-1] == GROUP}


def value(nwo, field):
    return getattr(nwo, field.property_name())


def enum_name(nwo, field):
    try:
        index = int(value(nwo, field))
    except (TypeError, ValueError):
        return None
    return field.options[index] if 0 <= index < len(field.options) else None


def team_items():
    return (('ANY', 'Any Team', ''), *((name, name.title(), '') for name in fields('scenery')[TEAM].options))


def matches(nwo, label, team):
    if label is None and team == 'ANY':
        return True
    props = fields(nwo.scenario_object_type)
    if label is not None and (LABEL not in props or value(nwo, props[LABEL]).casefold() != label.casefold()):
        return False
    return team == 'ANY' or TEAM in props and enum_name(nwo, props[TEAM]) == team


def boundary_size(nwo, defaults=None):
    props = fields(nwo.scenario_object_type)
    shape = enum_name(nwo, props[SHAPE]) if SHAPE in props else None
    if shape == 'unused' and defaults is not None:
        shape = defaults.shape
    names = DIMENSIONS.get(shape, ())
    dimensions = tuple(value(nwo, props[name]) for name in names)
    if defaults is not None:
        dimensions = tuple(authored if authored != 0. else defaults.dimensions[SIZE_FIELDS.index(name)]
                           for name, authored in zip(names, dimensions))
    if not dimensions or not all(map(isfinite, dimensions)):
        return None
    return (shape, *dimensions)


@lru_cache(maxsize=8)
def boundary_lines(size):
    """Line pairs in Halo local world units, shared by drawing and framing."""
    shape, width, *rest = size
    if width < 0:
        return ()
    lines = []

    def ring(points):
        for i, point in enumerate(points):
            lines.extend((points[i - 1], point))

    if shape == 'sphere':
        circle = [(x * width, y * width) for x, y in _circle]
        ring([(x, y, 0.) for x, y in circle])
        ring([(x, 0., z) for x, z in circle])
        ring([(0., y, z) for y, z in circle])
    else:
        if shape == 'box':
            length, top, bottom = rest
            if length < 0:
                return ()
            footprint = [(x * width / 2, y * length / 2) for x, y in ((-1, -1), (1, -1), (1, 1), (-1, 1))]
        else:
            top, bottom = rest
            footprint = [(x * width, y * width) for x, y in _circle]
        if -bottom > top:
            return ()
        for z in (-bottom, top):
            ring([(x, y, z) for x, y in footprint])
        for x, y in footprint[::len(footprint) // 4]:
            lines.extend(((x, y, -bottom), (x, y, top)))
    return tuple(lines)


def preview_key(context):
    from .objects import SCENARIO_OBJECT
    ob = context.active_object
    if (ob is None or ob.type != 'EMPTY' or ob.nwo.marker_type != SCENARIO_OBJECT or ob.nwo.get('runtime_read_only')
            or not ob.select_get(view_layer=context.view_layer)):
        return None
    return (context.scene.session_uid, ob.session_uid, Path(utils.get_tags_path()), ob.nwo.scenario_object_tag_name)


def read_defaults(context, root, definition):
    from blam_tags import TagFile
    from ...tags.scenario_attachment_markers import field
    from . import attachments, node_poses
    if not definition:
        return BoundaryDefaults()
    path = root / definition
    if not path.is_relative_to(root) or '..' in Path(definition).parts:
        raise ValueError('The object tag is outside the scenario project')
    tag = TagFile.read(path)
    data = field(tag.root(), 'multiplayer object')
    if data is None or not len(data.as_block()):
        return BoundaryDefaults()
    row = data.as_block()[0]
    center = row.field('boundary center marker').value
    offset = (0., 0., 0.)
    if center:
        ob = context.active_object
        model = attachments.catalog(context, ob).get(definition)
        entries = model['markers'].get(center)
        if not entries:
            raise ValueError(f'Boundary center marker {center!r} is absent from the object’s render model.')
        node, location, _rotation, *_ = entries[0]
        pose = node_poses.stored_pose(context.scene, ob)
        offset = tuple(attachments.node_matrix(model, node, pose if pose and pose.node_count else None) @ Vector(location))
    return BoundaryDefaults(row.field('boundary shape').value, tuple(row.field(name).value for name in
        ('boundary width/radius', 'boundary box length', 'boundary +height', 'boundary -height')),
        'fixed boundary orientation' in row.field('flags').value, offset, center or '')


def prepare_preview(context):
    """Resolve the active object's tag once outside the viewport draw callback."""
    from . import node_poses, object_edits
    from blam_tags import BlamTagsError
    key = preview_key(context)
    window = context.window.as_pointer()
    if key is None:
        _prepared.pop(window, None)
        return
    root, definition = key[2:]
    path = root / definition
    revision = None
    if definition and path.is_relative_to(root) and '..' not in Path(definition).parts:
        try:
            stat = path.stat()
            ob = context.active_object
            source = ob.nwo.scenario_object_source_scenario
            placement = root / source
            source_stat = placement.stat() if source and placement.is_file() else None
            revision = (stat.st_mtime_ns, stat.st_size, ob.nwo.get(node_poses.POSE), ob.nwo.scenario_object_identifier,
                        source, source_stat.st_mtime_ns if source_stat else None)
        except OSError:
            pass
    cached = _prepared.get(window)
    if cached and cached.key == key and cached.revision == revision:
        return
    result = PreviewSource(key, revision)
    try:
        if object_edits.markers(context.scene, root, candidates=(context.active_object,)):
            result.defaults = read_defaults(context, root, definition)
    except (BlamTagsError, OSError, RuntimeError, ValueError) as exc:
        result.error = str(exc)
    _prepared[window] = result
    for area in context.screen.areas:
        if area.type in {'VIEW_3D', 'PROPERTIES'}:
            area.tag_redraw()


def clear_preview():
    _prepared.clear()
    _boundary_overlay.clear()


def collections_changed(depsgraph):
    if _prepared and depsgraph.id_type_updated('COLLECTION'):
        _prepared.clear()


def live_request(context, ready, controller):
    from ..game_view import _live as live
    from . import node_poses, workspaces
    if (not ready or not ready.defaults or not ready.defaults.marker or not controller or not live
            or live.sapien_sync is not controller
            or live.window != context.window or live.scene != context.scene or live.suspended or controller.failed
            or controller.closed or workspaces.mode(context.workspace) != 'OBJECTS'
            or not context.workspace.nwo_scenario_object_visibility.show_multiplayer_boundary
            or ready.key != preview_key(context)):
        return None
    ob = context.active_object
    identity, source = ob.nwo.scenario_object_identifier, ob.nwo.scenario_object_source_scenario
    if not identity or not source or ready.key[2] / source != controller.root / controller.source:
        return None
    return (ready.key, ready.revision, (live.session.pid, live.map, live.connections), identity,
            ready.defaults.marker, tuple(tuple(row) for row in ob.matrix_world), ob.nwo.get(node_poses.POSE))


def preview_request(context, controller, now):
    from . import workspaces
    if (context.window is None or workspaces.mode(context.workspace) != 'OBJECTS'
            or not isinstance(context.space_data, bpy.types.SpaceView3D)
            or not context.space_data.overlay.show_overlays):
        return None
    ready = _prepared.get(context.window.as_pointer())
    if not ready or now < ready.live_due:
        return None
    if request := live_request(context, ready, controller):
        ready.live_due = now + .2
        return request


def preview_center(placements, request, deadline):
    from ...game.object_transform import key
    from ...game.sapien_reference_frames import marker_center
    source, _, _, identity, marker, *_ = request
    point = placements.model.get(identity) if placements else None
    if point is not None and key(point.definition) == key(source[3]):
        try:
            return request, marker_center(placements, identity, marker, deadline)
        except (KeyError, OSError, ValueError, RuntimeError):
            pass
    return request, None


def consume_preview(context, controller, payload):
    if context.window is None:
        return
    request, center = payload
    ready = _prepared.get(context.window.as_pointer())
    if ready and request == live_request(context, ready, controller):
        if (ready.live_request, ready.live_center) != (request, center):
            ready.live_request, ready.live_center = request, center
            controller.view.area.tag_redraw()


def current_live_center(context, ready):
    from .. import game_view
    controller = getattr(game_view._live, 'sapien_sync', None)
    if ready.live_request is not None and ready.live_request == live_request(context, ready, controller):
        return ready.live_center


def selected_boundary(context, viewport, *, prepare=True):
    from . import workspaces
    if prepare:
        prepare_preview(context)
    ready = _prepared.get(context.window.as_pointer())
    if not ready or ready.key != preview_key(context) or ready.defaults is None:
        return None
    root = ready.key[2]
    defaults = ready.defaults
    ob = context.active_object
    if not ob.visible_get(view_layer=context.view_layer, viewport=viewport):
        return None
    source = ob.nwo.scenario_object_source_scenario
    if not source or not workspaces.editing_source(context.workspace, root / source, children=True):
        return None
    size = boundary_size(ob.nwo, defaults)
    if size is None or not boundary_lines(size):
        return None
    coordinates = CoordinateSystem.from_scene(context.scene.nwo)
    # The boundary dimensions are absolute world units, even for a scaled placement.
    world = ob.matrix_world
    rotation = Matrix.Identity(4) if defaults.fixed else world.to_quaternion().to_matrix().to_4x4()
    matrix = rotation @ axis_rotation(coordinates.from_halo_rotation) @ Matrix.Scale(coordinates.distance(1, world_units=True), 4)
    center = current_live_center(context, ready)
    matrix.translation = (coordinates.position(center, world_units=True) if center is not None
                          else world @ coordinates.position(defaults.offset, world_units=True))
    return size, matrix


def draw_overlay(context):
    display = context.workspace.nwo_scenario_object_visibility
    if not display.show_multiplayer_boundary:
        return
    boundary = selected_boundary(context, context.space_data, prepare=False)
    if boundary is None:
        return
    size, matrix = boundary
    with gpu.matrix.push_pop():
        gpu.matrix.multiply_matrix(matrix)
        _boundary_overlay.draw_geometry(size, lambda: (boundary_lines(size),), (True,),
                                        ((0.30, 0.84, 1.0, 1.0),), (2.0,), xray=display.multiplayer_boundary_in_front)


def draw_boundary(layout, nwo):
    from . import workspaces
    props = fields(nwo.scenario_object_type)
    shape = enum_name(nwo, props[SHAPE])
    layout.prop(nwo, props[SHAPE].property_name(), text='Boundary Shape')
    context = bpy.context
    in_workspace = workspaces.mode(context.workspace) == 'OBJECTS' and context.active_object == nwo.id_data
    previewing = in_workspace and context.workspace.nwo_scenario_object_visibility.show_multiplayer_boundary
    ready = _prepared.get(context.window.as_pointer()) if previewing else None
    if ready and ready.key != preview_key(context):
        ready = None
    defaults = ready.defaults if ready else None
    if shape == 'unused' and defaults and defaults.shape != 'unused':
        shape = defaults.shape
        layout.label(text=f'{shape.title()} from object tag', icon='OBJECT_DATA')
    labels = {WIDTH: 'Width' if shape == 'box' else 'Radius', LENGTH: 'Length', TOP: 'Top', BOTTOM: 'Bottom'}
    for name in DIMENSIONS.get(shape, ()):
        row = layout.row(align=True)
        row.prop(nwo, props[name].property_name(), text=f'{labels[name]} (WU)')
        if defaults and value(nwo, props[name]) == 0. and (inherited := defaults.dimensions[SIZE_FIELDS.index(name)]):
            row.label(text=f'Tag {inherited:g}')
    if in_workspace:
        row = layout.row(align=True)
        row.prop(context.workspace.nwo_scenario_object_visibility, 'show_multiplayer_boundary')
        if previewing:
            row.prop(context.workspace.nwo_scenario_object_visibility, 'multiplayer_boundary_in_front', text='', icon='XRAY')
        row.operator('nwo.frame_multiplayer_boundary', text='', icon='VIEWZOOM')
        if ready and ready.error:
            layout.label(text=ready.error, icon='ERROR')
        elif ready and defaults and defaults.marker:
            layout.label(text=f'Live marker · {defaults.marker}' if current_live_center(context, ready) is not None
                         else f'Blender marker · {defaults.marker}', icon='CONSTRAINT')
        elif defaults and shape == 'unused':
            layout.label(text='This placement has no boundary')


@dataclass(frozen=True)
class ParentChoice:
    identity: str
    definition: str
    object_uid: int | None


def parent_candidates(context, *, include_saved=False, lookup=''):
    from . import object_edits, placement_tools
    from .object_collections import source_key
    child = context.active_object
    root = Path(utils.get_tags_path()).resolve()
    source = child.nwo.scenario_object_source_scenario
    path = (root / source).resolve() if source else placement_tools.scenario_path(context)[0]
    if not path.is_relative_to(root):
        raise ValueError('The placement belongs to another project.')
    local = [ob for ob in object_edits.markers(context.scene, root)
             if placement_tools.matches(ob, source_key(path.relative_to(root)))]
    if child not in local or not child.is_editable or child.override_library or len(child.users_scene) != 1:
        raise ValueError('Choose a local placement owned by this scene.')
    ids = {}
    for ob in local:
        key = ob.nwo.scenario_object_identifier
        if key and ob.nwo.scenario_object_source_scenario:
            ids.setdefault(key, []).append(ob)
    if len(ids.get(child.nwo.scenario_object_identifier, ())) > 1:
        raise ValueError('Resolve the duplicate scenario object ID before assigning a Map Variant Parent.')
    targets = {ob.name: ParentChoice(key, ob.nwo.marker_game_instance_tag_name, ob.session_uid)
               for key, group in ids.items() if len(group) == 1
               for ob in group if ob != child and ob.nwo.scenario_object_unique_name}
    links = {key: group[0].nwo.scenario_map_variant_parent for key, group in ids.items() if len(group) == 1}
    if (include_saved or lookup and lookup not in ids and not lookup.startswith(forge.OPAQUE)) and path.is_file():
        from blam_tags import BlamTagsError
        from ...tags.backend import read_only_tags
        from ...tags.scenario import ScenarioDocument
        try:
            with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as document:
                named, saved_links = forge.parent_catalog(document)
        except BlamTagsError as exc:
            raise ValueError(f'Could not read named placements from {path.name}: {exc}') from exc
        ledger = json.loads(context.scene.get(object_edits.LEDGER, '{}')).get(str(path).casefold(), {})
        # Absent placements previously owned by this blend are pending deletion.
        hidden = set(ids).union(ledger.get('baseline', ()))
        links.update((key, ref) for key, ref in saved_links.items() if key not in hidden)
        for key, group in ids.items():
            if key in saved_links and len(group) == 1 and not group[0].nwo.is_property_set('scenario_map_variant_parent'):
                links[key] = saved_links[key]
        for key, (name, definition) in named.items():
            if key in hidden or (lookup and lookup != key):
                continue
            label = f'{name} (scenario tag)'
            while label in targets:
                label += f' [{key}]'
            targets[label] = ParentChoice(key, definition, None)
    return path, targets, links


def search_parent(self, context, edit_text):
    return list(parent_search_choices(self.offered))


@lru_cache(maxsize=4)
def parent_search_choices(offered):
    return json.loads(offered) if offered else {}


def draw_parent(layout, nwo):
    row = layout.row(align=True)
    row.enabled = bpy.context.active_object == nwo.id_data
    row.operator_context = 'INVOKE_DEFAULT'
    assigned = bool(nwo.scenario_map_variant_parent)
    row.operator('nwo.assign_map_variant_parent', text='Change Parent…' if assigned else 'Choose Parent…', icon='OBJECT_DATA')
    if assigned or not nwo.is_property_set('scenario_map_variant_parent'):
        row.operator('nwo.assign_map_variant_parent', text='', icon='X').clear = True


class NWO_OT_AssignMapVariantParent(bpy.types.Operator):
    bl_idname = 'nwo.assign_map_variant_parent'
    bl_label = 'Set Map Variant Parent'
    bl_description = 'Choose the named scenario placement used as the parent in Forge'
    bl_options = {'UNDO'}

    target: bpy.props.StringProperty(name='Named Placement', search=search_parent, options={'SKIP_SAVE'})
    clear: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})
    offered: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    source: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    unresolved: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        from .objects import SCENARIO_OBJECT
        ob = context.active_object
        return (context.mode == 'OBJECT' and ob is not None and ob.type == 'EMPTY' and ob.nwo.marker_type == SCENARIO_OBJECT
                and not ob.nwo.get('runtime_read_only') and utils.get_game() == 'reach' and SHAPE in fields(ob.nwo.scenario_object_type))

    def invoke(self, context, event):
        if self.clear:
            return self.execute(context)
        try:
            path, targets, links = parent_candidates(context, include_saved=True)
        except (OSError, ValueError) as exc:
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}
        child = context.active_object
        ref = links.get(child.nwo.scenario_object_identifier, child.nwo.scenario_map_variant_parent)
        self.source = json.dumps((str(path), context.scene.session_uid, child.session_uid, ref))
        self.offered = json.dumps({name: [targets[name].identity, targets[name].object_uid]
                                   for name in sorted(targets, key=str.casefold)})
        self.target = next((name for name, choice in targets.items() if choice.identity == ref), '')
        self.unresolved = bool(ref and not self.target)
        return context.window_manager.invoke_props_dialog(self)

    def draw(self, context):
        if self.unresolved:
            self.layout.label(text='The current parent could not be resolved to a named scenario placement.', icon='INFO')
        self.layout.prop(self, 'target')

    def execute(self, context):
        try:
            path, targets, links = parent_candidates(context, include_saved=not self.clear)
            child = context.active_object
            choice = targets.get(self.target)
            if self.source:
                previous = links.get(child.nwo.scenario_object_identifier, child.nwo.scenario_map_variant_parent)
                source = json.dumps((str(path), context.scene.session_uid, child.session_uid, previous))
                offered = parent_search_choices(self.offered).get(self.target)
                if source != self.source or choice is None or offered != [choice.identity, choice.object_uid]:
                    raise ValueError('The placement changed. Reopen Set Map Variant Parent.')
            if not self.clear and choice is None:
                raise ValueError('Choose a named placement with a scenario ID in the same scenario.')
            ref = '' if self.clear else choice.identity
            forge.check_cycles(links, links | {child.nwo.scenario_object_identifier: ref})
            child.nwo.scenario_map_variant_parent = ref
        except (OSError, ValueError) as exc:
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_FrameMultiplayerBoundary(bpy.types.Operator):
    bl_idname = 'nwo.frame_multiplayer_boundary'
    bl_label = 'Frame Multiplayer Boundary'
    bl_description = 'Show the full extent of the selected placement boundary in the scenario viewport'

    @classmethod
    def poll(cls, context):
        from . import workspaces
        ob = context.active_object
        return (workspaces.mode(context.workspace) == 'OBJECTS' and preview_key(context) is not None
                and SHAPE in fields(ob.nwo.scenario_object_type))

    def execute(self, context):
        from . import objectives, workspaces
        area = workspaces.main_view(context.screen)
        boundary = selected_boundary(context, area.spaces.active) if area else None
        if boundary is None:
            ready = _prepared.get(context.window.as_pointer())
            self.report({'WARNING'}, (ready and ready.error) or 'Select a visible placement with a boundary in this scenario')
            return {'CANCELLED'}
        size, matrix = boundary
        points = [matrix @ Vector(point) for point in boundary_lines(size)]
        minimum = CoordinateSystem.from_scene(context.scene.nwo).distance(.5, world_units=True)
        if not objectives.frame_points(context.screen, points, minimum):
            return {'CANCELLED'}
        context.workspace.nwo_scenario_object_visibility.show_multiplayer_boundary = True
        return {'FINISHED'}


class NWO_OT_CopyMultiplayerPlacement(bpy.types.Operator):
    bl_idname = 'nwo.copy_multiplayer_placement'
    bl_label = 'Copy Multiplayer Settings to Selected'
    bl_description = 'Copy the checked settings from the active placement to the other selected scenario objects'
    bl_options = {'UNDO'}

    boundary: bpy.props.BoolProperty(name='Boundary Shape and Size', default=True, options={'SKIP_SAVE'},
        description="Copy the authored shape and its size fields. Inherited values use each destination's object tag")
    megalo_label: bpy.props.BoolProperty(name='Megalo Label', options={'SKIP_SAVE'})
    owner_team: bpy.props.BoolProperty(name='Owner Team', options={'SKIP_SAVE'})
    spawn_order: bpy.props.BoolProperty(name='Spawn Order', options={'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        from .placement_tools import can_edit, SCENARIO_OBJECT
        ob = context.active_object
        return (can_edit(context) and ob is not None and ob.type == 'EMPTY' and ob.nwo.marker_type == SCENARIO_OBJECT
                and ob.select_get() and SHAPE in fields(ob.nwo.scenario_object_type) and len(context.selected_objects) > 1)

    def invoke(self, context, event):
        self.source_uid = context.active_object.session_uid
        self.targets = frozenset(ob.session_uid for ob in context.selected_objects)
        return context.window_manager.invoke_props_dialog(self)

    def draw(self, context):
        if context.active_object:
            self.layout.label(text=context.active_object.name, icon='COPYDOWN')
        for prop in ('boundary', 'megalo_label', 'owner_team', 'spawn_order'):
            self.layout.prop(self, prop)

    def execute(self, context):
        from . import object_edits, placement_tools
        from .object_collections import source_key
        try:
            active = context.active_object
            selected = context.selected_objects
            if hasattr(self, 'source_uid') and (active is None or self.source_uid != active.session_uid
                    or self.targets != frozenset(ob.session_uid for ob in selected)):
                raise ValueError('The selection changed. Open Copy Multiplayer Settings again.')
            path, root = placement_tools.scenario_path(context)
            source = source_key(path.relative_to(root))
            local = [ob for ob in object_edits.markers(context.scene, root, candidates=selected)
                     if placement_tools.matches(ob, source)]
            if active not in local or len(local) < 2:
                raise ValueError('Select a source and at least one other placement in this scenario.')
            props = fields(active.nwo.scenario_object_type)
            names = [name for name, checked in ((LABEL, self.megalo_label), (TEAM, self.owner_team),
                                                (ORDER, self.spawn_order)) if checked]
            if self.boundary:
                shape = enum_name(active.nwo, props[SHAPE])
                if shape not in DIMENSIONS:
                    raise ValueError(f'Unsupported multiplayer boundary shape {shape}.')
                if shape == 'unused':
                    prepare_preview(context)
                    ready = _prepared[context.window.as_pointer()]
                    if ready.defaults is None:
                        raise ValueError(ready.error or 'Could not resolve the multiplayer boundary of this placement')
                    shape = ready.defaults.shape
                names.extend((SHAPE, *DIMENSIONS[shape]))
            if not names:
                raise ValueError('Choose at least one multiplayer setting to copy.')
            changes = []
            targets = set()
            for name in names:
                field = props[name]
                authored = value(active.nwo, field)
                if isinstance(authored, float) and not isfinite(authored):
                    raise ValueError(f'{active.name} has a non-finite {name}.')
                for ob in local:
                    if ob == active:
                        continue
                    target = fields(ob.nwo.scenario_object_type).get(name)
                    if target != field:
                        raise ValueError(f'{ob.name} does not support {name}.')
                    if not ob.is_editable or ob.override_library or len(ob.users_scene) != 1:
                        raise ValueError(f'{ob.name} must be a local placement owned by this scene.')
                    previous = value(ob.nwo, target)
                    if previous != authored:
                        changes.append((ob.nwo, target.property_name(), previous, authored))
                        targets.add(ob)
            applied = []
            try:
                for nwo, prop, previous, authored in changes:
                    setattr(nwo, prop, authored)
                    applied.append((nwo, prop, previous))
            except Exception:
                for nwo, prop, previous in reversed(applied):
                    setattr(nwo, prop, previous)
                raise
        except (OSError, ReferenceError, RuntimeError, TypeError, ValueError) as exc:
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}
        if not targets:
            self.report({'INFO'}, 'The selected placements already have these settings.')
            return {'CANCELLED'}
        self.report({'INFO'}, f'Updated {len(targets)} multiplayer placement{"s" if len(targets) != 1 else ""}.')
        return {'FINISHED'}
