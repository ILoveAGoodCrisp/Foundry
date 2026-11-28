import bpy
from mathutils import Matrix

from ..icons import get_icon_id

from .. import object_type_defaults, utils
from ..game_capabilities import marker_type_supported

class NWO_MeshToMarker(bpy.types.Operator):
    bl_idname = 'nwo.mesh_to_marker'
    bl_label = 'Convert to Marker'
    bl_description = 'Converts selected objects to markers'
    bl_options = {'REGISTER', 'UNDO'}
    
    @classmethod
    def poll(cls, context):
        return bpy.ops.object.mode_set.poll()
    
    def items_marker_type(self, context):
        h4 = utils.is_corinth()
        items = []

        if utils.poll_ui(("model", "sky")):
            items.append(
                (
                    "_connected_geometry_marker_type_model",
                    "Model Marker",
                    "Default marker type. Can be used as an attachment point for objects and effects",
                    get_icon_id("marker"),
                    0,
                )
            )
            items.append(
                (
                    "_connected_geometry_marker_type_effects",
                    "Effects",
                    'Marker type which automatically gets "fx_" prepended to the marker name at export',
                    get_icon_id("effects"),
                    1,
                )
            )
            if utils.poll_ui("model"):
                items.append(
                    (
                        "_connected_geometry_marker_type_garbage",
                        "Garbage",
                        "Marker for creating effects with velocity. Typically used for model damage sections",
                        get_icon_id("garbage"),
                        2,
                    )
                )
                items.append(
                    (
                        "_connected_geometry_marker_type_hint",
                        "Hint",
                        "This marker tells AI how to interact with parts of the model",
                        get_icon_id("hint"),
                        3,
                    )
                )
                items.append(
                    (
                        "_connected_geometry_marker_type_pathfinding_sphere",
                        "Pathfinding Sphere",
                        "Informs AI about how to path around this object. The sphere defines a region that AI should not enter",
                        get_icon_id("pathfinding_sphere"),
                        4,
                    )
                )
                items.append(
                    (
                        "_connected_geometry_marker_type_physics_constraint",
                        "Physics Constraint",
                        "Used for creating hinge and socket like contraints for objects. Allows object to have parts which react physically. For example creating a door which can be pushed open by the player, or a bipeds ragdoll",
                        get_icon_id("physics_constraint"),
                        5,
                    )
                )
                items.append(
                    (
                        "_connected_geometry_marker_type_target",
                        "Target",
                        "Used to specify an area on the model AI should target. Also used for checking whether a player is aiming at a target or not. Target properties are specified in the model tag",
                        get_icon_id("target"),
                        6,
                    )
                )
                if h4:
                    items.append(
                        (
                            "_connected_geometry_marker_type_airprobe",
                            "Airprobe",
                            "Airprobes store a representation of scenario lighting at their origins. Objects close to this airprobe will take its lighting values as their own. Helpful if an object is not being lit correctly in the scenario",
                            get_icon_id("airprobe"),
                            7,
                        )
                    )
        elif utils.poll_ui("scenario"):
            items.append(
                (
                    "_connected_geometry_marker_type_model",
                    "Structure Marker",
                    "Default marker type. Can be used as an attachment point for objects in Sapien",
                    get_icon_id("marker"),
                    0,
                )
            )
            items.append(
                (
                    "_connected_geometry_marker_type_game_instance",
                    'Game Object',
                    "Creates the specified tag at this point in the scenario",
                    get_icon_id('game_object'),
                    1,
                )
            )
            
            items.append(
                (
                    "_connected_geometry_marker_type_airprobe",
                    "Airprobe",
                    "Airprobes store a representation of scenario lighting at their origins. Objects close to this airprobe will take its lighting values as their own. Helpful if an object is not being lit correctly in the scenario",
                    get_icon_id("airprobe"),
                    2,
                )
            )

            if h4:
                items.append(
                    (
                        "_connected_geometry_marker_type_envfx",
                        "Environment Effect",
                        "Marker which loops the specified effect",
                        get_icon_id("environment_effect"),
                        3,
                    )
                )
                items.append(
                    (
                        "_connected_geometry_marker_type_lightCone",
                        "Light Cone",
                        "Creates a light cone with the parameters defined",
                        get_icon_id("light_cone"),
                        4,
                    )
                )

        if utils.poll_ui('scenario'):
            for index, (kind, label, icon) in enumerate((('decal', 'Decal', 'marker'), ('decorator', 'Decorator', 'decorator'),
                                                        ('player_start', 'Player Starting Location', 'marker'), ('cutscene_flag', 'Cutscene Flag', 'marker'),
                                                        ('scenario_object', 'Scenario Object', 'scenario'), ('cubemap', 'Cubemap Point', 'cubemap')), 5):
                items.append(('_connected_geometry_marker_type_' + kind, label, '', get_icon_id(icon), index))
        return [item for item in items if marker_type_supported(item[0], utils.get_game(), utils.get_scene_props().asset_type)]
    
    marker_type: bpy.props.EnumProperty(
        name='Marker Type',
        items=items_marker_type,
        options={'SKIP_SAVE'}
    )
    maintain_mesh: bpy.props.BoolProperty(
        description='Saves the object mesh to the blend and adds to an instanced collection linked to the new marker',
        options={'SKIP_SAVE'}
    )
    
    called_once: bpy.props.BoolProperty()
    
    meshes_selected: bpy.props.BoolProperty(options={'SKIP_SAVE'})

    def execute(self, context):
        if not marker_type_supported(self.marker_type, utils.get_game(), utils.get_scene_props().asset_type):
            self.report({'ERROR'}, 'This marker type is not supported by the selected game')
            return {'CANCELLED'}
        # Redo restores objects before evaluating their world matrices. Refresh
        # them before conversion captures the source and child transforms.
        context.view_layer.update()
        self.meshes_selected = any([utils.is_mesh(ob) for ob in context.selected_objects])
        if not self.called_once and self.meshes_selected and self.marker_type == '_connected_geometry_marker_type_game_instance':
            self.maintain_mesh = True
        self.called_once = True
        to_convert = set()
        to_set = set()
        active_name = context.object.name
        for ob in context.selected_objects:
            if utils.is_mesh(ob):
                to_convert.add(ob)
            elif utils.is_marker(ob):
                to_set.add(ob)
                ob.select_set(False)
            else:
                ob.select_set(False)

        if not to_convert and not to_set:
            self.report({'INFO'}, 'No valid objects to convert')
            return {'CANCELLED'}

        for ob in to_convert:
            marker = convert_to_marker(ob, self.maintain_mesh)
            marker.select_set(False)
            to_set.add(marker)

        for ob in to_set:
            match self.marker_type:
                case '_connected_geometry_marker_type_model':
                    ob.nwo.marker_type = '_connected_geometry_marker_type_model'
                    ob.empty_display_type = 'ARROWS'
                case '_connected_geometry_marker_type_effects':
                    ob.nwo.marker_type = '_connected_geometry_marker_type_effects'
                    ob.empty_display_type = 'ARROWS'
                    if not ob.name.lower().startswith("fx_"):
                        ob.name = 'fx_' + ob.name
                case '_connected_geometry_marker_type_garbage':
                    ob.nwo.marker_type = '_connected_geometry_marker_type_garbage'
                    ob.empty_display_type = 'ARROWS'
                case '_connected_geometry_marker_type_hint':
                    ob.nwo.marker_type = '_connected_geometry_marker_type_hint'
                    ob.empty_display_type = 'ARROWS'
                case '_connected_geometry_marker_type_pathfinding_sphere':
                    ob.nwo.marker_type = '_connected_geometry_marker_type_pathfinding_sphere'
                    ob.empty_display_type = 'SPHERE'
                case '_connected_geometry_marker_type_physics_constraint':
                    ob.nwo.marker_type = '_connected_geometry_marker_type_physics_constraint'
                    ob.empty_display_type = 'ARROWS'
                case '_connected_geometry_marker_type_target':
                    ob.nwo.marker_type = '_connected_geometry_marker_type_target'
                    ob.empty_display_type = 'SPHERE'
                case '_connected_geometry_marker_type_airprobe':
                    ob.nwo.marker_type = '_connected_geometry_marker_type_airprobe'
                    ob.empty_display_type = 'SPHERE'
                case '_connected_geometry_marker_type_cubemap':
                    ob.nwo.marker_type = self.marker_type
                    ob.empty_display_type = 'CUBE'
                case '_connected_geometry_marker_type_game_instance':
                    ob.nwo.marker_type = '_connected_geometry_marker_type_game_instance'
                    ob.empty_display_type = 'ARROWS'
                case '_connected_geometry_marker_type_decal' | '_connected_geometry_marker_type_decorator' | '_connected_geometry_marker_type_player_start' | '_connected_geometry_marker_type_cutscene_flag' | '_connected_geometry_marker_type_scenario_object':
                    ob.nwo.marker_type = self.marker_type
                    ob.empty_display_type = 'ARROWS'
                case '_connected_geometry_marker_type_envfx':
                    ob.nwo.marker_type = '_connected_geometry_marker_type_envfx'
                    ob.empty_display_type = 'ARROWS'
                case '_connected_geometry_marker_type_lightCone':
                    ob.nwo.marker_type = '_connected_geometry_marker_type_lightCone'
                    ob.empty_display_type = 'ARROWS'
            if self.maintain_mesh and ob.instance_type == 'COLLECTION':
                ob.empty_display_type = 'PLAIN_AXES'
                ob.empty_display_size = 0.01
                ob.nwo.marker_instance = True
            object_type_defaults.apply(ob, ob.nwo.marker_type)
        
        bpy.ops.object.delete()
        
        [ob.select_set(True) for ob in to_set]
        new_active = bpy.data.objects.get(active_name, 0)
        if new_active:
            utils.set_active_object(new_active)
        self.report({'INFO'}, f"Converted {len(to_set)} objects to markers")
        return {'FINISHED'}
    
    def invoke(self, context, event):
        if self.meshes_selected and self.marker_type == '_connected_geometry_marker_type_game_instance':
            self.maintain_mesh = True
        return self.execute(context)
    
    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.prop(self, 'marker_type', text='Marker Type')
        if self.meshes_selected:
            layout.prop(self, 'maintain_mesh', text='Keep Mesh')
            

def convert_to_marker(ob: bpy.types.Object, maintain_mesh=False) -> bpy.types.Object:
    original_name = str(ob.name)
    ob.name += "_OLD"
    children = {child_ob: child_ob.matrix_world.copy() for child_ob in ob.children}
    original_collections = ob.users_collection
    marker = bpy.data.objects.new(original_name, None)
    for coll in original_collections:
        coll.objects.link(marker)
    if ob.parent is not None:
        marker.parent = ob.parent
        marker.parent_type = ob.parent_type
        if marker.parent_type == "BONE":
            marker.parent_bone = ob.parent_bone
        marker.matrix_parent_inverse = ob.matrix_parent_inverse.copy()

    marker.matrix_world = ob.matrix_world.copy()
    marker.nwo.region_name = ob.nwo.region_name
    marker.nwo.permutation_name = ob.nwo.permutation_name
    marker.nwo.marker_uses_regions = ob.nwo.marker_uses_regions
    for perm in ob.nwo.marker_permutations:
        marker.nwo.marker_permutations.add().name = perm.name
        
    ob_length = max(ob.dimensions.x, ob.dimensions.y, ob.dimensions.z)
    if ob_length == ob.dimensions.x:
        ob_length_scaled = ob_length / ob.scale.x
    elif ob_length == ob.dimensions.y:
        ob_length_scaled = ob_length / ob.scale.y
    else:
        ob_length_scaled = ob_length / ob.scale.z
        
    marker.empty_display_size = ob_length_scaled / 2
    if maintain_mesh:
        # Reset a separate display object so the source and its hierarchy stay
        # in place until conversion finishes. Only the marker supplies placement.
        mesh_ob = ob.copy()
        mesh_ob.name = original_name + '_MARKER_SHAPE'
        mesh_ob.parent = None
        mesh_ob.matrix_parent_inverse = Matrix.Identity(4)
        mesh_ob.animation_data_clear()
        mesh_ob.constraints.clear()
        mesh_ob.delta_location = (0, 0, 0)
        mesh_ob.delta_rotation_euler = (0, 0, 0)
        mesh_ob.delta_rotation_quaternion = (1, 0, 0, 0)
        mesh_ob.delta_scale = (1, 1, 1)
        mesh_ob.matrix_world = Matrix.Identity(4)
        secret_coll = bpy.data.collections.new(original_name)
        secret_coll.objects.link(mesh_ob)
        marker.instance_type = 'COLLECTION'
        marker.instance_collection = secret_coll
        marker.nwo.marker_instance = True
        
    for child_ob, matrix_world in children.items():
        child_ob.parent = marker
        child_ob.matrix_world = matrix_world
        
    return marker
