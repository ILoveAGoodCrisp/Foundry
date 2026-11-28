"""User defaults for reusable mesh and marker settings."""

import json
from functools import lru_cache

import bmesh
import bpy
from bpy.app.handlers import persistent

from . import face_attributes, preference_store, utils
from .constants import face_prop_type_items
from .game_capabilities import marker_type_supported, mesh_type_supported


MESH = '_connected_geometry_mesh_type_'
MARKER = '_connected_geometry_marker_type_'
FACE_TYPES = {item[0] for item in face_prop_type_items}
FACE_DATA_FIELDS = face_attributes.STORAGE_FIELDS | {'type', 'debug_emissive_index'}

# A trailing underscore matches a family of settings. Scene assignments, object
# references, and imported placement identities are specific to each object.
OBJECT_FIELDS = {
    MESH + 'structure': ('proxy_instance', 'poop_'),
    MESH + 'collision': ('poop_',),
    MESH + 'physics': ('mesh_primitive_type', 'rigid_body_type', 'mopp_physics', 'havok_',
                       'global_material', 'physics_material_name', 'physics_material_override_global'),
    MESH + 'portal': ('portal_',),
    MESH + 'planar_fog_volume': ('fog_',),
    MESH + 'water_surface': ('water_', 'halo2_water_'),
    MESH + 'decorator': ('decorator_lod',),
    MARKER + 'model': ('marker_scale',),
    MARKER + 'effects': ('marker_scale',),
    MARKER + 'garbage': ('marker_scale', 'marker_velocity'),
    MARKER + 'hint': ('marker_scale',),
    MARKER + 'target': ('marker_scale',),
    MARKER + 'pathfinding_sphere': ('marker_pathfinding_sphere_vehicle', 'pathfinding_sphere_'),
    MARKER + 'physics_constraint': ('rigid_body_type', 'havok_constraint_type', 'physics_constraint_type',
                                    'physics_constraint_uses_limits', 'hinge_constraint_', 'cone_angle_',
                                    'plane_constraint_', 'twist_constraint_', 'point_change_rest_length',
                                    'point_rest_length', 'prismatic_'),
    MARKER + 'game_instance': ('marker_game_instance_tag_name', 'marker_game_instance_tag_variant_name',
                               'marker_always_run_scripts', 'prefab_'),
    MARKER + 'scenario_object': ('scenario_object_type', 'marker_game_instance_tag_name',
                                 'scenario_object_unique_name'),
    MARKER + 'decal': ('marker_decal_tag_name', 'decal_'),
    MARKER + 'decorator': ('marker_decorator_tag_name', 'marker_game_instance_tag_variant_name',
                           'detail_object_sprite_index', 'decorator_permutation_index',
                           'decorator_motion_scale', 'decorator_ground_tint', 'decorator_tint'),
    MARKER + 'player_start': ('player_start_team', 'player_start_team_designator', 'player_start_type_',
                             'player_start_spawn_type_', 'player_start_campaign_player',
                             'player_start_insertion_point', 'player_start_survival', 'player_start_survival_elite'),
    MARKER + 'cubemap': ('cubemap_point_resolution',),
    MARKER + 'envfx': ('marker_looping_effect',),
    MARKER + 'lightCone': ('marker_light_cone_',),
}

MESH_FIELDS = {
    MESH + 'boundary_surface': ('boundary_surface_type',),
    MESH + 'obb_volume': ('obb_volume_type',),
}


def _object_fields(type_id, asset_type):
    if type_id in {MESH + 'default', MESH + 'collision', MESH + 'structure'}:
        if asset_type not in {'scenario', 'prefab', 'multi_prefab', 'resource'}:
            return ()
        if type_id == MESH + 'default':
            return ('poop_',)
    return OBJECT_FIELDS.get(type_id, ())


def _groups(ob, type_id, asset_type):
    if fields := _object_fields(type_id, asset_type):
        yield 'object', ob.nwo, fields
    if fields := MESH_FIELDS.get(type_id):
        yield 'mesh', ob.data.nwo, fields


def _matches(name, fields):
    return any(name.startswith(field) if field.endswith('_') else name == field for field in fields)


def _scope(type_id, asset_type, game):
    return f'{game}/{asset_type}/{type_id}'


@lru_cache(maxsize=1)
def _saved(value):
    try:
        data = json.loads(value)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _saved_defaults():
    addon = bpy.context.preferences.addons.get(__package__)
    return _saved(addon.preferences.object_type_defaults) if addon is not None else {}


def _capture_faces(mesh):
    total = len(bmesh.from_edit_mesh(mesh).faces) if mesh.is_editmode else len(mesh.polygons)
    if not total:
        return []

    whole_mesh = {}
    for prop in mesh.nwo.face_props:
        kind = prop.type
        if kind not in FACE_TYPES:
            continue
        try:
            if face_attributes.count(mesh, prop) != total:
                continue
        except ValueError:
            continue

        rna = prop.bl_rna.properties
        values = {name: value for name, value in prop.id_properties_ensure().to_dict().items()
                  if name not in FACE_DATA_FIELDS and name in rna and not rna[name].is_readonly}
        # Legacy assignments can overlap. Keep the last whole-mesh record for
        # each type, with the exporter's priority for explicit opaque faces.
        if kind == 'transparent' and prop.transparent and kind in whole_mesh:
            if not whole_mesh[kind]['values'].get('transparent', True):
                continue
        whole_mesh.pop(kind, None)
        whole_mesh[kind] = {'type': kind, 'values': values, 'color': list(prop.color)}
    return list(whole_mesh.values())


def _apply_faces(mesh, records):
    if not isinstance(records, list) or not records:
        return
    total = len(bmesh.from_edit_mesh(mesh).faces) if mesh.is_editmode else len(mesh.polygons)
    if not total:
        return

    existing = {prop.type for prop in mesh.nwo.face_props}
    for record in records:
        if not isinstance(record, dict):
            continue
        kind = record.get('type')
        values = record.get('values')
        if not isinstance(kind, str) or kind not in FACE_TYPES or kind in existing or not isinstance(values, dict):
            continue
        prop = face_attributes.add(mesh, kind)
        existing.add(kind)
        if color := record.get('color'):
            prop.color = color
        for name, value in values.items():
            field = prop.bl_rna.properties.get(name)
            if field is None or field.is_readonly or name in FACE_DATA_FIELDS:
                continue
            if getattr(field, 'is_array', False):
                setattr(prop, name, value)
            else:
                prop[name] = value


def _capture(ob, type_id, asset_type):
    settings = {}
    for group, props, fields in _groups(ob, type_id, asset_type):
        values = {}
        for prop in props.bl_rna.properties:
            name = prop.identifier
            if prop.is_hidden or prop.is_readonly or prop.type not in {'BOOLEAN', 'INT', 'FLOAT', 'STRING', 'ENUM'}:
                continue
            if not _matches(name, fields) or not props.is_property_set(name):
                continue
            value = getattr(props, name)
            if prop.type == 'ENUM' and not value and not prop.is_enum_flag:
                continue
            if getattr(prop, 'is_array', False):
                value = list(value)
            elif isinstance(value, set):
                value = sorted(value)
            values[name] = value
        settings[group] = values
    if ob.type == 'MESH':
        if faces := _capture_faces(ob.data):
            settings['faces'] = faces
    return settings


def apply(ob, type_id, asset_type=None, game=None, saved=None):
    """Fill in saved defaults for settings the object does not already author."""
    if not ob.is_editable:
        return
    if saved is None:
        saved = _saved_defaults()
    if not saved:
        return
    asset_type = asset_type or utils.get_scene_props().asset_type
    game = game or utils.get_game(use_external=False)
    settings = saved.get(_scope(type_id, asset_type, game))
    if not isinstance(settings, dict):
        return
    for group, props, fields in _groups(ob, type_id, asset_type):
        if group == 'mesh' and (ob.data.users > 1 or not ob.data.is_editable):
            continue
        values = settings.get(group)
        if not isinstance(values, dict):
            continue
        for name, value in values.items():
            if not _matches(name, fields) or props.is_property_set(name):
                continue
            prop = props.bl_rna.properties.get(name)
            if prop is None or prop.is_readonly:
                continue
            try:
                if prop.type == 'ENUM' and prop.is_enum_flag:
                    value = set(value)
                setattr(props, name, value)
            except (TypeError, ValueError):
                # Saved enum values and other property types can change between versions.
                continue

    if type_id.startswith(MESH) and ob.type == 'MESH' and ob.data.users == 1 and ob.data.is_editable:
        _apply_faces(ob.data, settings.get('faces'))


def _active_type(context, asset_type, game):
    ob = context.object
    if ob is None:
        return None
    if utils.is_mesh(ob) and not utils.is_decorator_cloud(ob):
        kind = ob.nwo.mesh_type
        if kind.startswith(MESH) and mesh_type_supported(kind, game, asset_type):
            return kind
    elif utils.is_marker(ob) and not ob.nwo.is_frame:
        if ob.is_instancer and not ob.nwo.marker_instance:
            return None
        kind = ob.nwo.marker_type
        if kind.startswith(MARKER) and marker_type_supported(kind, game, asset_type):
            return kind


def draw(layout, context, asset_type):
    game = utils.get_game(use_external=False)
    type_id = _active_type(context, asset_type, game)
    if type_id is None:
        return
    row = layout.row(align=True)
    row.operator('nwo.save_object_type_default')
    clear = row.row(align=True)
    clear.enabled = _scope(type_id, asset_type, game) in _saved_defaults()
    clear.operator('nwo.clear_object_type_default')


def _change_default(operator, context, clear=False):
    ob = context.object
    asset_type = utils.get_scene_props().asset_type
    game = utils.get_game(use_external=False)
    type_id = _active_type(context, asset_type, game)
    if type_id is None:
        return {'CANCELLED'}
    key = _scope(type_id, asset_type, game)
    type_key = _scope('mesh_type' if type_id.startswith(MESH) else 'marker_type', asset_type, game)
    prefs = utils.get_prefs()
    previous = prefs.object_type_defaults
    saved = _saved(previous).copy()
    if clear:
        if saved.pop(key, None) is None:
            return {'CANCELLED'}
        if saved.get(type_key) == type_id:
            del saved[type_key]
    else:
        saved[key] = _capture(ob, type_id, asset_type)
        saved[type_key] = type_id
    prefs.object_type_defaults = json.dumps(saved, sort_keys=True) if saved else ''
    if not preference_store.save(prefs):
        prefs.object_type_defaults = previous
        operator.report({'ERROR'}, 'Could not save Foundry defaults')
        return {'CANCELLED'}
    if not clear and (not previous or _known_objects is None):
        _remember_objects()
    return {'FINISHED'}


class NWO_OT_SaveObjectTypeDefault(bpy.types.Operator):
    bl_idname = 'nwo.save_object_type_default'
    bl_label = 'Save as Default'
    bl_description = 'Use this Foundry type and its settings, including properties assigned to every mesh face, for new objects in this game and asset type'

    def execute(self, context):
        return _change_default(self, context)


class NWO_OT_ClearObjectTypeDefault(bpy.types.Operator):
    bl_idname = 'nwo.clear_object_type_default'
    bl_label = 'Clear Default'
    bl_description = 'Clear the saved settings for this type and restore the built-in starting type if this was the default'

    def execute(self, context):
        return _change_default(self, context, clear=True)


_known_objects = None
_open_scene_objects = {}
_paused = False


@persistent
def _pause(*_args):
    global _paused
    _paused = True


@persistent
def _remember_objects(*_args):
    global _known_objects, _paused
    _known_objects = {ob.session_uid for ob in bpy.data.objects}
    _open_scene_objects.clear()
    _paused = False


@persistent
def _new_objects(scene, depsgraph):
    if _paused or depsgraph.mode != 'VIEWPORT' or scene != bpy.context.scene:
        return
    saved = _saved_defaults()
    if not saved or not depsgraph.id_type_updated('OBJECT'):
        return
    known_objects = _known_objects
    first_update = known_objects is None
    if first_update:
        known_objects = _open_scene_objects.get(scene.session_uid)
        _remember_objects()
        if known_objects is None:
            return
    new = []
    for update in depsgraph.updates:
        if isinstance(update.id, bpy.types.Object):
            ob = update.id.original
            if ob.session_uid not in known_objects and (not first_update or ob.name in scene.objects):
                known_objects.add(ob.session_uid)
                new.append(ob)
    if not new:
        return
    asset_type = utils.get_scene_props().asset_type
    game = utils.get_game(use_external=False)
    mesh_type = saved.get(_scope('mesh_type', asset_type, game))
    use_mesh_type = (isinstance(mesh_type, str) and mesh_type.startswith(MESH)
                     and mesh_type_supported(mesh_type, game, asset_type))
    marker_type = saved.get(_scope('marker_type', asset_type, game))
    use_marker_type = (isinstance(marker_type, str) and marker_type.startswith(MARKER)
                       and marker_type_supported(marker_type, game, asset_type))
    for ob in new:
        # Native Blender additions have an implicit Foundry type. Explicit
        # assignments and Foundry imports supply their own metadata.
        if not ob.is_editable or ob.nwo.keys():
            continue
        if utils.is_mesh(ob) and ob.data.users == 1 and ob.data.is_editable and not ob.data.nwo.keys():
            if use_mesh_type and ob.data.nwo.mesh_type != mesh_type:
                ob.data.nwo.mesh_type = mesh_type
            apply(ob, ob.nwo.mesh_type, asset_type, game, saved)
        elif utils.is_marker(ob) and not ob.is_instancer:
            if use_marker_type and ob.nwo.marker_type != marker_type:
                ob.nwo.marker_type = marker_type
            apply(ob, ob.nwo.marker_type, asset_type, game, saved)


_HANDLERS = {
    'depsgraph_update_post': _new_objects,
    'load_pre': _pause,
    'load_post': _remember_objects,
    'load_post_fail': _remember_objects,
    'undo_pre': _pause,
    'undo_post': _remember_objects,
    'redo_pre': _pause,
    'redo_post': _remember_objects,
    'blend_import_pre': _pause,
    'blend_import_post': _remember_objects,
}


def register():
    if _saved_defaults():
        # Blender restricts bpy.data while enabling an add-on. Snapshot open
        # scenes through the window manager until the first depsgraph update.
        try:
            window_manager = bpy.context.window_manager
        except IndexError:
            window_manager = None
        if window_manager is not None:
            for window in window_manager.windows:
                scene = window.scene
                if scene is not None and scene.session_uid not in _open_scene_objects:
                    _open_scene_objects[scene.session_uid] = {ob.session_uid for ob in scene.objects}
    for name, handler in _HANDLERS.items():
        getattr(bpy.app.handlers, name).append(handler)


def unregister():
    global _known_objects, _paused
    for name, handler in _HANDLERS.items():
        getattr(bpy.app.handlers, name).remove(handler)
    _known_objects = None
    _open_scene_objects.clear()
    _paused = False
