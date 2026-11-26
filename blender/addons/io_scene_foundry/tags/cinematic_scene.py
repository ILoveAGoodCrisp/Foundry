from collections import Counter, defaultdict
import json
from pathlib import Path
from typing import cast
from mathutils import Matrix, Vector

from .cinematic_lighting import CinematicLightingTag

from .cinematic import CinematicCameraDocument, CinematicSceneDataTag, cinematic_blender_lens
from .blender import BlenderTag
from .cinematic_script import custom_cinematic_script, encode_script_data, script_from_text
from .cinematic_cues import cue_available, move_attached_objects_script
from .cinematic_weapon import cinematic_weapon_attachment, read_cinematic_player_weapon_clone
from .cinematic_extra import import_extra_camera_tracks, read_texture_camera_settings
from .. import utils
from ..props.scene import NWO_CinematicEvent
from .. import import_transform
from .backend import TagReference
import bpy
from .camera_track import camera_correction_matrix


class CinematicDialogue:
    @classmethod
    def from_native(cls, record):
        result = cls()
        for name, value in vars(record).items():
            setattr(result, name, value)
        return result

    def __init__(self):
        self.dialogue: TagReference | str | None = None
        self.female_dialogue: TagReference | str | None = None
        self.frame = 0
        self.scale = 1
        self.actor = ""
        self.default_sound_effect = ""
        self.subtitle = ""
        self.female_subtitle = ""
        self.character = ""
    
    
    def to_event(self, nwo, corinth: bool, *, game=None):
        event = cast(NWO_CinematicEvent, nwo.cinematic_events.add())
        event.type = 'DIALOGUE'
        if game in {'reach', 'halo2a'}:
            event.dialogue_use_fallback = False
        if self.dialogue is not None:
            event.sound_tag = self.dialogue.RelativePathWithExtension
        if self.female_dialogue is not None:
            event.female_sound_tag = self.female_dialogue.RelativePathWithExtension
            
        event.frame = utils.blender_frame(self.frame + int((not corinth)))
        event.sound_scale = self.scale
        event.default_sound_effect = self.default_sound_effect
        event.subtitle = self.subtitle
        event.female_subtitle = self.female_subtitle
        event.subtitle_character = self.character
        event['cinematic_lipsync_actor'] = self.actor
        
        return event
        
    
        
    def from_event(self, event: NWO_CinematicEvent, actor_objects: dict, *, game=None):
        self.blender_event = event
        primary = event.sound_tag.strip()
        female = event.female_sound_tag.strip()
        self.dialogue = utils.relative_path(primary) if primary else None
        self.female_dialogue = utils.relative_path(female) if female else None
        self.scale = event.sound_scale
        self.actor = actor_objects.get(event.actor, event.get('cinematic_lipsync_actor', ""))
        self.default_sound_effect = event.default_sound_effect
        self.subtitle = event.subtitle
        self.female_subtitle = event.female_subtitle
        self.character = event.subtitle_character
        if game not in {'reach', 'halo2a'} or event.dialogue_use_fallback:
            if self.dialogue is None:
                self.dialogue = self.female_dialogue
            if self.female_dialogue is None:
                self.female_dialogue = self.dialogue
            if not self.female_subtitle.strip():
                self.female_subtitle = self.subtitle

class CinematicMusic:
    @classmethod
    def from_native(cls, record):
        result = cls()
        result.music = record.music
        result.frame = record.frame
        result.stops_music_at_frame = record.stops_music_at_frame
        return result

    def __init__(self):
        self.stops_music_at_frame = False
        self.music: TagReference | str | None = None
        self.frame = 0
        
    
        
    def to_event(self, nwo, corinth: bool):
        event = cast(NWO_CinematicEvent, nwo.cinematic_events.add())
        event.type = 'MUSIC'
        event.stop = self.stops_music_at_frame
        event.music = self.music.RelativePathWithExtension
        event.frame = utils.blender_frame(self.frame + int((not corinth)))
        return event
        
    def from_event(self, event: NWO_CinematicEvent):
        self.blender_event = event
        self.stops_music_at_frame = event.stop
        music = event.music.strip()
        self.music = utils.relative_path(music) if music else None
        self.last_music = event.foley_last_path
        
class CinematicEffect:
    @classmethod
    def from_native(cls, record):
        result = cls()
        for name, value in vars(record).items():
            setattr(result, name, value)
        return result

    def __init__(self):
        self.use_maya_value = False
        self.looping = False
        self.state = 0
        self.effect: TagReference | str | None = None
        self.size_scale = 1
        self.blender_event = None
        self.frame = 0
        self.marker_name = ""
        self.marker_parent = ""
        self.function_a = ""
        self.function_b = ""
        self.node_id = 0
        self.sequence_id = 0
        
        
    
            
    def to_event(self, nwo, corinth: bool):
        event = cast(NWO_CinematicEvent, nwo.cinematic_events.add())
        event.type = 'EFFECT'
        event.effect = self.effect.RelativePathWithExtension
        event.marker_name = self.marker_name
        event.function_a = self.function_a
        event.function_b = self.function_b
        event.looping = self.looping
        event.effect_state = str(self.state)
        event.effect_size_scale = self.size_scale
        event[CinematicCameraDocument.EFFECT_SCALE_BASELINE] = event.effect_size_scale
        
        event.frame = utils.blender_frame(self.frame + int((not corinth)))
        return event
            
    def from_event(self, event: NWO_CinematicEvent, actor_objects: dict):
        self.use_maya_value = True
        self.blender_event = event
        self.size_scale = event.effect_size_scale
        effect = event.effect.strip()
        self.effect = utils.relative_path(effect) if effect else None
        self.last_effect = event.cinematic_effect_last_path
        
        ob = event.marker
        if ob is None or ob.type != 'EMPTY':
            self.marker_name = event.marker_name
        else:
            self.marker_name = event.marker.nwo.marker_model_group
            
        if ob is not None:
            actor = utils.ultimate_armature_parent(ob)
            actor_name = actor_objects.get(actor, "")
            self.marker_parent = actor_name
                
        self.function_a = event.function_a
        self.function_b = event.function_b
        self.looping = event.looping
        self.state = int(event.effect_state)
            
        
class CinematicObjectFunctionKeyframe:
    @classmethod
    def from_native(cls, record):
        result = cls()
        for name, value in vars(record).items():
            setattr(result, name, value)
        return result

    def __init__(self, ob: str = "", func: str = ""):
        self.clear_function = False
        self.frame = 0
        self.value = 0
        self.interpolation_time = 0
        self.object = ob
        self.function_name = func
        
    
        
    def from_event(self, event: NWO_CinematicEvent, actor_objects: dict, *, game=None):
        self.clear_function = event.clear_function
        self.blender_event = event
        self.value = event.value
        ticks = event.interpolation_time * 30
        self.interpolation_time = ticks if game in {'reach', 'halo2a'} else int(ticks)
        self.object = actor_objects.get(event.actor, "")
        self.function_name = event.function_name
        
        return event
        
    def to_event(self, nwo, corinth: bool):
        event = cast(NWO_CinematicEvent, nwo.cinematic_events.add())
        event.type = 'FUNCTION'
        event.clear_function = self.clear_function
        event.value = self.value
        event.interpolation_time = float(self.interpolation_time / 30)
        event.function_name = self.function_name
        event.frame = utils.blender_frame(self.frame + int((not corinth)))
        
        return event

        
        
class CinematicCustomScript:
    @classmethod
    def from_native(cls, record):
        result = cls()
        for name, value in vars(record).items():
            setattr(result, name, value)
        return result

    def __init__(self):
        self.use_maya_value = False
        self.frame = 0
        self.script = ""
        self.weapon_name = ""
        self.weapon_barrel = 0
        self.node_id = 0
        self.sequence_id = 0
        self.blender_event = None
        self.generated_release = False

    def set_weapon_trigger_script(self, weapon_name: str, firing: bool, barrel: int = 0, *, game: str = None):
        self.use_maya_value = True
        self.weapon_name = weapon_name
        self.weapon_barrel = barrel
        if game in {'halo3', 'halo3odst'}:
            weapon = f'(unit_get_primary_weapon (unit (cinematic_object_get "{weapon_name}")))'
        else:
            weapon = f'(cinematic_weapon_get "{weapon_name}")'
        self.script = f'weapon_hold_trigger {weapon} {barrel} {int(firing)}'
        
    
        
    def to_event(self, nwo):
        event = cast(NWO_CinematicEvent, nwo.cinematic_events.add())
        event.type = 'SCRIPT'
        event.script_type = 'CUSTOM'
        event.script = self.script
        
        return event
        
    def from_event(self, event: NWO_CinematicEvent, object_tag_weapon_names: dict, actor_objects: set, corinth: bool, actor_attachment_names: dict | None = None, actor_attachment_weapon_names: dict | None = None, *, game: str = None):
        self.blender_event = event
        self.use_maya_value = True
        if not cue_available(game, event.script_type):
            utils.print_warning(f'Script cue at frame {event.frame}: this script type is unavailable in this game')
            return
        actor_name = actor_objects.get(event.actor, "")
        actor_attachment_names = actor_attachment_names or {}
        actor_attachment_weapon_names = actor_attachment_weapon_names or {}
        attachment_name = ""
        attachment_key = event.script_attachment
        if attachment_key and attachment_key != "NONE":
            attachment_name = actor_attachment_names.get(event.actor, {}).get(attachment_key, "")

        target_name = attachment_name or actor_name
        obj_text = f'(cinematic_object_get "{target_name}")' if target_name else 'None'
        match event.script_type:
            case 'CUSTOM':
                try:
                    self.script = custom_cinematic_script(corinth, event.script, event.text,
                                                          event.script_use_text, actor_name=actor_name)
                except ValueError as exc:
                    utils.print_warning(f'Custom cinematic script at frame {event.frame}: {exc}')
            case 'MOVE_ATTACHMENTS':
                target = f'(cinematic_object_get "{actor_name}")' if actor_name else ''
                try:
                    self.script = move_attached_objects_script(event, target)
                except ValueError as exc:
                    utils.print_warning(f'Attachment move at frame {event.frame}: {exc}')
            case 'WEAPON_TRIGGER_START' | 'WEAPON_TRIGGER_STOP':
                if actor_name:
                    if attachment_key and attachment_key != "NONE":
                        weapon_name = actor_attachment_weapon_names.get(event.actor, {}).get(attachment_key, "")
                    else:
                        weapon_name = object_tag_weapon_names.get(event.actor, "")
                    if weapon_name:
                        self.set_weapon_trigger_script(weapon_name, event.script_type == "WEAPON_TRIGGER_START",
                                                       int(event.script_weapon_barrel), game=game)
                    elif event.actor:
                        utils.print_warning(f"Event at frame {event.frame} tries to fire a weapon but actor {event.actor.name} is not an weapon tag or does not use a weapon tag attachment")
                            
            case 'SET_VARIANT':
                if target_name and event.script_variant:
                    self.script = f'object_set_variant {obj_text} "{event.script_variant}"'
            case 'SET_PERMUTATION':
                if target_name and event.script_permutation:
                    self.script = f'object_set_permutation {obj_text} "{event.script_region}" "{event.script_permutation}"'
            case 'SET_REGION_STATE':
                if target_name:
                    self.script = f'object_set_region_state {obj_text} "{event.script_region}" {int(event.script_state)}'
            case 'SET_MODEL_STATE_PROPERTY':
                if target_name:
                    self.script = f'object_set_model_state_property {obj_text} {int(event.script_state_property)} {event.script_bool}'
            case 'HIDE' | 'UNHIDE':
                if target_name:
                    self.script = f'object_hide {obj_text} {int(event.script_type == "HIDE")}'
            case 'DESTROY':
                if target_name:
                    self.script = f'object_destroy {obj_text}'
            case 'FADE_IN':
                red, green, blue = event.script_color
                self.script = f'fade_in {red} {green} {blue} {int(event.script_seconds * 30)}'
            case 'FADE_OUT':
                red, green, blue = event.script_color
                self.script = f'fade_out {red} {green} {blue} {int(event.script_seconds * 30)}'
            case 'SET_TITLE':
                self.script = f'cinematic_set_title {event.script_text}'
            case 'SHOW_HUD':
                if not corinth:
                    self.script = 'chud_cinematic_fade 0 0\nchud_show_cinematics 1'
            case 'HIDE_HUD':
                if not corinth:
                    self.script = f'chud_cinematic_fade 1 0\nchud_show_cinematics 0'
            case 'OBJECT_CANNOT_DIE' | 'OBJECT_CAN_DIE':
                if target_name:
                    self.script = f'object_cannot_die {obj_text} {int(event.script_type == "OBJECT_CANNOT_DIE")}'
            case 'OBJECT_PROJECTILE_COLLISION_ON' | 'OBJECT_PROJECTILE_COLLISION_OFF':
                if target_name:
                    # weird script function, setting this to false makes the object had projectile collision
                    self.script = f'object_cinematic_visibility {obj_text} {int(event.script_type == "OBJECT_PROJECTILE_COLLISION_OFF")}'
            case 'DAMAGE_OBJECT':
                if target_name:
                    self.script = f'damage_object {obj_text} "{event.script_region}" {event.script_damage}'
            case 'PLAY_SOUND':
                if event.sound_tag.strip():
                    self.script = f'sound_impulse_start {utils.relative_path(event.sound_tag)} {obj_text} {event.script_factor}'
            case 'SOUND_CLASS_GAIN':
                self.script = f'sound_class_set_gain_db "{event.script_text}" {event.script_float} {int(event.script_seconds * utils.real_frame_rate())}'
            case 'SOUND_ENABLE_DUCKER':
                self.script = f'sound_class_enable_ducker "{event.script_text}" 1'
            case 'SOUND_DISABLE_DUCKER':
                self.script = f'sound_class_enable_ducker "{event.script_text}" 0'
            case 'START_GLOBAL_EFFECT':
                if self.script_text.strip():
                    if self.script_seconds > 0.0:
                        self.script = f'sound_start_timed_global_effect "{event.script_text}" {self.script_factor} {event.script_seconds}'
                    else:
                        self.script = f'sound_start_global_effect "{event.script_text}" {self.script_factor}'
            case 'STOP_GLOBAL_EFFECT':
                if self.script_text.strip():
                    self.script = f'sound_stop_global_effect "{event.script_text}"'
            case 'SET_GRAVITY':
                self.script = f'physics_set_gravity {event.script_float}'
        
        
    
        
class CamFrame:
    def __init__(self):
        self.matrix = None
        self.lens = 0

class CinObject():
    def __init__(self):
        self.name = ""
        self.identifier = ""
        self.attachments = []
        self.variant = ""
        self.graph_path = ""
        self.object_path = ""
        self.armature = None
        self.animations = None
        self.cameras = {}
        self.shadow_shots = None
        self.high_res_shots = None
        self.cinematic_lighting: object | None = None
        self.events = []
    
class NativeCinematicSceneTag(BlenderTag, CinematicCameraDocument):
    """Native cinematic-scene import entry point."""
    tag_ext = 'cinematic_scene'
    SCENE_SCRIPT_BASELINES = 'foundry_cinematic_scene_scripts'

    @classmethod
    def bind_imported_timeline_actors(cls, settings):
        for prop, id_prop, event_type, actor_prop, index in (
                (cls.TIMED_EFFECT_BASELINE, cls.TIMED_EFFECT_EVENT_ID, 'EFFECT', 'marker', 3),
                (cls.FUNCTION_BASELINE, cls.FUNCTION_EVENT_ID, 'FUNCTION', 'actor', 0)):
            baseline = json.loads(settings.get(prop, '{}'))
            actors = {event.get(id_prop): utils.clean_text(actor.name, replace_spaces=True).casefold()
                      for event in settings.cinematic_events
                      if event.type == event_type and (actor := getattr(event, actor_prop)) is not None}
            for shot in baseline.values():
                for key, signature in shot['authored'].items():
                    signature[index] = actors.get(key, '')
            settings[prop] = json.dumps(baseline)

    def save(self):
        super().save()
        pending_scripts = getattr(self, '_scene_script_baselines', None)
        if pending_scripts is not None:
            settings, baselines = pending_scripts
            settings[self.SCENE_SCRIPT_BASELINES] = baselines
            self._scene_script_baselines = None
        for pending_attr, destination_prop in (
                ('_actor_preload_baselines', self.ACTOR_PRELOAD_DESTINATIONS),
                ('_actor_high_res_baselines', self.ACTOR_HIGH_RES_DESTINATIONS)):
            pending = getattr(self, pending_attr, ())
            if pending:
                key = self._cinematic_destination_key()
                for settings, value in pending:
                    exports = dict(settings.get(destination_prop, {}).items())
                    exports[key] = value
                    settings[destination_prop] = exports
            setattr(self, pending_attr, ())

    def _set_value(self, element, name, value):
        self.required_field(element, name).set(value)
        self.tag_has_changes = True

    def _set_script(self, root, name, text):
        script = self.required_field(root, name).as_struct()
        if script is None:
            raise TypeError(f'{self.path}: {name!r} is not a script structure')
        self._set_value(script, 'script', encode_script_data(text))

    def write_export_header(self, name, reset_object_lighting, header, footer,
                            data_path=None, *, scene_settings=None):
        root = self.tag.root()
        if self.game in {'halo3', 'halo3odst'}:
            self._set_value(root, 'version', 1)
        elif self.game == 'reach' and (self.tag_is_new or self.value(root, 'version') == 0):
            # Reach Tool treats an unversioned scene as needing source reimport.
            self._set_value(root, 'version', 2)
        self._set_value(root, 'name', name)
        self._set_value(root, 'anchor', f'{name}_anchor')
        if self.game == 'reach' and scene_settings is not None:
            self._write_reach_scene_settings(root, scene_settings, reset_object_lighting,
                                             {'header': header, 'footer': footer})
        else:
            if root.field('reset object lighting') is not None:
                self._set_value(root, 'reset object lighting', int(reset_object_lighting))
            self._set_script(root, 'header', header)
            self._set_script(root, 'footer', footer)
        if data_path is not None:
            self.set_reference(root, 'data', data_path)

    def _write_reach_scene_settings(self, root, settings, reset_object_lighting, scripts):
        baselines = {key: dict(fields.items()) for key, fields in
                     settings.get(self.SCENE_SCRIPT_BASELINES, {}).items()}
        key = self._cinematic_destination_key()
        previous = baselines.get(key, baselines.get('imported', {}))
        changed = {}
        reset_prop = 'reset_object_lighting'
        if reset_prop in previous:
            edited = reset_object_lighting != previous[reset_prop]
        else:
            edited = settings.is_property_set(reset_prop)
        if self.tag_is_new or edited:
            self._set_value(root, 'reset object lighting', int(reset_object_lighting))
            changed[reset_prop] = reset_object_lighting
        for field, text in scripts.items():
            if field in previous:
                edited = text != previous[field]
            else:
                edited = any(settings.is_property_set(field + suffix) for suffix in ('', '_text', '_use_text'))
            if self.tag_is_new or edited:
                self._set_script(root, field, text)
                changed[field] = text
        if changed:
            self._scene_script_baselines = settings, baselines | {key: previous | changed}

    def _set_shot_flags(self, element, name, indices, document=None):
        document = document or self
        field = document.required_field(element, name)
        if field.type_name == 'long block flags':
            mask = sum(1 << index for index in indices if 0 <= index < 32)
            if mask & 0x80000000:
                mask -= 0x100000000
            field.set(mask)
        elif field.type_name == 'array':
            chunks = field.as_array()
            masks = [0] * len(chunks)
            for index in indices:
                if 0 <= index < len(chunks) * 32:
                    masks[index // 32] |= 1 << (index % 32)
            for chunk, mask in zip(chunks, masks):
                document.required_field(chunk, 'shot flag data').set(mask)
        else:
            raise TypeError(f'{self.path}: {name!r} is not a supported shot-flags field')
        document.tag_has_changes = True

    @staticmethod
    def _set_available_flag(field, name, value):
        if name in field.options().names:
            field.set_flag(name, value)

    def _add_export_attachment(self, block, invisible, marker_name, object_name,
                               attachment_marker_name, attachment_type):
        attachment_type = cinematic_weapon_attachment(attachment_type,
            tags_root=self.tags_root, game=self.game, definitions=self.definitions)
        element = block[block.add()]
        flags = element.field('flags')
        if flags is not None:
            flags.set_flag('invisible', invisible)
        self._set_value(element, 'object marker name', marker_name)
        self._set_value(element, 'attachment object name', object_name)
        self._set_value(element, 'attachment marker name', attachment_marker_name)
        self.set_reference(element, 'attachment type', attachment_type)

    def _actor_high_res_selection(self, actor, shots, matches, existing, active, destination_key):
        settings = actor.ob.nwo
        imported = settings.get(self.ACTOR_HIGH_RES_BASELINE, {})
        exports = settings.get(self.ACTOR_HIGH_RES_DESTINATIONS, {})
        previous = exports.get(destination_key, {})
        authored = set(actor.shots_high_res)
        result, baseline = set(), {}
        for index, (shot, match) in enumerate(zip(shots, matches)):
            if not shot.in_scope and existing is not None:
                if index in existing:
                    result.add(index)
                if str(index) in previous:
                    baseline[str(index)] = previous[str(index)]
                continue
            if index not in actor.shots_active:
                continue

            enabled = index in authored
            camera = shot.camera.original.nwo
            entry = (next((item for item in camera.actors if item.actor == actor.ob), None)
                     if camera.actors_type == 'include' else None)
            choice = entry.high_res if entry is not None else 'DEFAULT'
            if choice == 'DEFAULT':
                choice = 'DEFAULT_ON' if enabled else 'DEFAULT_OFF'
            baseline[str(index)] = choice
            if existing is not None and match in active:
                expected = previous.get(str(match))
                if expected is None and (origin := camera.get(self.SHOT_EFFECT_ORIGIN)):
                    expected = imported.get(str(origin[0]))
                if expected is None:
                    edited = (camera.is_property_set('use_high_res')
                              or (entry is not None and entry.is_property_set('high_res')))
                else:
                    edited = choice != expected
                if not edited:
                    enabled = match in existing
            if enabled:
                result.add(index)

        self._actor_high_res_baselines.append((settings, baseline))
        return sorted(result)

    def write_export_objects(self, actors, script_from_text, data=None, *, shots=(), shot_matches=None):
        objects = self.block(self.tag.root(), 'objects')
        previous_preload, previous_high_res, previous_active = {}, {}, {}
        preserve_high_res = self.game == 'halo2a' and data is not None and shot_matches is not None
        data_objects = data.block(data.tag.root(), 'objects') if data is not None else None
        if self.game == 'halo2a':
            names = [(self.value(row, 'name') or '').casefold() for row in objects]
            counts = Counter(names)
            old_shot_count = len(data.block(data.tag.root(), 'shots')) if preserve_high_res else 0
            for name, row in zip(names, objects):
                if not name or counts[name] != 1:
                    continue
                flags = row.field('flags')
                if flags is not None and 'Preload Textures' in flags.options().names:
                    previous_preload[name] = flags.get_flag('Preload Textures')
                if preserve_high_res:
                    previous_high_res[name] = self._read_shot_flags(row, 'high res flags', old_shot_count)
            if preserve_high_res:
                data_names = [(data.value(row, 'name') or '').casefold() for row in data_objects]
                data_counts = Counter(data_names)
                for name, row in zip(data_names, data_objects):
                    if name and data_counts[name] == 1:
                        previous_active[name] = data._read_shot_flags(row, 'shots active flags', old_shot_count) or ()
            self._actor_preload_baselines = []
            self._actor_high_res_baselines = []
            destination_key = self._cinematic_destination_key()
        objects.clear()
        emulate_attachment_visibility = self.game in {'halo3', 'halo3odst'}
        hidden_attachments = {}
        if data_objects is not None:
            data_objects.clear()

        for actor in actors:
            element = objects[objects.add()]
            self._set_value(element, 'name', actor.name)
            self._set_value(element, 'variant name', actor.variant)
            actor_nwo = actor.ob.nwo
            attachments = self.block(element, 'attachments')
            actor_hidden_attachments = []
            if actor.weapon_tag is not None:
                self._add_export_attachment(attachments, True, 'primary_trigger',
                    f'{actor.name}_weapon', 'primary_trigger', actor.weapon_tag)
                if emulate_attachment_visibility:
                    actor_hidden_attachments.append(f'{actor.name}_weapon')
            for index, attachment in enumerate(actor_nwo.attachments):
                attachment_type = attachment.attachment_type.strip()
                if not attachment_type:
                    continue
                attachment_type = utils.relative_path(attachment_type)
                marker_name = utils.clean_text(attachment.marker_name, empty_string_allowed=True)
                attachment_marker = utils.clean_text(
                    attachment.attachment_marker_name or attachment.marker_name,
                    empty_string_allowed=True)
                base_name = Path(attachment_type).with_suffix('').name or 'attachment'
                object_name = utils.clean_text(
                    f'{actor.name}_{base_name}_{index + 1}', replace_spaces=True)
                self._add_export_attachment(attachments, attachment.invisible,
                    marker_name, object_name, attachment_marker, attachment_type)
                if emulate_attachment_visibility and attachment.invisible:
                    actor_hidden_attachments.append(object_name)

            if actor_hidden_attachments:
                for shot_index in actor.shots_active:
                    if 0 <= shot_index < 32:
                        hidden_attachments.setdefault(shot_index, []).extend(actor_hidden_attachments)

            flags = self.required_field(element, 'flags')
            special_case = actor.name in {'player0', 'player1', 'player2', 'player3'}
            self._set_available_flag(flags, 'Special Case (like player0)', special_case)
            self._set_available_flag(flags, 'Placed Manually in Sapien',
                not special_case and actor_nwo.object_source == 'CREATE_ANEW')
            self._set_available_flag(flags, 'Object Comes From Game',
                not special_case and actor_nwo.object_source == 'USE')
            for name, value in (
                    ('Effect Object', actor_nwo.effect_object),
                    ('No Lightmap Shadow', actor_nwo.no_lightmap_shadow),
                    ('Apply Player Customization', actor_nwo.apply_player_customization),
                    ('Apply First Person Player Customization', actor_nwo.apply_first_person_player_customization),
                    ('I will animate the English lipsync manually', actor_nwo.english_lipsync_manual)):
                self._set_available_flag(flags, name, value)
            self._set_available_flag(flags, 'Use Master Chief player appearance', actor_nwo.apply_player_customization)
            if self.corinth:
                self._set_available_flag(flags, 'Primary Cortana', actor_nwo.primary_cortana)
                preload = actor_nwo.preload_textures
                if self.game == 'halo2a' and 'Preload Textures' in flags.options().names:
                    exports = actor_nwo.get(self.ACTOR_PRELOAD_DESTINATIONS, {})
                    baseline = exports.get(destination_key, actor_nwo.get(self.ACTOR_PRELOAD_BASELINE))
                    edited = (preload != baseline if baseline is not None
                              else actor_nwo.is_property_set('preload_textures'))
                    self._actor_preload_baselines.append((actor_nwo, preload))
                    if not edited:
                        preload = previous_preload.get(actor.name.casefold(), preload)
                self._set_available_flag(flags, 'Preload Textures', preload)

            overrides = self.required_field(element, 'override creation flags')
            for name, value in (
                    ('single player', not actor_nwo.override_1_player),
                    ('2 player co-op', not actor_nwo.override_2_player),
                    ('3 player co-op', not actor_nwo.override_3_player),
                    ('4 player co-op', not actor_nwo.override_4_player)):
                overrides.set_flag(name, value)
            self._set_script(element, 'custom don\'t create condition', script_from_text(
                self.corinth, actor_nwo.override_script, actor_nwo.override_script_text,
                actor_nwo.override_script_use_text))

            if data_objects is None:
                self._set_value(element, 'identifier', '' if getattr(actor, 'scenario_only', False) else actor.name)
                self.set_reference(element, 'model animation graph', actor.graph or None)
                self.set_reference(element, 'object type', actor.tag or None)
                self._set_shot_flags(element, 'shots active flags', actor.shots_active)
                lightmap = element.field('lightmap shadow flags')
                if lightmap is not None:
                    self._set_shot_flags(element, 'lightmap shadow flags', actor.shots_lightmap)
            else:
                self._set_shot_flags(element, 'lightmap shadow flags', actor.shots_lightmap)
                high_res = actor.shots_high_res
                if preserve_high_res:
                    name = actor.name.casefold()
                    high_res = self._actor_high_res_selection(
                        actor, shots, shot_matches, previous_high_res.get(name),
                        previous_active.get(name, ()), destination_key)
                self._set_shot_flags(element, 'high res flags', high_res)
                data_element = data_objects[data_objects.add()]
                data.required_field(data_element, 'name').set(actor.name)
                data.required_field(data_element, 'identifier').set(actor.name)
                data.set_reference(data_element, 'model animation graph', actor.graph or None)
                data.set_reference(data_element, 'object type', actor.tag or None)
                self._set_shot_flags(data_element, 'shots active flags',
                    actor.shots_active, data)
        self.tag_has_changes = True
        if data is not None:
            data.tag_has_changes = True
        return hidden_attachments

    def write_attachment_visibility_header(self, attachments_by_shot):
        if self.game not in {'halo3', 'halo3odst'}:
            return
        root = self.tag.root()
        shot_count = min(len(self.block(root, 'shots')), 32)
        names = dict.fromkeys(name for shot_index, attachments in attachments_by_shot.items()
                              if 0 <= shot_index < shot_count for name in attachments)
        header = self.required_field(root, 'header').as_struct()
        text = bytes(self.value(header, 'script')).rstrip(b'\x00').decode('utf-8-sig')
        existing_lines = {line.strip() for line in text.splitlines()}
        commands = '\n'.join(command for name in names
            if (command := f'(object_set_scale (cinematic_object_get "{name}") 0.00000001 1)')
            not in existing_lines)
        if commands:
            # Apply defaults before the user's header. Near-zero scale keeps
            # effects active; repeated shots or exports must not add duplicates.
            self._set_script(root, 'header', f'{commands}\n{text}' if text else commands)
    
    def to_blender(self, film_aperture: float, cinematic_name: str, data: CinematicSceneDataTag):
        with CinematicCameraDocument(data.tag_path.Filename, tags_root=utils.get_tags_path(),
                                     game=utils.get_project().game, must_exist=True) as native:
            camera_shots = native.camera_shots()
            extra_camera_tracks = native.extra_camera_tracks()
            scene_header = (bytes(native.value(native.required_field(native.tag.root(), 'header').as_struct(), 'script'))
                            .rstrip(b'\x00').decode('utf-8-sig')) if not self.corinth else ''
            scene_footer = (bytes(native.value(native.required_field(native.tag.root(), 'footer').as_struct(), 'script'))
                            .rstrip(b'\x00').decode('utf-8-sig')) if not self.corinth else ''
            frame_counts = native.shot_frame_counts()
            scene_metadata = native.scene_metadata() if not self.corinth else None
            if self.game == 'reach':
                reset_field = native.required_field(native.tag.root(), 'reset object lighting')
                reset_object_lighting = str(reset_field.options().names.index(reset_field.value))
            dialogue_shots = native.dialogue_shots()
            effect_shots = native.effect_shots()
            script_shots = native.script_shots()
            native_data_objects = native.object_records()
            native_scene_objects = native_data_objects if not self.corinth else None
            music_shots = native.music_shots() if not self.corinth else None
            function_shots = native.object_function_shots() if not self.corinth else None
            screen_effect_shots = native.screen_effect_shots() if not self.corinth else None
            user_constraint_shots = native.user_constraint_shots() if not self.corinth else None
            lighting_shots = native.lighting_shots() if not self.corinth else None
            clip_plane_shots = native.clip_plane_shots() if not self.corinth else None
        if self.corinth:
            with CinematicCameraDocument(self.tag_path.Filename, tags_root=utils.get_tags_path(),
                                         game=utils.get_project().game, must_exist=True) as native_scene:
                music_shots = native_scene.music_shots()
                function_shots = native_scene.object_function_shots()
                screen_effect_shots = native_scene.screen_effect_shots()
                user_constraint_shots = native_scene.user_constraint_shots()
                if self.game == 'halo2a':
                    texture_movie_shots = native_scene.texture_movie_shots()
                clip_plane_shots = native_scene.clip_plane_shots()
                lighting_shots = native_scene.lighting_shots()
                native_scene_objects = native_scene.object_records()
                scene_metadata = native_scene.scene_metadata()
                scene_header = bytes(native_scene.value(native_scene.required_field(native_scene.tag.root(), 'header').as_struct(), 'script')).rstrip(b'\x00').decode('utf-8-sig')
                scene_footer = bytes(native_scene.value(native_scene.required_field(native_scene.tag.root(), 'footer').as_struct(), 'script')).rstrip(b'\x00').decode('utf-8-sig')
        if len(music_shots) != len(camera_shots):
            raise ValueError('Cinematic scene and camera-data shot counts differ')
        if len(native_scene_objects) != len(native_data_objects):
            raise ValueError('Cinematic scene and data object counts differ')
        if any(record.active_shots is None for record in native_data_objects):
            raise ValueError('Unsupported cinematic shot-visibility layout')
        camera_objects = []
        object_animations = []
        frame = 1
        actions = []
        shot_frames = []
        
        prefix = cinematic_name + '_'
        scene_id = self.tag_path.ShortName.removeprefix(prefix)
        cin_scene = next((item for item in self.scene_nwo.cinematic_scenes
                          if item.scene is not None and item.scene.name == self.tag_path.ShortName), None)
        if cin_scene is not None:
            scene_id = cin_scene.name
        if cin_scene is None and (not scene_id or len(scene_id) > 3):
            scene_id = next(f'{index:03}' for index in range(1, 1000)
                            if self.scene_nwo.cinematic_scenes.get(f'{index:03}') is None)
        if cin_scene is None:
            cin_scene = self.scene_nwo.cinematic_scenes.get(scene_id)
        if cin_scene is None:
            cin_scene = self.scene_nwo.cinematic_scenes.add()
        
        cin_scene.name = scene_id
        blender_scene = bpy.data.scenes.get(self.tag_path.ShortName)
        if blender_scene is None:
            blender_scene = bpy.data.scenes.new(self.tag_path.ShortName)
            blender_scene.nwo.is_main_scene = False

        cin_scene.scene = blender_scene
        # Compiled cinematics are sampled at 30 Hz, including their actor clips.
        blender_scene.render.fps = 30
        blender_scene.render.fps_base = 1
        cin_scene_nwo = blender_scene.nwo
        cin_scene.header, cin_scene.footer = scene_header, scene_footer
        if self.game == 'reach':
            cin_scene.reset_object_lighting = reset_object_lighting
            cin_scene[NativeCinematicSceneTag.SCENE_SCRIPT_BASELINES] = {'imported': {
                'header': script_from_text(False, scene_header),
                'footer': script_from_text(False, scene_footer),
                'reset_object_lighting': reset_object_lighting,
            }}
        read_texture_camera_settings(blender_scene, scene_header)
        
        utils.print_tag(f"Importing cinematic scene: {self.tag_path.ShortName}")
        
        object_count = len(native_scene_objects)
        
        object_lighting = defaultdict(list)
        object_events = defaultdict(list) # object name: event
        camera_events = defaultdict(list) # shot index: class instance
        foley_baseline = {}
        script_baseline = {}
        clone_markers = defaultdict(set)
        for shot in script_shots:
            for record in shot:
                if record.frame == int(self.corinth) and (clone := read_cinematic_player_weapon_clone(
                        record.script, self.corinth)) is not None:
                    name, markers = clone
                    clone_markers[name].add(markers)
        player_weapon_clones = {record.name: next(iter(clone_markers[record.name]))
                                for record in native_data_objects
                                if len(clone_markers.get(record.name, ())) == 1
                                and record.object_type is not None
                                and Path(record.object_type.RelativePathWithExtension).suffix.lower() == '.biped'}
        effect_baseline = {}
        dialogue_baseline = {}
        function_baseline = {}
        
        for shot_index in range(len(camera_shots)):
            utils.print_step(f"Importing cinematic events for shot: {shot_index + 1}")
            
            spoken_cues = {}
            for dialogue_record in dialogue_shots[shot_index]:
                dialogue = CinematicDialogue.from_native(dialogue_record)
                event = dialogue.to_event(cin_scene_nwo, self.corinth, game=self.game)
                event.frame = frame + dialogue.frame - int(self.corinth)
                if self.game == 'reach':
                    spoken_cues[self.timeline_event_id(event, self.DIALOGUE_EVENT_ID)] = (
                        self.dialogue_signature(dialogue, dialogue.frame))
                object_events[dialogue.actor].append(len(cin_scene_nwo.cinematic_events) - 1)
            if self.game == 'reach':
                dialogue_baseline[str(shot_index)] = {'authored': spoken_cues, 'rows': list(spoken_cues.items())}
                
            foley = {}
            for music_record in music_shots[shot_index]:
                music = CinematicMusic.from_native(music_record)
                event = music.to_event(cin_scene_nwo, self.corinth)
                event.frame = frame + music.frame - int(self.corinth)
                if self.game == 'reach':
                    foley[self.timeline_event_id(event, self.FOLEY_EVENT_ID)] = self.foley_signature(
                        event.music, music.frame, music.stops_music_at_frame)
            if self.game == 'reach':
                foley_baseline[str(shot_index)] = {'authored': foley, 'rows': list(foley.items())}
                
            timed_effects, effect_rows = {}, []
            for effect_record in effect_shots[shot_index]:
                effect = CinematicEffect.from_native(effect_record)
                event = effect.to_event(cin_scene_nwo, self.corinth)
                event.frame = frame + effect.frame - int(self.corinth)
                if self.game == 'reach':
                    key = self.timeline_event_id(event, self.TIMED_EFFECT_EVENT_ID)
                    timed_effects[key] = self.effect_signature(event.effect, effect.frame, effect.marker_name, '')
                    effect_rows.append((key, self.effect_signature(
                        event.effect, effect.frame, effect.marker_name, effect.marker_parent)))
                object_events[effect.marker_parent].append(len(cin_scene_nwo.cinematic_events) - 1)
            if self.game == 'reach':
                effect_baseline[str(shot_index)] = {'authored': timed_effects, 'rows': effect_rows}
                
            object_functions, function_rows = {}, []
            for function_record in function_shots[shot_index]:
                keyframe = CinematicObjectFunctionKeyframe.from_native(function_record)
                event = keyframe.to_event(cin_scene_nwo, self.corinth)
                event.frame = frame + keyframe.frame - int(self.corinth)
                if self.game == 'reach':
                    key = self.timeline_event_id(event, self.FUNCTION_EVENT_ID)
                    signature = self.function_signature(keyframe, keyframe.frame)
                    function_rows.append((key, signature))
                    object_functions[key] = ['', *signature[1:]]
                object_events[keyframe.object].append(len(cin_scene_nwo.cinematic_events) - 1)
            if self.game == 'reach':
                function_baseline[str(shot_index)] = {'authored': object_functions, 'rows': function_rows}
                
            timed_scripts = {}
            for script_record in script_shots[shot_index]:
                if script_record.frame == int(self.corinth) and (clone := read_cinematic_player_weapon_clone(
                        script_record.script, self.corinth)) is not None and player_weapon_clones.get(clone[0]) == clone[1]:
                    continue
                script = CinematicCustomScript.from_native(script_record)
                event = script.to_event(cin_scene_nwo)
                event.frame = frame + script.frame - int(self.corinth)
                if self.game == 'reach' and script.script.strip():
                    key = self.timeline_event_id(event, self.TIMED_SCRIPT_EVENT_ID)
                    timed_scripts[key] = [script.frame, script_from_text(False, script.script)]
            if self.game == 'reach':
                script_baseline[str(shot_index)] = {'authored': timed_scripts, 'rows': list(timed_scripts.items())}
                
            utils.print_step(f"Importing cinematic lighting for shot: {shot_index + 1}")
            for assignment in lighting_shots[shot_index]:
                cin_lighting_path = assignment.lighting
                if not self.path_exists(cin_lighting_path):
                    continue
                
                subject = assignment.subject
                
                if subject < 0 or subject >= object_count:
                    continue
                
                marker = assignment.marker
                persist = assignment.persist
                with CinematicLightingTag(path=cin_lighting_path) as lighting_tag:
                    object_lighting[subject].append(lighting_tag.to_cinematic_lighting(marker, persist, shot_index))
            
            utils.print_step(f"Creating camera data for shot: {shot_index + 1}")
            shot_camera_name = f"{self.tag_path.ShortName}_shot{shot_index + 1}"
            shot_camera_data = bpy.data.cameras.new(shot_camera_name)
            shot_camera = bpy.data.objects.new(shot_camera_name, shot_camera_data)
            with CinematicCameraDocument(self.tag_path, tags_root=self.tags_root,
                                         game=self.game, must_exist=True) as settings_tag:
                shot_settings = settings_tag.block(settings_tag.tag.root(), 'shots')[shot_index]
                for name in ('header', 'footer'):
                    value = settings_tag.value(settings_tag.required_field(shot_settings, name).as_struct(), 'script')
                    setattr(shot_camera.nwo, name, bytes(value).rstrip(b'\x00').decode('utf-8-sig'))
                if self.game == 'reach':
                    shot_camera.nwo[self.SHOT_SCRIPT_BASELINE] = {
                        name: script_from_text(False, getattr(shot_camera.nwo, name))
                        for name in ('header', 'footer')
                    }
                settings_tag.read_shot_controls(shot_settings, shot_camera.nwo)
                if self.game == 'halo2a':
                    settings_tag.read_shot_effects(shot_settings, shot_camera, shot_index, len(camera_shots))
            shot_camera_data.display_size *= (1 / 0.03048) * import_transform.scale_factor()
            shot_camera_data.clip_end = 100000
            camera_objects.append(shot_camera)
            
            self.read_clip_planes(shot_camera.nwo, clip_plane_shots[shot_index])
            if self.game == 'halo2a':
                self.read_camera_event_settings(shot_camera.nwo, screen_effect_shots[shot_index],
                                                user_constraint_shots[shot_index], texture_movie_shots[shot_index])
            else:
                if self.game == 'reach':
                    self.read_reach_screen_effect(shot_camera.nwo, screen_effect_shots[shot_index],
                                                  shot_index, len(camera_shots))
                    self.read_input_constraints(shot_camera.nwo, user_constraint_shots[shot_index])
                elif screen_effect_shots[shot_index]:
                    shot_camera.nwo.screen_effect = screen_effect_shots[shot_index][-1].screen_effect.RelativePathWithExtension
                if self.game != 'reach' and user_constraint_shots[shot_index]:
                    for name, angle in zip(self.LOOK_LIMITS, user_constraint_shots[shot_index][-1].maximum_look_angles):
                        setattr(shot_camera.nwo, name, abs(angle))
            
            cam_frames = []
            
            timeline_marker = blender_scene.timeline_markers.new(shot_camera.name, frame=frame)
            timeline_marker.camera = shot_camera
            
            for camera_frame in camera_shots[shot_index]:
                cam_position = Vector(camera_frame.position) * 100
                cam_forward = Vector(camera_frame.forward).normalized()
                cam_up = Vector(camera_frame.up).normalized()
                focal_length = camera_frame.lens
                
                cam_left = cam_up.cross(cam_forward).normalized()
                
                matrix = Matrix((
                    (cam_forward[0], cam_left[0], cam_up[0], cam_position[0]),
                    (cam_forward[1], cam_left[1], cam_up[1], cam_position[1]),
                    (cam_forward[2], cam_left[2], cam_up[2], cam_position[2]),
                    (0, 0, 0, 1),
                ))
                
                cam_frame = CamFrame()
                cam_frame.matrix = import_transform.object_matrix(matrix @ camera_correction_matrix.to_4x4())
                cam_frame.lens = focal_length
                cam_frames.append(cam_frame)
            
            matrices = [cf.matrix.freeze() for cf in cam_frames]
            keyframe_matrices = len(set(matrices)) > 1
            camera_data_action = None
            camera_action = None
            shot_camera.matrix_world = matrices[0]
            dof_frames = [getattr(cf, 'dof', {}) for cf in camera_shots[shot_index]]
            dof_keys = dof_frames[0].keys()
            shot_camera.nwo.cinematic_dof_source = 'HALO'
            for name in dof_keys:
                value = dof_frames[0][name]
                setattr(shot_camera.nwo, 'cinematic_dof_' + name, bool(value) if name == 'enabled' else value)
            animated_dof = [name for name in dof_keys if len({cf[name] for cf in dof_frames}) > 1]
            if keyframe_matrices or animated_dof:
                camera_action = bpy.data.actions.new(f"{shot_camera.name}")
                slot = camera_action.slots.new('OBJECT', shot_camera.name)
                actions.append(camera_action)
                
                shot_camera.animation_data_create()
                shot_camera.animation_data.action = camera_action
                shot_camera.animation_data.last_slot_identifier = slot.identifier
                
                camera_fcurves = utils.get_fcurves(camera_action, slot)
            if keyframe_matrices:
                loc_curves = [camera_fcurves.new(data_path="location", index=i) for i in range(3)]

                shot_camera.rotation_mode = 'QUATERNION'
                rot_curves = [camera_fcurves.new(data_path="rotation_quaternion", index=i) for i in range(4)]
            for name in animated_dof:
                curve = camera_fcurves.new(data_path='nwo.cinematic_dof_' + name)
                for offset, values in enumerate(dof_frames):
                    point = curve.keyframe_points.insert(frame + offset, values[name], options={'FAST'})
                    point.interpolation = 'CONSTANT' if name == 'enabled' else 'LINEAR'
                curve.update()
                
            lenses = [cf.lens for cf in cam_frames]
            keyframe_lenses = len(set(lenses)) > 1
            shot_camera_data.sensor_width = film_aperture
            if self.game in {'halo3', 'halo3odst'}:
                # A 36 mm sensor keeps the complete clamped FOV range within
                # Blender's 1–5000 mm lens limits, including the narrowest view.
                shot_camera_data.sensor_width = 36.0
                # H3/ODST angle scaling makes this nonlinear; convert every lens
                # key rather than approximating the projection with a sensor size.
                lenses = [cinematic_blender_lens(lens, shot_camera_data.sensor_width, film_aperture,
                          16 / 9, game=self.game) for lens in lenses]
                shot_camera_data.sensor_fit = 'HORIZONTAL'
            shot_camera_data.lens = lenses[0]
            if keyframe_lenses:
                camera_data_action = bpy.data.actions.new(f"{shot_camera.name}_data")
                slot = camera_data_action.slots.new('CAMERA', shot_camera_data.name)
                
                shot_camera_data.animation_data_create()
                shot_camera_data.animation_data.action = camera_data_action
                shot_camera_data.animation_data.last_slot_identifier = slot.identifier
                
                camera_data_fcurves = utils.get_fcurves(camera_data_action, slot)
                lens_curve = camera_data_fcurves.new(data_path="lens")
                
            if keyframe_matrices or keyframe_lenses:
                shot_frame = frame
                for cf, lens in zip(cam_frames, lenses):
                    if keyframe_matrices:
                        loc, rot, _ = cf.matrix.decompose()
                        for i in range(3):
                            loc_curves[i].keyframe_points.insert(shot_frame, loc[i], options={'FAST'})

                        for i in range(4):
                            rot_curves[i].keyframe_points.insert(shot_frame, rot[i], options={'FAST'})
                        
                    if keyframe_lenses:
                        lens_curve.keyframe_points.insert(shot_frame, lens, options={'FAST'})
                        
                    shot_frame += 1

            shot_frames.append(frame)
            frame += frame_counts[shot_index]
            
        blender_scene.frame_start = 1
        blender_scene.frame_end = max(1, frame - 1)
        if self.game == 'reach':
            cin_scene_nwo[self.FOLEY_BASELINE] = json.dumps(foley_baseline)
            cin_scene_nwo[self.TIMED_SCRIPT_BASELINE] = json.dumps(script_baseline)
            cin_scene_nwo[self.TIMED_EFFECT_BASELINE] = json.dumps(effect_baseline)
            cin_scene_nwo[self.DIALOGUE_BASELINE] = json.dumps(dialogue_baseline)
            cin_scene_nwo[self.FUNCTION_BASELINE] = json.dumps(function_baseline)
        
        utils.print_tag("Cinematic Objects")
        
        for scene_record, data_record in zip(native_scene_objects, native_data_objects):
            name, variant = scene_record.name, scene_record.variant
            graph, obj = data_record.graph, data_record.object_type
            
            if self.path_exists(obj) or obj is None:
                cin_object = CinObject()
                cin_object.name = name
                cin_object.identifier = data_record.identifier or name
                cin_object.attachments = scene_record.attachments
                cin_object.variant = variant
                cin_object.graph_path = graph.Filename if self.path_exists(graph) else ''
                if graph is not None and not cin_object.graph_path:
                    utils.print_warning(f'{name}: missing cinematic animation graph {graph.RelativePathWithExtension}')
                cin_object.object_path = obj.Filename if obj is not None else ''
                cin_object.settings = scene_record.settings
                if markers := player_weapon_clones.get(name):
                    cin_object.settings.update(cinematic_clone_player_weapon=True,
                        cinematic_player_weapon_marker=markers[0], cinematic_player_weapon_child_marker=markers[1])
                if self.game == 'reach':
                    cin_object.shadow_shots = scene_record.shadow_shots
                cin_object.high_res_shots = scene_record.high_res_shots
                cin_object.cinematic_lighting = object_lighting.get(scene_record.index)
                cin_object.events = object_events.get(name, [])
                object_animations.append(cin_object)
                shots = []
                for idx in data_record.active_shots:
                    shots.append(idx + 1)
                    cin_object.cameras[idx] = camera_objects[idx]
                        
                utils.print_step(f"{name} is present in shots {shots}")
            else:
                utils.print_warning(f'{name}: missing cinematic object tag')
        
        light_tags = [path.Filename for path in scene_metadata.lights if self.path_exists(path)]
            
        extra_objects, extra_actions = import_extra_camera_tracks(
            blender_scene, extra_camera_tracks, film_aperture, shot_frames, self.scene_nwo,
            corinth=self.corinth, game=self.game)
        camera_objects.extend(extra_objects)
        actions.extend(extra_actions)
        return self.tag_path.ShortName, blender_scene, camera_objects, object_animations, scene_metadata.anchor, actions, shot_frames, light_tags
