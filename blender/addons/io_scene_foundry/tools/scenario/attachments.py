"""Author marker choices; display a derived attachment transform in Blender."""
import json
import math
from functools import lru_cache
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import bpy
from mathutils import Matrix, Quaternion, Vector

from ... import import_transform, utils
from ...tags.scenario_attachments import PARENT
from ...tags import scenario_map_variant_parents as forge
from ...tags.scenario_attachment_markers import Catalog
from ...tags.scenario_objects import object_fields
from . import node_poses

MANAGED = 'scenario_marker_attachment'
CHOICE = 'scenario_attachment_choice'
AUTHORED_LOCAL = 'scenario_attachment_authored_local'
_catalogs = {}


def catalog(context, ob):
    root = Path(utils.get_tags_path()).resolve()
    key = str(root).casefold()
    if key not in _catalogs:
        # Own-asset markers may not have a scenario identity yet. Reading
        # model metadata needs the project's tag API, not a bound scenario.
        _catalogs[key] = Catalog(SimpleNamespace(api=import_module('blam_tags'), tags_root=root))
    return _catalogs[key]


def fields(ob, group=PARENT):
    return {f.path[-1]: f for f in object_fields('reach', ob.nwo.scenario_object_type)
            if f.path[:-1] == group and f.path[-1] in {'parent marker', 'connection marker'}}


def choices(ob):
    return {name: getattr(ob.nwo, f.property_name()) for name, f in fields(ob).items()}


def attached(ob):
    from .objects import SCENARIO_OBJECT
    return bool(ob.parent and ob.parent.nwo.marker_type == SCENARIO_OBJECT and ob.nwo.marker_type == SCENARIO_OBJECT)


def selected_ancestor(ob, selection):
    parent = ob.parent
    while parent is not None and parent not in selection:
        parent = parent.parent
    return parent


def signature(ob):
    if not attached(ob): return ''
    parent = ob.parent
    return json.dumps((parent.nwo.scenario_object_identifier, parent.name,
        parent.nwo.marker_game_instance_tag_name, parent.nwo.marker_game_instance_tag_variant_name,
        ob.nwo.marker_game_instance_tag_name, ob.nwo.marker_game_instance_tag_variant_name, choices(ob),
        parent.nwo.get(node_poses.POSE), parent.nwo.get(node_poses.SAVED_POSE),
        ob.nwo.get(node_poses.POSE), ob.nwo.get(node_poses.SAVED_POSE)), sort_keys=True)


def bind_pose(position, rotation, label):
    if not all(math.isfinite(v) for v in (*position, *rotation)):
        raise ValueError(f'{label} has a non-finite transform')
    q = Quaternion((rotation[3], *rotation[:3]))
    if q.magnitude < 1e-6:
        raise ValueError(f'{label} has an invalid rotation')
    return Matrix.LocRotScale(Vector(position), q.normalized(), Vector.Fill(3, 1.))


def node_matrix(data, node, pose=None):
    if pose is not None and pose.node_count != len(data['nodes']):
        raise ValueError('The placement node pose does not match its render model.')
    result = Matrix.Identity(4)
    seen = set()
    while node != -1:
        if node in seen or not 0 <= node < len(data['nodes']): raise ValueError('Invalid attachment marker node hierarchy')
        seen.add(node)
        label = f'Model node {node}'
        parent, position, rotation = data['nodes'][node]
        if pose is not None:
            position = pose.translations[node] or position
            rotation = pose.rotations[node] or rotation
        result = bind_pose(position, rotation, label) @ result
        node = parent
    return result


def marker_matrix(data, name, pose=None):
    if not name: return Matrix.Identity(4)
    entries = data['markers'].get(name)
    if not entries: raise ValueError(f'Attachment marker {name!r} does not exist')
    # Marker scale is its display size. The bind pose works without geometry.
    node, position, rotation, _, _, _ = entries[0]
    return node_matrix(data, node, pose) @ bind_pose(position, rotation, f'Attachment marker {name!r}')


def local_preview(context, ob, values=None, *, poses=None):
    values = values or choices(ob)
    source = catalog(context, ob)
    poses = {} if poses is None else poses

    def anchor(owner, name):
        if not name:
            return Matrix.Identity(4)
        if owner not in poses:
            poses[owner] = node_poses.preview_pose(context.scene, owner)
        data = source.get(owner.nwo.marker_game_instance_tag_name)
        return marker_matrix(data, name, poses[owner])

    parent = anchor(ob.parent, values['parent marker'])
    child = anchor(ob, values['connection marker'])
    result = parent @ child.inverted()
    result.translation *= 100
    return import_transform.marker_matrix(result, context.scene.nwo)


def manage(ob, matrix):
    if 'sapien_attachment_locks' not in ob:
        ob['sapien_attachment_locks'] = tuple(ob.lock_location) + tuple(ob.lock_rotation) + tuple(ob.lock_scale)
    ob.nwo[MANAGED] = True
    ob.nwo[AUTHORED_LOCAL] = tuple(value for row in matrix for value in row)
    ob.matrix_basis = Matrix.Identity(4)
    ob.matrix_parent_inverse = matrix
    ob.lock_location = ob.lock_rotation = ob.lock_scale = (True, True, True)
    ob.nwo[CHOICE] = signature(ob)


def release(ob):
    ob.nwo.pop(MANAGED, None)
    ob.nwo.pop(CHOICE, None)
    ob.nwo.pop(AUTHORED_LOCAL, None)
    locks = ob.pop('sapien_attachment_locks', None)
    if locks is not None:
        ob.lock_location, ob.lock_rotation, ob.lock_scale = locks[:3], locks[3:6], locks[6:9]


def validate_basis(ob):
    if ob.nwo.get(MANAGED) and attached(ob):
        if any(abs(ob.matrix_basis[i][j] - (i == j)) > 1e-4 for i in range(4) for j in range(4)):
            raise ValueError(f'{ob.name}: detach before moving an attached object')
        if ob.constraints: raise ValueError(f'{ob.name}: remove transform constraints before authoring its attachment')


def authored_local(ob):
    values = ob.nwo.get(AUTHORED_LOCAL)
    if values is not None and len(values) == 16:
        return Matrix(tuple(values[i:i + 4] for i in range(0, 16, 4)))


def set_preview(ob, matrix, *, tolerance=1e-5):
    if any(abs(a - b) > tolerance for row, other in zip(matrix, ob.matrix_parent_inverse) for a, b in zip(row, other)):
        ob.matrix_parent_inverse = matrix
        return True
    return False


def restore_markers(scene, *, identities=None, context=None):
    """Discard sampled transforms and retain the authored marker choices."""
    updated = False
    poses = {}
    for ob in scene.objects:
        if ob.type != 'EMPTY' or not ob.nwo.get(MANAGED) or not ob.is_editable or ob.override_library:
            continue
        if (identities is not None and ob.nwo.scenario_object_identifier not in identities) or not attached(ob):
            continue
        try:
            validate_basis(ob)
        except ValueError:
            continue
        if context is not None and (AUTHORED_LOCAL not in ob.nwo or ob.nwo.get(CHOICE) != signature(ob)):
            try:
                manage(ob, local_preview(context, ob, poses=poses))
            except (OSError, ValueError, RuntimeError):
                pass  # Keep the last authored binding when a tag is unavailable.
            else:
                updated = True
                continue
        if (local := authored_local(ob)) is not None:
            updated = set_preview(ob, local, tolerance=0.) or updated
    return updated


def restore_loaded(context):
    for scene in bpy.data.scenes:
        if scene.library is None and scene.override_library is None:
            updated = restore_markers(scene, context=context if scene == context.scene else None)
            if updated and scene == context.scene and context.view_layer:
                context.view_layer.update()


def prepare(context, markers):
    """Refresh derived bind poses only when the authored marker choices change."""
    updated = False
    poses = {}
    for ob in markers:
        if not attached(ob): continue
        if ob.nwo.get(MANAGED): validate_basis(ob)
        if not ob.nwo.get(MANAGED) or AUTHORED_LOCAL not in ob.nwo or ob.nwo.get(CHOICE) != signature(ob):
            manage(ob, local_preview(context, ob, poses=poses)); updated = True
    if updated: context.view_layer.update()


def node_previews(context, marker, pose):
    """Resolve affected attachments before changing any authored node state."""
    poses = {marker: pose}
    result = []
    for ob in (marker, *marker.children):
        if attached(ob):
            validate_basis(ob)
            result.append((ob, local_preview(context, ob, poses=poses)))
    return result


def draw(layout, context, ob):
    if not attached(ob): return
    box = layout.box(); box.label(text='Attachment · ' + ob.parent.name, icon='LINKED')
    for name, field in fields(ob).items():
        row = box.row(align=True); row.label(text=name.title())
        row.operator('nwo.pick_attachment_marker', text=getattr(ob.nwo, field.property_name()) or 'Object Origin',
                     icon='DOWNARROW_HLT').field = name
    box.label(text='Live View resolves animation and variants', icon='INFO')


_marker_items = {'': ('ORIGIN', 'Object Origin', '', 0)}


def marker_source(context, ob, field, map_variant):
    if ob is None or not ob.is_editable or ob.override_library:
        raise ValueError('Choose an editable scenario placement.')
    if map_variant:
        from .multiplayer_placements import parent_candidates
        if ob != context.active_object or utils.get_game() != 'reach' or field not in fields(ob, forge.GROUP):
            raise ValueError('Select the Reach multiplayer placement whose marker you want to edit.')
        ref = ob.nwo.scenario_map_variant_parent
        inherited = field == 'parent marker' and not ob.nwo.is_property_set('scenario_map_variant_parent')
        path, targets, links = parent_candidates(context, include_saved=inherited, lookup=ref if field == 'parent marker' else '')
        if field == 'parent marker':
            if inherited:
                ref = links.get(ob.nwo.scenario_object_identifier)
            parent = next((choice for choice in targets.values() if choice.identity == ref), None)
            if parent is None:
                raise ValueError('Choose a named Map Variant Parent to browse its model markers.')
            return parent.definition, (str(path), ref, parent.object_uid)
        return ob.nwo.marker_game_instance_tag_name, (str(path), ob.session_uid)
    if not attached(ob):
        raise ValueError('Select a placement attached to another scenario object.')
    owner = ob.parent if field == 'parent marker' else ob
    return owner.nwo.marker_game_instance_tag_name, (owner.session_uid,)


def marker_edit(op, context):
    ob = context.scene.objects.get(op.target) if op.target else context.object
    definition, binding = marker_source(context, ob, op.field, op.map_variant)
    prop = fields(ob, forge.GROUP if op.map_variant else PARENT)[op.field].property_name()
    stamp = (context.scene.session_uid, ob.session_uid, definition, getattr(ob.nwo, prop), binding)
    return ob, definition, prop, stamp


def marker_names(context, ob, definition):
    return sorted((name for name, entries in catalog(context, ob).get(definition)['markers'].items()
                   if name and entries), key=str.casefold)


@lru_cache(maxsize=32)
def marker_menu(names):
    items = [_marker_items['']]
    for name in names:
        if name not in _marker_items:
            identifier = '@' + name if name == 'ORIGIN' or name.startswith('@') else name
            _marker_items[name] = (identifier, name, '', len(_marker_items))
        items.append(_marker_items[name])
    return items


class NWO_OT_PickAttachmentMarker(bpy.types.Operator):
    bl_idname = 'nwo.pick_attachment_marker'
    bl_label = 'Choose Attachment Marker'
    bl_options = {'UNDO'}
    bl_property = 'marker'
    field: bpy.props.EnumProperty(items=[('parent marker','Parent Marker',''),('connection marker','Connection Marker','')])
    target: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    map_variant: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})
    # Blender also invokes the enum callback on OperatorProperties. Store
    # the popup's choices on RNA so keyboard filtering needs no tag access.
    suggestions: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    original: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def description(cls, context, properties):
        if properties.map_variant:
            return ('Choose a marker from the Forge parent model' if properties.field == 'parent marker'
                    else 'Choose a connection marker from this placement’s model')
        return 'Choose the model marker used by this scenario object attachment'

    def items(self, context):
        if self.suggestions:
            return marker_menu(tuple(json.loads(self.suggestions)))
        if context is not None:
            try:
                ob, definition, _, _ = marker_edit(self, context)
                return marker_menu(tuple(marker_names(context, ob, definition)))
            except (ValueError, RuntimeError, OSError): pass
        return marker_menu(())

    marker: bpy.props.EnumProperty(items=items)
    def invoke(self, context, event):
        ob = context.object
        if ob is None: return {'CANCELLED'}
        self.target = ob.name
        try:
            ob, definition, _, stamp = marker_edit(self, context)
            self.original = json.dumps(stamp)
            self.suggestions = json.dumps(marker_names(context, ob, definition))
        except (ValueError, RuntimeError, OSError) as exc:
            self.report({'ERROR'}, str(exc)); return {'CANCELLED'}
        context.window_manager.invoke_search_popup(self); return {'RUNNING_MODAL'}

    def execute(self, context):
        try:
            ob, definition, prop, stamp = marker_edit(self, context)
            if self.original and self.original != json.dumps(stamp):
                raise ValueError('The placement or marker source changed. Reopen Choose Attachment Marker.')
            selected = self.marker
            if not selected:
                raise ValueError('Choose an available model marker or Object Origin.')
            name = '' if selected == 'ORIGIN' else selected.removeprefix('@')
            if name and not catalog(context, ob).get(definition)['markers'].get(name):
                raise ValueError(f'Marker {name!r} is missing from {definition}.')
            if not self.map_variant:
                matrix = local_preview(context, ob, choices(ob) | {self.field: name})
            setattr(ob.nwo, prop, name)
            if not self.map_variant:
                manage(ob, matrix)
        except (ValueError, RuntimeError, OSError) as exc:
            self.report({'ERROR'}, str(exc)); return {'CANCELLED'}
        return {'FINISHED'}


def parent_move_pending(ob, queued):
    """An attachment pose depends on every placement above it."""
    parent = ob.parent
    while parent is not None:
        if parent.session_uid in queued:
            return True
        parent = parent.parent
    return False


class Preview:
    """Rate-limited read-only runtime poses, never copied into saved offsets."""
    def __init__(self, controller):
        self.controller = controller
        self.next_tick = 0.
        self.cursor = 0
        self.applying = False
        self.request = {}
        self.candidates = ()
        self.targets = ()
        # An earlier undo checkpoint can still contain a runtime transform.
        self.sampled = set()

    def restore(self, context, scene):
        if self.sampled:
            self.applying = True
            try:
                active = context if context.scene == scene else None
                updated = restore_markers(scene, identities=self.sampled, context=active)
                if updated and active and active.view_layer:
                    active.view_layer.update()
            finally:
                self.applying = False
        self.request.clear()
        self.candidates = self.targets = ()
        self.next_tick = 0.

    def sample(self, context, now):
        c = self.controller
        if now < self.next_tick or c.placements.dirty or c.placements.error: return ()
        if context.window and any(op.bl_idname.startswith('TRANSFORM_OT_') for op in context.window.modal_operators): return ()
        rows = [o for o in self.candidates if attached(o) and o.nwo.get(MANAGED)]
        if not rows: return ()
        self.next_tick = now + .1
        self.cursor %= len(rows)
        batch = (rows[self.cursor:] + rows[:self.cursor])[:32]
        self.cursor += len(batch)
        queued = c.changed_objects
        # A queued parent outside the current pose batch still has its old
        # transform in Sapien, even when Blender's matrix has stopped changing.
        self.targets = tuple(o for o in batch if not queued or not parent_move_pending(o, queued))
        self.request = {o.nwo.scenario_object_identifier: (o.session_uid, signature(o), o.parent.matrix_world.copy())
                        for o in self.targets}
        return tuple(self.request)

    def consume(self, context, data):
        if not self.targets or (not data and not self.sampled): return
        from ..game_view_scene import same_matrix

        c = self.controller
        context.view_layer.update()
        if c.placements.dirty or c.placements.error or c.view.undoing: return
        updates = []
        for ob in self.targets:
            identity = ob.nwo.scenario_object_identifier
            raw = data.get(identity)
            requested = self.request.get(identity)
            if requested is None: continue
            if not attached(ob) or not ob.nwo.get(MANAGED): continue
            if requested[:2] != (ob.session_uid, signature(ob)): continue
            # Sapien sampled a world pose. Applying it against a newer Blender
            # parent would move the child backwards until the next reply.
            if not same_matrix(requested[2], ob.parent.matrix_world): continue
            if c.changed_objects and parent_move_pending(ob, c.changed_objects): continue
            try: validate_basis(ob)
            except ValueError: continue
            if raw is None or raw[15] == 0xffffffff:
                if identity in self.sampled and (local := authored_local(ob)) is not None:
                    updates.append((ob, None, local))
                continue
            scale = raw[0] * raw[13]
            matrix = Matrix(((raw[1]*scale,raw[4]*scale,raw[7]*scale,raw[10]*100),
                             (raw[2]*scale,raw[5]*scale,raw[8]*scale,raw[11]*100),
                             (raw[3]*scale,raw[6]*scale,raw[9]*scale,raw[12]*100),(0,0,0,1)))
            world = import_transform.marker_matrix(matrix, context.scene.nwo)
            updates.append((ob, world, None))
        if not updates: return
        # Parents precede children so nested attachments share one coherent
        # snapshot. The graph update is explicitly excluded from authoring.
        def depth(ob):
            count = 0
            while ob.parent: count += 1; ob = ob.parent
            return count
        self.applying = True
        try:
            worlds = {}
            changed = False
            for ob, world, local in sorted(updates, key=lambda item: depth(item[0])):
                parent_world = worlds.get(ob.parent, ob.parent.matrix_world)
                identity = ob.nwo.scenario_object_identifier
                runtime = local is None
                if runtime:
                    local = parent_world.inverted() @ world
                else:
                    world = parent_world @ local
                worlds[ob] = world
                if set_preview(ob, local, tolerance=1e-5 if runtime else 0.):
                    if runtime:
                        self.sampled.add(identity)
                    changed = True
            if changed: context.view_layer.update()
        finally: self.applying = False
