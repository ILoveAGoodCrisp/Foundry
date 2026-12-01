

# Full Prefixes:

render = {'full': 'render:', 'legacy': ''}
decorator = {'full': 'decorator:', 'legacy': ''}
collision = {'full': 'collision:', 'legacy': '@'}
physics = {'full': 'physics:', 'legacy': '$'}
io = {'full': 'io:', 'legacy': ''}
structure = {'full': 'structure:', 'legacy': ''}
instance = {'full': 'instance:', 'legacy': '%'}
seam = {'full': 'seam:', 'legacy': ''}
portal = {'full': 'portal:', 'legacy': ''}
water_surface = {'full': 'water_surface:', 'legacy': ''}
soft_ceiling = {'full': 'soft_ceiling:', 'legacy': ''}
soft_kill = {'full': 'soft_kill:', 'legacy': ''}
slip_surface = {'full': 'slip_surface:', 'legacy': ''}
lightmap_region = {'full': 'lightmap_region:', 'legacy': ''}
water_physics = {'full': 'water_physics:', 'legacy': ''}
rain_blocker = {'full': 'rain_blocker:', 'legacy': ''}
rain_sheet = {'full': 'rain_sheet:', 'legacy': ''}
weather_polyhedron = {'full': 'weather_polyhedron:', 'legacy': '+weather_'}
cookie_cutter = {'full': 'cookie_cutter:', 'legacy': ''}
fog = {'full': 'fog:', 'legacy': ''}
lightmap = {'full': 'lightmap_exclude:', 'legacy': ''}
streaming = {'full': 'streaming_volume:', 'legacy': ''}

model = {'full': 'marker:', 'legacy': '#'}
game_instance = {'full': 'tag:', 'legacy': '?'}
envfx = {'full': 'env_fx:', 'legacy': '#'}
lightcone = {'full': 'light_cone:', 'legacy': '#'}
airprobe = {'full': 'airprobe:', 'legacy': '#'}
cubemap = {'full': 'cubemap:', 'legacy': '#'}
effects = {'full': 'fx:', 'legacy': '#'}
garbage = {'full': 'garbage:', 'legacy': '#'}
hint = {'full': 'hint:', 'legacy': '#'}
pathfinding_sphere = {'full': 'pathfinding_sphere:', 'legacy': '#'}
physics_constraint = {'full': 'constraint:', 'legacy': '$'}
target = {'full': 'target:', 'legacy': '#'}

mesh_prefixes = {prefix for dictionary in (
    render, decorator, collision, physics, io, structure, instance, seam, portal,
    water_surface, soft_ceiling, soft_kill, slip_surface, lightmap_region, water_physics,
    rain_blocker, rain_sheet, weather_polyhedron, cookie_cutter, fog, lightmap, streaming,
) for prefix in dictionary.values() if prefix}
marker_prefixes = {prefix for dictionary in (
    model, game_instance, envfx, lightcone, airprobe, cubemap, effects, garbage, hint,
    pathfinding_sphere, physics_constraint, target,
) for prefix in dictionary.values() if prefix}
all_prefixes = mesh_prefixes | marker_prefixes

import bpy

from ..constants import VALID_FRAMES, VALID_MESHES
from ..utils import is_corinth, get_prefs, get_game, is_frame, material_add_visibility, poll_ui
from ..legacy.instance_fade import strip_instance_pixel_fade
from ..tools.materials import convention_materials, find_standard_material

special_materials = (
    "InvisibleSky",
    "Physics",
    "Seam",
    "Portal",
    "Collision",
    "PlayCollision",
    "WallCollision",
    "BulletCollision",
    "CookieCutter",
    "RainBlocker",
    "RainSheet",
    "+weather",
    "WaterVolume",
    "Structure",
    "Volume",
    "Fog",
    "SoftCeiling",
    "LightmapRegion",
    "SoftKill",
    "SlipSurface",
)
# face_prop_types = ()


def clear_special_mats(materials):
    """Removes special materials from an objects material slots i.e. ones that are not used as Halo shaders/materials"""
    # Remove backwards so slot indices remain valid, and leave empty slots for cleanup_empty_slots.
    for idx in range(len(materials) - 1, -1, -1):
        mat = materials[idx]
        if mat is not None and mat.get("name", 0) and mat.name in special_materials:
            materials.pop(index=idx)

def halo_material(mat_name, *, exclude=()):
    """Adds a halo material to the blend if it doesn't exist and applies settings, then returning the material"""
    # first check if the material already exists
    mat = find_standard_material(mat_name, exclude)
    if mat:
        material_add_visibility(mat)
        return mat
    # if not, make it, apply settings, and return it
    for m in convention_materials:
        if m.name == mat_name:
            convention = m
            break
    else:
        raise ValueError(f"halo material of name {mat_name} does not exist in nwo_materials.py")
    
    new_material = bpy.data.materials.new(mat_name)
    new_material['foundry_standard_material'] = mat_name
    new_material.diffuse_color = convention.color
    new_material.use_nodes = True
    bsdf = next(node for node in new_material.node_tree.nodes if node.type == 'BSDF_PRINCIPLED')
    bsdf.inputs['Base Color'].default_value = convention.color
    bsdf.inputs['Alpha'].default_value = convention.color[3]
    if hasattr(new_material, 'surface_render_method'):
        new_material.surface_render_method = 'BLENDED'
    else:
        new_material.blend_method = 'BLEND'
    material_add_visibility(new_material)

    return new_material

def cleanup_empty_slots(slots):
    materials = bpy.data.materials
    h4 = is_corinth()
    for slot in slots:
        slot_mat = slot.material
        if slot_mat:
            continue
        
        invalid_mat = materials.get('invalid')
        if not invalid_mat:
            invalid_mat = materials.new("invalid")

        slot.material = invalid_mat

def apply_props_material(ob, mat_name):
    if mat_name != "":
        ob.data.materials.clear()
        ob.data.materials.append(halo_material(mat_name))
    else:
        clear_special_mats(ob.data.materials)
        cleanup_empty_slots(ob.material_slots)
        
def apply_props_material_data(data, mat_name):
    data.materials.clear()
    data.materials.append(halo_material(mat_name))

def apply_prefix(ob, type, setting):
    if setting == 'none':
        return
    original_name = ob.name
    no_prefix = original_name
    # Match start of string
    for p in all_prefixes:
        if original_name.startswith(p):
            no_prefix = original_name[len(p):]
            if no_prefix: break
    type_dict = globals()[type]
    prefix = type_dict[setting]
    ob.name = prefix + no_prefix
    
types = {
    # Mesh
    '_connected_geometry_mesh_type_default': ('render:', ''),
    '_connected_geometry_mesh_type_decorator': ('decorator:', ''),
    '_connected_geometry_mesh_type_poop': ('instance:', '%'),
    '_connected_geometry_mesh_type_collision': ('collision:', '@'),
    '_connected_geometry_mesh_type_physics': ('physics:', '$'),
    '_connected_geometry_mesh_type_object_instance': ('flair:', '%'),
    '_connected_geometry_mesh_type_structure': ('structure:', ''),
    '_connected_geometry_mesh_type_seam': ('seam:', 'seam:'),
    '_connected_geometry_mesh_type_portal': ('portal:', 'portal:'),
    '_connected_geometry_mesh_type_water_surface': ('water:', "'"),
    '_connected_geometry_mesh_type_water_physics_volume': ('water_physics:', ''),
    '_connected_geometry_mesh_type_poop_vertical_rain_sheet': ('rain_sheet:', '%'),
    '_connected_geometry_mesh_type_planar_fog_volume': ('planar_fog_volume:', 'planar_fog_volume:'),
    '_connected_geometry_mesh_type_lightmap_region': ('lightmap_region:', 'lightmap_region:'),
    '_connected_geometry_mesh_type_boundary_surface': ('boundary_surface:', 'boundary_surface:'),
    '_connected_geometry_mesh_type_obb_volume': ('obb_volume:', 'obb_volume:'),
    '_connected_geometry_mesh_type_cookie_cutter': ('cookie_cutter:', 'cookie_cutter:'),
    '_connected_geometry_mesh_type_poop_rain_blocker': ('rain_blocker:', 'rain_blocker:'),
    '_connected_geometry_mesh_type_weather_polyhedron': ('weather_polyhedron:', '+weather_'),
}
    
_import_mesh_prefixes = tuple(sorted(mesh_prefixes | {
    prefix for pair in types.values() for prefix in pair if prefix
}, key=lambda prefix: (-len(prefix), prefix)))
_import_marker_prefixes = tuple(sorted(marker_prefixes | {'?machine?', '?scenery?'},
                                      key=lambda prefix: (-len(prefix), prefix)))


def _strip_import_prefixes(name, prefixes):
    """Consume known leading conventions, retaining the authored base name."""
    while name:
        prefix = next((prefix for prefix in prefixes if name.startswith(prefix)), None)
        if prefix is None:
            break
        name = name[len(prefix):]
        if prefix == '%':
            # Instance policies have already been decoded into object settings.
            name = name.lstrip('+-!?*>&^<|')
    return name


def apply_prefix_bulk(objects):
    """Normalize imported object names after adapters have read their properties."""
    prefs = get_prefs()
    setting = prefs.apply_prefix
    if setting == 'none' and not prefs.strip_object_prefixes_on_import:
        return

    prefix_type = int(setting == 'legacy')

    # A model can return the same armature more than once. Rename each object
    # once, and never visit bones, vertex groups or animation data.
    for ob in dict.fromkeys(objects):
        if ob.type in VALID_FRAMES:
            if is_frame(ob):
                no_prefix = _strip_import_prefixes(ob.name, ('frame_', 'frame ')) or 'frame'
                prefix = 'frame_'
            else:
                no_prefix = _strip_import_prefixes(ob.name, _import_marker_prefixes) or 'marker'
                prefix = '$' if ob.nwo.marker_type == '_connected_geometry_marker_type_physics_constraint' else '#'
        elif ob.type in VALID_MESHES:
            mesh_type = types.get(ob.data.nwo.mesh_type)
            if mesh_type is None:
                continue
            prefixes = _import_mesh_prefixes
            if ob.data.nwo.mesh_type in {'_connected_geometry_mesh_type_water_surface',
                                        '_connected_geometry_mesh_type_water_physics_volume'}:
                prefixes = ('~',) + prefixes
            no_prefix = _strip_import_prefixes(ob.name, prefixes) or 'mesh'
            if get_game() in {'halo3', 'halo3odst'} and (
                    ob.data.nwo.mesh_type == '_connected_geometry_mesh_type_poop'
                    or (ob.data.nwo.mesh_type == '_connected_geometry_mesh_type_default'
                        and poll_ui(('scenario', 'prefab', 'multi_prefab')))):
                no_prefix = strip_instance_pixel_fade(no_prefix) or 'mesh'
            prefix = mesh_type[prefix_type]
        else:
            continue
        ob.name = ('' if setting == 'none' else prefix) + no_prefix
