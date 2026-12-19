from enum import Enum
from math import radians
import random
import uuid
import bpy
from functools import lru_cache

from ..constants import face_prop_descriptions
from ..constraint_frames import physics_child_bones
from ..animation_events import (CINEMATIC_ANIMATION_EVENT_TYPES, EVENT_TYPE_OBJECT_FUNCTION,
                                OBJECT_FUNCTION_ITEMS, WRINKLE_FACE_REGIONS)
from ..game_capabilities import ANIMATION_EVENT_ITEMS

from .. import utils
from ..tags.scenario_cubemaps import RESOLUTIONS as CUBEMAP_RESOLUTIONS
from ..tags.scenario_markers import enum_options


@lru_cache(maxsize=None)
def player_start_items(game, field):
    options = enum_options(game, 'player starting locations', field)
    return [(str(i), name.title(), '', i) for i, name in enumerate(options)] or [('0', 'Default', '', 0)]


def player_start_enum(field):
    def items(self, context):
        project = utils.get_project()
        game = project.game if project else 'reach'
        return player_start_items(game, field)
    return items


@lru_cache(maxsize=7)
def camera_point_type_items(game):
    options = enum_options(game, 'cutscene camera points', 'type')
    return [(str(i), name.title(), '', i) for i, name in enumerate(options)] or [('0', 'Normal', '', 0)]


def camera_point_types(self, context):
    project = utils.get_project()
    return camera_point_type_items(project.game if project else 'reach')

class IgnoreReason(Enum):
    none = 0
    export_this = 1
    invalid_type = 2
    view_layer = 3
    exclude = 4
    parent = 5

def recursive_parentage(ob):
    if ob.parent:
        return recursive_parentage(ob.parent)
        
    return ob.nwo.ignore_for_export

class NWO_FaceAnimationSettings(bpy.types.PropertyGroup):
    source_kind: bpy.props.EnumProperty(
        name="Pose Source",
        items=(
            ('AUTO', "Automatic", "Use a compatible action or the original animation graph, with default poses as a fallback"),
            ('TAG', "Animation Graph", "Read poses directly from an animation graph and its parents"),
            ('ACTION', "Blender Action", "Read poses from a Blender action"),
            ('DEFAULT', "Default Poses", "Generate expressions from the rig's facial bones"),
        ),
    )
    graph_path: bpy.props.StringProperty(
        name="Animation Graph", subtype='FILE_PATH',
        description="Optional graph override. Leave blank to use the rig's original animation graph",
    )
    source: bpy.props.PointerProperty(
        name="Source Action", type=bpy.types.Action,
        description="Action containing facial poses for this character",
    )
    layout: bpy.props.EnumProperty(
        name="Frame Layout",
        items=(
            ('AUTO', "Automatic", "Detect a supported facial overlay layout"),
            ('HALO3', "Halo 3 Overlay", "Use the documented or retail Halo 3 expression order"),
            ('CUSTOM', "Custom Frames", "Use the frame assignments saved on this character"),
        ),
    )
    source_frame: bpy.props.IntProperty(
        name="Source Frame", default=1, description="Blender frame to sample in the source action",
    )
    expression_frames: bpy.props.IntVectorProperty(
        size=9, min=-1, default=(-1,) * 9,
        description="Source action frame for this expression. Use -1 to use the detected layout when available",
    )
    jaw_open_frame: bpy.props.IntProperty(
        name="Jaw Open", min=-1, default=-1,
        description="Source frame for Jaw Open. Use -1 to use the detected layout when available",
    )
    show_expression_frames: bpy.props.BoolProperty(name="Expression Frames")
    strength: bpy.props.FloatProperty(
        name="Strength", min=0.0, max=1.0, default=1.0, subtype='FACTOR',
        description="Blend from the current face pose towards the selected expression",
    )
    insert_keys: bpy.props.BoolProperty(
        name="Insert Keys", description="Key the affected facial controls in the active animation",
    )


# MARKER PERM PROPERTIES
# ----------------------------------------------------------
class NWO_MarkerPermutationItems(bpy.types.PropertyGroup):
    name: bpy.props.StringProperty(name="Permutation")
    
# CAMERA ACTOR PROPERTIES
# ----------------------------------------------------------
def poll_actor(self, object):
    if object.type == 'ARMATURE' and (object.nwo.cinematic_object or object.nwo.cinematic_objectless):
        for item in self.id_data.nwo.actors:
            if item.actor is object:
                return False
        return True
    
actor_cam_items = [
    ('DEFAULT', "Default", "Use the camera's setting"),
    ('OFF', "Disabled", ""),
    ('ON', "Enabled", ""),
]

class NWO_ActorItems(bpy.types.PropertyGroup):
    actor: bpy.props.PointerProperty(
        name="Actor",
        type=bpy.types.Object,
        poll=poll_actor,
    )
    
    lightmap_shadow: bpy.props.EnumProperty(
        name="Lightmap Shadow",
        description="Object receives and casts shadows from the lightmap",
        items=actor_cam_items,
    )
    high_res: bpy.props.EnumProperty(
        name="Never Imposter",
        description="Object never switches to its imposter model",
        items=actor_cam_items,
    )

class NWO_ActorAttachmentItems(bpy.types.PropertyGroup):
    def attachment_type_clean_tag_path(self, context):
        self["attachment_type"] = utils.clean_tag_path(self["attachment_type"]).strip('"')

    name: bpy.props.StringProperty(
        name="Name",
        options={'HIDDEN'},
    )

    invisible: bpy.props.BoolProperty(
        name="Invisible",
        description="Make this attachment invisible in game",
        options=set(),
    )

    marker_name: bpy.props.StringProperty(
        name="Marker Name",
        description="Marker on this actor where the attachment should be placed",
        options=set(),
    )

    attachment_marker_name: bpy.props.StringProperty(
        name="Attachment Marker Name",
        description="Marker on the attachment object used to align it to the actor marker",
        options=set(),
    )

    attachment_type: bpy.props.StringProperty(
        name="Attachment Type",
        description="Object tag to attach to this actor",
        options=set(),
        update=attachment_type_clean_tag_path,
    )
    
def poll_cinematic_light(self, object):
    if object.type == 'LIGHT':
        for item in self.id_data.nwo.cinematic_lights:
            if item.light is object:
                return False
        return True

class NWO_CinematicLightItems(bpy.types.PropertyGroup):
    light: bpy.props.PointerProperty(
        name="Light",
        type=bpy.types.Object,
        poll=poll_cinematic_light,
    )

class NWO_CinematicLightingTemplate(bpy.types.PropertyGroup):
    def clean_lighting_path(self, context):
        self['lighting'] = utils.clean_tag_path(self['lighting'], 'new_cinematic_lighting').strip('"')

    shot: bpy.props.IntProperty(name="Shot", default=1, min=1, max=64)
    lighting: bpy.props.StringProperty(name="Lighting Template", update=clean_lighting_path)
    marker: bpy.props.StringProperty(name="Marker")
    persist: bpy.props.BoolProperty(name="Persist Across Shots")
    source_data: bpy.props.StringProperty(
        name="Original Cinematic Lighting", options={'HIDDEN'},
        description="Versioned source lighting parameters retained for future export",
    )
    preview_rig: bpy.props.PointerProperty(name="Lighting Preview Rig", type=bpy.types.Object)
    
class NWO_AuthoredCinematicLighting(bpy.types.PropertyGroup):
    scene: bpy.props.PointerProperty(name="Scene", type=bpy.types.Scene)
    shot: bpy.props.IntProperty(name="Shot", default=1, min=1, max=64)
    persist: bpy.props.BoolProperty(name="Persist Across Shots", default=True)
    marker: bpy.props.StringProperty(name="Lighting Marker")
    settings: bpy.props.StringProperty(options={'HIDDEN'})
    source_data: bpy.props.StringProperty(name="Native Lighting Settings", options={'HIDDEN'})
    preview_rig: bpy.props.PointerProperty(type=bpy.types.Object)


cin_shot_options = [
    ('DEFAULT', "Default", "Enables this setting for the current shot only"),
    ('CLEAR', "Clear", "Clear settings that have persisted across shots"),
    ('PERSIST', "Persist Across Shots", "Carry this setting forward to future shots, stopping if cleared"),
]

# OBJECT PROPERTIES
# ----------------------------------------------------------
class NWO_CinematicAnimationEvent(bpy.types.PropertyGroup):
    shot: bpy.props.IntProperty(
        name="Shot", min=1, max=64, default=1, options=set(),
        description="Shot whose actor animation graph clip receives this event",
    )
    event_type: bpy.props.EnumProperty(
        name="Type", options=set(), default=EVENT_TYPE_OBJECT_FUNCTION,
        items=[item for item in ANIMATION_EVENT_ITEMS if item[0] in CINEMATIC_ANIMATION_EVENT_TYPES],
    )
    object_function_name: bpy.props.EnumProperty(
        name="Object Function", options=set(), items=OBJECT_FUNCTION_ITEMS,
    )
    object_function_custom_name: bpy.props.StringProperty(name="Function Name", options=set())
    wrinkle_map_face_region: bpy.props.EnumProperty(
        name="Face Region", options=set(), items=[(name, name, '') for name in WRINKLE_FACE_REGIONS],
    )
    use_frame_range: bpy.props.BoolProperty(name="Limit to Frame Range", options=set())
    frame_start: bpy.props.IntProperty(name="Start Offset", min=0, options=set(),
                                        description="First frame of the event, relative to the start of the shot")
    frame_end: bpy.props.IntProperty(name="End Offset", min=0, options=set(),
                                      description="Last frame of the event, relative to the start of the shot")


class NWO_CinematicScreenEffect(bpy.types.PropertyGroup):
    def clean_tag_path(self, context):
        self["screen_effect"] = utils.clean_tag_path(self["screen_effect"]).strip('"')

    screen_effect: bpy.props.StringProperty(
        name="Screen Effect", options=set(), update=clean_tag_path,
        description="Area screen effect tag to play during this shot",
    )
    delay: bpy.props.IntProperty(
        name="Delay", min=0, options=set(),
        description="Frames from the start of the shot to the start of the effect",
    )
    duration: bpy.props.IntProperty(
        name="Duration", min=0, options=set(),
        description="Frames from the start to the end of the effect",
    )
    persist: bpy.props.BoolProperty(name="Persist Entire Shot", default=True, options=set())


class NWO_CinematicInputConstraint(bpy.types.PropertyGroup):
    user_input_bounds_t: bpy.props.FloatProperty(name="Look Up Limit", subtype='ANGLE', options=set())
    user_input_bounds_l: bpy.props.FloatProperty(name="Look Left Limit", subtype='ANGLE', options=set())
    user_input_bounds_b: bpy.props.FloatProperty(name="Look Down Limit", subtype='ANGLE', options=set())
    user_input_bounds_r: bpy.props.FloatProperty(name="Look Right Limit", subtype='ANGLE', options=set())
    user_input_bounds_delay: bpy.props.IntProperty(
        name="Delay", options=set(), description="Frames from shot start to the constraint",
    )
    user_input_bounds_time: bpy.props.IntProperty(
        name="Duration", options=set(), description="Duration of this constraint in frames",
    )
    frictional_force: bpy.props.FloatProperty(
        name="User Input Friction", options=set(),
        description="Amount of friction applied when the user attempts to move the camera",
    )


class NWO_CinematicTextureMovie(bpy.types.PropertyGroup):
    def clean_tag_path(self, context):
        self["bink_movie"] = utils.clean_tag_path(self["bink_movie"], '.bink').strip('"')

    bink_movie: bpy.props.StringProperty(
        name="Bink Movie", options=set(), update=clean_tag_path,
        description="Bink movie tag for this shot cue",
    )
    frame_offset: bpy.props.IntProperty(
        name="Frame Offset", options=set(), description="Frame of this cue relative to the start of the shot",
    )
    action: bpy.props.EnumProperty(name="Action", options=set(), items=(
        ('START', "Start", "Start the texture movie"),
        ('STOP', "Stop", "Stop the texture movie"),
    ))


class NWO_Halo1ScreenTreatment(bpy.types.PropertyGroup):
    filter: bpy.props.BoolProperty(name="Screen Filter")
    tint: bpy.props.BoolProperty(name="Desaturation Tint")
    convolution: bpy.props.BoolProperty(name="Convolution")
    video: bpy.props.BoolProperty(name="Video Noise and Overbright")
    script_value: bpy.props.BoolProperty(name="Screen Effect Script Value")
    script_screen_light: bpy.props.FloatVectorProperty(size=2, min=0)
    script_screen_desaturation: bpy.props.FloatVectorProperty(size=2, default=(0, 1), min=0, max=1)
    script_bool: bpy.props.BoolProperty(name="Additive")
    filter_time: bpy.props.FloatProperty(name="Filter Duration", min=0, subtype='TIME_ABSOLUTE')
    script_color: bpy.props.FloatVectorProperty(name="Tint", size=3, default=(1, 1, 1), min=0, max=1, subtype='COLOR')
    script_screen_modes: bpy.props.IntVectorProperty(size=2, default=(1, 2), min=0, max=3)
    script_screen_amount: bpy.props.FloatVectorProperty(size=2, default=(0, 10), min=0)
    convolution_time: bpy.props.FloatProperty(name="Convolution Duration", min=0, subtype='TIME_ABSOLUTE')
    script_screen_noise: bpy.props.IntProperty(name="Noise Mode", default=1, min=0, max=2)
    script_screen_overbright: bpy.props.FloatProperty(
        name="Overbright", description="0 leaves brightness unchanged, 1 doubles it, and 2 quadruples it",
        min=0, max=2,
    )
    value_index: bpy.props.IntProperty(name="Value Index", min=0, max=32767)
    value: bpy.props.FloatProperty(name="Value")


class NWO_CinematicClipSubject(bpy.types.PropertyGroup):
    def update_actor(self, context):
        self.actor_name = self.actor.name if self.actor is not None else ""

    actor_name: bpy.props.StringProperty(options={'HIDDEN'})
    actor: bpy.props.PointerProperty(name="Actor", type=bpy.types.Object, poll=poll_actor, update=update_actor)


class NWO_CinematicClipPlane(bpy.types.PropertyGroup):
    center: bpy.props.FloatVectorProperty(
        name="Center", size=3, options=set(), description="Plane center in Halo world coordinates",
    )
    direction: bpy.props.FloatVectorProperty(
        name="Direction", size=3, default=(0.0, 0.0, 1.0), options=set(), description="Plane direction in Halo axes",
    )
    frame_start: bpy.props.IntProperty(name="Start Offset", options=set())
    frame_end: bpy.props.IntProperty(name="End Offset", options=set())
    subjects: bpy.props.CollectionProperty(type=NWO_CinematicClipSubject, options=set())


class NWO_ObjectPropertiesGroup(bpy.types.PropertyGroup):
    biped_controller_bone: bpy.props.StringProperty(
        name="Biped Controller Bone",
        description="Bone containing character movement. Legacy exports write it as controller motion and omit it from the model skeleton",
        options=set())
    scale_model: bpy.props.BoolProperty(options={'HIDDEN'})
    
    export_name: bpy.props.StringProperty(options={'HIDDEN'})
    
    def node_order_source_clean_tag_path(self, context):
        project = utils.get_project()
        extension = '.render_model'
        if project is not None and project.game == 'halo1':
            extension = '.model' if self["node_order_source"].lower().endswith('.model') else '.gbxmodel'
        self["node_order_source"] = utils.clean_tag_path(self["node_order_source"], extension).strip('"')
    
    node_order_source: bpy.props.StringProperty(
        name="Original Render Model",
        description="Tag relative path to the render_model tag which provides the bone order for this armature",
        update=node_order_source_clean_tag_path,
        override={'LIBRARY_OVERRIDABLE'},
    )
    
    invert_control_aim: bpy.props.BoolProperty(
        name="Aim Control Toggle",
        description="Inverts the constraint relationship between the Aim Control and aim pitch / aim yaw bones. Allows the aim pitch and aim yaw bones to control the aim control bone"
    )
    
    control_aim: bpy.props.StringProperty(
        name="Aim Control Bone",
        description="Bone used to control the aim yaw and pitch bones on a halo armature",
        options=set(),
    )
    
    invert_control_rig: bpy.props.BoolProperty(
        name="Invert Control Rig",
        description="Inverts the constraint relationship between the control (FK & IK) rig and deform bones"
    )
    
    face_animation: bpy.props.PointerProperty(type=NWO_FaceAnimationSettings)

    # CINEMATIC
    
    # CIN CAMERA
    cinematic_extra_camera_enabled: bpy.props.BoolProperty(
        name="Enabled", default=True,
        description="Enable this extra camera's game feed at the current frame; can be keyframed",
        override={'LIBRARY_OVERRIDABLE'},
    )
    
    def screen_effect_clean_tag_path(self, context):
        self["screen_effect"] = utils.clean_tag_path(self["screen_effect"]).strip('"')
    
    screen_effect: bpy.props.StringProperty(
        name="Screen Effect",
        options=set(),
        description="Screen Effect tag to play while this camera is used for a shot",
        update=screen_effect_clean_tag_path,
    )
    
    screen_effect_delay: bpy.props.IntProperty(
        name="Delay",
        options=set(),
        description="Delay the appearance of this screen effect by x frames",
    )
    
    screen_effect_time: bpy.props.IntProperty(
        name="End After",
        options=set(),
        description="Ends the screen effect x frames after starting. 0 means this screen effect lasts for the entire shot duration"
    )

    screen_effects: bpy.props.CollectionProperty(type=NWO_CinematicScreenEffect, options=set())
    active_screen_effect_index: bpy.props.IntProperty(min=0, options={'HIDDEN'})
    screen_effects_initialized: bpy.props.BoolProperty(options={'HIDDEN'})

    def add_screen_effect(self):
        self.screen_effects_initialized = True
        item = self.screen_effects.add()
        item.name = uuid.uuid4().hex
        return item
    
    user_input_bounds_t: bpy.props.FloatProperty(
        name="Look Up Limit",
        description="The maximum angle the user may look up",
        subtype='ANGLE',
        options=set(),
        min=0,
        max=radians(180)
    )
    user_input_bounds_l: bpy.props.FloatProperty(
        name="Look Left Limit",
        description="The maximum angle the user may look left",
        subtype='ANGLE',
        options=set(),
        min=0,
        max=radians(180)
    )
    user_input_bounds_b: bpy.props.FloatProperty(
        name="Look Down Limit",
        description="The maximum angle the user may look down",
        subtype='ANGLE',
        options=set(),
        min=0,
        max=radians(180)
    )
    user_input_bounds_r: bpy.props.FloatProperty(
        name="Look Right Limit",
        description="The maximum angle the user may look right",
        subtype='ANGLE',
        options=set(),
        min=0,
        max=radians(180)
    )
    
    user_input_bounds_delay: bpy.props.IntProperty(
        name="Delay",
        options=set(),
        description="Delay allowing user input by x frames"
    )
    
    user_input_bounds_time: bpy.props.IntProperty(
        name="End After",
        options=set(),
        description="Restricts user input x frames after starting. 0 means the user input is allowed for the entire shot duration"
    )
    
    frictional_force: bpy.props.FloatProperty(
        name="User Input Friction",
        options=set(),
        description="Amount of friction applied when the user attempts to move the camera"
    )

    input_constraints: bpy.props.CollectionProperty(type=NWO_CinematicInputConstraint, options=set())
    active_input_constraint_index: bpy.props.IntProperty(min=0, options={'HIDDEN'})
    input_constraints_initialized: bpy.props.BoolProperty(options={'HIDDEN'})

    def add_input_constraint(self):
        self.input_constraints_initialized = True
        item = self.input_constraints.add()
        item.name = uuid.uuid4().hex
        return item

    texture_movies: bpy.props.CollectionProperty(type=NWO_CinematicTextureMovie, options=set())
    active_texture_movie_index: bpy.props.IntProperty(min=0, options={'HIDDEN'})

    def add_texture_movie(self):
        item = self.texture_movies.add()
        item.name = uuid.uuid4().hex
        return item

    cinematic_auto_clip: bpy.props.BoolProperty(
        name="Use Camera Clipping",
        description="Use Clip Start and Clip End to generate clipping planes for actors entering those planes",
        default=True, options=set(),
    )
    halo1_screen_treatment: bpy.props.PointerProperty(type=NWO_Halo1ScreenTreatment)

    clip_planes: bpy.props.CollectionProperty(type=NWO_CinematicClipPlane, options=set())
    active_clip_plane_index: bpy.props.IntProperty(min=0, options={'HIDDEN'})

    def add_clip_plane(self):
        item = self.clip_planes.add()
        item.name = uuid.uuid4().hex
        return item
    
    # CIN ACTOR
    
    def cinematic_object_clean_tag_path(self, context):
        self["cinematic_object"] = utils.clean_tag_path(self["cinematic_object"]).strip('"')
    
    cinematic_object: bpy.props.StringProperty(
        name="Cinematic Object",
        description="The object that should represent this actor in cinematic scene tags. This should be any high level object tag such as .scenery or .biped",
        update=cinematic_object_clean_tag_path,
        options=set(),
        override={'LIBRARY_OVERRIDABLE'}
    )
    
    cinematic_variant: bpy.props.StringProperty(
        name="Cinematic Variant",
        description="Cinematic Object Variant",
        options=set()
    )
    
    cinematic_permutation: bpy.props.StringProperty(
        name="Cinematic Permutation",
        description="Halo 1 model permutation to apply when the actor is created",
        options=set(),
        override={'LIBRARY_OVERRIDABLE'},
    )

    # Retain the numbered selection in Blender files authored with older builds.
    cinematic_permutation_index: bpy.props.IntProperty(
        min=0, max=32767, default=0,
        options={'HIDDEN'},
        override={'LIBRARY_OVERRIDABLE'},
    )

    @property
    def cinematic_permutation_selection(self) -> str | int:
        if self.is_property_set('cinematic_permutation'):
            return self.cinematic_permutation.strip()
        return self.cinematic_permutation_index or ''

    cinematic_animation_compression: bpy.props.EnumProperty(
        name="Animation compression",
        description="Compression applied to every animation in this actor's exported cinematic graph",
        options=set(),
        override={'LIBRARY_OVERRIDABLE'},
        items=[
            ('uncompressed', "Uncompressed", "Use the highest quality animation setting"),
            ('medium', "Medium", "Medium animation compression"),
            ('rough', "Rough", "Highest level of animation compression"),
        ],
        default='uncompressed',
    )

    cinematic_animation_events: bpy.props.CollectionProperty(type=NWO_CinematicAnimationEvent)
    active_cinematic_animation_event_index: bpy.props.IntProperty(default=-1, options=set())

    cinematic_objectless: bpy.props.BoolProperty(
        name="No Object Tag", description="Retain an imported cinematic actor with no object tag reference",
        options={'HIDDEN'},
    )

    def update_cinematic_lighting(self, context):
        if (any(row.preview_rig is not None for row in self.cinematic_lighting_templates)
                or any(row.scene == context.scene and row.preview_rig is not None
                       for row in self.cinematic_authored_lighting)):
            from ..ui.panel.cinematic_lighting import refresh_actor_lighting
            refresh_actor_lighting(context, self.id_data)

    cinematic_lighting: bpy.props.EnumProperty(
        name="Cinematic Lighting",
        options=set(),
        update=update_cinematic_lighting,
        items=[
            ('NONE', "None", "No special cinematic lighting tag is created for this actor"),
            ('PERSIST', "Persist", "One cinematic lighting tag is created for this actor and it persists in each shot the actor is active"),
            ('PER_SHOT', "Per Shot", "A cinematic lighting tag is created per shot for this actor"),
            ('TEMPLATE', "Imported Assignments", "Preserve imported lighting assignments, copying their templates only when destination tags are missing"),
            ('AUTHORED', "Authored in Blender", "Use the actor's Foundry lighting setups"),
        ]
    )

    def clean_cinematic_lighting_template(self, context):
        self['cinematic_lighting_template'] = utils.clean_tag_path(self['cinematic_lighting_template'], 'new_cinematic_lighting').strip('"')

    cinematic_lighting_template: bpy.props.StringProperty(
        name="Lighting Template", update=clean_cinematic_lighting_template,
        description="Optional new_cinematic_lighting tag to copy, with its light tags, when creating lighting for this actor",
    )
    cinematic_lighting_templates: bpy.props.CollectionProperty(type=NWO_CinematicLightingTemplate)
    cinematic_authored_lighting: bpy.props.CollectionProperty(type=NWO_AuthoredCinematicLighting)
    
    cinematic_lighting_marker: bpy.props.StringProperty(
        name="Lighting Marker",
        description="Marker to use as the lighting origin. If blank, the root of the character is the lighting origin",
        options=set(),
    )
    
    # cinematic flags
    
    _actor_source_items = (
        ('CREATE', "Create", "Creates the object from the specified object tag and variant"),
        ('CREATE_ANEW', "Create from Scenario", "Recreates a named scenario placement for this cinematic"),
        ('USE', "From Scenario", "Uses a named object already present in the scenario"),
    )

    object_source: bpy.props.EnumProperty( # ignored if actor name is player0, player1, player2, or player3
        name="Actor Source",
        options=set(),
        description="How the cinematic gets or creates this actor. Scenario sources use the actor name as the scenario object name",
        items=_actor_source_items,
    )

    classic_actor_source: bpy.props.EnumProperty(
        name="Actor Source",
        description="How the cinematic gets or creates this actor",
        items=(_actor_source_items[0],
               ('PLAYER_1', "Player 1", "Use the first player's live biped. Choose a biped tag matching the player's rig"),
               ('PLAYER_2', "Player 2", "Use the second player's live biped when present"),
               *_actor_source_items[1:]),
        options=set(),
    )

    classic_actor_scenario_name: bpy.props.StringProperty(
        name="Scenario Object",
        description="Name in the linked scenario's Object Names block. Leave blank to use the armature name",
        options=set(),
    )
    
    # placed_manually_in_sapien: bpy.props.BoolProperty(
    #     name="Placed Manually in Sapien",
    #     description="",
    #     options=set(),
    # )
    # object_comes_from_game: bpy.props.BoolProperty(
    #     name="Object Comes From Game",
    #     description="The cinematic script won't create this object, instead it will be retrieved from the scenario. For this flag to work the name of the cinematic actor (i.e. the armature name in Blender) must match an object in the scenario object names block",
    #     options=set(),
    # )
    # special_case: bpy.props.BoolProperty( # NOTE user should name their object player0, player1 etc
    #     name="Special Case (like player0)",
    #     description="",
    #     options=set(),
    # )
    effect_object: bpy.props.BoolProperty(
        name="Effect Object",
        description="Cinematic does not play animations on this object",
        options=set(),
    )
    no_lightmap_shadow: bpy.props.BoolProperty(
        name="No Lightmap Shadow",
        description="",
        options=set(),
    )
    apply_player_customization: bpy.props.BoolProperty(
        name="Apply Player Customization",
        description="",
        options=set(),
    )
    apply_first_person_player_customization: bpy.props.BoolProperty(
        name="Apply First Person Player Customization",
        description="",
        options=set(),
    )
    english_lipsync_manual: bpy.props.BoolProperty(
        name="Manually Animated English Lipsync",
        description="",
        options=set(),
    )
    primary_cortana: bpy.props.BoolProperty(
        name="Primary Cortana",
        description="Will the real Cortana please stand up. Indicates the primary Cortana in case you have multiple at once",
        options=set(),
    )
    preload_textures: bpy.props.BoolProperty(
        name="Preload Textures",
        description="",
        options=set(),
    )
    
    # override creation flags
    override_1_player: bpy.props.BoolProperty(
        name="Single Player",
        description="Create this actor if the game is singleplayer",
        default=True,
        options=set(),
    )
    override_2_player: bpy.props.BoolProperty(
        name="2 Player Co-op",
        description="Create this actor if the game is 2 player co-op",
        default=True,
        options=set(),
    )
    override_3_player: bpy.props.BoolProperty(
        name="3 Player Co-op",
        description="Create this actor if the game is 3 player co-op",
        default=True,
        options=set(),
    )
    override_4_player: bpy.props.BoolProperty(
        name="4 Player Co-op",
        description="Create this actor if the game is 4 player co-op",
        default=True,
        options=set(),
    )
    
    override_script: bpy.props.StringProperty(
        name="Script",
        description="Custom halo script which creates this actor if the script returns true or is left empty"
    )
    override_script_use_text: bpy.props.BoolProperty(
        name="Use Script Text",
        description="Use a Blender text datablock for the custom create condition instead of inline script text",
        options=set(),
    )
    override_script_text: bpy.props.PointerProperty(
        name="Script Text",
        options=set(),
        type=bpy.types.Text,
        description="Use the script located in the referenced blender text file. Custom halo script which creates this actor if the script returns true or is left empty"
    )
    
    # Shot props
    header: bpy.props.StringProperty(
        name="Header Script",
        options=set(),
        description="Halo script to execute before this cinematic shot starts"
    )
    header_use_text: bpy.props.BoolProperty(
        name="Use Header Text",
        description="Use a Blender text datablock for the header script instead of inline script text",
        options=set(),
    )
    
    footer: bpy.props.StringProperty(
        name="Footer Script",
        options=set(),
        description="Halo script to execute after this cinematic shot ends"
    )
    footer_use_text: bpy.props.BoolProperty(
        name="Use Footer Text",
        description="Use a Blender text datablock for the footer script instead of inline script text",
        options=set(),
    )
    header_text: bpy.props.PointerProperty(
        name="Header Text",
        options=set(),
        type=bpy.types.Text,
        description="Use the script located in the referenced blender text file. Executed before this cinematic shot starts"
    )
    
    footer_text: bpy.props.PointerProperty(
        name="Footer Text",
        options=set(),
        type=bpy.types.Text,
        description="Use the script located in the referenced blender text file. Executed after this cinematic shot ends"
    )
    
    instant_auto_exposure: bpy.props.BoolProperty(
        name="Instant Auto-Exposure",
        options=set(),
        description="Instantly adopt auto exposure values in the first shot frame"
    )
    force_exposure: bpy.props.BoolProperty(
        name="Force Exposure",
        options=set(),
        description="Set the animated exposure specified by the Forced Exposure field"
    )
    generate_looping_script: bpy.props.BoolProperty(
        name="Generate Looping Script",
        options=set(),
        description="Adds a script function to the cinematic script which can be called to loop this shot. Doesn't actually make the shot itself loop without added scripting"
    )
    environment_darken: bpy.props.FloatProperty(
        name="Environment Darken",
        options=set(),
        description="Darkens the environment. Works best with auto-exposure off",
        subtype='FACTOR',
        soft_min=0,
        soft_max=1
    )
    forced_exposure: bpy.props.FloatProperty(
        name="Forced Exposure",
        options=set(),
        description="Disables auto-exposure, and allows setting it manually",
        subtype='FACTOR',
        soft_min=-1,
        soft_max=1
    )
    
    # H4+ props
    # flags
    lightmap_direct_scalar: bpy.props.FloatProperty(
        name="Lightmap Direct Scalar",
        description="",
        default=1.0,
        options=set(),
    )
    lightmap_indirect_scalar: bpy.props.FloatProperty(
        name="Lightmap Indirect Scalar",
        description="",
        default=1.0,
        options=set(),
    )
    lightmap_scalar_option: bpy.props.EnumProperty(
        name="Lightmap Scalar Option",
        description="",
        options=set(),
        items=cin_shot_options,
    )
    sun_scalar: bpy.props.FloatProperty(
        name="Sun Scalar",
        description="",
        default=1.0,
        options=set(),
    )
    sun_scalar_option: bpy.props.EnumProperty(
        name="Sun Scalar Option",
        description="",
        options=set(),
        items=cin_shot_options,
    )
    atmosphere_fog: bpy.props.StringProperty(
        name="Atmosphere Fog",
        description="",
        options=set(),
    )
    atmosphere_fog_option: bpy.props.EnumProperty(
        name="Atmosphere Fog Option",
        description="",
        options=set(),
        items=cin_shot_options,
    )
    camera_effects: bpy.props.StringProperty(
        name="Camera Effects",
        description="",
        options=set(),
    )
    camera_effects_option: bpy.props.EnumProperty(
        name="Camera Effects Option",
        description="",
        options=set(),
        items=cin_shot_options,
    )
    cubemap: bpy.props.StringProperty(
        name="Cubemap",
        description="",
        options=set(),
    )
    cubemap_option: bpy.props.EnumProperty(
        name="Cubemap Option",
        description="",
        options=set(),
        items=cin_shot_options,
    )
    
    disable_all_lightmap_shadows: bpy.props.BoolProperty(
        name="Disable All Lightmap Shadows",
        description="",
        options=set(),
    )
    
    ### PROXY
    # proxy_parent: bpy.props.PointerProperty(type=bpy.types.Mesh)
    proxy_type : bpy.props.StringProperty()
    #### MARKER PERM
    marker_permutations: bpy.props.CollectionProperty(
        type=NWO_MarkerPermutationItems,
        override={'LIBRARY_OVERRIDABLE'},
    )

    marker_permutations_index: bpy.props.IntProperty(
        name="Index for Animation Event",
        default=0,
        min=0,
        options=set(),
        override={'LIBRARY_OVERRIDABLE'},
    )

    marker_permutation_type: bpy.props.EnumProperty(
        name="Include/Exclude",
        description="Toggle whether this marker should be included in, or excluded from the below list of permutations. If this is set to include and no permutations are defined, this property will be ignored at export",
        items=[
            ("exclude", "Exclude", ""),
            ("include", "Include", ""),
        ],
        options=set(),
        override={'LIBRARY_OVERRIDABLE'},
    )
    
    # ACTOR ATTACHMENTS
    cinematic_clone_player_weapon: bpy.props.BoolProperty(
        name="Clone Player Weapon",
        description="Attach a copy of player one's weapon when this cinematic actor spawns",
        options=set(),
        override={'LIBRARY_OVERRIDABLE'},
    )

    def _search_cinematic_player_weapon_markers(self, _context, text):
        from ..ui.panel.object import _actor_attachment_marker_items_from_tag_path
        return [name for name, _, _ in _actor_attachment_marker_items_from_tag_path(self.cinematic_object)
                if name and text.casefold() in name.casefold()]

    cinematic_player_weapon_marker: bpy.props.StringProperty(
        name="Actor Marker",
        description="Marker on the actor to attach the cloned weapon to",
        default="right_hand",
        search=_search_cinematic_player_weapon_markers,
        options=set(),
        override={'LIBRARY_OVERRIDABLE'},
    )

    cinematic_player_weapon_child_marker: bpy.props.StringProperty(
        name="Weapon Marker",
        description="Marker on the cloned weapon to align to the actor marker. Leave empty to use the weapon origin",
        options=set(),
        override={'LIBRARY_OVERRIDABLE'},
    )

    attachments: bpy.props.CollectionProperty(
        type=NWO_ActorAttachmentItems,
        override={'LIBRARY_OVERRIDABLE'},
    )

    active_attachment_index: bpy.props.IntProperty(
        name="Index for Attachment",
        default=0,
        min=0,
        options=set(),
        override={'LIBRARY_OVERRIDABLE'},
    )

    actors: bpy.props.CollectionProperty(
        type=NWO_ActorItems,
        override={'LIBRARY_OVERRIDABLE'},
    )

    active_actor_index: bpy.props.IntProperty(
        name="Index for Actor",
        default=0,
        min=0,
        options=set(),
        override={'LIBRARY_OVERRIDABLE'},
    )

    actors_type: bpy.props.EnumProperty(
        name="Include/Exclude",
        description="Toggle whether actors should be included in, or excluded from the shots covered by this camera",
        items=[
            ("exclude", "Exclude", "Exclude the following actors from this camera's shots"),
            ("include", "Include", "Include only the following actors in this camera's shots, exclude all others"),
        ],
        options=set(),
        override={'LIBRARY_OVERRIDABLE'},
    )
    
    use_lightmap: bpy.props.BoolProperty(
        name="Actors Use Lightmap Shadows",
        options=set(),
        default=True,
        description="Sets whether by default actors receive and cast shadows from the lightmap"
    )
    use_high_res: bpy.props.BoolProperty(
        name="Never Imposter",
        options=set(),
        default=True,
        description="Sets whether actors may switch to their imposter models for this shot"
    )

    
    game_use_near_clip: bpy.props.BoolProperty(
        name="Use Clip Start",
        description="Set the clip start distance from this camera for all in game shots it covers"
    )
    game_use_far_clip: bpy.props.BoolProperty(
        name="Use Clip end",
        description="Set the clip end distance from this camera for all in game shots it covers"
    )
    
    # LIGHTS (H4 Only)
    cinematic_lights: bpy.props.CollectionProperty(
        type=NWO_CinematicLightItems,
        override={'LIBRARY_OVERRIDABLE'},
    )
    
    active_cinematic_light_index: bpy.props.IntProperty(
        name="Index for Cinematic Light",
        default=0,
        min=0,
        options=set(),
        override={'LIBRARY_OVERRIDABLE'},
    )
    
    cinematic_lights_type: bpy.props.EnumProperty(
        name="Include/Exclude",
        description="Toggle whether cinematic lights should be included in, or excluded from the shots covered by this camera",
        items=[
            ("exclude", "Exclude", "Exclude the following cinematic lights from this camera's shots"),
            ("include", "Include", "Include only the following cinematic lights in this camera's shots, exclude all others"),
        ],
        options=set(),
        override={'LIBRARY_OVERRIDABLE'},
    )
    
    # MAIN
    proxy_instance: bpy.props.BoolProperty(
        name="Proxy Instance",
        description="Duplicates this structure mesh as instanced geometry at export",
        options=set(),
        override={'LIBRARY_OVERRIDABLE'},
        default=True,
    )
    
    marker_instance: bpy.props.BoolProperty(
        name="Instance Collection is a Marker",
        description="Collection instance is a marker, as opposed a mesh. If this option is off, then the visible mesh will be made real at export",
        override={'LIBRARY_OVERRIDABLE'},
    )
    
    collection_region: bpy.props.StringProperty(options={'HIDDEN'})
    collection_permutation: bpy.props.StringProperty(options={'HIDDEN'})
    
    #########################################################################################################################
    # MESH TYPE UI ####################################################################################################
    #########################################################################################################################
    
    def get_mesh_type(self):
        if not utils.is_mesh(self.id_data):
            return '_connected_geometry_mesh_type_none'
        
        mesh_type = self.id_data.data.nwo.mesh_type
        if mesh_type == '_connected_geometry_mesh_type_poop':
            return '_connected_geometry_mesh_type_default'
        return mesh_type

    mesh_type: bpy.props.StringProperty(
        name="Mesh Type",
        default='_connected_geometry_mesh_type_default',
        options={'HIDDEN', 'SKIP_SAVE'},
        get=get_mesh_type,
    )
    
    mesh_type_temp: bpy.props.StringProperty(options={'HIDDEN'})

    #########################################################################################################################
    # MARKER TYPE UI ####################################################################################################
    #########################################################################################################################

    marker_type: bpy.props.StringProperty(
        name="Marker Type",
        options=set(),
        default='_connected_geometry_marker_type_model',
        override={'LIBRARY_OVERRIDABLE'},
    )

    marker_type_help: bpy.props.IntProperty(options=set(), override={'LIBRARY_OVERRIDABLE'})

    airprobe_bsp: bpy.props.StringProperty(name="Airprobe BSP", options=set(),
        description="BSP tag name for this airprobe; leave empty to use its BSP set assignment",
        override={'LIBRARY_OVERRIDABLE'})

    from .scenario_objects import scenario_object_types, placement_changed
    scenario_object_type: bpy.props.EnumProperty(name="Object Type", items=scenario_object_types, options=set(), update=placement_changed)
    scenario_child_scenario: bpy.props.StringProperty(name="Child Scenario", options=set(),
        description="Scenario file name in the asset scenario folder; leave empty to author in the asset scenario")
    scenario_object_unique_name: bpy.props.BoolProperty(name="Unique Name", default=True, options=set(), update=placement_changed,
        description="Use the Blender object name in the scenario object names block, for scripting and attachments")
    scenario_object_identifier: bpy.props.StringProperty(name="Scenario Object ID", options={'HIDDEN'},
        description="Preserved scenario placement identity used for unnamed live object sync")
    scenario_object_source_scenario: bpy.props.StringProperty(name="Source Scenario", options={'HIDDEN'})
    scenario_map_variant_parent: bpy.props.StringProperty(name="Map Variant Parent", options={'HIDDEN'},
        description="Named scenario placement used as this object's Forge parent", update=placement_changed)
    def get_scenario_object_tag(self):
        return self.marker_game_instance_tag_name
    def set_scenario_object_tag(self, value):
        self.marker_game_instance_tag_name = value
    scenario_object_tag_name: bpy.props.StringProperty(name="Object Tag", options=set(),
        get=get_scenario_object_tag, set=set_scenario_object_tag)
    
    # frame_override: bpy.props.BoolProperty(
    #     name="Frame Override",
    #     description="Sets this empty as a frame regardless of whether it has children",
    # )

    export_this: bpy.props.BoolProperty(
        name="Export",
        default=True,
        description="Whether this object is exported or not",
        override={'LIBRARY_OVERRIDABLE'},
    )
    
    def get_ignore_for_export(self):
        if not self.export_this:
            return IgnoreReason.export_this.value
        ob = self.id_data
        ob: bpy.types.Object
        if not utils.valid_export_object_type(ob):
            return IgnoreReason.invalid_type.value
        
        # if not ob.users_collection:
        #     return IgnoreReason.collection.value
        
        if bpy.context.view_layer.objects.get(ob.name) is None:
            return IgnoreReason.view_layer.value
        
        in_exclude_collection = utils.get_prop_from_collection(ob, 'exclude')
        if in_exclude_collection:
            return IgnoreReason.exclude.value

        if ob.parent and recursive_parentage(ob):
            return IgnoreReason.parent.value
        
        return IgnoreReason.none.value
    
    ignore_for_export: bpy.props.IntProperty(
        options={'HIDDEN', 'SKIP_SAVE'},
        get=get_ignore_for_export,
    )
    
    is_frame: bpy.props.BoolProperty(
        name="Is Frame",
        description="Allows this empty to be used for parenting but does not export the empty itself"
    )

    # OBJECT LEVEL PROPERTIES

    seam_back: bpy.props.StringProperty(
        name="Seam Back Facing BSP",
        default="default",
        description="The BSP that the normals of this seam are facing away from",
        options=set(),
        override={'LIBRARY_OVERRIDABLE'},
    )
    
    seam_back_manual: bpy.props.BoolProperty(
        name="Manual Seam Backface",
        description="Seam backface is defined by a separate seam object",
        options=set(),
        override={'LIBRARY_OVERRIDABLE'},
    )

    def mesh_primitive_type_items(self, context):
        if utils.get_game(use_external=False) == 'halo1':
            return [('_connected_geometry_primitive_type_sphere', 'Mass Point Sphere', 'Halo 1 physics mass point', 3)]
        items = []
        items.append(("_connected_geometry_primitive_type_none", "None", "None", 0))
        items.append(("_connected_geometry_primitive_type_box", "Box", "Box", 1))
        items.append(("_connected_geometry_primitive_type_pill", "Pill", "Pill", 2))
        items.append(
            (
                "_connected_geometry_primitive_type_sphere",
                "Sphere",
                "Sphere",
                3,
            )
        )

        return items

    def get_mesh_primitive_type(self):
        return self.get('mesh_primitive_type', 3 if utils.get_game(use_external=False) == 'halo1' else 0)

    def set_mesh_primitive_type(self, value):
        self['mesh_primitive_type'] = value
    
    def update_mesh_primitive_type(self, context):
        match self.mesh_primitive_type:
            case "_connected_geometry_primitive_type_box":
                utils.set_bounds_display(self.id_data, utils.BoundsDisplay.BOX)
            case "_connected_geometry_primitive_type_pill":
                utils.set_bounds_display(self.id_data, utils.BoundsDisplay.PILL)
            case "_connected_geometry_primitive_type_sphere":
                utils.set_bounds_display(self.id_data, utils.BoundsDisplay.SPHERE)

    mesh_primitive_type: bpy.props.EnumProperty(
        name="Mesh Primitive Type",
        options=set(),
        description="If this is not none then the in game physics shape will be simplified to the selected primitive, using the objects dimensions",
        items=mesh_primitive_type_items,
        get=get_mesh_primitive_type,
        set=set_mesh_primitive_type,
        override={'LIBRARY_OVERRIDABLE'},
        # update=update_mesh_primitive_type,
    )
    
    rigid_body_type: bpy.props.EnumProperty(
        name="Rigid Body Type",
        options=set(),
        override={'LIBRARY_OVERRIDABLE'},
        items=[
            ('LEGACY', "Legacy", "Legacy Reach style physics"),
            ('HAVOK', "Havok", "New havok physics options for H4+")
        ]
    )
    
    # All new Halo 4 physics definitions!
    
    mopp_physics: bpy.props.BoolProperty(
        name="Don't Convex Hull",
        options=set(),
        description="Tells the game to generate a physics representation of this mesh without converting it to a convex hull",
        override={'LIBRARY_OVERRIDABLE'},
    )
    
    havok_change_mass: bpy.props.BoolProperty(
        name="Change Mass",
        options=set(),
        override={'LIBRARY_OVERRIDABLE'},
    )
    
    havok_mass: bpy.props.FloatProperty(
        name="Mass (KG)",
        options=set(),
        default=1.0,
        description="Mass in Kilograms",
        override={'LIBRARY_OVERRIDABLE'},
    )
    
    havok_change_center_of_mass: bpy.props.BoolProperty(
        name="Change Center of Mass",
        options=set(),
        override={'LIBRARY_OVERRIDABLE'},
    )
    
    havok_center_of_mass: bpy.props.FloatVectorProperty(
        name="Center of Mass Offset",
        options=set(),
        default=(0, 0, 0),
        override={'LIBRARY_OVERRIDABLE'},
        subtype='TRANSLATION'
    )
    
    havok_change_inertia_tensor: bpy.props.BoolProperty(
        name="Change Inertia Tensor",
        options=set(),
        override={'LIBRARY_OVERRIDABLE'},
    )
    
    havok_inertia_tensor: bpy.props.FloatVectorProperty(
        name="Inertia Tensor",
        options=set(),
        default=(1, 1, 1),
        override={'LIBRARY_OVERRIDABLE'},
        subtype='XYZ'
    )
    
    havok_scale_inertia_tensor: bpy.props.BoolProperty(
        name="Scale Inertia Tensor",
        options=set(),
        override={'LIBRARY_OVERRIDABLE'},
    )
    
    havok_inertia_tensor_scale: bpy.props.FloatProperty(
        name="Inertia Tensor Scale",
        options=set(),
        default=1,
        override={'LIBRARY_OVERRIDABLE'},
    )
    
    havok_friction: bpy.props.FloatProperty(
        name="Friction",
        options=set(),
        default=0,
        override={'LIBRARY_OVERRIDABLE'},
    )
    
    havok_restitution: bpy.props.FloatProperty(
        name="Restitution",
        options=set(),
        default=0,
        override={'LIBRARY_OVERRIDABLE'},
    )
    
    havok_change_linear_damping: bpy.props.BoolProperty(
        name="Change Linear Damping",
        options=set(),
        override={'LIBRARY_OVERRIDABLE'},
    )
    
    havok_linear_damping: bpy.props.FloatProperty(
        name="Linear Damping",
        options=set(),
        default=0,
        min=0,
        max=10,
        override={'LIBRARY_OVERRIDABLE'},
    )
    
    havok_change_angular_damping: bpy.props.BoolProperty(
        name="Change Angular Damping",
        options=set(),
        override={'LIBRARY_OVERRIDABLE'},
    )
    
    havok_angular_damping: bpy.props.FloatProperty(
        name="Angular Damping",
        options=set(),
        default=0.05,
        min=0,
        max=10,
        override={'LIBRARY_OVERRIDABLE'},
    )
    
    physics_material_name: bpy.props.StringProperty(
        name="Physics Material",
        description="Local physics material name. Distinct names can use the same global material and different phantom profiles",
        options=set(),
        override={'LIBRARY_OVERRIDABLE'},
    )

    physics_material_override_global: bpy.props.BoolProperty(
        name="Override Global Material",
        description="Use Blender's global material assignment instead of an existing tag or template setting. Editing the global material enables this",
        options=set(),
        override={'LIBRARY_OVERRIDABLE'},
    )

    def global_material_changed(self, context):
        if self.physics_material_name:
            self.physics_material_override_global = True

    global_material: bpy.props.StringProperty(
        name="Global Material",
        options=set(),
        description="Applies the given global material to this object. This affects the sounds and effects that play when objects interact with this mesh",
        update=global_material_changed,
        override={'LIBRARY_OVERRIDABLE'},
    )

    poop_lighting_items = [
        (
            "per_pixel",
            "Per Pixel",
            "Per pixel provides good fidelity and lighting variation but it takes up resolution in the lightmap bitmap",
        ),
        (
            "per_vertex",
            "Per Vertex",
            "Uses a separate and additional per-vertex lightmap budget. Cost is dependent purely on complexity/vert count of the mesh",
        ),
        (
            "single_probe",
            "Single Probe",
            "Cheap but effective lighting",
        ),
    ]
    poop_lighting_legacy_items = [*poop_lighting_items,
        ('automatic', 'Automatic', 'Halo 3 MCC Tool selects Per Vertex for Automatic lighting, regardless of instance size')]
    poop_lighting_halo2_items = [*poop_lighting_items[:2],
        ('single_probe', 'Single Probe (uses Automatic)',
         'Halo 2 does not support Single Probe instance lighting. Uses Automatic instead'),
        ('automatic', 'Automatic', "Halo 2 Tool uses the geometry definition's bounding-sphere radius "
         '(half the bounding-box diagonal): Per Vertex at or below 0.5 world units (1.524 metres), '
         'otherwise Per Pixel. Placement scale does not affect the choice')]
    poop_lighting_halo3odst_items = [*poop_lighting_items,
        ('automatic', 'Automatic', "Halo 3: ODST Tool uses the geometry definition's mesh radius about its origin: "
         'Single Probe below 8 world units (24.384 metres), otherwise Per Pixel. '
         'Placement scale does not affect the choice')]
    poop_lighting_auto_items = [*poop_lighting_items,
        ('automatic', 'Automatic', "Foundry chooses at export from the evaluated mesh's radius about its origin, "
         'including instance placement scale: '
         'Single Probe below 8 world units (24.384 metres), otherwise Per Pixel')]

    def poop_lighting_options(self, context):
        game = utils.get_game()
        if game == 'halo2':
            return self.poop_lighting_halo2_items
        if game == 'halo3':
            return self.poop_lighting_legacy_items
        if game == 'halo3odst':
            return self.poop_lighting_halo3odst_items
        if game in {'reach', 'halo4', 'halo2a'}:
            return self.poop_lighting_auto_items
        return self.poop_lighting_items

    def get_poop_lighting(self, value, is_set):
        # Keep normal RNA storage/reset behavior and saved enum numbers.
        # Games without Automatic retain their Per Pixel default.
        if not is_set and utils.get_game() not in {'halo2', 'halo3', 'halo3odst', 'reach', 'halo4', 'halo2a'}:
            return 0
        return value

    # POOP PROPERTIES
    
    poop_global_material: bpy.props.StringProperty(
        name="Collision Material Override",
        description="Override the collision materials for this mesh (which will be derived from the materials) with the given global material",
        options=set(),
        override={'LIBRARY_OVERRIDABLE'},
    )

    poop_collision_type: bpy.props.EnumProperty(
        name="Collision Type",
        description="The type of Havok collision to generate from this instance",
        options=set(),
        default="default",
        items=[
            ("default", "Full", "Collision that interacts with physics objects and projectiles"),
            ("invisible_wall", "Invisible Wall", "Collision that interacts with physics objects only"),
            ("play_collision", "Player Collision", "Collision that affects physics objects and physical projectiles, such as grenades"),
            ("bullet_collision", "Bullet Collision", "Collision that only interacts with simple projectiles, such as bullets"),
            ("none", "None", "Do not generate Havok collision for this instance"),
        ],
        override={'LIBRARY_OVERRIDABLE'},
    )
    
    poop_render_only: bpy.props.BoolProperty(
        name="Render Only",
        options=set(),
        description="Instance is render only regardless of whether the underlying mesh itself has collision",
        override={'LIBRARY_OVERRIDABLE'},
    )
    
    poop_lighting: bpy.props.EnumProperty(
        name="Lighting Policy",
        options=set(),
        description="Determines how this instance is lightmapped",
        default=3,
        items=poop_lighting_options,
        get_transform=get_poop_lighting,
        override={'LIBRARY_OVERRIDABLE'},
    )
    
    poop_ao: bpy.props.BoolProperty(
        name="Ambient Occlusion",
        options=set(),
        description="Per vertex lighting gets ambient occlusion only",
        override={'LIBRARY_OVERRIDABLE'},
    )

    poop_lightmap_resolution_scale: bpy.props.FloatProperty(
        name="Lightmap Resolution",
        options=set(),
        description="Determines how much texel space this instance (if per pixel) will be given on the lightmap bitmap. Higher values do not automatically increase light resolution, instead the resolution is taken away from other instances. This value acts like a weight, deciding how the lightmap bitmap resolution gets divided up between instances",
        default=1,
        min=0.001,
        max=50000,
        override={'LIBRARY_OVERRIDABLE'},
    )
    
    def poop_pathfinding_items(self, context):
        items = []
        if utils.is_corinth(context):
            items.append(("cutout", "Walkable", "AI will be able to pathfind around and on this mesh"))
            items.append(("static", "Force Walkable", "AI will be able to pathfind around and on this mesh"))
        else:
            items.append(("cutout", "Cut-Out", "AI will be able to pathfind around this instance, but not on it"))
            items.append(("static", "Walkable", "AI will be able to pathfind around and on this mesh"))
        items.append(("none", "None", "This mesh will be ignored during pathfinding generation. AI will attempt to walk though it as if it is not there"))
        
        return items

    poop_pathfinding: bpy.props.EnumProperty(
        name="Instanced Geometry Pathfinding",
        options=set(),
        description="How this instanced is assessed when the game builds a pathfinding representation of the map",
        items=poop_pathfinding_items,
        override={'LIBRARY_OVERRIDABLE'},
    )

    poop_fade_pixels_start: bpy.props.IntProperty(
        name="Fade Pixels Start",
        options=set(),
        description="Screen size in pixels of the instance bounding sphere at which fading starts. Set both fade sizes to 0 to use the BSP defaults",
        default=0,
        min=0,
        max=32767,
        override={'LIBRARY_OVERRIDABLE'},
    )

    poop_fade_pixels_end: bpy.props.IntProperty(
        name="Fade Pixels End",
        options=set(),
        description="Screen size in pixels of the instance bounding sphere at which it disappears. Set both fade sizes to 0 to use the BSP defaults",
        default=0,
        min=0,
        max=32767,
        override={'LIBRARY_OVERRIDABLE'},
    )

    poop_imposter_policy: bpy.props.EnumProperty(
        name="Instanced Geometry Imposter Policy",
        options=set(),
        description="Sets what kind of imposter model is assigned to this instance. If any the policy is set to anything other than 'Never', you will need to generate imposters for this to render correctly. See https://c20.reclaimers.net/hr/guides/imposter-generation/ for how to generate these",
        default="never",
        items=[
            (
                "polygon_default",
                "Polygon Default",
                "",
            ),
            (
                "polygon_high",
                "Polygon High",
                "",
            ),
            (
                "card_default",
                "Card Default",
                "",
            ),
            (
                "card_high",
                "Card High",
                "",
            ),
            ("never", "Never", ""),
        ],
    )

    poop_imposter_brightness: bpy.props.FloatProperty(  # h4+
        name="Imposter Brightness",
        options=set(),
        description="The brightness of the imposter variant of this instance",
        default=0.0,
        min=0.0,
        override={'LIBRARY_OVERRIDABLE'},
    )

    poop_imposter_transition_distance: bpy.props.FloatProperty(
        name="Instanced Geometry Imposter Transition Distance",
        options=set(),
        description="The distance at which the instanced geometry transitions to its imposter variant",
        default=utils.wu(50),
        subtype='DISTANCE',
        override={'LIBRARY_OVERRIDABLE'},
    )

    poop_imposter_transition_distance_auto: bpy.props.BoolProperty(
        name="Instanced Geometry Imposter Transition Automatic",
        options=set(),
        description="Enable to let the engine set the imposter transition distance by object size",
        default=True,
        override={'LIBRARY_OVERRIDABLE'},
    )

    poop_streaming_priority: bpy.props.EnumProperty(  # h4+
        name="Streaming Priority",
        options=set(),
        description="When the game loads textures it will prioritise textures on those objects with a higher streaming priority",
        default="_connected_geometry_poop_streamingpriority_default",
        items=[
            (
                "_connected_geometry_poop_streamingpriority_default",
                "Default",
                "",
            ),
            (
                "_connected_geometry_poop_streamingpriority_higher",
                "Higher",
                "",
            ),
            (
                "_connected_geometry_poop_streamingpriority_highest",
                "Highest",
                "",
            ),
        ],
    )

    reach_poop_collision : bpy.props.BoolProperty(options={'HIDDEN'}) # INTERNAL

    poop_chops_portals: bpy.props.BoolProperty(
        name="Chops Portals",
        options=set(),
        description="Lets this instance chop a portal the same way structure geometry does",
        default=False,
        override={'LIBRARY_OVERRIDABLE'},
    )

    poop_does_not_block_aoe: bpy.props.BoolProperty(
        name="Does Not Block AOE",
        options=set(),
        description="Instance does not block area of effect damage",
        default=False,
        override={'LIBRARY_OVERRIDABLE'},
    )

    poop_excluded_from_lightprobe: bpy.props.BoolProperty(
        name="Excluded From Lightprobe",
        options=set(),
        description="Instanced geometry to be excluded from any lightprobes (e.g. placed airprobes)",
        default=False,
        override={'LIBRARY_OVERRIDABLE'},
    )

    poop_decal_spacing: bpy.props.BoolProperty(
        name="Decal Spacing",
        options=set(),
        description="Gives this instance a small offset from its game calculated position, so that it avoids z-fighting with another mesh",
        default=False,
        override={'LIBRARY_OVERRIDABLE'},
    )

    poop_remove_from_shadow_geometry: bpy.props.BoolProperty(  # H4+
        name="Dynamic Sun Shadow",
        options=set(),
        description="Shadows cast by this object are dynamic. Useful for example on tree leaves with foliage materials",
        default=False,
        override={'LIBRARY_OVERRIDABLE'},
    )

    poop_disallow_lighting_samples: bpy.props.BoolProperty(  # H4+
        name="Disallow Lighting Samples",
        options=set(),
        description="",
        default=False,
        override={'LIBRARY_OVERRIDABLE'},
    )

    poop_cinematic_properties: bpy.props.EnumProperty(  # h4+
        name="Cinematic Properties",
        options=set(),
        override={'LIBRARY_OVERRIDABLE'},
        description="Sets whether the instance should render only in cinematics, only outside of cinematics, or in both environments",
        default="_connected_geometry_poop_cinema_default",
        items=[
            (
                "_connected_geometry_poop_cinema_default",
                "Default",
                "Include both in cinematics and outside of them",
            ),
            (
                "_connected_geometry_poop_cinema_only",
                "Cinematic Only",
                "Only render in cinematics",
            ),
            (
                "_connected_geometry_poop_cinema_exclude",
                "Exclude From Cinematics",
                "Do not render in cinematics",
            ),
        ],
    )

    # poop light channel flags. Not included for now

    # portal PROPERTIES
    portal_group_index: bpy.props.IntProperty(
        name="Portal Index",
        description="Material group, not a device-machine door index. -1 assigns a separate group automatically; 0 exports +portal, higher values export +portalN. Matching indices share a group",
        default=-1,
        min=-1,
        options=set(),
        override={'LIBRARY_OVERRIDABLE'},
    )

    portal_exact: bpy.props.BoolProperty(
        name="Exact Portal",
        description="Imported Halo 1 exact portal metadata; all Halo 1 portals export as +exactportal",
        default=False,
        options=set(),
        override={'LIBRARY_OVERRIDABLE'},
    )

    portal_type: bpy.props.EnumProperty(
        name="Portal Type",
        options=set(),
        override={'LIBRARY_OVERRIDABLE'},
        description="Determines how this portal handles visibilty culling",
        default="_connected_geometry_portal_type_two_way",
        items=[
            (
                "_connected_geometry_portal_type_no_way",
                "No Way",
                "Blocks all visibility",
            ),
            (
                "_connected_geometry_portal_type_one_way",
                "One Way",
                "Allows visibility through the front face (i.e the front facing normal), but culls visibility when viewed from the opposite side",
            ),
            (
                "_connected_geometry_portal_type_two_way",
                "Two Way",
                "Allows visibilty when viewed from either side",
            ),
        ],
    )

    portal_ai_deafening: bpy.props.BoolProperty(
        name="AI Deafening",
        options=set(),
        description="Stops AI hearing through this portal",
        default=False,
        override={'LIBRARY_OVERRIDABLE'},
    )

    portal_blocks_sounds: bpy.props.BoolProperty(
        name="Blocks Sounds",
        options=set(),
        description="Stops sound from travelling past this portal",
        default=False,
        override={'LIBRARY_OVERRIDABLE'},
    )

    portal_is_door: bpy.props.BoolProperty(
        name="Is Door",
        options=set(),
        description="Portal visibility is attached to a device machine state",
        default=False,
        override={'LIBRARY_OVERRIDABLE'},
    )

    # DECORATOR PROPERTIES
    decorator_lod: bpy.props.EnumProperty(
        name="Decorator Level of Detail",
        options=set(),
        override={'LIBRARY_OVERRIDABLE'},
        description="Level of detail of this object. The game will switch to this LOD at the appropriate range",
        items=[
            ("high", "High", ""),
            ("medium", "Medium", ""),
            ("low", "Low", ""),
            ("very_low", "Very Low", ""),
        ]
    )

    # WATER VOLUME PROPERTIES
    
    water_type: bpy.props.EnumProperty(
        name="Water Type",
        options=set(),
        description="",
        override={'LIBRARY_OVERRIDABLE'},
        items=[
            ('BOTH', "Both", "Generate a water surface and water physics. The water surface requires a .shader_water or a .material tag which supports water"),
            ('SURFACE', "Surface", "Generate a visible render only water surface. Requires a .shader_water or a .material tag which supports water"),
            ('PHYSICS', "Physics", "Generate a water physics volume only"),
        ]
    )
    
    water_volume_depth: bpy.props.FloatProperty(  # this something which can probably be automated?
        name="Water Volume Depth",
        options=set(),
        description="How deep the water physics volume extends",
        default=utils.wu(20),
        min=0,
        subtype='DISTANCE',
        override={'LIBRARY_OVERRIDABLE'},
    )
    water_volume_direction: bpy.props.FloatVectorProperty(
        name="Water Current Direction",
        description="Halo 3 and ODST water current vector in game world axes; zero disables the current",
        size=3,
        default=(0, 0, 0),
        options=set(),
        override={'LIBRARY_OVERRIDABLE'},
    )

    water_volume_angle: bpy.props.FloatProperty(
        name="Water Current Angle",
        description="Halo 3 and ODST water current angle",
        subtype='ANGLE',
        options=set(),
        override={'LIBRARY_OVERRIDABLE'},
    )

    water_volume_flow_direction: bpy.props.FloatProperty(  # this something which can probably be automated?
        name="Water Volume Flow Direction",
        options=set(),
        description="The flow direction of this water volume mesh. It will carry physics objects in this direction. 0 matches the scene forward direction",
        subtype='ANGLE',
        override={'LIBRARY_OVERRIDABLE'},
    )

    water_volume_flow_velocity: bpy.props.FloatProperty(
        name="Water Volume Flow Velocity",
        options=set(),
        description="Velocity of the water flow physics",
        default=1,
        subtype='FACTOR',
        min=0,
        max=6,
        override={'LIBRARY_OVERRIDABLE'},
    )

    water_volume_fog_color: bpy.props.FloatVectorProperty(
        name="Water Volume Fog Color",
        options=set(),
        description="Color of the fog that renders when below the water surface",
        size=4,
        default=(0.322, 0.379, 0.466, 1.0),
        subtype="COLOR",
        min=0.0,
        max=1.0,
        override={'LIBRARY_OVERRIDABLE'},
    )

    water_volume_fog_murkiness: bpy.props.FloatProperty(
        name="Water Volume Fog Murkiness",
        options=set(),
        description="How murky, i.e. opaque, the underwater fog appears",
        default=0.5,
        min=0.0,
        override={'LIBRARY_OVERRIDABLE'},
    )

    def fog_clean_tag_path(self, context):
        self["fog_appearance_tag"] = utils.clean_tag_path(
            self["fog_appearance_tag"]
        ).strip('"')

    fog_appearance_tag: bpy.props.StringProperty(
        name="Fog Appearance Tag",
        description="Link the planar fog parameters tag that provides settings for this fog volume",
        update=fog_clean_tag_path,
        override={'LIBRARY_OVERRIDABLE'},
    )

    fog_volume_depth: bpy.props.FloatProperty(
        name="Fog Volume Depth",
        options=set(),
        description="How deep the fog volume volume extends",
        min=0,
        default=utils.wu(20),
        override={'LIBRARY_OVERRIDABLE'},
    )

    marker_uses_regions: bpy.props.BoolProperty(
        name="Marker All Regions",
        options=set(),
        description="Link this object to a specific region and consequently, permutation(s)",
        default=False,
        override={'LIBRARY_OVERRIDABLE'},
    )
    
    def get_marker_model_group(self):
        stripped_name = utils.dot_partition(self.id_data.name).strip("#_?$-")
        if self.marker_type == '_connected_geometry_marker_type_effects':
            if not stripped_name.startswith('fx_'):
                return "fx_" + stripped_name
        elif self.marker_type == '_connected_geometry_marker_type_garbage':
            if not stripped_name.startswith('garbage_'):
                return "garbage_" + stripped_name
                
        return stripped_name.lower()
    
    marker_model_group: bpy.props.StringProperty(
        name="Marker Group",
        description="The group this marker is assigned to. Defined by the Blender object name, ignoring any characters after the last period (if any) and legacy object prefix/suffixes [#_?$-]",
        get=get_marker_model_group,
    )

    def game_instance_clean_tag_path(self, context):
        self["marker_game_instance_tag_name"] = utils.clean_tag_path(
            self["marker_game_instance_tag_name"]
        ).strip('"')
        from .scenario_objects import placement_changed
        placement_changed(self, context)

    marker_game_instance_tag_name: bpy.props.StringProperty(
        name="Marker Game Instance Tag",
        description="Reference to the object tag that should be placed at this marker in your scenario",
        update=game_instance_clean_tag_path,
        override={'LIBRARY_OVERRIDABLE'},
    )

    marker_game_instance_tag_variant_name: bpy.props.StringProperty(
        name="Marker Game Instance Tag Variant",
        description="Setting this will always create the given object variant provided that this name is a valid variant for the object",
        override={'LIBRARY_OVERRIDABLE'},
    )

    marker_always_run_scripts: bpy.props.BoolProperty(
        name="Always Run Scripts",
        options=set(),
        description="Tells this game object to always run scripts if it has any",
        default=True,
        override={'LIBRARY_OVERRIDABLE'},
    )
    
    # Decorators

    def decorator_tag_get(self):
        return self.marker_game_instance_tag_name

    def decorator_tag_set(self, value):
        self.marker_game_instance_tag_name = value

    marker_decorator_tag_name: bpy.props.StringProperty(
        name="Decorator Tag", get=decorator_tag_get, set=decorator_tag_set,
        description="Decorator set, or Halo 1 detail object collection",
        override={'LIBRARY_OVERRIDABLE'},
    )
    cinematic_halo1_camera_mode: bpy.props.EnumProperty(
        name="Camera Mode", description="How Halo 1 plays this shot",
        items=[('GRAPH', "Exact", "Play the Blender camera animation in game with perfect accuracy, at the cost of being stuck at Halo 1's fixed cinematic focal length"),
               ('POINTS', "Approximate", "Generate camera points which approximate the Blender camera with the specified accuracy. Allows variable focal length")],
        default='POINTS', options=set(),
    )
    cinematic_camera_point_reduction: bpy.props.FloatProperty(
        name="Point Reduction",
        description="Higher values allow more framing and path error to use fewer points. All values favour smooth motion",
        default=.5, min=0, max=1, subtype='FACTOR', options=set(),
    )

    cinematic_override_near_clip: bpy.props.BoolProperty(
        name="Use Camera Near Clip", description="Use the Blender camera's Clip Start for this shot in game",
        options=set(),
    )
    cinematic_override_far_clip: bpy.props.BoolProperty(
        name="Use Camera Far Clip", description="Use the Blender camera's Clip End for this shot in game",
        options=set(),
    )

    cinematic_crossfade_duration: bpy.props.FloatProperty(
        name="Crossfade to Next Shot",
        description="Blend this shot into the next camera shot over this many seconds. Set to zero for a cut",
        default=0, min=0, precision=3, options=set(),
    )
    cinematic_crossfade_exponent: bpy.props.FloatProperty(
        name="Crossfade Exponent",
        description="Shape of the crossfade. 1 gives a linear blend",
        default=1, min=0.001, soft_max=4, precision=3, options=set(),
    )

    cinematic_dof_source: bpy.props.EnumProperty(
        name="Depth of Field",
        description="Use Blender's lens model or preserve Halo's authored blur ramps",
        items=[('BLENDER', "Blender Camera", "Convert the camera's depth of field to Halo"),
               ('HALO', "Halo Settings", "Export the native Halo depth of field values")],
        default='BLENDER', options=set())
    cinematic_dof_enabled: bpy.props.BoolProperty(name="Enable Depth of Field")
    cinematic_dof_near_focal_plane_distance: bpy.props.FloatProperty(name="Near Focal Plane", description="Distance in Halo tag units")
    cinematic_dof_far_focal_plane_distance: bpy.props.FloatProperty(name="Far Focal Plane", description="Distance in Halo tag units")
    cinematic_dof_focal_depth: bpy.props.FloatProperty(name="Focal Depth")
    cinematic_dof_blur_amount: bpy.props.FloatProperty(name="Blur Amount")
    cinematic_dof_near_focal_depth: bpy.props.FloatProperty(name="Near Focal Depth")
    cinematic_dof_far_focal_depth: bpy.props.FloatProperty(name="Far Focal Depth")
    cinematic_dof_near_blur_amount: bpy.props.FloatProperty(name="Near Blur Amount")
    cinematic_dof_far_blur_amount: bpy.props.FloatProperty(name="Far Blur Amount")

    def decal_clean_tag_path(self, context):
        self['marker_decal_tag_name'] = utils.clean_tag_path(self.marker_decal_tag_name).strip('"')

    marker_decal_tag_name: bpy.props.StringProperty(
        name="Decal Tag", update=decal_clean_tag_path,
        description="Decal tag (Halo 1/2) or decal system (Halo 3 and later). Classic decals project along local +X",
        override={'LIBRARY_OVERRIDABLE'},
    )
    decal_force_planar: bpy.props.BoolProperty(name="Force Planar", options=set())
    decal_cull_angle: bpy.props.FloatProperty(name="Cull Angle", min=0, subtype='ANGLE', options=set())
    decorator_type_index: bpy.props.IntProperty(name="Decorator Type Index", default=-1, min=-1,
        options={'HIDDEN'}, description="Identifies the selected or imported decorator type when names are shared")
    cutscene_flag_source_bsp: bpy.props.IntProperty(name="Source BSP", default=-1, min=-1, max=32767, options=set())
    cutscene_flag_name: bpy.props.StringProperty(name="Flag Name", options=set(),
        description="Native cutscene flag name; imported entries may share a name. Leave empty to use the object name")
    cutscene_flag_occurrence: bpy.props.IntProperty(name="Imported Flag Occurrence", default=-1, min=-1,
        options={'HIDDEN'}, description="Distinguishes imported cutscene flags with the same native name")
    def update_cubemap_point(self, context):
        from ..tools.game_view_sapien_cubemaps import changed
        changed(context.scene)

    cubemap_point_name: bpy.props.StringProperty(name="Cubemap Name", options=set(), update=update_cubemap_point)
    cubemap_point_resolution: bpy.props.EnumProperty(
        name="Resolution", items=[(size, size, f'{size} Ã— {size} pixels per face') for size in CUBEMAP_RESOLUTIONS],
        default='32', options=set(), update=update_cubemap_point)
    cubemap_point_bsps: bpy.props.StringProperty(
        name="Manual BSPs", options=set(),
        description="Comma-separated scenario BSP names or tag paths. Leave empty for automatic selection",
        update=update_cubemap_point)
    cubemap_point_index: bpy.props.IntProperty(default=-1, min=-1, options={'HIDDEN'})
    cubemap_point_references: bpy.props.StringProperty(default='[]', options={'HIDDEN'})
    scenario_editor_folder: bpy.props.StringProperty(name="Editor Folder", options=set(),
        description="Scenario editor folder name or parent/name path; leave empty for no folder")
    player_start_team: bpy.props.IntProperty(name="Team Index", min=0, max=32767, options=set())
    player_start_bsp: bpy.props.IntProperty(name="BSP Index", default=-1, min=-1, max=32767, options=set())
    player_start_team_designator: bpy.props.EnumProperty(name="Team", items=player_start_enum('team designator'))
    player_start_type_0: bpy.props.EnumProperty(name="Game Type 0", items=player_start_enum('type 0'))
    player_start_type_1: bpy.props.EnumProperty(name="Game Type 1", items=player_start_enum('type 1'))
    player_start_type_2: bpy.props.EnumProperty(name="Game Type 2", items=player_start_enum('type 2'))
    player_start_type_3: bpy.props.EnumProperty(name="Game Type 3", items=player_start_enum('type 3'))
    player_start_spawn_type_0: bpy.props.EnumProperty(name="Spawn Type 0", items=player_start_enum('spawn type 0'))
    player_start_spawn_type_1: bpy.props.EnumProperty(name="Spawn Type 1", items=player_start_enum('spawn type 1'))
    player_start_spawn_type_2: bpy.props.EnumProperty(name="Spawn Type 2", items=player_start_enum('spawn type 2'))
    player_start_spawn_type_3: bpy.props.EnumProperty(name="Spawn Type 3", items=player_start_enum('spawn type 3'))
    player_start_campaign_player: bpy.props.EnumProperty(name="Campaign Player", items=player_start_enum('campaign player type'))
    def player_start_changed(self, context):
        if self.id_data.get('foundry_player_start') is not None:
            from ..tools.scenario.players import changed
            changed(self, context)

    player_start_insertion_point: bpy.props.IntProperty(name="Insertion Point Index", min=-1, max=32767, options=set(), update=player_start_changed)
    player_start_survival: bpy.props.BoolProperty(name="Survival Mode", options=set(), update=player_start_changed)
    player_start_survival_elite: bpy.props.BoolProperty(name="Survival Mode Elite", options=set(), update=player_start_changed)
    camera_point_name: bpy.props.StringProperty(name="Point Name", description="Script name of this camera point; empty uses the camera object name")
    camera_point_type: bpy.props.EnumProperty(name="Camera Point Type", items=camera_point_types)
    # camera_point_edit_as_relative: bpy.props.BoolProperty(name="Edit as Relative", options=set())
    camera_point_zone_set: bpy.props.IntProperty(name="Zone Set Index", default=-1, min=-1, max=32767, options=set())
    
    decorator_motion_scale: bpy.props.FloatProperty(
        name="Motion Scale",
        description="How much this decorator sways in the wind. Limited by the decorator type",
        default=0,
        subtype='FACTOR',
        min=0,
        max=1,
        options=set(),
        override={'LIBRARY_OVERRIDABLE'},
    )

    detail_object_sprite_index: bpy.props.IntProperty(name="Sprite Index", min=0, max=15, options=set())
    decorator_permutation_index: bpy.props.IntProperty(name="Permutation Index", min=0, max=63, options=set())
    decorator_cluster_index: bpy.props.IntProperty(name="Cluster Index", default=-1, min=-1, max=32767, options=set())
    decorator_bsp_index: bpy.props.IntProperty(name="Decorator BSP Index", default=-1, min=-1, max=32767, options=set())
    
    decorator_ground_tint: bpy.props.FloatProperty(
        name="Ground Tint Influence",
        description="How much tint this decorator takes from the diffuse color of the surface its on. The higher this is, the less influence taken from the decorator tint color",
        subtype='FACTOR',
        min=0,
        max=1,
        default=0,
        options=set(),
        override={'LIBRARY_OVERRIDABLE'},
    )
    
    decorator_tint: bpy.props.FloatVectorProperty(
        name="Tint",
        subtype='COLOR',
        size=3,
        default=(1.0, 1.0, 1.0),
        min=0,
        max=1,
        options=set(),
        override={'LIBRARY_OVERRIDABLE'},
    )
    
    # Prefab marker specific props
    
    prefab_lightmap_res: bpy.props.FloatProperty(
        name="Lightmap Resolution",
        options=set(),
        description="0 means override and the default resolution will be used. Determines how much texel space this prefab (if per pixel) will be given on the lightmap. Higher values do not automatically increase light resolution, instead the resolution is taken away from other prefabs. This value acts like a weight, deciding how the lightmap bitmap resolution gets divided up between prefabs",
        default=0,
        min=0,
        override={'LIBRARY_OVERRIDABLE'},
    )
    
    prefab_render_only: bpy.props.BoolProperty(
        name="Render Only",
        description="Prefab instance has no collision",
        options=set(),
        override={'LIBRARY_OVERRIDABLE'},
    )
    prefab_does_not_block_aoe: bpy.props.BoolProperty(
        name="Does Not Block AOE",
        options=set(),
        description="Prefab instance does not block area of effect damage",
        default=False,
        override={'LIBRARY_OVERRIDABLE'},
    )
    prefab_decal_spacing: bpy.props.BoolProperty(
        name="Decal Spacing",
        options=set(),
        description="Prefab instance set to have decal spacing. This gives the mesh a small offset from its game calculated position, so that it avoids z-fighting with another mesh",
        default=False,
        override={'LIBRARY_OVERRIDABLE'},
    )
    prefab_remove_from_shadow_geometry: bpy.props.BoolProperty(
        name="Dynamic Sun Shadow",
        options=set(),
        description="Shadows cast by this prefab instance are dynamic. Useful for example on tree leaves with foliage materials",
        default=False,
        override={'LIBRARY_OVERRIDABLE'},
    )
    prefab_disallow_lighting_samples: bpy.props.BoolProperty(
        name="Disallow Lighting Samples",
        options=set(),
        description="",
        default=False,
        override={'LIBRARY_OVERRIDABLE'},
    )
    
    prefab_excluded_from_lightprobe: bpy.props.BoolProperty(
        name="Excluded From Lightprobe",
        options=set(),
        description="Prefab instance is excluded from any lightprobes",
        default=False,
        override={'LIBRARY_OVERRIDABLE'},
    )
    
    prefab_cinematic_properties: bpy.props.EnumProperty(
        name="Cinematic Properties",
        options=set(),
        override={'LIBRARY_OVERRIDABLE'},
        description="Sets whether the prefab instance should render only in cinematics, only outside of cinematics, or in both environments",
        default="_connected_geometry_poop_cinema_default",
        items=[
            (
                "_connected_geometry_poop_cinema_default",
                "Default",
                "Include both in cinematics and outside of them",
            ),
            (
                "_connected_geometry_poop_cinema_only",
                "Cinematic Only",
                "Only render in cinematics",
            ),
            (
                "_connected_geometry_poop_cinema_exclude",
                "Exclude From Cinematics",
                "Do not render in cinematics",
            ),
        ],
    )
    
    prefab_lighting_items = [
        (
            "no_override",
            "No Override",
            "Does not override the lighting policy for this prefab instance",
        ),
        (
            "per_pixel",
            "Per Pixel",
            "Per pixel provides good fidelity and lighting variation but it takes up resolution in the lightmap bitmap",
        ),
        (
            "per_vertex",
            "Per Vertex",
            "Uses a separate and additional per-vertex lightmap budget. Cost is dependent purely on complexity/vert count of the mesh",
        ),
        (
            "single_probe",
            "Single Probe",
            "Cheap but effective lighting",
        ),
    ]

    prefab_lighting: bpy.props.EnumProperty(
        name="Lighting Policy",
        options=set(),
        description="Sets the lighting policy for this prefab instance",
        default="no_override",
        items=prefab_lighting_items,
        override={'LIBRARY_OVERRIDABLE'},
    )
    
    prefab_ao: bpy.props.BoolProperty(
        name="Ambient Occlusion",
        options=set(),
        description="Per vertex lighting gets ambient occlusion only",
        override={'LIBRARY_OVERRIDABLE'},
    )

    def prefab_pathfinding_items(self, context):
        items = []
        items.append(("no_override", "No Override", "Does not override the pathfinding policy for this prefab instance"))
        items.append(("cutout", "Walkable", "AI will be able to pathfind around and on this mesh"))
        items.append(("static", "Force Walkable", "AI will be able to pathfind around and on this mesh"))
        items.append(("none", "None", "This mesh will be ignored during pathfinding generation. AI will attempt to walk though it as if it is not there"))
        
        return items

    prefab_pathfinding: bpy.props.EnumProperty(
        name="Pathfinding Policy",
        options=set(),
        description="Sets the pathfinding policy for this prefab instance",
        items=prefab_pathfinding_items,
        override={'LIBRARY_OVERRIDABLE'},
    )

    prefab_imposter_policy: bpy.props.EnumProperty(
        name="Imposter Policy",
        options=set(),
        description="Sets the imposter policy for this prefab instance",
        default="no_override",
        override={'LIBRARY_OVERRIDABLE'},
        items=[
            (
                "no_override",
                "No Override",
                "Does not override the imposter policy for this prefab instance",
            ),
            (
                "polygon_default",
                "Polygon Default",
                "",
            ),
            (
                "polygon_high",
                "Polygon High",
                "",
            ),
            (
                "card_default",
                "Card Default",
                "",
            ),
            (
                "card_high",
                "Card High",
                "",
            ),
            ("never", "Never", ""),
        ],
    )

    prefab_imposter_brightness: bpy.props.FloatProperty(
        name="Imposter Brightness",
        options=set(),
        description="Sets the brightness of the imposter variant of this prefab. Leave at zero for no override",
        default=0.0,
        min=0.0,
        override={'LIBRARY_OVERRIDABLE'},
    )

    prefab_imposter_transition_distance: bpy.props.FloatProperty(
        name="Imposter Transition Distance",
        options=set(),
        description="The distance at which the instanced geometry transitions to its imposter variant",
        default=utils.wu(50),
        subtype='DISTANCE',
        override={'LIBRARY_OVERRIDABLE'},
    )

    prefab_imposter_transition_distance_auto: bpy.props.BoolProperty(
        name="Imposter Transition Override",
        options=set(),
        description="Enable to override the imposter transition distance of this prefab instance",
        default=True,
        override={'LIBRARY_OVERRIDABLE'},
    )

    prefab_streaming_priority: bpy.props.EnumProperty(
        name="Streaming Priority",
        options=set(),
        description="Sets the streaming priority for this prefab instance",
        default="no_override",
        override={'LIBRARY_OVERRIDABLE'},
        items=[
            (
                "no_override",
                "No Override",
                "Does not override the streaming priority for this prefab instance",
            ),
            (
                "_connected_geometry_poop_streamingpriority_default",
                "Default",
                "",
            ),
            (
                "_connected_geometry_poop_streamingpriority_higher",
                "Higher",
                "",
            ),
            (
                "_connected_geometry_poop_streamingpriority_highest",
                "Highest",
                "",
            ),
        ],
    )
    
    #####
    
    marker_scale: bpy.props.FloatProperty(
        name="Marker Scale",
        description="Scale stored in Halo 3 render-model markers, multiplied by object scale; independent of display size",
        default=1.0,
        min=0.0,
        options=set(),
        override={'LIBRARY_OVERRIDABLE'},
    )

    marker_velocity: bpy.props.FloatVectorProperty(
        name="Marker Velocity",
        options=set(),
        description="Manages the direction and speed with which an object created at this marker is given on spawn",
        subtype="VELOCITY",
        override={'LIBRARY_OVERRIDABLE'},
    )

    marker_pathfinding_sphere_vehicle: bpy.props.BoolProperty(
        name="Vehicle Only Pathfinding Sphere",
        options=set(),
        override={'LIBRARY_OVERRIDABLE'},
        description="This pathfinding sphere only affects vehicle pathfinding",
    )

    pathfinding_sphere_remains_when_open: bpy.props.BoolProperty(
        name="Pathfinding Sphere Remains When Open",
        options=set(),
        description="Pathfinding sphere remains even when a machine is open",
        override={'LIBRARY_OVERRIDABLE'},
    )

    pathfinding_sphere_with_sectors: bpy.props.BoolProperty(
        name="Pathfinding Sphere With Sectors",
        options=set(),
        description="Only active when the pathfinding policy of the object is set to Sectors",
        override={'LIBRARY_OVERRIDABLE'},
    )
    
    def poll_physics_constraint_target(self, object):
        return object.type == 'ARMATURE' or object.nwo.mesh_type == '_connected_geometry_mesh_type_physics'

    physics_constraint_parent: bpy.props.PointerProperty(
        name="Physics Constraint Parent",
        description="Parent body when the marker hierarchy does not specify it. Leave empty for a world anchor where supported",
        type=bpy.types.Object,
        poll=poll_physics_constraint_target,
        override={'LIBRARY_OVERRIDABLE'},
    )

    physics_constraint_parent_bone: bpy.props.StringProperty(
        name="Physics Constraint Parent Bone",
        description="Parent bone with at least one physics mesh",
        override={'LIBRARY_OVERRIDABLE'},
    )

    physics_constraint_child_is_world: bpy.props.BoolProperty(
        name="World / External",
        description="Leave body B outside this skeleton (node -1). Use a fixed anchor unless the constraint belongs to a physical child",
        options=set(),
        override={'LIBRARY_OVERRIDABLE'},
    )

    physics_constraint_is_physical_child: bpy.props.BoolProperty(
        name="Is Physical Child",
        description="Reach creates this joint only when this object is attached to another physical object. Preview follows the imported variant attachment",
        options=set(),
        override={'LIBRARY_OVERRIDABLE'},
    )

    physics_constraint_child: bpy.props.PointerProperty(
        name="Physics Constraint Child",
        description="The physics object (or armature and bone) this constraint is attached to",
        type=bpy.types.Object,
        poll=poll_physics_constraint_target,
        override={'LIBRARY_OVERRIDABLE'},
    )

    def search_physics_child_bones(self, context, text):
        # Blender passes the saved name on opening the popup, before any typing.
        query = '' if text == self.physics_constraint_child_bone else text.casefold()
        return sorted(name for name in physics_child_bones(self, context) if query in name.casefold())

    physics_constraint_child_bone: bpy.props.StringProperty(
        name="Physics Constraint Child Bone",
        description="Child bone with an exportable physics mesh in this view layer",
        search=search_physics_child_bones,
        search_options={'SORT'},
        override={'LIBRARY_OVERRIDABLE'},
    )

    physics_constraint_child_frame: bpy.props.PointerProperty(
        name="Child Frame",
        description="Optional independent child-side joint frame. Move or rotate this object to edit the child anchor; leave empty to use the constraint marker for both endpoints",
        type=bpy.types.Object,
        poll=lambda self, ob: ob.type == 'EMPTY',
        override={'LIBRARY_OVERRIDABLE'},
    )

    physics_constraint_type: bpy.props.EnumProperty(
        name="Constraint Type",
        options=set(),
        description="Whether this is a hinge or socket (i.e ragdoll) constraint",
        default="_connected_geometry_marker_type_physics_hinge_constraint",
        override={'LIBRARY_OVERRIDABLE'},
        items=[
            (
                "_connected_geometry_marker_type_physics_hinge_constraint",
                "Hinge",
                "Constraint that enables rotation around this marker on a single axis",
            ),
            (
                "_connected_geometry_marker_type_physics_socket_constraint",
                "Socket",
                "Constraint that enables rotation around this marker on any axis. For ragdolls",
            ),
        ],
    )

    physics_constraint_uses_limits: bpy.props.BoolProperty(
        name="Physics Constraint Uses Limits",
        options=set(),
        description="Allows setting of constraint limits",
        override={'LIBRARY_OVERRIDABLE'},
    )

    hinge_constraint_minimum: bpy.props.FloatProperty(
        name="Hinge Constraint Minimum",
        options=set(),
        description="Minimum angle of a physics hinge",
        subtype='ANGLE',
        default=radians(-180),
        min=radians(-180),
        max=radians(180),
        override={'LIBRARY_OVERRIDABLE'},
    )

    hinge_constraint_maximum: bpy.props.FloatProperty(
        name="Hinge Constraint Maximum",
        options=set(),
        description="Maximum angle of a physics hinge",
        subtype='ANGLE',
        default=radians(180),
        min=radians(-180),
        max=radians(180),
        override={'LIBRARY_OVERRIDABLE'},
    )

    cone_angle_minimum: bpy.props.FloatProperty(
        name="Cone Minimum",
        options=set(),
        subtype='ANGLE',
        description="Minimum cone angle for JMS constraints and external Reach joints",
        default=0,
        min=radians(-180),
        max=radians(180),
        override={'LIBRARY_OVERRIDABLE'},
    )

    cone_angle: bpy.props.FloatProperty(
        name="Cone Angle",
        options=set(),
        subtype='ANGLE',
        description="Cone angle",
        default=radians(90),
        min=0,
        max=radians(180),
        override={'LIBRARY_OVERRIDABLE'},
    )

    plane_constraint_minimum: bpy.props.FloatProperty(
        name="Plane Constraint Minimum",
        options=set(),
        description="",
        subtype='ANGLE',
        default=radians(-90),
        min=radians(-90),
        max=0,
        override={'LIBRARY_OVERRIDABLE'},
    )

    plane_constraint_maximum: bpy.props.FloatProperty(
        name="Plane Constraint Maximum",
        options=set(),
        description="",
        subtype='ANGLE',
        default=radians(90),
        min=0,
        max=radians(90),
        override={'LIBRARY_OVERRIDABLE'},
    )

    twist_constraint_start: bpy.props.FloatProperty(
        name="Twist Constraint Minimum",
        options=set(),
        subtype='ANGLE',
        description="Starting angle of a twist constraint",
        default=radians(-180),
        min=radians(-180),
        max=radians(180),
        override={'LIBRARY_OVERRIDABLE'},
    )

    twist_constraint_end: bpy.props.FloatProperty(
        name="Twist Constraint Maximum",
        options=set(),
        description="Ending angle of a twist constraint",
        default=radians(180),
        subtype='ANGLE',
        min=radians(-180),
        max=radians(180),
        override={'LIBRARY_OVERRIDABLE'},
    )
    
    havok_constraint_type: bpy.props.EnumProperty(
        name="Constraint Type",
        options=set(),
        description="",
        default="hkNodeHingeConstraint",
        override={'LIBRARY_OVERRIDABLE'},
        items=[
            (
                "hkNodeBallAndSocketConstraint",
                "Ball and Socket",
                "",
            ),
            (
                "hkNodeHingeConstraint",
                "Hinge",
                "",
            ),
            (
                "hkNodeStiffSpringConstraint",
                "Stiff Spring",
                "",
            ),
            (
                "hkNodePrismaticConstraint",
                "Prismatic",
                "",
            ),
            (
                "hkNodeRagDollConstraint",
                "Ragdoll",
                "",
            ),
        ],
    )
    
    point_change_rest_length: bpy.props.BoolProperty(
        name="Change Rest Length",
        options=set(),
        override={'LIBRARY_OVERRIDABLE'},
    )
    
    point_rest_length: bpy.props.FloatProperty(
        name="Rest Length",
        default=1.0,
        options=set(),
        override={'LIBRARY_OVERRIDABLE'},
    )
    
    prismatic_change_min: bpy.props.BoolProperty(
        name="Change Min Limit",
        options=set(),
        override={'LIBRARY_OVERRIDABLE'},
    )
    
    prismatic_change_max: bpy.props.BoolProperty(
        name="Change Max Limit",
        options=set(),
        override={'LIBRARY_OVERRIDABLE'},
    )
    
    prismatic_limit_min: bpy.props.FloatProperty(
        name="Min Linear Limit",
        options=set(),
        override={'LIBRARY_OVERRIDABLE'},
    )
    prismatic_limit_max: bpy.props.FloatProperty(
        name="Max Linear Limit"
    )
    prismatic_limit_friction: bpy.props.FloatProperty(
        name="Max Friction Torque",
        options=set(),
        override={'LIBRARY_OVERRIDABLE'},
    )

    def effect_clean_tag_path(self, context):
        self["marker_looping_effect"] = utils.clean_tag_path(
            self["marker_looping_effect"]
        ).strip('"')

    marker_looping_effect: bpy.props.StringProperty(
        name="Effect Path",
        description="Tag path to an effect tag",
        update=effect_clean_tag_path,
        override={'LIBRARY_OVERRIDABLE'},
    )

    def light_cone_clean_tag_path(self, context):
        self["marker_light_cone_tag"] = utils.clean_tag_path(
            self["marker_light_cone_tag"]
        ).strip('"')

    marker_light_cone_tag: bpy.props.StringProperty(
        name="Light Cone Tag Path",
        description="Tag path to a light cone tag",
        update=light_cone_clean_tag_path,
        override={'LIBRARY_OVERRIDABLE'},
    )

    marker_light_cone_color: bpy.props.FloatVectorProperty(
        name="Light Cone Color",
        options=set(),
        description="",
        subtype="COLOR",
        default=(1, 1, 1, 1),
        size=4,
        min=0.0,
        max=1.0,
        override={'LIBRARY_OVERRIDABLE'},
    )

    # marker_light_cone_alpha: bpy.props.FloatProperty(
    #     name="Light Cone Alpha",
    #     options=set(),
    #     description="",
    #     default=1.0,
    #     subtype="FACTOR",
    #     min=0.0,
    #     max=1.0,
    # )

    marker_light_cone_width: bpy.props.FloatProperty(
        name="Light Cone Width",
        options=set(),
        description="",
        default=5,
        min=0,
        override={'LIBRARY_OVERRIDABLE'},
    )

    marker_light_cone_length: bpy.props.FloatProperty(
        name="Light Cone Length",
        options=set(),
        description="",
        default=10,
        min=0,
        override={'LIBRARY_OVERRIDABLE'},
    )

    marker_light_cone_intensity: bpy.props.FloatProperty(
        name="Light Cone Intensity",
        options=set(),
        description="",
        default=1,
        min=0,
        override={'LIBRARY_OVERRIDABLE'},
    )

    def light_cone_curve_clean_tag_path(self, context):
        self["marker_light_cone_curve"] = utils.clean_tag_path(
            self["marker_light_cone_curve"]
        ).strip('"')

    marker_light_cone_curve: bpy.props.StringProperty(
        name="Light Cone Curve Tag Path",
        description="Tag path to a curve scalar tag",
        update=light_cone_curve_clean_tag_path,
        override={'LIBRARY_OVERRIDABLE'},
    )

    def _get_set_name(self, table_name, property_name):
        scene_nwo = utils.get_scene_props()
        entries = getattr(scene_nwo, table_name)
        if utils.set_type_from_asset(scene_nwo) == 'SCENARIO':
            entries = utils.scenario_set_entries(entries)
        if not entries:
            return "default"
        name = self.get(property_name, "")
        if any(name in (entry.name, entry.old) for entry in entries):
            return name
        return entries[0].name

    def get_region_name(self):
        return self._get_set_name('regions_table', 'region_name')

    def set_region_name(self, value):
        self['region_name'] = value

    region_name: bpy.props.StringProperty(
        name="Face Region",
        description="",
        get=get_region_name,
        set=set_region_name,
        override={'LIBRARY_OVERRIDABLE'},
    )

    def get_region_from_collection(self):
        region = utils.get_prop_from_collection(self.id_data, 'region')
        return region

    region_name_locked: bpy.props.StringProperty(
        name="Face Region",
        description="",
        get=get_region_from_collection,
    )

    def get_permutation_name(self):
        return self._get_set_name('permutations_table', 'permutation_name')

    def set_permutation_name(self, value):
        self['permutation_name'] = value

    permutation_name: bpy.props.StringProperty(
        name="Permutation",
        default="default",
        description="The permutation of this object. Permutations get exported to separate files in scenario exports, or in model exports if the mesh type is one of render/collision/physics",
        get=get_permutation_name,
        set=set_permutation_name,
        override={'LIBRARY_OVERRIDABLE'},
    )

    def get_permutation_from_collection(self):
        permutation = utils.get_prop_from_collection(self.id_data, 'permutation')
        return permutation

    permutation_name_locked: bpy.props.StringProperty(
        name="Permutation",
        description="The permutation of this object",
        get=get_permutation_from_collection,
    )

    mesh_lod: bpy.props.EnumProperty(
        name="LOD",
        description="Halo 1 or Halo 2 model level of detail (L1 is lowest, L5 is highest; L6 is Halo 2 cinematic)",
        items=[
            ('L1', "L1", "Lowest-detail model"),
            ('L2', "L2", "Low-detail model"),
            ('L3', "L3", "Medium-detail model"),
            ('L4', "L4", "High-detail model"),
            ('L5', "L5", "Default model"),
            ('L6', "L6", "Cinematic-use-only model"),
        ],
        default='L5',
        override={'LIBRARY_OVERRIDABLE'},
        options=set(),
    )

    is_pca: bpy.props.BoolProperty(
        name="Frame PCA",
        options=set(),
        description="",
        default=False,
        override={'LIBRARY_OVERRIDABLE'},
    )
    
    export_collection: bpy.props.StringProperty(options={'HIDDEN'})
    
    # # GETTER PROPS
    # def get_object_id(self):
    #     current_id = self.get('object_id', 0)
    #     if current_id:
    #         return current_id
        
    #     rnd = random.Random()
    #     id = str(uuid.UUID(int=rnd.getrandbits(128)))
    #     self['object_id'] = id
    #     return id
    
    # ObjectID: bpy.props.StringProperty(
    #     get=get_object_id,
    # )

    # INSTANCED GEOMETRY ONLY

    instanced_collision: bpy.props.BoolProperty(
        name="Bullet Collision",
        override={'LIBRARY_OVERRIDABLE'},
    )
    instanced_physics: bpy.props.BoolProperty(
        name="Player Collision",
        override={'LIBRARY_OVERRIDABLE'},
    )

    cookie_cutter: bpy.props.BoolProperty(
        name="Cookie Cutter",
        override={'LIBRARY_OVERRIDABLE'},
    )

    #########

    toggle_face_defaults: bpy.props.BoolProperty(override={'LIBRARY_OVERRIDABLE'},)

    # MARKER PERMS
    marker_exclude_permutations : bpy.props.StringProperty(override={'LIBRARY_OVERRIDABLE'},)
    marker_include_permutations : bpy.props.StringProperty(override={'LIBRARY_OVERRIDABLE'},)
    
    # LIGHT OBJECT LEVEL PROPS
    
    # Reach
    
    light_game_type: bpy.props.EnumProperty(
        name="Light Type",
        options=set(),
        description="Determines how this light renders and whether it is dynamic (i.e. casts light without lightmapping) or static",
        default="_connected_geometry_bungie_light_type_default",
        items=[
            ("_connected_geometry_bungie_light_type_default", "Default", "Lightmap light. Requires lightmapping to complete for this light appear"),
            ("_connected_geometry_bungie_light_type_inlined", "Inlined", "For large lights"),
            ("_connected_geometry_bungie_light_type_rerender", "Rerender", "High quality shadowing light"),
            (
                "_connected_geometry_bungie_light_type_screen_space",
                "Screen Space",
                "Cheap low quality dynamic light",
            ),
            ("_connected_geometry_bungie_light_type_uber", "Uber", "High quality light"),
        ],
    )
    
    light_screenspace_has_specular: bpy.props.BoolProperty(
        name="Screenspace Light Has Specular",
        options=set(),
        description="",
        default=False,
    )
    
    light_bounce_ratio: bpy.props.FloatProperty(
        name="Light Bounce Ratio",
        options=set(),
        description="",
        default=1,
        min=0.0,
    )
    
    light_volume_distance: bpy.props.FloatProperty(
        name="Light Volume Distance",
        options=set(),
        description="",
    )

    light_volume_intensity: bpy.props.FloatProperty(
        name="Light Volume Intensity",
        options=set(),
        description="",
        default=1.0,
        min=0.0,
        soft_max=10.0,
        subtype="FACTOR",
    )

    light_fade_start_distance: bpy.props.FloatProperty(
        name="Light Fade Out Start",
        options=set(),
        description="The light starts to fade out when the camera is x units away",
        default=utils.wu(1),
        subtype='DISTANCE',
        unit='LENGTH',
    )

    light_fade_end_distance: bpy.props.FloatProperty(
        name="Light Fade Out End",
        options=set(),
        description="The light completely fades out when the camera is x units away",
        default=utils.wu(1.5),
        subtype='DISTANCE',
        unit='LENGTH',
    )
    
    def light_tag_clean_tag_path(self, context):
        self["light_tag_override"] = utils.clean_tag_path(self["light_tag_override"]).strip(
            '"'
        )

    light_tag_override: bpy.props.StringProperty(
        name="Light Tag Override",
        options=set(),
        description="",
        update=light_tag_clean_tag_path,
    )

    def light_shader_clean_tag_path(self, context):
        self["light_shader_reference"] = utils.clean_tag_path(
            self["light_shader_reference"]
        ).strip('"')

    light_shader_reference: bpy.props.StringProperty(
        name="Light Shader Reference",
        options=set(),
        description="",
        update=light_shader_clean_tag_path,
    )

    def light_gel_clean_tag_path(self, context):
        self["light_gel_reference"] = utils.clean_tag_path(self["light_gel_reference"]).strip(
            '"'
        )

    light_gel_reference: bpy.props.StringProperty(
        name="Light Gel Reference",
        options=set(),
        description="",
        update=light_gel_clean_tag_path,
    )

    def light_lens_flare_clean_tag_path(self, context):
        self["light_lens_flare_reference"] = utils.clean_tag_path(
            self["light_lens_flare_reference"]
        ).strip('"')

    light_lens_flare_reference: bpy.props.StringProperty(
        name="Light Lens Flare Reference",
        options=set(),
        description="",
        update=light_lens_flare_clean_tag_path,
    )
    
    def get_light_preview_dynamic(self):
        if self.is_cinematic_light:
            return 1.0
        if not self.is_property_set('light_mode'):
            data = getattr(self.id_data, 'data', None)
            if isinstance(data, bpy.types.Light) and data.nwo.light_tag_runtime:
                return 1.0
        return float(self.light_mode == '_connected_geometry_light_mode_dynamic')

    # Read per instance by the shader so linked data can be used for both a
    # baked light and a dynamic light without modifying the other instance.
    light_preview_dynamic: bpy.props.FloatProperty(
        get=get_light_preview_dynamic, options={'HIDDEN'})

    def update_h4_light_mode(self, context):
        from ..rendering.corinth_lighting import update_instance
        update_instance(self.id_data)

    light_mode: bpy.props.EnumProperty(
        name="Light Mode",
        update=update_h4_light_mode,
        options=set(),
        description="Type of light to export. Static and Analytic must be lightmapped to be visible, dynamic is always visible",
        default="_connected_geometry_light_mode_static",
        items=[
            (
                "_connected_geometry_light_mode_static",
                "Static",
                "Lights used in lightmapping",
            ),
            (
                "_connected_geometry_light_mode_dynamic",
                "Dynamic",
                "Lights that appear regardless of whether the map has been lightmapped",
            ),
            ("_connected_geometry_light_mode_analytic", "Analytic", "Similar to static lights but provides better results, however only one analytic light should ever light an object at a time"),
        ],
    )
    
    is_cinematic_light: bpy.props.BoolProperty(
        name="Cinematic Light",
        update=update_h4_light_mode,
        description="This light will be exported as cinematic light",
        options=set()
    )

from .scenario_objects import add_object_properties
add_object_properties(NWO_ObjectPropertiesGroup)

from .halo2_water import halo2_water_properties
NWO_ObjectPropertiesGroup.__annotations__.update(halo2_water_properties())
